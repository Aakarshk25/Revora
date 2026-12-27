"""Single-owner hosted password rotation and versioned session primitives.

This additive hosted-only table does not alter the local Revora migrations.
The Vercel owner password is used only until the first successful in-app
change. After that, only a salted, bounded PBKDF2 verifier is accepted. The
session signing key is separate from the password, and every password change
atomically increments the session generation. No email, reset-token service,
credential endpoint, or remote write is triggered by importing this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import secrets
import time

from revora.state import StateManager


MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_BYTES = 1024
MIN_SESSION_SECRET_BYTES = 32
SESSION_TTL = 8 * 60 * 60
MAX_GENERATION = 2**63 - 1
KDF_ALGORITHM = "pbkdf2-sha256-v1"
KDF_ITERATIONS = 600_000
SALT_BYTES = 32
DIGEST_BYTES = 32

_TABLE = "hosted_owner_credential"
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    algorithm TEXT NOT NULL,
    salt_hex TEXT NOT NULL,
    verifier_hex TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    changed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


class CredentialStorageError(RuntimeError):
    """Safe, non-diagnostic error: do not disclose driver exception contents."""

    def __init__(self):
        super().__init__("Owner credentials are temporarily unavailable")


class CredentialChangeError(ValueError):
    """An expected password-change failure. ``code`` and message are safe."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class OwnerCredentialState:
    """Server-internal auth snapshot with a safe status-only conversion.

    Do not use a dataclass here: automatic dataclass serialization includes
    private fields. ``dict(state)`` and ordinary JSON encoders see only the
    three status fields. Hidden salt/verifier slots never contain raw passwords.
    """
    __slots__ = ("generation", "has_custom_verifier", "configured", "_salt", "_verifier")

    def __init__(self, generation: int, has_custom_verifier: bool, configured: bool,
                 salt: bytes = b"", verifier: bytes = b""):
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "has_custom_verifier", has_custom_verifier)
        object.__setattr__(self, "configured", configured)
        object.__setattr__(self, "_salt", salt)
        object.__setattr__(self, "_verifier", verifier)

    def __setattr__(self, name, value):
        raise AttributeError("Credential snapshots are immutable")

    def __iter__(self):
        yield "generation", self.generation
        yield "has_custom_verifier", self.has_custom_verifier
        yield "configured", self.configured

    def __repr__(self):
        return f"OwnerCredentialState({dict(self)!r})"


def _password_bytes(value: str) -> bytes | None:
    if not isinstance(value, str) or not value or len(value) > MAX_PASSWORD_BYTES:
        return None
    try:
        raw = value.encode("utf-8")
    except UnicodeError:
        return None
    return raw if len(raw) <= MAX_PASSWORD_BYTES else None


def _same(left: str, right: str) -> bool:
    """Compare fixed-size digests; avoid variable-length secret comparisons."""
    a, b = _password_bytes(left), _password_bytes(right)
    return bool(a and b) and hmac.compare_digest(hashlib.sha256(a).digest(), hashlib.sha256(b).digest())


def _bootstrap_password() -> str:
    value = os.environ.get("REVORA_OWNER_PASSWORD", "")
    agent = os.environ.get("REVORA_AGENT_TOKEN", "")
    if len(value) < MIN_PASSWORD_LENGTH or _password_bytes(value) is None or _same(value, agent):
        return ""
    return value


def session_secret() -> str:
    """Return a configured independent session key, or empty if unusable.

    Provision a random key out of band (never a user password or agent token).
    The string length check is a safety floor, not an entropy estimator.
    """
    value = os.environ.get("REVORA_SESSION_SECRET", "")
    raw = _password_bytes(value)
    if (raw is None or len(raw) < MIN_SESSION_SECRET_BYTES or
            _same(value, os.environ.get("REVORA_OWNER_PASSWORD", "")) or
            _same(value, os.environ.get("REVORA_AGENT_TOKEN", ""))):
        return ""
    return value


