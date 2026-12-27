"""Secure hosted owner rotation; no live DB, credentials, or provider calls."""
import asyncio
from contextlib import asynccontextmanager
import sqlite3
import libsql

import pytest
import pytest_asyncio

from revora import storage
from revora import hosted_credentials as credentials
from revora.state import StateManager
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed


BOOTSTRAP = "fixture-bootstrap-password"
NEW = "fixture-distinct-new-password"
SECOND = "second-unique-fixture-password"
AGENT = "fixture-agent-token-with-sufficient-length"
SESSION_KEY = "fixture-independent-session-key-with-length"
RECOVERY = "fixture-admin-recovery-token-unique-and-long"
RECOVERY_2 = "fixture-second-admin-recovery-token-independent"


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("REVORA_OWNER_PASSWORD", BOOTSTRAP)
    monkeypatch.setenv("REVORA_AGENT_TOKEN", AGENT)
    monkeypatch.setenv("REVORA_SESSION_SECRET", SESSION_KEY)
    monkeypatch.delenv("REVORA_RECOVERY_TOKEN", raising=False)


@pytest_asyncio.fixture(params=["local", "hosted_adapter", "libsql_adapter"])
async def dbstate(request, tmp_path):
    path = tmp_path / "credentials.sqlite"
    if request.param == "local":
        state = StateManager(str(path))
        await state.init_db()
        yield state
        return
    seed = await build_seed()
    with sqlite3.connect(path) as db:
        db.executescript(seed)
    prefix = "credential_fixture"
    if request.param == "hosted_adapter":
        backend = TursoBackend(lambda: sqlite3.connect(path), sqlite3.Row, sqlite3.IntegrityError)
    else:
        # Exercise the actual local libSQL driver and transaction semantics
        # through the same adapter used for a libsql:// hosted database.
        backend = TursoBackend(lambda: libsql.connect(database=str(path)), sqlite3.Row, libsql.Error)
    storage.register_backend(prefix, backend)
    try:
        state = StateManager(prefix + ":revora")
        await state.init_db()
        yield state
    finally:
        storage.unregister_backend(prefix)


@pytest.mark.asyncio
async def test_bootstrap_and_rotation(dbstate, monkeypatch):
    initial = await credentials.owner_credential_state(dbstate)
    assert (initial.configured, initial.has_custom_verifier, initial.generation) == (True, False, 0)
    assert await credentials.verify_owner_password(dbstate, BOOTSTRAP, credential_state=initial)
    assert not await credentials.verify_owner_password(dbstate, "incorrect")
    token0 = credentials.make_owner_session(credentials.session_secret(), initial.generation)
    assert credentials.valid_owner_session(token0, SESSION_KEY, 0)

    generation = await credentials.change_owner_password(dbstate, BOOTSTRAP, NEW)
    assert generation == 1
    state = await credentials.owner_credential_state(dbstate)
    assert (state.configured, state.has_custom_verifier, state.generation) == (True, True, 1)
    assert await credentials.current_session_generation(dbstate) == 1
    assert not credentials.valid_owner_session(token0, SESSION_KEY, state.generation)
    assert await credentials.verify_owner_password(dbstate, NEW, credential_state=state)
    assert not await credentials.verify_owner_password(dbstate, BOOTSTRAP)
    token1 = credentials.make_owner_session(SESSION_KEY, state.generation)
    assert credentials.valid_owner_session(token1, SESSION_KEY, 1)
    # Changing an env secret is NOT an in-app recovery route after enrollment.
    monkeypatch.setenv("REVORA_OWNER_PASSWORD", "another-bootstrap-fixture")
    assert not await credentials.verify_owner_password(dbstate, "another-bootstrap-fixture")
    assert await credentials.verify_owner_password(dbstate, NEW)
    assert await credentials.change_owner_password(dbstate, NEW, SECOND) == 2
    assert not credentials.valid_owner_session(token1, SESSION_KEY, 2)
    assert not await credentials.verify_owner_password(dbstate, NEW)
    assert await credentials.verify_owner_password(dbstate, SECOND)
    assert state._salt != (await credentials.owner_credential_state(dbstate))._salt

    # The actual store contains only a salt, verifier, algorithm and metadata.
    async with dbstate._connect() as db:
        async with db.execute("SELECT * FROM hosted_owner_credential") as cursor:
            row = tuple(await cursor.fetchone())
    serialized = repr(row)
    assert all(secret not in serialized for secret in (BOOTSTRAP, NEW, SECOND, AGENT, SESSION_KEY))
    assert len(row[2]) == 64 and len(row[3]) == 64
    assert row[4] == 2
    assert row[2] not in repr(state) and state._verifier.hex() not in repr(state)
    # An accidental FastAPI encoding cannot serialize the hidden verifier.
    from fastapi.encoders import jsonable_encoder
    assert jsonable_encoder(state) == {"generation": 1, "has_custom_verifier": True, "configured": True}


