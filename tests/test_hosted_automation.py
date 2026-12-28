"""Durable hosted automation: auth, source attribution, retries, no sending."""
import asyncio
import sqlite3
from contextlib import asynccontextmanager

import libsql
import pytest
import pytest_asyncio

from revora import storage
from revora import hosted_automation as automation
from revora import hosted_records as records
from revora.models.campaign import Campaign
from revora.state import StateManager
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed
from tests.test_hosted_pilot import client, auth


def lead(n):
    host = f"sample-salon-{n}.example.org"
    source = f"https://data.example.org/listings/{n}"
    return {"name": f"Fixture Salon {n}", "website": f"https://{host}/", "email": f"info@{host}",
            "location": "Bengaluru", "industry": "salon", "source_dataset": "Fixture Open Places",
            "listing_source": source, "source_url": source,
            "listing_id": f"12345678-1234-1234-1234-{n:012d}", "listing_release": "2026-01-01.0",
            "listing_license": "CDLA-Permissive-2.0", "license_url": "https://cdla.dev/permissive-2-0/",
            "email_source_url": source, "email_evidence": "published_listing",
            "email_status": "unverified", "email_verified": False}


def payload(campaign_id, key="salon-fixture-event-1", limit=2):
    return {"campaign_id": campaign_id, "industry": "salon", "city": "Bengaluru", "limit": limit,
            "offer": "AI booking and appointment reminders for local businesses", "idempotency_key": key}


def fake_discovery(monkeypatch, leads=None):
    calls = []
    async def discover(industry, city, limit):
        calls.append((industry, city, limit))
        rows = (leads if leads is not None else [lead(n+1) for n in range(limit)])[:limit]
        return {"status": "ok" if len(rows) == limit else "partial", "leads": rows,
                "found": len(rows), "sending_enabled": False}
    monkeypatch.setattr(automation.discovery, "discover_leads", discover)
    return calls


def campaign(client):
    result = client.post("/api/campaigns", headers=auth("owner"), json={"name": "Fixture campaign"})
    assert result.status_code == 200, result.text
    return result.json()["id"]


def post_event(client, data, actor="agent"):
    result = client.post("/api/automation/events", headers=auth(actor), json=data)
    assert result.status_code == 200, result.text
    return result.json()


def process(client, event_id, actor="agent"):
    result = client.post(f"/api/automation/events/{event_id}/process", headers=auth(actor), json={})
    assert result.status_code == 200, result.text
    assert result.json()["sending_enabled"] is False
    return result.json()


def assert_private_response(result):
    assert set(result) <= {"event_id", "status", "counts", "remaining", "sending_enabled", "retry_after_seconds", "error"}
    assert result["sending_enabled"] is False
    assert "@" not in repr(result) and "Fixture Salon" not in repr(result)


def test_auth_scope_and_input_safety(client, monkeypatch):
    fake_discovery(monkeypatch)
    cid = campaign(client)
    data = payload(cid)
    assert client.post("/api/automation/events", json=data).status_code == 401
    assert client.get("/api/automation/events", headers=auth()).status_code == 403
    assert client.post("/api/automation/events", headers=auth(), json={**data, "send": True}).status_code == 422
    for offer in ("<script>bad</script>", "bad\nheader in offer", "api_key=fixture-private-token"):
        response = client.post("/api/automation/events", headers=auth(), json={**data, "offer": offer})
        assert response.status_code == 422
        assert offer not in response.text
    wrong_origin = auth("owner"); wrong_origin["Origin"] = "https://bad.invalid"
    assert client.post("/api/automation/events", headers=wrong_origin, json=data).status_code == 403
    owner = post_event(client, data, "owner")
    assert client.post(f"/api/automation/events/{owner['event_id']}/process", headers=auth(), json={}).status_code == 404
    assert client.get(f"/api/automation/events/{owner['event_id']}", headers=auth()).status_code == 403
    # The owner and agent scopes have separate idempotency keys; the agent
    # cannot access an owner-enqueued event by knowing the key or event ID.
    agent = post_event(client, data)
    assert agent["event_id"] != owner["event_id"]
    assert post_event(client, data)["event_id"] == agent["event_id"]
    assert client.post("/api/automation/events", headers=auth(), json={**data, "city": "Chennai"}).status_code == 409
    assert client.post(f"/api/automation/events/{agent['event_id']}/process", headers=auth(), json={"approve": True}).status_code == 422
    assert_private_response(agent)


