"""Hosted telemetry tests exercise real SQLite through Turso's connection API."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import inspect
import json
import sqlite3

import pytest

from revora import storage
from revora import hosted_observability as obs
from revora.state import MIGRATIONS
from revora.turso_backend import TursoBackend


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "hosted.db"
    # A real existing hosted schema marker. The observability migration must
    # not change it or any of the application data.
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE revora_hosted_schema(id INTEGER PRIMARY KEY, version INTEGER);"
            "CREATE TABLE preserved_data(id INTEGER PRIMARY KEY, label TEXT);"
            "INSERT INTO preserved_data VALUES(1,'existing customer data');"
        )
        db.execute("INSERT INTO revora_hosted_schema VALUES(1,?)", (len(MIGRATIONS),))
    monkeypatch.setitem(storage._BACKENDS, "turso",
                        TursoBackend(lambda: sqlite3.connect(path), sqlite3.Row, sqlite3.IntegrityError))
    monkeypatch.setenv("REVORA_OWNER_PASSWORD", "owner-password-unique")
    monkeypatch.setenv("REVORA_AGENT_TOKEN", "a" * 48)
    monkeypatch.setattr(obs, "_REJECT_NEXT", 0.0)
    return path


def test_public_health_is_read_only_and_version_checked(database):
    payload, code = asyncio.run(obs.public_health())
    assert code == 200
    assert payload["status"] == "ok"
    assert payload["mode"] == "draft-only"
    assert payload["database"]["status"] == "connected"
    assert payload["database"]["latency_ms"] >= 0
    assert set(payload) == {"status", "mode", "database"}
    assert set(payload["database"]) == {"status", "latency_ms"}
    with sqlite3.connect(database) as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'hosted_%'").fetchall()
        db.execute("UPDATE revora_hosted_schema SET version=0 WHERE id=1")
    payload, code = asyncio.run(obs.public_health())
    assert code == 503
    assert payload == {"status": "degraded", "mode": "draft-only",
                       "database": {"status": "unavailable", "latency_ms": None}}


def test_initial_private_status_additive_and_no_data_write(database):
    status = asyncio.run(obs.private_status())
    assert status["database"]["status"] == "connected"
    assert status["database"]["telemetry_available"]
    assert status["database"]["last_write"] is None
    assert status["agent"]["token_configured"]
    assert status["agent"]["status"] == "never_connected"
    assert not status["agent"]["connected"]
    assert status["agent"]["last_seen"] is None
    assert status["audit_log"] == []
    # Idempotent on independent event loops and remote-style connections.
    assert asyncio.run(obs.private_status())["database"]["telemetry_available"]
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT version FROM revora_hosted_schema").fetchone() == (len(MIGRATIONS),)
        assert db.execute("SELECT label FROM preserved_data").fetchone() == ("existing customer data",)
        assert db.execute("SELECT COUNT(*) FROM hosted_status").fetchone() == (1,)


def test_agent_recent_success_failure_and_last_domain_write(database, monkeypatch):
    now = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(obs, "_now", lambda: now)
    assert asyncio.run(obs.record_agent_seen())
    status = asyncio.run(obs.private_status())
    assert status["agent"]["connected"]
    assert status["agent"]["status"] == "recent"
    assert status["agent"]["last_successful_tool_call"] is None
    assert status["database"]["last_write"] is None

    now += timedelta(seconds=1)
    assert asyncio.run(obs.record_agent_success("get_summary"))
    status = asyncio.run(obs.private_status())
    assert status["agent"]["last_action"] == "get_summary"
    assert status["agent"]["last_successful_tool_call"] == "get_summary"
    assert status["database"]["last_write"] is None

    now += timedelta(seconds=1)
    assert asyncio.run(obs.record_agent_failure("save_company"))
    status = asyncio.run(obs.private_status())
    assert status["agent"]["last_action"] == "save_company"
    assert status["agent"]["last_successful_tool_call"] == "get_summary"
    assert status["agent"]["last_error"] == "Agent tool failed."
    assert status["database"]["last_write"] is None

    now += timedelta(seconds=1)
    assert asyncio.run(obs.record_agent_success("save_company", write=True))
    status = asyncio.run(obs.private_status())
    assert status["agent"]["last_error"] is None
    assert status["agent"]["last_successful_tool_call"] == "save_company"
    assert status["agent"]["last_seen"] == now.isoformat(timespec="microseconds")
    assert status["database"]["last_write"] == now.isoformat(timespec="microseconds")

    now += timedelta(seconds=obs.AGENT_RECENT_SECONDS + 1)
    assert asyncio.run(obs.record_write("reject_draft", actor="owner"))
    status = asyncio.run(obs.private_status())
    assert status["agent"]["status"] == "stale"
    assert not status["agent"]["connected"]
    assert status["agent"]["last_successful_tool_call"] == "save_company"
    assert status["database"]["last_write"] == now.isoformat(timespec="microseconds")
    assert status["audit_log"][0]["actor"] == "owner"
    assert status["audit_log"][0]["action"] == "reject_draft"
    assert all(set(e) == {"actor", "action", "outcome", "at"} for e in status["audit_log"])


def test_rejections_sampled_warm_and_across_cold_instances(database, monkeypatch):
    now = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(obs, "_now", lambda: now)

    async def warm_burst():
        results = await asyncio.gather(*(obs.record_invalid_token() for _ in range(12)))
        assert results.count(True) == 1

    asyncio.run(warm_burst())
    status = asyncio.run(obs.private_status())
    assert status["agent"]["invalid_token_count"] == 1
    assert status["agent"]["invalid_token_count_sampled"]
    assert status["agent"]["last_error"] == "Agent token rejected (sampled)."
    assert status["agent"]["last_seen"] is None
    assert status["agent"]["status"] == "never_connected"
    # Simulate another cold ASGI instance: independent local gate, shared DB.
    monkeypatch.setattr(obs, "_REJECT_NEXT", 0.0)
    assert not asyncio.run(obs.record_invalid_token())
    assert asyncio.run(obs.private_status())["agent"]["invalid_token_count"] == 1
    # Next minute is recorded; no token input or request detail exists in API.
    now += timedelta(seconds=obs.AUTH_REJECTION_INTERVAL + 1)
    monkeypatch.setattr(obs, "_REJECT_NEXT", 0.0)
    assert asyncio.run(obs.record_invalid_token())
    status = asyncio.run(obs.private_status())
    assert status["agent"]["invalid_token_count"] == 2
    assert [e["action"] for e in status["audit_log"]] == ["token_rejected", "token_rejected"]


def test_concurrent_initialization_writes_and_bounded_audit(database, monkeypatch):
    monkeypatch.setattr(obs, "AUDIT_LIMIT", 7)

    async def burst():
        results = await asyncio.gather(*(
            obs.record_agent_success("save_company", write=True) for _ in range(15)
        ))
        assert all(results)
    asyncio.run(burst())
    status = asyncio.run(obs.private_status())
    assert status["database"]["last_write"]
    assert len(status["audit_log"]) == 7
    assert all(e["action"] == "save_company" for e in status["audit_log"])
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM hosted_audit_log").fetchone() == (7,)
        assert db.execute("SELECT COUNT(*) FROM hosted_status").fetchone() == (1,)


def test_wrapper_preserves_signature_result_and_redacts_failures(database):
    private = "sk-private-credential-not-for-logs"

    async def tool(value: str) -> dict:
        if value == private:
            raise RuntimeError(private)
        return {"value": value}

    observed = obs.observe_agent("get_summary")(tool)
    assert inspect.signature(observed) == inspect.signature(tool)
    assert asyncio.run(observed("ok")) == {"value": "ok"}
    with pytest.raises(RuntimeError, match=private):
        asyncio.run(observed(private))
    # Even an accidental unsafe label is normalized rather than persisted.
    asyncio.run(obs.record_write(private, actor=private))
    status = asyncio.run(obs.private_status())
    assert private not in json.dumps(status)
    assert status["agent"]["last_successful_tool_call"] == "get_summary"
    assert status["agent"]["last_error"] == "Agent tool failed."
    assert status["audit_log"][0]["action"] == "other_action"
    assert status["audit_log"][0]["actor"] == "system"


def test_database_failure_redacted_and_nonfatal(database, monkeypatch):
    secret_in_driver_message = "libsql://private-host.example?secret=raw-secret"

    @asynccontextmanager
    async def fail(*a, **kw):
        raise RuntimeError(secret_in_driver_message)
        yield

    monkeypatch.setattr(storage, "connect", fail)
    payload, code = asyncio.run(obs.public_health())
    assert code == 503
    status = asyncio.run(obs.private_status())
    assert secret_in_driver_message not in json.dumps([payload, status])
    assert status["database"]["status"] == "unavailable"
    assert status["agent"]["status"] == "unavailable"
    assert not asyncio.run(obs.record_write("add_company"))

    @obs.observe_agent("save_company", write=True)
    async def successful_already_committed():
        return {"id": "already-saved"}

    assert asyncio.run(successful_already_committed()) == {"id": "already-saved"}


def test_health_timeout_is_degraded(database, monkeypatch):
    original = storage.connect

    @asynccontextmanager
    async def slow(*a, **kw):
        await asyncio.sleep(0.25)
        async with original(*a, **kw) as db:
            yield db

    monkeypatch.setattr(storage, "connect", slow)
    monkeypatch.setattr(obs, "DB_TIMEOUT", 0.02)
    payload, code = asyncio.run(obs.public_health())
    assert code == 503
    assert payload["database"]["status"] == "unavailable"


def test_not_configured_status(database, monkeypatch):
    monkeypatch.delenv("REVORA_AGENT_TOKEN")
    status = asyncio.run(obs.private_status())
    assert status["agent"]["status"] == "not_configured"
    assert not status["agent"]["token_configured"]
    assert not status["agent"]["connected"]


def test_libsql_driver_with_local_file(database, monkeypatch):
    """The real driver supports the same bound SQL and additive schema.

    A local libSQL file exercises DB-API cursor rowcount and row conversion,
    without any remote credentials or production risk.
    """
    libsql = pytest.importorskip("libsql")
    monkeypatch.setitem(storage._BACKENDS, "turso",
                        TursoBackend(lambda: libsql.connect(database=str(database))))
    payload, code = asyncio.run(obs.public_health())
    assert code == 200 and payload["database"]["status"] == "connected"
    assert asyncio.run(obs.record_agent_success("save_contact", write=True))
    assert asyncio.run(obs.record_invalid_token())
    status = asyncio.run(obs.private_status())
    assert status["database"]["telemetry_available"]
    assert status["database"]["last_write"]
    assert status["agent"]["last_successful_tool_call"] == "save_contact"
    assert status["agent"]["invalid_token_count"] == 1


from tests.test_hosted_pilot import client as hosted_client, auth as hosted_auth


def test_hosted_routes_real_mcp_tools_and_owner_only_status(hosted_client, monkeypatch):
    """End-to-end through the same HTTP entry points the hosted user sees."""
    monkeypatch.setattr(obs, "_REJECT_NEXT", 0.0)
    c = hosted_client
    health = c.get("/health")
    assert health.status_code == 200
    assert health.json()["database"]["status"] == "connected"
    assert "agent" not in health.json()
    assert c.get("/api/status").status_code == 401
    assert c.get("/api/status", headers=hosted_auth()).status_code == 403
    owner = hosted_auth("owner")
    assert c.get("/api/status", headers=owner).json()["agent"]["status"] == "never_connected"

    headers = {**hosted_auth(), "Accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_summary", "arguments": {}}}
    assert c.post("/mcp/", headers=headers, json=body).status_code == 200
    status = c.get("/api/status", headers=owner).json()
    assert status["agent"]["status"] == "recent"
    assert status["agent"]["last_successful_tool_call"] == "get_summary"
    assert status["database"]["last_write"] is None

    bad = "this-token-is-never-logged-123"
    assert c.post("/mcp/", headers={**headers, "Authorization": "Bearer " + bad},
                  json=body).status_code == 401
    status = c.get("/api/status", headers=owner).json()
    assert status["agent"]["last_rejected_at"]
    assert status["agent"]["invalid_token_count"] == 1
    assert bad not in json.dumps(status)

    created = c.post("/api/companies", headers=owner,
                     json={"name": "Example business", "website": "https://example.com"})
    assert created.status_code == 200, created.text
    status = c.get("/api/status", headers=owner).json()
    assert status["database"]["last_write"]
    assert status["audit_log"][0]["action"] == "save_company"