def _decode_fixed_hex(value, length: int) -> bytes:
    if not isinstance(value, str) or len(value) != length * 2:
        raise ValueError("Invalid stored credential")
    raw = bytes.fromhex(value)
    if len(raw) != length:
        raise ValueError("Invalid stored credential")
    return raw


async def owner_credential_state(s: StateManager) -> OwnerCredentialState:
    """Read the singleton verifier; bootstrap only if there is genuinely no row.

    If the DB cannot be read or contains an invalid verifier, fail closed.
    An unavailable DB must never re-enable an old deployment password.
    """
    try:
        async with s._connect() as db:
            async with db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                  (_TABLE,)) as cursor:
                exists = await cursor.fetchone()
            if not exists:
                # Additive, idempotent initialization in the hosted database;
                # no sales data or original schema version are modified.
                await db.execute(_SCHEMA)
                await db.commit()
            async with db.execute(f"SELECT algorithm, salt_hex, verifier_hex, generation FROM {_TABLE} WHERE id=1") as cursor:
                row = await cursor.fetchone()
        if row is None:
            return OwnerCredentialState(0, False, bool(_bootstrap_password()))
        algorithm, salt_hex, verifier_hex, generation = row
        if (algorithm != KDF_ALGORITHM or type(generation) is not int or
                not 1 <= generation <= MAX_GENERATION):
            raise ValueError("Invalid stored credential")
        return OwnerCredentialState(generation, True, True,
                                    _decode_fixed_hex(salt_hex, SALT_BYTES),
                                    _decode_fixed_hex(verifier_hex, DIGEST_BYTES))
    except Exception:
        raise CredentialStorageError() from None


def _derive(password: bytes, salt: bytes) -> bytes:
    # Fixed algorithm and cost: a malicious/corrupt DB row cannot choose an
    # arbitrary KDF iteration count. The bounded password input guards memory.
    return hashlib.pbkdf2_hmac("sha256", password, salt, KDF_ITERATIONS, dklen=DIGEST_BYTES)


async def verify_owner_password(s: StateManager, supplied: str, *,
                                credential_state: OwnerCredentialState | None = None) -> bool:
    """Check one candidate. Storage errors raise rather than allowing fallback.

    A caller that fetched a state for this request can pass that snapshot and
    issue only a cookie with *that same generation*. Do not cache it across
    requests; concurrent password changes revoke any old-generation session.
    """
    state = credential_state if credential_state is not None else await owner_credential_state(s)
    raw = _password_bytes(supplied)
    if not state.configured or raw is None:
        return False
    if not state.has_custom_verifier:
        return state.generation == 0 and _same(supplied, _bootstrap_password())
    try:
        candidate = await asyncio.to_thread(_derive, raw, state._salt)
    except (ValueError, OverflowError, RuntimeError):
        raise CredentialStorageError() from None
    return hmac.compare_digest(candidate, state._verifier)


async def current_session_generation(s: StateManager) -> int:
    """Get current generation (bootstrap 0, persisted verifier >=1)."""
    state = await owner_credential_state(s)
    if not state.configured:
        raise CredentialStorageError()
    return state.generation


_COMMON = frozenset({"password", "password1", "password123", "12345678", "123456789",
                     "qwertyui", "qwerty123", "abcdefgh", "letmein123", "admin123"})


def _validate_new_password(new: str, current: str) -> bytes:
    raw = _password_bytes(new)
    if (raw is None or len(new) < MIN_PASSWORD_LENGTH or not new.strip() or
            any(ord(char) < 32 or ord(char) == 127 for char in new)):
        raise CredentialChangeError("invalid_new", "Use a new password of at least 8 characters without control characters")
    if (new.casefold() in _COMMON or len(set(new)) == 1 or
            _same(new, current) or _same(new, os.environ.get("REVORA_OWNER_PASSWORD", "")) or
            _same(new, os.environ.get("REVORA_AGENT_TOKEN", "")) or _same(new, session_secret())):
        raise CredentialChangeError("invalid_new", "Choose a distinct, strong new password")
    return raw


