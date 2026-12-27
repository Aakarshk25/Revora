"""Hosted auth attempt budgets: durable, bounded and privacy-preserving."""
import asyncio
from contextlib import asynccontextmanager
import sqlite3
from types import SimpleNamespace

import libsql
import pytest
import pytest_asyncio
from fastapi.encoders import jsonable_encoder
from starlette.requests import Request

from revora import storage
from revora import hosted_auth_limits as limits
from revora.state import StateManager
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("REVORA_OWNER_PASSWORD", "fixture-distinct-bootstrap")
    monkeypatch.setenv("REVORA_AGENT_TOKEN", "fixture-agent-token-independent-with-length")
    monkeypatch.setenv("REVORA_SESSION_SECRET", "fixture-session-secret-independent-with-length")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("REVORA_AUTH_LIMITS_DISABLED", raising=False)


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=1_200_000)
    monkeypatch.setattr(limits, "time", SimpleNamespace(time=lambda: value.now))
    return value


@pytest_asyncio.fixture(params=["sqlite", "libsql_adapter"])
async def dbstate(request, tmp_path):
    path = tmp_path / "limits.sqlite"
    if request.param == "sqlite":
        state = StateManager(str(path))
        await state.init_db()
        yield state
        return
    seed = await build_seed()
    with sqlite3.connect(path) as db:
        db.executescript(seed)
    prefix = "limits_fixture"
    storage.register_backend(prefix, TursoBackend(
        lambda: libsql.connect(database=str(path)), sqlite3.Row, libsql.Error))
    try:
        state = StateManager(prefix + ":revora")
        await state.init_db()
        yield state
    finally:
        storage.unregister_backend(prefix)


def req(peer="192.0.2.17", headers=()):
    scope = {"type": "http", "method": "POST", "path": "/login", "scheme": "https",
             "headers": [(name.encode("ascii"), value.encode("ascii")) for name, value in headers],
             "client": (peer, 12345) if peer else None}
    return Request(scope)


async def bucket_rows(s):
    async with s._connect() as db:
        async with db.execute("""SELECT purpose,client_digest,window_start,attempts
                              FROM hosted_auth_attempt_buckets ORDER BY purpose, client_digest""") as cur:
            return [tuple(row) for row in await cur.fetchall()]


@pytest.mark.asyncio
async def test_independent_capped_budgets_and_no_ip_storage(dbstate, clock):
    ip = "192.0.2.17"
    a = req(ip)
    b = req("198.51.100.7")
    for _ in range(15):
        result = await limits.reserve_auth_attempt(dbstate, a, "login")
        assert result.allowed and result.retry_after == 0 and result.enabled
    denied = await limits.reserve_auth_attempt(dbstate, a, "login")
    assert not denied.allowed and denied.retry_after == 600
    assert jsonable_encoder(denied) == {"allowed": False, "retry_after": 600, "enabled": True}
    clock.now += 100
    assert (await limits.reserve_auth_attempt(dbstate, a, "login")).retry_after == 500
    # Same client can use an independently budgeted Basic or recovery path;
    # another client can always use its own login budget.
    assert (await limits.reserve_auth_attempt(dbstate, a, "basic")).allowed
    assert (await limits.reserve_auth_attempt(dbstate, b, "login")).allowed
    for _ in range(8):
        assert (await limits.reserve_auth_attempt(dbstate, a, "recover")).allowed
    assert not (await limits.reserve_auth_attempt(dbstate, a, "recover")).allowed
    rows = await bucket_rows(dbstate)
    assert sorted(row[3] for row in rows) == [1, 1, 8, 15]
    assert len(set(row[1] for row in rows)) == 4
    assert all(len(row[1]) == 64 for row in rows)
    assert ip not in repr(rows) and "198.51.100.7" not in repr(rows)
    assert all(row[1] not in repr(denied) for row in rows)


@pytest.mark.asyncio
async def test_local_spoofed_forwarding_ignored_and_ips_normalized(dbstate, clock):
    a = req("192.0.2.17", (("x-vercel-forwarded-for", "203.0.113.4"),
                           ("x-forwarded-for", "203.0.113.5")))
    b = req("::ffff:192.0.2.17", (("x-vercel-forwarded-for", "203.0.113.6"),))
    assert (await limits.reserve_auth_attempt(dbstate, a, "login")).allowed
    assert (await limits.reserve_auth_attempt(dbstate, b, "login")).allowed
    assert len(await bucket_rows(dbstate)) == 1
    assert (await bucket_rows(dbstate))[0][3] == 2
    for host in ("2001:db8::7", "2001:0db8:0000:0000:0000:0000:0000:0007"):
        await limits.reserve_auth_attempt(dbstate, req(host), "basic")
    assert len(await bucket_rows(dbstate)) == 2
    with pytest.raises(limits.AuthLimitError) as error:
        await limits.reserve_auth_attempt(dbstate, req("not-an-ip"), "login")
    assert "not-an-ip" not in str(error.value)


