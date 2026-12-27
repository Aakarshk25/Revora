"""Owner-triggered in-app review reminders for the hosted draft-only pilot.

A heartbeat only marks existing scheduled reminders as due. This module has
no mail, WhatsApp, notification, model, discovery or delivery integration; it
does not create, act on, or change companies, contacts, campaigns or drafts.
Reminders are additive metadata, independent of the local follow-up sender.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hmac
import os
import secrets
import weakref
from typing import Any

import aiosqlite

from revora.state import MIGRATIONS, StateManager
from revora.turso_backend import LOCATOR

BATCH_LIMIT = 20
MAX_NOTE = 500
STATUSES = frozenset({"scheduled", "due", "cancelled", "completed"})
_TARGETS = {"draft": "outbox", "contact": "prospects", "campaign": "campaigns"}
_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

_DDL = (
    """CREATE TABLE IF NOT EXISTS hosted_review_reminders (
        id TEXT PRIMARY KEY,
        target_kind TEXT NOT NULL CHECK (target_kind IN ('draft','contact','campaign')),
        target_id TEXT NOT NULL,
        due_at TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK (status IN ('scheduled','due','cancelled','completed')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        due_marked_at TEXT,
        cancelled_at TEXT,
        completed_at TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS idx_hosted_review_due
        ON hosted_review_reminders(status,due_at,id)""",
    # Same target + due time can be active only once. Once dismissed or
    # cancelled, a new future reminder is an explicit new owner action.
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_hosted_review_unique
        ON hosted_review_reminders(target_kind,target_id,due_at)
        WHERE status IN ('scheduled','due')""",
    """CREATE TABLE IF NOT EXISTS hosted_review_heartbeat (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        last_heartbeat_at TEXT,
        last_attempt_at TEXT,
        last_due_count INTEGER NOT NULL DEFAULT 0,
        last_error TEXT
    )""",
)
_SCHEMA_NAMES = {
    "hosted_review_reminders", "idx_hosted_review_due",
    "idx_hosted_review_unique", "hosted_review_heartbeat",
}
_COLS = (
    "id", "target_kind", "target_id", "due_at", "note", "status",
    "created_at", "updated_at", "due_marked_at", "cancelled_at", "completed_at",
)
_HEARTBEAT_COLS = ("last_heartbeat_at", "last_attempt_at", "last_due_count", "last_error")


class SchedulerError(Exception):
    """Safe client response; no private driver diagnostics or credentials."""
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        self.detail = message
        super().__init__(message)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(dt: datetime | None = None) -> str:
    return (dt if dt is not None else _now()).astimezone(timezone.utc).isoformat(timespec="microseconds")


def _state(s: StateManager | None) -> StateManager:
    return s if s is not None else StateManager(LOCATOR)


def _lock(s):
    # Local serialization complements BEGIN IMMEDIATE, which protects
    # independent serverless workers sharing the same remote SQLite database.
    return _LOCKS.setdefault(asyncio.get_running_loop(), {}).setdefault(s.db_path, asyncio.Lock())


def _safe_error() -> SchedulerError:
    return SchedulerError(503, "Review scheduler temporarily unavailable. Retry later.")


async def _one(db, sql: str, args=()) -> dict | None:
    async with db.execute(sql, args) as cursor:
        row = await cursor.fetchone()
    return dict(row) if row is not None else None


async def _all(db, sql: str, args=()) -> list[dict]:
    async with db.execute(sql, args) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


async def _ensure(db) -> None:
    # No DDL on the normal path; migration is safe under concurrent cold
    # starts and doesn't touch upstream schema/user_version.
    async with db.execute(
        "SELECT name FROM sqlite_master WHERE name IN (?,?,?,?)",
        tuple(sorted(_SCHEMA_NAMES)),
    ) as cursor:
        names = {row[0] for row in await cursor.fetchall()}
    row = None
    if names == _SCHEMA_NAMES:
        row = await _one(db, "SELECT id FROM hosted_review_heartbeat WHERE id=1")
        if row is not None:
            return
    async with db.execute("SELECT version FROM revora_hosted_schema WHERE id=1") as cursor:
        version = await cursor.fetchone()
    if not version or version[0] != len(MIGRATIONS):
        raise SchedulerError(503, "Hosted database schema is unavailable or incompatible")
    for sql in _DDL:
        await db.execute(sql)
    await db.execute("INSERT OR IGNORE INTO hosted_review_heartbeat(id) VALUES(1)")
    await db.commit()


@asynccontextmanager
async def _write(s: StateManager):
    try:
        async with _lock(s):
            async with s._connect() as db:
                db.row_factory = aiosqlite.Row
                await _ensure(db)
                await db.execute("BEGIN IMMEDIATE")
                try:
                    yield db
                    await db.commit()
                except BaseException:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    raise
    except SchedulerError:
        raise
    except Exception:
        raise _safe_error() from None


def _record_id(value: str) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= 100
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or value.strip() != value):
        raise SchedulerError(422, "Provide a valid record ID")
    return value


