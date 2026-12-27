"""Hosted scheduler checks against seed schema and actual DB-API adapter."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from revora import hosted_scheduler as sched, storage
from revora.state import MIGRATIONS, StateManager
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
FUTURE = "2026-12-27T18:00:00+05:30"
UTC_FUTURE = "2026-12-27T12:30:00.000000+00:00"


@pytest.fixture
def world(tmp_path, monkeypatch):
    path = tmp_path / "reminders.db"
    with sqlite3.connect(path) as db:
        db.executescript(asyncio.run(build_seed()))
        db.execute("INSERT INTO companies(id,name) VALUES('co','Existing company')")
        db.execute("INSERT INTO prospects(id,company_id,first_name,email) VALUES('p','co','Jane','jane@example.com')")
        db.execute("INSERT INTO campaigns(id,name) VALUES('c','Existing campaign')")
        db.execute("""INSERT INTO outbox(id,campaign_id,prospect_id,subject,status)
                    VALUES('d','c','p','Existing draft','pending_review')""")
    monkeypatch.setitem(storage._BACKENDS, "schedtest",
                        TursoBackend(lambda: sqlite3.connect(path, timeout=10), sqlite3.Row, sqlite3.IntegrityError))
    monkeypatch.setattr(sched, "_now", lambda: NOW)
    return StateManager("schedtest:revora"), path


def test_initial_schema_is_additive_and_time_is_utc(world):
    s, path = world
    initial = asyncio.run(sched.list_reminders(s))
    assert initial["items"] == [] and initial["sending_enabled"] is False
    assert initial["heartbeat"]["last_heartbeat_at"] is None
    created = asyncio.run(sched.schedule_reminder(s, "draft", "d", FUTURE, "Review before approval"))
    assert created["status"] == "scheduled"
    assert created["duplicate"] is False
    assert created["due_at"] == UTC_FUTURE
    duplicate = asyncio.run(sched.schedule_reminder(s, "draft", "d", UTC_FUTURE, "ignored duplicate"))
    assert duplicate["id"] == created["id"] and duplicate["duplicate"]
    rows = asyncio.run(sched.list_reminders(s, "scheduled"))
    assert rows["total"] == 1 and rows["counts"]["scheduled"] == 1
    assert rows["items"][0]["note"] == "Review before approval"
    assert rows["items"][0]["target_label"] == "Existing draft"
    assert not rows["items"][0]["target_missing"]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT version FROM revora_hosted_schema").fetchone() == (len(MIGRATIONS),)
        assert db.execute("SELECT status,subject FROM outbox WHERE id='d'").fetchone() == (
            "pending_review", "Existing draft")
        assert db.execute("SELECT COUNT(*) FROM hosted_review_heartbeat").fetchone() == (1,)


@pytest.mark.parametrize("kind,id_,due,note,code", [
    ("company", "co", FUTURE, "", 422),
    ("draft", "missing", FUTURE, "", 404),
    ("contact", "p", "2026-12-27T18:00:00", "", 422),
    ("campaign", "c", "2026-12-27T01:00:00Z", "", 422),
    ("draft", "d", FUTURE, "x" * 501, 422),
    ("draft", " ", FUTURE, "", 422),
    ("draft", "d", "not a time", "", 422),
])
def test_invalid_input(world, kind, id_, due, note, code):
    s, _ = world
    with pytest.raises(sched.SchedulerError) as err:
        asyncio.run(sched.schedule_reminder(s, kind, id_, due, note))
    assert err.value.status_code == code
    assert asyncio.run(sched.list_reminders(s))["total"] == 0


def test_cancel_complete_and_due_retry_are_idempotent(world, monkeypatch):
    s, _ = world
    cancelled = asyncio.run(sched.schedule_reminder(s, "draft", "d", FUTURE))
    due = asyncio.run(sched.schedule_reminder(s, "contact", "p", FUTURE))
    with pytest.raises(sched.SchedulerError) as err:
        asyncio.run(sched.complete_reminder(s, due["id"]))
    assert err.value.status_code == 409
    assert asyncio.run(sched.cancel_reminder(s, cancelled["id"]))["status"] == "cancelled"
    assert asyncio.run(sched.cancel_reminder(s, cancelled["id"]))["duplicate"]
    tick = asyncio.run(sched.run_due(s))
    assert tick["processed"] == 0
    assert tick["heartbeat"]["last_heartbeat_at"]
    monkeypatch.setattr(sched, "_now", lambda: NOW + timedelta(hours=1))
    tick = asyncio.run(sched.run_due(s))
    assert tick["processed"] == 1 and tick["remaining_due"] == 0
    assert tick["heartbeat"]["last_due_count"] == 1
    assert asyncio.run(sched.run_due(s))["processed"] == 0
    assert asyncio.run(sched.complete_reminder(s, due["id"]))["status"] == "completed"
    assert asyncio.run(sched.complete_reminder(s, due["id"]))["duplicate"]
    with pytest.raises(sched.SchedulerError) as err:
        asyncio.run(sched.cancel_reminder(s, due["id"]))
    assert err.value.status_code == 409
    counts = asyncio.run(sched.list_reminders(s))["counts"]
    assert counts == {"cancelled": 1, "completed": 1, "due": 0, "scheduled": 0}


def test_batch_bound_and_no_underlying_record_writes(world, monkeypatch):
    s, path = world
    with sqlite3.connect(path) as db:
        old = {table: db.execute("SELECT * FROM " + table).fetchall()
               for table in ("companies", "prospects", "campaigns", "outbox")}
    async def setup():
        for i in range(25):
            due = (NOW + timedelta(minutes=i + 1)).isoformat()
            await sched.schedule_reminder(s, "campaign", "c", due)
    asyncio.run(setup())
    page = asyncio.run(sched.list_reminders(s, page=2, page_size=10))
    assert len(page["items"]) == 10 and page["total"] == 25 and page["total_pages"] == 3
    monkeypatch.setattr(sched, "_now", lambda: NOW + timedelta(hours=1))
    first = asyncio.run(sched.run_due(s))
    assert first["processed"] == 20 and first["remaining_due"] == 5
    second = asyncio.run(sched.run_due(s))
    assert second["processed"] == 5 and second["remaining_due"] == 0
    assert asyncio.run(sched.run_due(s))["processed"] == 0
    assert asyncio.run(sched.list_reminders(s, "due"))["total"] == 25
    with sqlite3.connect(path) as db:
        assert all(db.execute("SELECT * FROM " + table).fetchall() == old[table]
                   for table in old)


def test_concurrent_schedule_and_due_processing(world, monkeypatch):
    s, _ = world
    async def schedules():
        results = await asyncio.gather(*(sched.schedule_reminder(s, "draft", "d", FUTURE) for _ in range(12)))
        assert len({x["id"] for x in results}) == 1
        assert sum(not x["duplicate"] for x in results) == 1
        for i in range(24):
            await sched.schedule_reminder(s, "campaign", "c", (NOW + timedelta(seconds=i + 1)).isoformat())
    asyncio.run(schedules())
    monkeypatch.setattr(sched, "_now", lambda: NOW + timedelta(hours=1))
    # Independent StateManager objects on one URL share serialized SQLite
    # transactions; each tick can safely consume only still-scheduled rows.
    async def ticks():
        return await asyncio.gather(sched.run_due(s), sched.run_due(StateManager(s.db_path)))
    results = asyncio.run(ticks())
    assert sorted(r["processed"] for r in results) == [5, 20]
    assert asyncio.run(sched.list_reminders(s, "due"))["total"] == 25


def test_missing_target_is_visible_and_never_recreated(world):
    s, path = world
    asyncio.run(sched.schedule_reminder(s, "contact", "p", FUTURE))
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM prospects WHERE id='p'")
    result = asyncio.run(sched.list_reminders(s))
    assert result["items"][0]["target_missing"]
    assert result["items"][0]["target_label"] == "Target no longer exists"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM prospects").fetchone() == (0,)


def test_cron_separate_secret_and_constant_time_compare(monkeypatch):
    key = "cron-only-" + "c" * 40
    monkeypatch.setenv("CRON_SECRET", key)
    monkeypatch.setenv("REVORA_OWNER_PASSWORD", "owner-only-password")
    monkeypatch.setenv("REVORA_AGENT_TOKEN", "agent-only-" + "a" * 40)
    monkeypatch.setenv("REVORA_SESSION_SECRET", "session-only-" + "s" * 40)
    assert sched.cron_authorized("Bearer " + key)
    assert sched.cron_authorized("bEaReR " + key)
    assert not sched.cron_authorized(None)
    assert not sched.cron_authorized("Basic " + key)
    assert not sched.cron_authorized("Bearer wrong")
    assert not sched.cron_authorized("Bearer " + "agent-only-" + "a" * 40)
    monkeypatch.setenv("REVORA_AGENT_TOKEN", key)
    assert not sched.cron_authorized("Bearer " + key)
    monkeypatch.setenv("CRON_SECRET", "short")
    assert not sched.cron_authorized("Bearer short")


def test_driver_error_is_redacted(world, monkeypatch):
    s, _ = world
    secret = "private-url-and-token"
    @asynccontextmanager
    async def unavailable():
        raise RuntimeError(secret)
        yield
    monkeypatch.setattr(s, "_connect", unavailable)
    for fn in (sched.list_reminders(s), sched.schedule_reminder(s,"draft","d",FUTURE), sched.run_due(s)):
        with pytest.raises(sched.SchedulerError) as err:
            asyncio.run(fn)
        assert err.value.status_code == 503
        assert secret not in str(err.value)


def test_actual_local_libsql_driver(world, monkeypatch):
    libsql = pytest.importorskip("libsql")
    s, path = world
    monkeypatch.setitem(storage._BACKENDS, "schedtest",
                        TursoBackend(lambda: libsql.connect(database=str(path))))
    result = asyncio.run(sched.schedule_reminder(s, "draft", "d", FUTURE))
    monkeypatch.setattr(sched, "_now", lambda: NOW + timedelta(hours=1))
    assert asyncio.run(sched.run_due(s))["processed"] == 1
    assert asyncio.run(sched.complete_reminder(s, result["id"]))["status"] == "completed"


def test_failure_rolls_back_due_transition_and_retry_preserves_correctness(world, monkeypatch):
    s, _ = world
    reminder = asyncio.run(sched.schedule_reminder(s, "draft", "d", FUTURE))
    original_heartbeat = sched._heartbeat
    initial = asyncio.run(sched.run_due(s))["heartbeat"]["last_heartbeat_at"]
    monkeypatch.setattr(sched, "_now", lambda: NOW + timedelta(hours=1))

    async def interrupted(db):
        raise RuntimeError("private driver failure after due transition")

    monkeypatch.setattr(sched, "_heartbeat", interrupted)
    with pytest.raises(sched.SchedulerError) as err:
        asyncio.run(sched.run_due(s))
    assert err.value.status_code == 503
    assert "private driver" not in str(err.value)
    monkeypatch.setattr(sched, "_heartbeat", original_heartbeat)
    failed = asyncio.run(sched.list_reminders(s))
    assert failed["items"][0]["id"] == reminder["id"]
    assert failed["items"][0]["status"] == "scheduled"
    assert failed["heartbeat"]["last_heartbeat_at"] == initial
    assert failed["heartbeat"]["last_error"] == "Review scheduler temporarily unavailable."
    retry = asyncio.run(sched.run_due(s))
    assert retry["processed"] == 1
    assert retry["heartbeat"]["last_error"] is None
    assert asyncio.run(sched.run_due(s))["processed"] == 0


def test_independent_event_loops_serialize_through_sqlite(world, monkeypatch):
    # A distinct event loop has its own local asyncio lock, just like a
    # separate function instance. DB-level transactions remain the guard.
    from concurrent.futures import ThreadPoolExecutor
    s, _ = world
    async def setup():
        await sched.list_reminders(s)
        for i in range(25):
            await sched.schedule_reminder(s, "campaign", "c",
                                          (NOW + timedelta(seconds=i + 1)).isoformat())
    asyncio.run(setup())
    monkeypatch.setattr(sched, "_now", lambda: NOW + timedelta(hours=1))
    def tick():
        return asyncio.run(sched.run_due(StateManager(s.db_path)))
    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = list(workers.map(lambda _: tick(), range(2)))
    assert sorted((first["processed"], second["processed"])) == [5, 20]
    assert asyncio.run(sched.list_reminders(s, "due"))["total"] == 25