@pytest.mark.asyncio
async def test_invalid_passwords_and_disabled_change(dbstate, monkeypatch):
    monkeypatch.delenv("REVORA_SESSION_SECRET")
    assert await credentials.verify_owner_password(dbstate, BOOTSTRAP)
    with pytest.raises(credentials.CredentialChangeError) as error:
        await credentials.change_owner_password(dbstate, BOOTSTRAP, NEW)
    assert error.value.code == "not_configured"
    assert await credentials.current_session_generation(dbstate) == 0
    monkeypatch.setenv("REVORA_SESSION_SECRET", AGENT)
    assert credentials.session_secret() == ""
    monkeypatch.setenv("REVORA_SESSION_SECRET", SESSION_KEY)
    with pytest.raises(credentials.CredentialChangeError) as error:
        await credentials.change_owner_password(dbstate, "incorrect", NEW)
    assert error.value.code == "invalid_current"
    for invalid in ("short", BOOTSTRAP, AGENT, SESSION_KEY, "password1", "aaaaaaaa", "line\nbreak", "x" * 1025):
        with pytest.raises(credentials.CredentialChangeError) as error:
            await credentials.change_owner_password(dbstate, BOOTSTRAP, invalid)
        assert error.value.code == "invalid_new"
        assert invalid not in str(error.value) or invalid == "short"
    assert await credentials.current_session_generation(dbstate) == 0
    assert not await credentials.verify_owner_password(dbstate, "x" * 1025)


@pytest.mark.asyncio
async def test_concurrent_changes_only_one_succeeds(dbstate):
    # Test bootstrap insertion, and then the generation-guarded UPDATE.
    for old, first, second, expected in (
        (BOOTSTRAP, NEW, SECOND, 1),
        (None, "third-fixture-password", "fourth-fixture-password", 2),
    ):
        if old is None:
            old = NEW if await credentials.verify_owner_password(dbstate, NEW) else SECOND
        results = await asyncio.gather(
            credentials.change_owner_password(dbstate, old, first),
            credentials.change_owner_password(dbstate, old, second),
            return_exceptions=True,
        )
        assert results.count(expected) == 1
        loser = next(r for r in results if r != expected)
        assert isinstance(loser, credentials.CredentialChangeError)
        assert loser.code in {"conflict", "invalid_current"}
        assert await credentials.current_session_generation(dbstate) == expected
        assert not await credentials.verify_owner_password(dbstate, old)
        assert sum((await asyncio.gather(credentials.verify_owner_password(dbstate, first),
                                         credentials.verify_owner_password(dbstate, second)))) == 1


@pytest.mark.asyncio
async def test_storage_unavailable_and_corrupt_fail_closed(dbstate):
    class Unavailable:
        @asynccontextmanager
        async def _connect(self):
            raise OSError("driver error with fake secret that must not escape")
            yield
    with pytest.raises(credentials.CredentialStorageError) as error:
        await credentials.verify_owner_password(Unavailable(), BOOTSTRAP)
    assert "fake secret" not in str(error.value)
    await credentials.change_owner_password(dbstate, BOOTSTRAP, NEW)
    async with dbstate._connect() as db:
        await db.execute("UPDATE hosted_owner_credential SET algorithm='unbounded-kdf' WHERE id=1")
        await db.commit()
    with pytest.raises(credentials.CredentialStorageError):
        await credentials.verify_owner_password(dbstate, NEW)
    with pytest.raises(credentials.CredentialStorageError):
        await credentials.verify_owner_password(dbstate, BOOTSTRAP)
    with pytest.raises(credentials.CredentialStorageError):
        await credentials.current_session_generation(dbstate)