def _due_timestamp(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        raise SchedulerError(422, "Provide a future due time with a timezone")
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None or dt.utcoffset() is None or dt <= _now():
            raise ValueError()
        return _stamp(dt)
    except (ValueError, TypeError, OverflowError):
        raise SchedulerError(422, "Provide a future due time with a timezone") from None


def _note(value: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_NOTE or "\x00" in value:
        raise SchedulerError(422, f"Reminder note may contain at most {MAX_NOTE} characters")
    return value.strip()


def cron_authorized(authorization: str | None) -> bool:
    """Cron is independently authenticated; app owner/agent tokens never pass."""
    key = os.environ.get("CRON_SECRET", "")
    if len(key) < 32:
        return False
    secret = key.encode("utf-8")
    for name in ("REVORA_OWNER_PASSWORD", "REVORA_AGENT_TOKEN", "REVORA_SESSION_SECRET"):
        other = os.environ.get(name, "")
        if other and hmac.compare_digest(secret, other.encode("utf-8")):
            return False
    if not isinstance(authorization, str) or len(authorization) > 8192:
        return False
    scheme, sep, value = authorization.partition(" ")
    return bool(sep and scheme.lower() == "bearer" and
                hmac.compare_digest(secret, value.encode("utf-8")))


async def schedule_reminder(s: StateManager | None, target_kind: str, target_id: str,
                            due_at: str, note: str = "") -> dict:
    """Schedule one future in-app review; duplicate retries are harmless."""
    if not isinstance(target_kind, str) or target_kind not in _TARGETS:
        raise SchedulerError(422, "Choose a draft, contact or campaign reminder")
    target_id = _record_id(target_id)
    due_at = _due_timestamp(due_at)
    note = _note(note)
    s = _state(s)
    async with _write(s) as db:
        # Revalidate the due timestamp after waiting for concurrent writers.
        if due_at <= _stamp():
            raise SchedulerError(422, "Choose a future review time")
        target = await _one(db, f"SELECT id FROM {_TARGETS[target_kind]} WHERE id=?", (target_id,))
        if target is None:
            raise SchedulerError(404, "Reminder target not found")
        existing = await _one(
            db, """SELECT id,status FROM hosted_review_reminders
                   WHERE target_kind=? AND target_id=? AND due_at=?
                   AND status IN ('scheduled','due')""",
            (target_kind, target_id, due_at),
        )
        if existing:
            return {**existing, "duplicate": True, "sending_enabled": False}
        id_ = secrets.token_hex(16)
        now = _stamp()
        # The unique partial index is an additional cross-instance guard even
        # if a deployment's driver changes how transactions are serialized.
        await db.execute(
            """INSERT INTO hosted_review_reminders
               (id,target_kind,target_id,due_at,note,status,created_at,updated_at)
               VALUES (?,?,?,?,?,'scheduled',?,?)""",
            (id_, target_kind, target_id, due_at, note, now, now),
        )
        return {"id": id_, "status": "scheduled", "duplicate": False,
                "due_at": due_at, "sending_enabled": False}


async def _terminal(s: StateManager | None, reminder_id: str, target: str) -> dict:
    reminder_id = _record_id(reminder_id)
    s = _state(s)
    async with _write(s) as db:
        current = await _one(db, "SELECT status FROM hosted_review_reminders WHERE id=?", (reminder_id,))
        if not current:
            raise SchedulerError(404, "Reminder not found")
        status = current["status"]
        if status == target:
            return {"id": reminder_id, "status": target, "duplicate": True, "sending_enabled": False}
        if status in {"completed", "cancelled"}:
            raise SchedulerError(409, "Reminder is already completed or cancelled")
        if target == "completed" and status != "due":
            raise SchedulerError(409, "Only a due review reminder can be completed")
        now = _stamp()
        column = "cancelled_at" if target == "cancelled" else "completed_at"
        await db.execute(
            f"UPDATE hosted_review_reminders SET status=?, updated_at=?, {column}=? "
            "WHERE id=? AND status=?",
            (target, now, now, reminder_id, status),
        )
        return {"id": reminder_id, "status": target, "duplicate": False, "sending_enabled": False}


async def cancel_reminder(s: StateManager | None, reminder_id: str) -> dict:
    return await _terminal(s, reminder_id, "cancelled")


async def complete_reminder(s: StateManager | None, reminder_id: str) -> dict:
    return await _terminal(s, reminder_id, "completed")


async def _heartbeat(db) -> dict:
    return await _one(db, "SELECT " + ",".join(_HEARTBEAT_COLS) +
                      " FROM hosted_review_heartbeat WHERE id=1") or {
        "last_heartbeat_at": None, "last_attempt_at": None,
        "last_due_count": 0, "last_error": None,
    }


async def list_reminders(s: StateManager | None, status: str = "",
                         page: int = 1, page_size: int = 25) -> dict:
    if not isinstance(status, str) or (status and status not in STATUSES):
        raise SchedulerError(422, "Invalid reminder status filter")
    if (type(page) is not int or type(page_size) is not int
            or not 1 <= page <= 100_000 or not 1 <= page_size <= 100):
        raise SchedulerError(422, "Invalid reminder page or page size")
    s = _state(s)
    where = " WHERE r.status=?" if status else ""
    args = (status,) if status else ()
    try:
        # Initialize additive objects once in a private context.
        async with _lock(s):
            async with s._connect() as db:
                db.row_factory = aiosqlite.Row
                await _ensure(db)
                rows = await _all(db, """SELECT status,COUNT(*) AS n
                                         FROM hosted_review_reminders GROUP BY status""")
                counts = dict.fromkeys(sorted(STATUSES), 0)
                counts.update({r["status"]: r["n"] for r in rows})
                total = counts[status] if status else sum(counts.values())
                items = await _all(
                    db, "SELECT " + ",".join("r." + col for col in _COLS) + """,
                        CASE r.target_kind
                          WHEN 'draft' THEN COALESCE(o.subject,'Target no longer exists')
                          WHEN 'campaign' THEN COALESCE(c.name,'Target no longer exists')
                          ELSE COALESCE(NULLIF(TRIM(COALESCE(p.first_name,'') || ' ' ||
                               COALESCE(p.last_name,'')),''), NULLIF(p.email,''), 'Target no longer exists')
                        END AS target_label,
                        CASE WHEN r.target_kind='draft' THEN o.id IS NULL
                             WHEN r.target_kind='campaign' THEN c.id IS NULL
                             ELSE p.id IS NULL END AS target_missing
                        FROM hosted_review_reminders r
                        LEFT JOIN outbox o ON r.target_kind='draft' AND o.id=r.target_id
                        LEFT JOIN campaigns c ON r.target_kind='campaign' AND c.id=r.target_id
                        LEFT JOIN prospects p ON r.target_kind='contact' AND p.id=r.target_id
                        """ + where + """
                        ORDER BY CASE r.status WHEN 'due' THEN 0 WHEN 'scheduled' THEN 1 ELSE 2 END,
                                 r.due_at ASC,r.id ASC LIMIT ? OFFSET ?
                        """,
                    (*args, page_size, (page - 1) * page_size),
                )
                heartbeat = await _heartbeat(db)
    except SchedulerError:
        raise
    except Exception:
        raise _safe_error() from None
    for item in items:
        item["target_missing"] = bool(item["target_missing"])
    return {
        "items": items, "total": total, "page": page, "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
        "counts": counts, "heartbeat": heartbeat,
        "sending_enabled": False, "mode": "in_app_review_only",
        "note": "Due reminders appear for human review only. No external notification or message is sent.",
    }


async def _record_failure(s: StateManager) -> None:
    """Preserve the last good heartbeat on a failed tick; best effort only."""
    try:
        async with _write(s) as db:
            await db.execute(
                """UPDATE hosted_review_heartbeat SET last_attempt_at=?,last_error=?
                   WHERE id=1""",
                (_stamp(), "Review scheduler temporarily unavailable."),
            )
    except Exception:
        pass


async def run_due(s: StateManager | None = None) -> dict:
    """Atomically mark at most 20 due reminders; no action on underlying lead.

    A retry after commit sees only still-scheduled rows. A crash before commit
    rolls back both state transitions and heartbeat. The transaction serializes
    concurrent cold instances; no dispatched messages or side effects exist.
    """
    s = _state(s)
    try:
        async with _write(s) as db:
            now = _stamp()
            pending = await _all(
                db, """SELECT id FROM hosted_review_reminders WHERE status='scheduled'
                       AND due_at<=? ORDER BY due_at ASC,id ASC LIMIT ?""",
                (now, BATCH_LIMIT),
            )
            ids = [row["id"] for row in pending]
            if ids:
                marks = ",".join("?" for _ in ids)
                await db.execute(
                    "UPDATE hosted_review_reminders SET status='due',due_marked_at=?,updated_at=? "
                    f"WHERE status='scheduled' AND id IN ({marks})", (now, now, *ids),
                )
            remaining = await _one(
                db, "SELECT COUNT(*) AS n FROM hosted_review_reminders "
                    "WHERE status='scheduled' AND due_at<=?", (now,),
            )
            await db.execute(
                """UPDATE hosted_review_heartbeat SET last_attempt_at=?,last_heartbeat_at=?,
                   last_due_count=?,last_error=NULL WHERE id=1""",
                (now, now, len(ids)),
            )
            heartbeat = await _heartbeat(db)
            return {
                "processed": len(ids), "remaining_due": remaining["n"], "heartbeat": heartbeat,
                "sending_enabled": False, "mode": "in_app_review_only",
            }
    except SchedulerError:
        await _record_failure(s)
        raise
    except Exception:
        await _record_failure(s)
        raise _safe_error() from None
