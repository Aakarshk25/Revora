"""Durable per-client authentication attempt budgets for the hosted pilot.

Reserve one attempt before checking a password or recovery token. Each
client/purpose has an independent fixed-window counter, shared across
serverless instances. Only keyed digests, a purpose and coarse window time
are stored; no addresses, forwarded headers or credentials are recorded.

Do not call this for normal authenticated cookies or agent bearer requests.
The limiter controls guessing from one client, not distributed guessing; it
does not introduce an account-wide owner lockout. A production limiter failure
must fail closed rather than permit an unbounded password KDF/guess attempt.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import os
import time
import weakref

from revora import hosted_credentials
from revora.state import StateManager


WINDOW_SECONDS = 10 * 60
ATTEMPT_LIMITS = {"login": 15, "basic": 15, "recover": 8}
# Keep the current and immediately preceding windows, and prune expired rows
# in bounded batches on subsequent auth attempts. One row per client/purpose
# avoids a per-attempt audit table. No global account quota means other clients
# cannot intentionally exhaust the owner's individual attempt budget.
RETENTION_WINDOWS = 2
PRUNE_BATCH = 128
AUTH_DB_TIMEOUT = 8.0
_LOCKS = weakref.WeakKeyDictionary()

_TABLE = "hosted_auth_attempt_buckets"
_INDEX = "idx_hosted_auth_attempt_bucket_window"
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    purpose TEXT NOT NULL CHECK (purpose IN ('login','basic','recover')),
    client_digest TEXT NOT NULL CHECK (length(client_digest) = 64),
    window_start INTEGER NOT NULL,
    attempts INTEGER NOT NULL CHECK (attempts >= 0 AND attempts <= 15),
    PRIMARY KEY (purpose, client_digest)
)
"""
_INDEX_SCHEMA = f"CREATE INDEX IF NOT EXISTS {_INDEX} ON {_TABLE}(window_start)"


class AuthLimitError(RuntimeError):
    """A safe failure that never includes an address, digest or driver error."""

    def __init__(self):
        super().__init__("Authentication is temporarily unavailable")


class AuthAttempt:
    """Server-internal reservation; JSON conversion only includes safe status.

    Keep the exact original window and bucket for a bounded success refund.
    The caller must pass this instance once after successful credential proof.
    """
    __slots__ = ("allowed", "retry_after", "enabled", "_window_start", "_purpose", "_digest", "_refunded")

    def __init__(self, allowed: bool, retry_after: int = 0, enabled: bool = True, *,
                 window_start: int = 0, purpose: str = "", digest: str = ""):
        self.allowed = allowed
        self.retry_after = retry_after
        self.enabled = enabled
        self._window_start = window_start
        self._purpose = purpose
        self._digest = digest
        self._refunded = False

    def __iter__(self):
        yield "allowed", self.allowed
        yield "retry_after", self.retry_after
        yield "enabled", self.enabled

    def __repr__(self):
        return f"AuthAttempt({dict(self)!r})"


def _client_ip(request, *, vercel: bool) -> str:
    """Use only the documented edge-overwritten header on Vercel.

    In non-Vercel deployments the trusted ASGI peer is the source of identity;
    never accept X-Forwarded-For, Forwarded, X-Real-IP or similar supplied
    forwarding headers. Reject a missing/ambiguous identity rather than using
    random identities (which would bypass the limit).
    """
    if vercel:
        try:
            values = request.headers.getlist("x-vercel-forwarded-for")
        except (AttributeError, TypeError):
            raise AuthLimitError() from None
        if len(values) != 1:
            raise AuthLimitError()
        raw = values[0]
    else:
        raw = getattr(getattr(request, "client", None), "host", None)
    if not isinstance(raw, str) or len(raw) > 64:
        raise AuthLimitError()
    raw = raw.strip()
    # A chain, port, IPv6 scope identifier or hostname is not a single IP.
    # IPv4-mapped IPv6 spellings are normalized to one IPv4 bucket.
    if not raw or any(c in raw for c in (",", "%", "[", "]")):
        raise AuthLimitError()
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        raise AuthLimitError() from None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.compressed


def _bucket(request, purpose: str) -> str | None:
    if not isinstance(purpose, str) or purpose not in ATTEMPT_LIMITS:
        raise AuthLimitError()
    vercel = os.environ.get("VERCEL") == "1"
    # Local synthetic TestClient requests may have a non-IP hostname. The
    # explicit local-only fixture escape is never effective on Vercel.
    if not vercel and os.environ.get("REVORA_AUTH_LIMITS_DISABLED") == "1":
        return None
    secret = hosted_credentials.session_secret()
    if not secret:
        raise AuthLimitError()
    try:
        address = _client_ip(request, vercel=vercel)
        return hmac.new(secret.encode("utf-8"),
                        b"revora-auth-limit-v1\0" + purpose.encode("ascii") + b"\0" + address.encode("ascii"),
                        hashlib.sha256).hexdigest()
    except (UnicodeError, TypeError, ValueError, AttributeError):
        raise AuthLimitError() from None