async def change_owner_password(s: StateManager, current: str, new: str) -> int:
    """Change credentials and invalidate older sessions in one guarded write.

    Verify the current password first and use an atomic generation compare-and-
    swap. Two concurrent requests using one old password cannot both succeed.
    The original env password is not a reset mechanism after this succeeds;
    recovery requires the separately reviewed administrator recovery process.
    """
    if not session_secret():
        raise CredentialChangeError("not_configured", "Password change requires a separate configured session secret")
    state = await owner_credential_state(s)
    if not state.configured:
        raise CredentialChangeError("not_configured", "Owner authentication is not configured")
    if not await verify_owner_password(s, current, credential_state=state):
        raise CredentialChangeError("invalid_current", "Current password is incorrect")
    raw = _validate_new_password(new, current)
    if state.generation >= MAX_GENERATION:
        raise CredentialStorageError()
    generation = state.generation + 1
    salt = secrets.token_bytes(SALT_BYTES)
    try:
        digest = await asyncio.to_thread(_derive, raw, salt)
        async with s._connect() as db:
            args = (KDF_ALGORITHM, salt.hex(), digest.hex(), generation)
            if state.generation == 0:
                # The singleton primary key protects the bootstrap -> managed
                # transition from racing requests on different invocations.
                cursor = await db.execute(f"""INSERT INTO {_TABLE}
                    (id, algorithm, salt_hex, verifier_hex, generation) VALUES (1,?,?,?,?)
                    ON CONFLICT(id) DO NOTHING""", args)
            else:
                cursor = await db.execute(f"""UPDATE {_TABLE}
                    SET algorithm=?, salt_hex=?, verifier_hex=?, generation=?, changed_at=CURRENT_TIMESTAMP
                    WHERE id=1 AND generation=?""", (*args, state.generation))
            affected = cursor.rowcount
            await db.commit()
    except Exception:
        raise CredentialStorageError() from None
    if affected != 1:
        raise CredentialChangeError("conflict", "Credentials changed concurrently; sign in again and retry")
    return generation


def _generation_ok(generation: int) -> bool:
    return type(generation) is int and 0 <= generation <= MAX_GENERATION


def make_owner_session(secret: str, generation: int, *, ttl: int = SESSION_TTL) -> str:
    """Create an independent signed v2 cookie bound to a credential generation."""
    raw = _password_bytes(secret)
    if (raw is None or len(raw) < MIN_SESSION_SECRET_BYTES or not _generation_ok(generation) or
            type(ttl) is not int or not 1 <= ttl <= SESSION_TTL):
        raise ValueError("Session configuration is invalid")
    payload = f"v2.{generation}.{int(time.time()) + ttl}.{secrets.token_urlsafe(24)}"
    signature = hmac.new(raw, ("revora-owner-session-v2:" + payload).encode(), "sha256").hexdigest()
    return f"{payload}.{signature}"


def valid_owner_session(token: str, secret: str, generation: int) -> bool:
    """Verify signature, expiry and generation; legacy v1 tokens are rejected."""
    raw = _password_bytes(secret)
    if (raw is None or len(raw) < MIN_SESSION_SECRET_BYTES or not _generation_ok(generation) or
            not isinstance(token, str) or len(token) > 240):
        return False
    try:
        version, number, expiry_text, nonce, signature = token.split(".")
        expiry = int(expiry_text)
        now = int(time.time())
        if (version != "v2" or number != str(generation) or expiry_text != str(expiry) or
                not now < expiry <= now + SESSION_TTL or len(nonce) != 32 or
                not nonce.isascii() or not all(c.isalnum() or c in "_-" for c in nonce) or
                len(signature) != 64 or not signature.isascii()):
            return False
        payload = ".".join((version, number, expiry_text, nonce))
        expected = hmac.new(raw, ("revora-owner-session-v2:" + payload).encode(), "sha256").hexdigest()
        return hmac.compare_digest(signature, expected)
    except (TypeError, ValueError, OverflowError, UnicodeError):
        return False