def test_event_persists_snapshot_and_idempotent_draft_only_steps(client, monkeypatch, tmp_path):
    calls = fake_discovery(monkeypatch)
    cid = campaign(client)
    event = post_event(client, payload(cid))
    eid = event["event_id"]
    assert event["status"] == "queued" and event["remaining"] == 2
    discovered = process(client, eid)
    assert discovered["status"] == "queued" and discovered["counts"]["discovered"] == 2
    first = process(client, eid)
    assert first["status"] == "queued" and first["remaining"] == 1
    assert first["counts"]["drafts_created"] == 1
    finished = process(client, eid)
    assert finished["status"] == "succeeded" and finished["remaining"] == 0
    assert finished["counts"] == {"discovered": 2, "companies_saved": 2, "contacts_saved": 2,
        "drafts_created": 2, "drafts_ready": 2, "duplicates": 0, "skipped": 0, "errors": 0}
    assert process(client, eid) == finished
    assert post_event(client, payload(cid)) == finished
    assert calls == [("salon", "Bengaluru", 2)]
    assert_private_response(finished)
    detail = client.get(f"/api/automation/events/{eid}", headers=auth("owner")).json()
    assert len(detail["runs"]) == 3
    assert all(run["status"] == "succeeded" for run in detail["runs"])
    assert detail["campaign_id"] == cid
    listed = client.get("/api/automation/events", headers=auth("owner")).json()
    assert listed["total"] == 1 and listed["items"][0]["event_id"] == eid
    drafts = client.get("/api/drafts", headers=auth("owner")).json()
    assert all(row["status"] == "pending_review" and "Bengaluru" in row["body"] for row in drafts)
    assert all("Avenqeo AI" in row["body"] for row in drafts)
    assert client.post(f"/api/drafts/{drafts[0]['id']}/approve", headers=auth(), json={}).status_code == 403
    assert client.post("/api/sending/start", headers=auth("owner"), json={}).status_code == 404
    with sqlite3.connect(tmp_path / "hosted.db") as db:
        assert db.execute("SELECT count(*) FROM hosted_automation_events").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM hosted_automation_items WHERE status='done'").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM outbox WHERE sent_at IS NOT NULL OR send_at IS NOT NULL OR status!='pending_review'").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM prospects WHERE email_verified=0 AND length(source_url)>0").fetchone()[0] == 2

    # An entirely separate event for the same domain/campaign must not edit or
    # create a second draft, even when a human has already reviewed one.
    approved = drafts[0]["id"]
    assert client.post(f"/api/drafts/{approved}/approve", headers=auth("owner"), json={}).status_code == 200
    duplicate_event = post_event(client, payload(cid, "second-fixture-event-key"))
    second_id = duplicate_event["event_id"]
    process(client, second_id); process(client, second_id)
    dupes = process(client, second_id)
    assert dupes["status"] == "succeeded" and dupes["counts"]["drafts_created"] == 0
    assert dupes["counts"]["companies_saved"] == dupes["counts"]["contacts_saved"] == 0
    assert dupes["counts"]["duplicates"] == 2 and dupes["counts"]["drafts_ready"] == 1
    assert dupes["counts"]["skipped"] == 1
    assert len(client.get("/api/drafts", headers=auth("owner")).json()) == 2
    assert next(row for row in client.get("/api/drafts", headers=auth("owner")).json() if row["id"] == approved)["status"] == "approved_draft_only"


@pytest_asyncio.fixture(params=["sqlite", "libsql"])
async def state_fixture(tmp_path, request):
    path = tmp_path / "automation.sqlite"
    if request.param == "sqlite":
        s = StateManager(str(path)); await s.init_db()
        yield s
        return
    with sqlite3.connect(path) as db:
        db.executescript(await build_seed())
    prefix = "auto_test"
    storage.register_backend(prefix, TursoBackend(lambda: libsql.connect(database=str(path)), sqlite3.Row, libsql.Error))
    try:
        s = StateManager(prefix + ":revora"); await s.init_db()
        yield s
    finally:
        storage.unregister_backend(prefix)


async def enqueue_one(s, key="fixture-automation-event-01"):
    await s.add_campaign(Campaign(id="fixture-campaign", name="Fixture campaign", status="draft"))
    return await automation.enqueue_event(s, payload("fixture-campaign", key, 1), actor="agent")