async def _ensure_schema(db) -> None:
    async with db.execute("SELECT name FROM sqlite_master WHERE name IN (?,?)", (_TABLE, _INDEX)) as cursor:
        present = {row[0] for row in await cursor.fetchall()}
    if _TABLE not in present or _INDEX not in present:
        await db.execute(_SCHEMA)
        await db.execute(_INDEX_SCHEMA)
        await db.commit()


def _lock(s: StateManager):
    # Serializing this short transaction in one event loop avoids SQLite and
    # local libSQL workers waiting on one another. The SQL UPSERT/transaction
    # still performs the cross-instance check; a process lock is not relied
    # upon to enforce the rate limit in a serverless deployment.
    key = getattr(s, "db_path", id(s))
    return _LOCKS.setdefault(asyncio.get_running_loop(), weakref.WeakValueDictionary()).setdefault(key, asyncio.Lock())


async def reserve_auth_attempt(s: StateManager, request, purpose: str) -> AuthAttempt:
    """Atomically reserve one bounded attempt, or deny with Retry-After seconds.

    This shared SQL upsert is the authoritative race-safe budget check. A
    blocked counter does not grow. A clock moving backward must not reset a
    still-active future window. Expired rows are removed opportunistically,
    without denying all clients due to a single global row-cap/owner counter.
    """
    digest = _bucket(request, purpose)
    if digest is None:
        return AuthAttempt(True, enabled=False)
    limit = ATTEMPT_LIMITS[purpose]
    try:
        async with asyncio.timeout(AUTH_DB_TIMEOUT), _lock(s):
            now = int(time.time())
            window = now - now % WINDOW_SECONDS
            async with s._connect() as db:
                await _ensure_schema(db)
                # Bounded cleanup via an indexed, deterministic subquery. Only
                # obsolete windows are removed; active-client budgets survive.
                await db.execute(f"""DELETE FROM {_TABLE} WHERE rowid IN (
                    SELECT rowid FROM {_TABLE} WHERE window_start <= ?
                    ORDER BY window_start, rowid LIMIT ?
                )""", (window - RETENTION_WINDOWS * WINDOW_SECONDS, PRUNE_BATCH))
                cursor = await db.execute(f"""INSERT INTO {_TABLE}(purpose,client_digest,window_start,attempts)
                    VALUES (?,?,?,1)
                    ON CONFLICT(purpose,client_digest) DO UPDATE SET
                        window_start=excluded.window_start,
                        attempts=CASE WHEN {_TABLE}.window_start=excluded.window_start
                                      THEN {_TABLE}.attempts+1 ELSE 1 END
                    WHERE {_TABLE}.window_start < excluded.window_start
                       OR ({_TABLE}.window_start=excluded.window_start AND {_TABLE}.attempts < ?)
                """, (purpose, digest, window, limit))
                affected = cursor.rowcount
                retry_after = 0
                if affected == 0:
                    async with db.execute(f"SELECT window_start FROM {_TABLE} WHERE purpose=? AND client_digest=?",
                                          (purpose, digest)) as result:
                        row = await result.fetchone()
                    # A previous clock ahead of ours must not allow the counter to
                    # reset early or return arbitrarily large, corrupt delays.
                    retry_after = min(WINDOW_SECONDS, max(1, (int(row[0]) if row else window) + WINDOW_SECONDS - now))
                elif affected != 1:
                    raise AuthLimitError()
                await db.commit()
    except Exception:
        # Driver error text may contain queries, hostnames or connection info.
        # Refuse the credential check; never let storage errors bypass limits.
        raise AuthLimitError() from None
    if affected == 0:
        return AuthAttempt(False, retry_after, window_start=window, purpose=purpose, digest=digest)
    return AuthAttempt(True, window_start=window, purpose=purpose, digest=digest)


async def auth_success(s: StateManager, request, purpose: str, *,
                       attempt: AuthAttempt | None = None) -> bool:
    """Refund only one reserved attempt after a successful credential check.

    Require the actual reservation from this request, not just the current
    time window: a slow password check crossing the boundary must not credit
    a later attempt. A failed refund safely leaves the attempt counted. A
    success does not wipe failures from the same client (e.g. a shared NAT).
    """
    if (not isinstance(attempt, AuthAttempt) or not attempt.enabled or
            not attempt.allowed or attempt._refunded or attempt._purpose != purpose):
        return False
    # Mark before the first await, so two invocations within the same request
    # cannot refund the same reservation twice.
    attempt._refunded = True
    try:
        digest = _bucket(request, purpose)
        if not digest or not hmac.compare_digest(digest, attempt._digest):
            return False
        async with asyncio.timeout(AUTH_DB_TIMEOUT), _lock(s):
            async with s._connect() as db:
                cursor = await db.execute(f"""UPDATE {_TABLE} SET attempts=attempts-1
                    WHERE purpose=? AND client_digest=? AND window_start=? AND attempts>0
                """, (purpose, digest, attempt._window_start))
                affected = cursor.rowcount
                await db.commit()
                return affected == 1
    except Exception:
        # Refund is optional; never refund another bucket as a fallback.
        return False
