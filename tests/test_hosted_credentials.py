"""Secure hosted owner rotation; no live DB, credentials, or provider calls."""
import asyncio
from contextlib import asynccontextmanager
import sqlite3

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


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("REVORA_OWNER_PASSWORD", BOOTSTRAP)
    monkeypatch.setenv("REVORA_AGENT_TOKEN", AGENT)
    monkeypatch.setenv("REVORA_SESSION_SECRET", SESSION_KEY)


@pytest_asyncio.fixture(params=["local", "hosted_adapter"])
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
    storage.register_backend(prefix, TursoBackend(
        lambda: sqlite3.connect(path), sqlite3.Row, sqlite3.IntegrityError))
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