@pytest.mark.asyncio
async def test_interrupted_commit_replay_preserves_exact_record_ids_and_counts(state_fixture, monkeypatch):
    s = state_fixture
    calls = fake_discovery(monkeypatch)
    event = await enqueue_one(s)
    eid = event["event_id"]
    assert (await automation.process_event(s, eid, actor="agent"))["status"] == "queued"
    real_finish = automation._finish_item
    async def killed(*args, **kwargs):
        # Simulate serverless death after all record commits, before event/item
        # checkpoint. No exception handler can mark a killed invocation done.
        raise asyncio.CancelledError()
    monkeypatch.setattr(automation, "_finish_item", killed)
    with pytest.raises(asyncio.CancelledError):
        await automation.process_event(s, eid, actor="agent")
    current = await automation.get_event(s, eid)
    assert current["status"] == "processing"
    assert current["counts"]["drafts_created"] == 0
    async with records._write(s) as db:
        await db.execute("UPDATE hosted_automation_events SET lease_until=0 WHERE id=?", (eid,))
        async with db.execute("SELECT id FROM outbox") as cur:
            original = [row[0] for row in await cur.fetchall()]
    assert len(original) == 1
    monkeypatch.setattr(automation, "_finish_item", real_finish)
    resumed = await automation.process_event(s, eid, actor="agent")
    assert resumed["status"] == "succeeded"
    assert resumed["counts"]["companies_saved"] == resumed["counts"]["contacts_saved"] == resumed["counts"]["drafts_created"] == 1
    assert resumed["counts"]["duplicates"] == 0
    assert len(calls) == 1
    async with s._connect() as db:
        async with db.execute("SELECT id FROM outbox") as cur:
            assert [row[0] for row in await cur.fetchall()] == original
    assert "interrupted" in {run["status"] for run in (await automation.get_event(s, eid))["runs"]}


@pytest.mark.asyncio
async def test_retryable_error_wait_and_partial_write_replay(state_fixture, monkeypatch):
    s = state_fixture
    fake_discovery(monkeypatch)
    event = await enqueue_one(s)
    eid = event["event_id"]
    await automation.process_event(s, eid, actor="agent")
    real_create = records.create_draft_record
    async def temporary(*args, **kwargs):
        raise records.RecordError(503, "fixture sensitive diagnostics must not escape")
    monkeypatch.setattr(records, "create_draft_record", temporary)
    failed = await automation.process_event(s, eid, actor="agent")
    assert failed["status"] == "retryable" and failed["retry_after_seconds"] >= 1
    assert failed["counts"]["companies_saved"] == failed["counts"]["contacts_saved"] == 1
    assert failed["counts"]["drafts_created"] == 0 and "sensitive" not in repr(failed)
    waiting = await automation.process_event(s, eid, actor="agent")
    assert waiting["status"] == "retryable"
    assert (await automation.get_event(s, eid))["run_count"] == 2
    async with records._write(s) as db:
        await db.execute("UPDATE hosted_automation_events SET retry_at=0 WHERE id=?", (eid,))
    monkeypatch.setattr(records, "create_draft_record", real_create)
    recovered = await automation.process_event(s, eid, actor="agent")
    assert recovered["status"] == "succeeded"
    assert recovered["counts"]["companies_saved"] == recovered["counts"]["contacts_saved"] == recovered["counts"]["drafts_created"] == 1


@pytest.mark.asyncio
async def test_concurrent_discovery_claim_has_single_worker(state_fixture, monkeypatch):
    s = state_fixture
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def slow(*args):
        calls.append(args); started.set(); await release.wait()
        return {"status": "ok", "leads": [lead(1)]}
    monkeypatch.setattr(automation.discovery, "discover_leads", slow)
    event = await enqueue_one(s)
    eid = event["event_id"]
    first = asyncio.create_task(automation.process_event(s, eid, actor="agent"))
    await asyncio.wait_for(started.wait(), 5)
    busy = await automation.process_event(s, eid, actor="agent")
    assert busy["status"] == "processing" and busy["retry_after_seconds"] > 0
    release.set()
    assert (await first)["status"] == "queued"
    assert len(calls) == 1


def test_unconfigured_and_invalid_source_never_save(client, monkeypatch):
    cid = campaign(client)
    async def absent(*args):
        return {"status": "not_configured", "leads": [], "message": "private fixture diagnostics"}
    monkeypatch.setattr(automation.discovery, "discover_leads", absent)
    event = post_event(client, payload(cid, "missing-catalog-event"))
    failed = process(client, event["event_id"])
    assert failed["status"] == "failed" and "private" not in repr(failed)
    assert failed["counts"]["drafts_created"] == 0
    assert process(client, event["event_id"]) == failed
    fake_discovery(monkeypatch, [{**lead(1), "email_source_url": "", "email_verified": True}])
    invalid = post_event(client, payload(cid, "invalid-source-event", 1))
    result = process(client, invalid["event_id"])
    assert result["status"] == "succeeded" and result["counts"]["skipped"] == 1
    assert result["counts"]["drafts_created"] == 0
    assert client.get("/api/companies", headers=auth("owner")).json() == []


@pytest.mark.asyncio
async def test_suppressed_contact_not_saved_or_drafted(state_fixture, monkeypatch):
    s = state_fixture
    fake_discovery(monkeypatch)
    await s.add_suppression("address", lead(1)["email"], reason="manual")
    event = await enqueue_one(s)
    await automation.process_event(s, event["event_id"], actor="agent")
    result = await automation.process_event(s, event["event_id"], actor="agent")
    assert result["status"] == "succeeded"
    assert result["counts"]["skipped"] == 1
    assert result["counts"]["companies_saved"] == result["counts"]["drafts_created"] == 0
