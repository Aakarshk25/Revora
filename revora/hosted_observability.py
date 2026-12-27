"""Durable, redacted observability for the hosted draft-only pilot.

The public health check is read-only and only reports readiness and latency.
Private status tracks *recent* agent activity, not a persistent MCP session.
Small additive hosted-only tables are created lazily and idempotently; they do
not alter the upstream schema, its version marker, or any prospect data.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from functools import wraps
import os
import time
from typing import Any

from revora import storage
from revora.state import MIGRATIONS
from revora.turso_backend import LOCATOR

DB_TIMEOUT = 5.0
AGENT_RECENT_SECONDS = 300
AUTH_REJECTION_INTERVAL = 60
AUDIT_LIMIT = 200

# All persisted labels are internal literals. Never record tool inputs, URLs,
# header values, IP addresses, exception messages, or caller-controlled strings.
AGENT_ACTIONS = frozenset({
    "get_summary", "get_companies", "get_contacts", "get_campaigns", "get_drafts",
    "save_company", "save_contact", "create_campaign", "create_draft",
    "discover_leads", "get_status", "verify_contact", "get_audit_log",
    "search_companies", "search_contacts", "search_drafts",
})
WRITE_ACTIONS = AGENT_ACTIONS | frozenset({
    "add_company", "add_contact", "add_person", "add_campaign", "add_draft",
    "create_company", "create_contact", "save_campaign", "save_draft",
    "edit_company", "edit_contact", "edit_campaign", "edit_draft",
    "update_company", "update_contact", "update_campaign", "update_draft",
    "delete_company", "delete_contact", "delete_campaign", "delete_draft",
    "reject_draft", "approve_draft", "verify_email", "verify_contact",
    "discover", "save_discovery", "import_csv", "bulk_import", "bulk_add",
    "set_contact_phone", "change_password", "update_settings",
})
_REJECT_NEXT = 0.0

_STATUS_TABLE = """
CREATE TABLE IF NOT EXISTS hosted_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_write TEXT,
    last_seen TEXT,
    last_action TEXT,
    last_action_at TEXT,
    last_successful_tool_call TEXT,
    last_successful_at TEXT,
    last_error_at TEXT,
    invalid_token_count INTEGER NOT NULL DEFAULT 0,
    last_rejected_at TEXT
)
"""
_AUDIT_TABLE = """
CREATE TABLE IF NOT EXISTS hosted_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL,
    at TEXT NOT NULL
)
"""
_COLUMNS = (
    "last_write", "last_seen", "last_action", "last_action_at",
    "last_successful_tool_call", "last_successful_at", "last_error_at",
    "invalid_token_count", "last_rejected_at",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(dt: datetime | None = None) -> str:
    return (dt if dt is not None else _now()).isoformat(timespec="microseconds")


def _action(value: str, allowed: frozenset[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "other_action"


def _agent_configured() -> bool:
    token = os.environ.get("REVORA_AGENT_TOKEN", "")
    owner = os.environ.get("REVORA_OWNER_PASSWORD", "")
    return len(token) >= 32 and len(owner) >= 8 and token != owner


async def _validate_schema(db: Any) -> None:
    # Merely reaching a remote server or SELECT 1 alone is insufficient.
    async with db.execute("SELECT version FROM revora_hosted_schema WHERE id=1") as cur:
        row = await cur.fetchone()
    if not row or row[0] != len(MIGRATIONS):
        raise RuntimeError("Hosted schema is missing or incompatible")


async def _ensure_schema(db: Any) -> None:
    """Add telemetry tables without modifying production schema/version.

    Every DDL statement is idempotent, including under concurrent cold starts.
    Fast path is read-only; avoid writing schema on each status request/call.
    """
    async with db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?)",
        ("hosted_status", "hosted_audit_log"),
    ) as cur:
        names = {row[0] for row in await cur.fetchall()}
    if names == {"hosted_status", "hosted_audit_log"}:
        async with db.execute("SELECT id FROM hosted_status WHERE id=1") as cur:
            if await cur.fetchone():
                return
    await _validate_schema(db)
    # Multiple instances can race safely; no DROP, ALTER, version update.
    await db.execute(_STATUS_TABLE)
    await db.execute(_AUDIT_TABLE)
    await db.execute("INSERT OR IGNORE INTO hosted_status(id) VALUES (1)")
    await db.commit()


async def _audit(db: Any, *, actor: str, action: str, outcome: str, at: str) -> None:
    await db.execute(
        "INSERT INTO hosted_audit_log(actor,action,outcome,at) VALUES (?,?,?,?)",
        (actor, action, outcome, at),
    )
    # MAX(id) is indexed and stable even when concurrent inserts occur. IDs
    # can have gaps, so the retained count is at most AUDIT_LIMIT.
    await db.execute(
        "DELETE FROM hosted_audit_log WHERE id <= "
        "(SELECT COALESCE(MAX(id),0)-? FROM hosted_audit_log)",
        (AUDIT_LIMIT,),
    )


async def _work(callback, *, default=False):
    """Best-effort telemetry, bounded by a deadline; never break domain writes.

    A failed telemetry update must not convert an already committed mutation
    into a failed HTTP/tool response or trigger the user to retry the mutation.
    """
    async def invoke():
        async with storage.connect(LOCATOR, timeout=DB_TIMEOUT) as db:
            await _ensure_schema(db)
            return await callback(db)
    try:
        return await asyncio.wait_for(invoke(), timeout=DB_TIMEOUT)
    except Exception:
        # No raw driver diagnostics: they may contain remote credentials.
        return default


async def _probe() -> dict:
    async def query():
        async with storage.connect(LOCATOR, timeout=DB_TIMEOUT) as db:
            await _validate_schema(db)
    started = time.perf_counter()
    try:
        await asyncio.wait_for(query(), timeout=DB_TIMEOUT)
    except Exception:
        return {"status": "unavailable", "latency_ms": None}
    return {"status": "connected", "latency_ms": round((time.perf_counter() - started) * 1000, 1)}


async def public_health() -> tuple[dict, int]:
    """Public readiness: do not write, initialize tables or expose metadata."""
    database = await _probe()
    healthy = database["status"] == "connected"
    return {
        "status": "ok" if healthy else "degraded",
        "mode": "draft-only",
        "database": database,
    }, 200 if healthy else 503


async def record_agent_seen() -> bool:
    at = _stamp()

    async def op(db):
        await db.execute(
            "UPDATE hosted_status SET last_seen=? "
            "WHERE id=1 AND (last_seen IS NULL OR last_seen < ?)",
            (at, at),
        )
        await db.commit()
        return True
    return await _work(op)


async def record_agent_success(tool: str, write: bool = False) -> bool:
    """Record a completed successful tool call, not a JSON-RPC HTTP 200."""
    action = _action(tool, AGENT_ACTIONS)
    at = _stamp()

    async def op(db):
        await db.execute(
            "UPDATE hosted_status SET last_seen=? "
            "WHERE id=1 AND (last_seen IS NULL OR last_seen < ?)",
            (at, at),
        )
        await db.execute(
            "UPDATE hosted_status SET last_action=?,last_action_at=? "
            "WHERE id=1 AND (last_action_at IS NULL OR last_action_at < ?)",
            (action, at, at),
        )
        await db.execute(
            "UPDATE hosted_status SET last_successful_tool_call=?,last_successful_at=? "
            "WHERE id=1 AND (last_successful_at IS NULL OR last_successful_at < ?)",
            (action, at, at),
        )
        if write:
            await db.execute(
                "UPDATE hosted_status SET last_write=? "
                "WHERE id=1 AND (last_write IS NULL OR last_write < ?)",
                (at, at),
            )
        await _audit(db, actor="agent", action=action, outcome="success", at=at)
        await db.commit()
        return True
    return await _work(op)


async def record_agent_failure(tool: str) -> bool:
    """Mark a tool failure without inspecting or storing the exception/data."""
    action = _action(tool, AGENT_ACTIONS)
    at = _stamp()

    async def op(db):
        await db.execute(
            "UPDATE hosted_status SET last_seen=? "
            "WHERE id=1 AND (last_seen IS NULL OR last_seen < ?)",
            (at, at),
        )
        await db.execute(
            "UPDATE hosted_status SET last_action=?,last_action_at=? "
            "WHERE id=1 AND (last_action_at IS NULL OR last_action_at < ?)",
            (action, at, at),
        )
        await db.execute(
            "UPDATE hosted_status SET last_error_at=? "
            "WHERE id=1 AND (last_error_at IS NULL OR last_error_at < ?)",
            (at, at),
        )
        await _audit(db, actor="agent", action=action, outcome="failed", at=at)
        await db.commit()
        return True
    return await _work(op)


async def record_write(action: str, actor: str = "owner") -> bool:
    """Mark a successfully committed domain-data mutation, not telemetry DDL."""
    actor = actor if actor in ("owner", "agent") else "system"
    action = _action(action, WRITE_ACTIONS)
    at = _stamp()

    async def op(db):
        await db.execute(
            "UPDATE hosted_status SET last_write=? "
            "WHERE id=1 AND (last_write IS NULL OR last_write < ?)", (at, at),
        )
        if actor == "agent":
            # The direct bearer REST API may also mutate records. It is agent
            # activity, but not a successful MCP tool call.
            await db.execute(
                "UPDATE hosted_status SET last_seen=? "
                "WHERE id=1 AND (last_seen IS NULL OR last_seen < ?)", (at, at),
            )
            await db.execute(
                "UPDATE hosted_status SET last_action=?,last_action_at=? "
                "WHERE id=1 AND (last_action_at IS NULL OR last_action_at < ?)",
                (action, at, at),
            )
        await _audit(db, actor=actor, action=action, outcome="success", at=at)
        await db.commit()
        return True
    return await _work(op)


async def record_invalid_token() -> bool:
    """Coalesce token rejections (sampled count, not exact request count).

    A warm-instance throttle prevents most unauthenticated calls from opening
    DB connections at all. A conditional singleton update also coalesces across
    serverless instances. Never log token text or request details.
    """
    global _REJECT_NEXT
    monotonic = time.monotonic()
    if monotonic < _REJECT_NEXT:
        return False
    # No await before reserving the interval, so concurrent calls in a warm
    # ASGI event loop do not all open a DB connection.
    _REJECT_NEXT = monotonic + AUTH_REJECTION_INTERVAL
    now = _now()
    at = _stamp(now)
    cutoff = _stamp(now - timedelta(seconds=AUTH_REJECTION_INTERVAL))

    async def op(db):
        cursor = await db.execute(
            "UPDATE hosted_status SET invalid_token_count=invalid_token_count+1,last_rejected_at=? "
            "WHERE id=1 AND (last_rejected_at IS NULL OR last_rejected_at <= ?)",
            (at, cutoff),
        )
        changed = cursor.rowcount
        await cursor.close()
        if changed == 1:
            await _audit(db, actor="agent", action="token_rejected", outcome="rejected", at=at)
        await db.commit()
        return changed == 1
    return await _work(op)


def observe_agent(tool: str, write: bool = False):
    """Wrap a known MCP tool while preserving its signature and annotations."""
    def decorator(fn):
        @wraps(fn)
        async def wrapped(*args, **kwargs):
            try:
                result = await fn(*args, **kwargs)
            except Exception:
                await record_agent_failure(tool)
                raise
            await record_agent_success(tool, write=write)
            return result
        return wrapped
    return decorator


def _agent_status(data: dict, *, available: bool) -> dict:
    configured = _agent_configured()
    last_seen = data.get("last_seen")
    recent = False
    if last_seen:
        try:
            elapsed = (_now() - datetime.fromisoformat(last_seen)).total_seconds()
            recent = 0 <= elapsed <= AGENT_RECENT_SECONDS
        except (ValueError, TypeError):
            pass
    status = (
        "unavailable" if not available else
        "not_configured" if not configured else
        "recent" if recent else
        "stale" if last_seen else "never_connected"
    )
    last_success = data.get("last_successful_at") or ""
    failed_at = data.get("last_error_at") or ""
    rejected_at = data.get("last_rejected_at") or ""
    last_error = None
    if failed_at > last_success and failed_at >= rejected_at:
        last_error = "Agent tool failed."
    elif rejected_at > last_success:
        last_error = "Agent token rejected (sampled)."
    if not configured:
        last_error = "Agent token unavailable or not configured."
    return {
        "status": status,
        "connected": status == "recent",
        "token_configured": configured,
        "recent_window_seconds": AGENT_RECENT_SECONDS,
        "last_seen": last_seen,
        "last_action": data.get("last_action"),
        "last_successful_tool_call": data.get("last_successful_tool_call"),
        "last_successful_at": data.get("last_successful_at"),
        "last_error": last_error,
        "invalid_token_count": data.get("invalid_token_count", 0),
        "invalid_token_count_sampled": True,
        "last_rejected_at": data.get("last_rejected_at"),
    }


async def private_status() -> dict:
    """For authenticated owner-only dashboard; do not return this publicly."""
    database = await _probe()

    async def op(db):
        async with db.execute(
            "SELECT " + ",".join(_COLUMNS) + " FROM hosted_status WHERE id=1"
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise RuntimeError("Telemetry not initialized")
        data = dict(zip(_COLUMNS, tuple(row)))
        async with db.execute(
            "SELECT actor,action,outcome,at FROM hosted_audit_log ORDER BY id DESC LIMIT ?",
            (AUDIT_LIMIT,),
        ) as cur:
            audit = [dict(zip(("actor", "action", "outcome", "at"), tuple(r)))
                     for r in await cur.fetchall()]
        return data, audit

    result = await _work(op, default=None) if database["status"] == "connected" else None
    # Database connectivity and telemetry availability are different: if the
    # probe succeeds but the additive schema is missing/unwritable, show that.
    data, audit = result if result is not None else ({}, [])
    return {
        "database": {**database, "last_write": data.get("last_write"),
                     "telemetry_available": result is not None},
        "agent": _agent_status(data, available=result is not None),
        "audit_log": audit,
    }