@pytest.mark.asyncio
async def test_vercel_only_trusts_single_overwritten_header(dbstate, clock, monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("REVORA_AUTH_LIMITS_DISABLED", "1")
    valid = req("synthetic-edge-peer", (("x-vercel-forwarded-for", "203.0.113.10"),
                                        ("x-real-ip", "203.0.113.99")))
    assert (await limits.reserve_auth_attempt(dbstate, valid, "login")).enabled
    assert len(await bucket_rows(dbstate)) == 1
    invalid = [req(headers=(("x-forwarded-for", "203.0.113.2"),)),
               req(headers=(("x-vercel-forwarded-for", "203.0.113.1, 203.0.113.2"),)),
               req(headers=(("x-vercel-forwarded-for", "203.0.113.1"),
                            ("x-vercel-forwarded-for", "203.0.113.2"))),
               req(headers=(("x-vercel-forwarded-for", "203.0.113.1:9000"),)),
               req(headers=(("x-vercel-forwarded-for", "fe80::1%scope"),))]
    for request in invalid:
        with pytest.raises(limits.AuthLimitError) as error:
            await limits.reserve_auth_attempt(dbstate, request, "login")
        assert str(error.value) == "Authentication is temporarily unavailable"
    assert len(await bucket_rows(dbstate)) == 1


@pytest.mark.asyncio
async def test_expiry_backward_clock_and_bounded_prune(dbstate, clock):
    a = req()
    for _ in range(15):
        await limits.reserve_auth_attempt(dbstate, a, "login")
    assert not (await limits.reserve_auth_attempt(dbstate, a, "login")).allowed
    clock.now -= 600
    assert not (await limits.reserve_auth_attempt(dbstate, a, "login")).allowed
    clock.now += 1200
    assert (await limits.reserve_auth_attempt(dbstate, a, "login")).allowed
    assert (await bucket_rows(dbstate))[0][3] == 1
    # Populate expired rows synthetically. Each subsequent reservation prunes
    # at most PRUNE_BATCH obsolete rows, with no global client-count lockout.
    old_window = clock.now - limits.RETENTION_WINDOWS * limits.WINDOW_SECONDS
    async with dbstate._connect() as db:
        await db.executemany("""INSERT INTO hosted_auth_attempt_buckets
                             (purpose,client_digest,window_start,attempts) VALUES ('login',?,?,1)""",
                             [(f"{n:064x}", old_window) for n in range(limits.PRUNE_BATCH + 10)])
        await db.commit()
    assert (await limits.reserve_auth_attempt(dbstate, req("198.51.100.7"), "login")).allowed
    assert sum(row[2] == old_window for row in await bucket_rows(dbstate)) == 10
    assert (await limits.reserve_auth_attempt(dbstate, req("198.51.100.8"), "login")).allowed
    assert all(row[2] != old_window for row in await bucket_rows(dbstate))


@pytest.mark.asyncio
async def test_success_refunds_once_preserving_failures_and_no_cross_window_credit(dbstate, clock):
    request = req()
    # First two are failed credential checks; never call auth_success for them.
    await limits.reserve_auth_attempt(dbstate, request, "basic")
    await limits.reserve_auth_attempt(dbstate, request, "basic")
    for _ in range(20):
        accepted = await limits.reserve_auth_attempt(dbstate, request, "basic")
        assert accepted.allowed
        assert await limits.auth_success(dbstate, request, "basic", attempt=accepted)
        assert not await limits.auth_success(dbstate, request, "basic", attempt=accepted)
    assert (await bucket_rows(dbstate))[0][3] == 2
    wrong_client = await limits.reserve_auth_attempt(dbstate, request, "basic")
    assert not await limits.auth_success(dbstate, req("198.51.100.1"), "basic", attempt=wrong_client)
    assert (await bucket_rows(dbstate))[0][3] == 3
    old = await limits.reserve_auth_attempt(dbstate, request, "basic")
    clock.now += 600
    await limits.reserve_auth_attempt(dbstate, request, "basic")
    assert not await limits.auth_success(dbstate, request, "basic", attempt=old)
    assert (await bucket_rows(dbstate))[0][3] == 1


@pytest.mark.asyncio
async def test_concurrent_attempts_never_exceed_limit(dbstate, clock):
    request = req()
    # Ensure schema is created before testing the concurrent reservation CAS.
    initial = await limits.reserve_auth_attempt(dbstate, request, "recover")
    assert await limits.auth_success(dbstate, request, "recover", attempt=initial)
    results = await asyncio.gather(*(limits.reserve_auth_attempt(dbstate, request, "recover")
                                     for _ in range(20)), return_exceptions=True)
    allowed = sum(isinstance(r, limits.AuthAttempt) and r.allowed for r in results)
    assert 1 <= allowed <= 8
    assert all(isinstance(r, (limits.AuthAttempt, limits.AuthLimitError)) for r in results)
    assert (await bucket_rows(dbstate))[0][3] == allowed
    # A driver that rejects concurrent transactions fails closed. Fill unused
    # budget sequentially, then ensure the next and every further attempt fails.
    for _ in range(8 - allowed):
        assert (await limits.reserve_auth_attempt(dbstate, request, "recover")).allowed
    assert not (await limits.reserve_auth_attempt(dbstate, request, "recover")).allowed
    assert (await bucket_rows(dbstate))[0][3] == 8


@pytest.mark.asyncio
async def test_fail_closed_and_explicit_local_fixture_disable(dbstate, clock, monkeypatch):
    class Unavailable:
        @asynccontextmanager
        async def _connect(self):
            raise OSError("raw fixture IP 203.0.113.99 and confidential driver details")
            yield

    with pytest.raises(limits.AuthLimitError) as error:
        await limits.reserve_auth_attempt(Unavailable(), req(), "login")
    assert "203.0.113.99" not in str(error.value)
    assert "driver" not in str(error.value)
    monkeypatch.setenv("REVORA_AUTH_LIMITS_DISABLED", "1")
    # Explicit local test bypass works even with configured fake secrets and
    # a synthetic Starlette TestClient hostname; never works on Vercel.
    result = await limits.reserve_auth_attempt(Unavailable(), req("testclient"), "login")
    assert result.allowed and not result.enabled
    monkeypatch.delenv("REVORA_SESSION_SECRET")
    assert (await limits.reserve_auth_attempt(Unavailable(), req(), "login")).allowed
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(limits.AuthLimitError):
        await limits.reserve_auth_attempt(dbstate, req(headers=(("x-vercel-forwarded-for", "203.0.113.99"),)), "login")
    monkeypatch.delenv("VERCEL")
    monkeypatch.delenv("REVORA_AUTH_LIMITS_DISABLED")
    with pytest.raises(limits.AuthLimitError):
        await limits.reserve_auth_attempt(dbstate, req(), "login")


@pytest.mark.asyncio
async def test_cross_loop_reservations_use_database_guard_not_process_lock(tmp_path, clock):
    # Separate event loops do not share the helper's asyncio.Lock, simulating
    # independent request workers. The same durable SQL guard still caps the
    # number of successful reservations. Use native SQLite's busy handler for
    # this local cross-worker test; live Turso contention needs separate QA.
    state = StateManager(str(tmp_path / "cross-loop.sqlite"))
    await state.init_db()
    request = req()
    initial = await limits.reserve_auth_attempt(state, request, "recover")
    assert await limits.auth_success(state, request, "recover", attempt=initial)

    def reserve_other_loop():
        return asyncio.run(limits.reserve_auth_attempt(state, req(), "recover"))

    results = await asyncio.gather(*(asyncio.to_thread(reserve_other_loop) for _ in range(12)),
                                   return_exceptions=True)
    assert sum(isinstance(result, limits.AuthAttempt) and result.allowed for result in results) == 8
    assert (await bucket_rows(state))[0][3] == 8
    assert not (await limits.reserve_auth_attempt(state, request, "recover")).allowed


@pytest.mark.asyncio
async def test_wait_timeout_fails_closed(clock, monkeypatch):
    class Slow:
        @asynccontextmanager
        async def _connect(self):
            await asyncio.sleep(30)
            yield

    monkeypatch.setattr(limits, "AUTH_DB_TIMEOUT", 0.01)
    with pytest.raises(limits.AuthLimitError) as error:
        await limits.reserve_auth_attempt(Slow(), req(), "login")
    assert str(error.value) == "Authentication is temporarily unavailable"