def test_sessions_expiry_tampering_version_and_separate_signer(monkeypatch):
    monkeypatch.setattr(credentials.time, "time", lambda: 1_000_000)
    token = credentials.make_owner_session(SESSION_KEY, 3, ttl=20)
    assert credentials.valid_owner_session(token, SESSION_KEY, 3)
    assert not credentials.valid_owner_session(token, SESSION_KEY, 4)
    assert not credentials.valid_owner_session(token, BOOTSTRAP, 3)
    assert not credentials.valid_owner_session(token, AGENT, 3)
    pieces = token.split(".")
    pieces[-1] = ("0" if pieces[-1][0] != "0" else "1") + pieces[-1][1:]
    assert not credentials.valid_owner_session(".".join(pieces), SESSION_KEY, 3)
    assert not credentials.valid_owner_session("legacy.auth.v1", SESSION_KEY, 3)
    assert not credentials.valid_owner_session(token.replace(".3.", ".03.", 1), SESSION_KEY, 3)
    assert not credentials.valid_owner_session(None, SESSION_KEY, 3)
    monkeypatch.setattr(credentials.time, "time", lambda: 1_000_020)
    assert not credentials.valid_owner_session(token, SESSION_KEY, 3)
    with pytest.raises(ValueError):
        credentials.make_owner_session(SESSION_KEY, 3, ttl=credentials.SESSION_TTL + 1)
    with pytest.raises(ValueError):
        credentials.make_owner_session("short", 3)


@pytest.mark.asyncio
async def test_recovery_disabled_and_invalid(dbstate, monkeypatch):
    assert not await credentials.recovery_available(dbstate)
    for invalid in ("short", BOOTSTRAP, AGENT, SESSION_KEY, "x " * 20):
        monkeypatch.setenv("REVORA_RECOVERY_TOKEN", invalid)
        assert not await credentials.recovery_available(dbstate)
        with pytest.raises(credentials.CredentialChangeError) as error:
            await credentials.recover_owner_password(dbstate, invalid, NEW)
        assert error.value.code == "not_configured"
    monkeypatch.setenv("REVORA_RECOVERY_TOKEN", RECOVERY)
    monkeypatch.delenv("REVORA_SESSION_SECRET")
    assert not await credentials.recovery_available(dbstate)
    monkeypatch.setenv("REVORA_SESSION_SECRET", SESSION_KEY)
    assert await credentials.recovery_available(dbstate)
    with pytest.raises(credentials.CredentialChangeError) as error:
        await credentials.recover_owner_password(dbstate, "bad-token", NEW)
    assert error.value.code == "invalid_recovery"
    assert "bad-token" not in str(error.value)
    assert await credentials.recovery_available(dbstate)
    for invalid in ("short", BOOTSTRAP, RECOVERY, AGENT, SESSION_KEY):
        with pytest.raises(credentials.CredentialChangeError) as error:
            await credentials.recover_owner_password(dbstate, RECOVERY, invalid)
        assert error.value.code == "invalid_new"
        assert await credentials.recovery_available(dbstate)
    assert await credentials.current_session_generation(dbstate) == 0
    assert await credentials.verify_owner_password(dbstate, BOOTSTRAP)


@pytest.mark.asyncio
async def test_recovery_consumes_token_rotates_sessions_and_rejects_reuse(dbstate, monkeypatch):
    monkeypatch.setenv("REVORA_RECOVERY_TOKEN", RECOVERY)
    token0 = credentials.make_owner_session(SESSION_KEY, 0)
    assert await credentials.recovery_available(dbstate)
    assert await credentials.recover_owner_password(dbstate, RECOVERY, NEW) == 1
    assert not await credentials.recovery_available(dbstate)
    assert await credentials.verify_owner_password(dbstate, NEW)
    assert not await credentials.verify_owner_password(dbstate, BOOTSTRAP)
    assert not credentials.valid_owner_session(token0, SESSION_KEY, 1)
    with pytest.raises(credentials.CredentialChangeError) as error:
        await credentials.recover_owner_password(dbstate, RECOVERY, SECOND)
    assert error.value.code == "invalid_recovery"
    assert await credentials.current_session_generation(dbstate) == 1

    # The ledger keeps digests permanently across successive administrator
    # tokens; replacing an env variable is not permission to replay an old one.
    monkeypatch.setenv("REVORA_RECOVERY_TOKEN", RECOVERY_2)
    assert await credentials.recovery_available(dbstate)
    token1 = credentials.make_owner_session(SESSION_KEY, 1)
    assert await credentials.recover_owner_password(dbstate, RECOVERY_2, SECOND) == 2
    assert not credentials.valid_owner_session(token1, SESSION_KEY, 2)
    monkeypatch.setenv("REVORA_RECOVERY_TOKEN", RECOVERY)
    monkeypatch.setenv("REVORA_SESSION_SECRET", "fixture-new-independent-session-key-rotated")
    assert not await credentials.recovery_available(dbstate)
    with pytest.raises(credentials.CredentialChangeError) as error:
        await credentials.recover_owner_password(dbstate, RECOVERY, NEW)
    assert error.value.code == "invalid_recovery"
    assert await credentials.verify_owner_password(dbstate, SECOND)
    async with dbstate._connect() as db:
        async with db.execute("SELECT token_digest,generation FROM hosted_owner_recovery_receipt ORDER BY generation") as cursor:
            rows = [tuple(row) for row in await cursor.fetchall()]
    assert [row[1] for row in rows] == [1, 2]
    assert all(len(row[0]) == 64 for row in rows)
    assert all(secret not in repr(rows) for secret in (RECOVERY, RECOVERY_2, NEW, SECOND, BOOTSTRAP))


@pytest.mark.asyncio
async def test_recovery_rollback_preserves_unused_token_on_credential_failure(dbstate, monkeypatch):
    monkeypatch.setenv("REVORA_RECOVERY_TOKEN", RECOVERY)
    assert await credentials.recovery_available(dbstate)
    # Real DB failure *after* token receipt insertion. The transaction must
    # roll back the receipt and password together, even through libSQL.
    async with dbstate._connect() as db:
        await db.execute("""CREATE TRIGGER credential_fixture_fail BEFORE INSERT ON hosted_owner_credential
                            BEGIN SELECT RAISE(ABORT, 'injected credential write failure'); END""")
        await db.commit()
    with pytest.raises(credentials.CredentialStorageError) as error:
        await credentials.recover_owner_password(dbstate, RECOVERY, NEW)
    assert "injected" not in str(error.value)
    assert RECOVERY not in str(error.value)
    assert await credentials.recovery_available(dbstate)
    assert await credentials.current_session_generation(dbstate) == 0
    assert await credentials.verify_owner_password(dbstate, BOOTSTRAP)
    async with dbstate._connect() as db:
        await db.execute("DROP TRIGGER credential_fixture_fail")
        await db.commit()
    assert await credentials.recover_owner_password(dbstate, RECOVERY, NEW) == 1


@pytest.mark.asyncio
async def test_recovery_concurrent_only_one_and_conflict_rollback(dbstate, monkeypatch):
    monkeypatch.setenv("REVORA_RECOVERY_TOKEN", RECOVERY)
    assert await credentials.recovery_available(dbstate)
    real_write = credentials._write_verifier
    async def conflict(*args, **kwargs):
        return 0
    monkeypatch.setattr(credentials, "_write_verifier", conflict)
    with pytest.raises(credentials.CredentialChangeError) as error:
        await credentials.recover_owner_password(dbstate, RECOVERY, NEW)
    assert error.value.code == "conflict"
    assert await credentials.recovery_available(dbstate)
    assert await credentials.current_session_generation(dbstate) == 0
    monkeypatch.setattr(credentials, "_write_verifier", real_write)
    results = await asyncio.gather(
        credentials.recover_owner_password(dbstate, RECOVERY, NEW),
        credentials.recover_owner_password(dbstate, RECOVERY, SECOND),
        return_exceptions=True,
    )
    assert results.count(1) == 1
    loser = next(r for r in results if r != 1)
    # A backend that refuses a concurrent transaction can fail closed with a
    # storage error instead of the logical replay error; never retry silently.
    assert isinstance(loser, (credentials.CredentialChangeError, credentials.CredentialStorageError))
    if isinstance(loser, credentials.CredentialChangeError):
        assert loser.code in {"invalid_recovery", "conflict"}
    assert await credentials.current_session_generation(dbstate) == 1
    assert not await credentials.recovery_available(dbstate)
    assert sum(await asyncio.gather(credentials.verify_owner_password(dbstate, NEW),
                                    credentials.verify_owner_password(dbstate, SECOND))) == 1


@pytest.mark.asyncio
async def test_recovery_without_bootstrap_and_independence(dbstate, monkeypatch):
    monkeypatch.setenv("REVORA_RECOVERY_TOKEN", RECOVERY)
    monkeypatch.delenv("REVORA_OWNER_PASSWORD")
    assert not (await credentials.owner_credential_state(dbstate)).configured
    assert await credentials.recovery_available(dbstate)
    assert await credentials.recover_owner_password(dbstate, RECOVERY, NEW) == 1
    assert await credentials.verify_owner_password(dbstate, NEW)
    monkeypatch.setenv("REVORA_RECOVERY_TOKEN", NEW)
    with pytest.raises(credentials.CredentialChangeError) as error:
        await credentials.recover_owner_password(dbstate, NEW, SECOND)
    assert error.value.code == "not_configured"
    assert await credentials.verify_owner_password(dbstate, NEW)
    monkeypatch.setenv("REVORA_RECOVERY_TOKEN", RECOVERY_2)
    with pytest.raises(credentials.CredentialChangeError) as error:
        await credentials.change_owner_password(dbstate, NEW, RECOVERY_2)
    assert error.value.code == "invalid_new"
