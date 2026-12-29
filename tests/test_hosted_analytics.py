"""Analytics and onboarding count stored evidence, never an invented funnel."""
import sqlite3

import pytest
import pytest_asyncio

from revora import storage
from revora.hosted_analytics import campaign_analytics, onboarding_status
from revora.state import StateManager
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed


@pytest_asyncio.fixture(params=["local", "hosted_adapter"])
async def dbstate(tmp_path, request):
    path = tmp_path / "analytics.sqlite"
    if request.param == "local":
        state = StateManager(str(path))
        await state.init_db()
        yield state
        return
    # The production adapter, with a temporary local database and actual v23
    # schema. No Turso credentials or network are required.
    with sqlite3.connect(path) as db:
        db.executescript(await build_seed())
    prefix = "analytics_test"
    storage.register_backend(prefix, TursoBackend(
        lambda: sqlite3.connect(path), sqlite3.Row, sqlite3.IntegrityError))
    try:
        state = StateManager(prefix + ":revora")
        await state.init_db()
        yield state
    finally:
        storage.unregister_backend(prefix)


@pytest.mark.asyncio
async def test_empty_metrics_are_honest(dbstate):
    result = await campaign_analytics(dbstate)
    assert result["mode"] == "draft-only"
    assert result["sending_enabled"] is False
    assert result["campaigns"] == []
    assert result["totals"]["drafts_created"] == 0
    assert result["totals"]["approved"] == 0
    assert result["totals"]["sent"] == 0
    assert result["totals"]["meetings_booked"] == 0
    assert result["totals"]["replies"] is None
    assert result["capabilities"]["replies"]["supported"] is False
    assert result["capabilities"]["sent"]["live_tracking"] is False
    assert result["pagination"]["has_more"] is False
    checklist = await onboarding_status(dbstate)
    assert checklist["completed"] == 0
    assert checklist["total"] == 6
    assert checklist["next_step"] == "company"


@pytest.mark.asyncio
async def test_analytics_counts_retained_records_not_inferred_campaign_results(dbstate):
    async with dbstate._connect() as db:
        await db.executemany("INSERT INTO campaigns(id,name,created_at) VALUES (?,?,?)", [
            ("older", "Older campaign", "2026-12-01T00:00:00"),
            ("new", "New campaign", "2026-12-02T00:00:00"),
            ("zero", "Empty campaign", "2026-12-03T00:00:00"),
        ])
        await db.execute("INSERT INTO companies(id,name,domain) VALUES ('c','Example','example.test')")
        await db.execute("INSERT INTO prospects(id,company_id,email) VALUES ('p','c','hello@example.test')")
        # Different steps prevent the real unique sequence index from collapsing
        # the deliberately distinct synthetic records. No messages are sent.
        await db.executemany("""
            INSERT INTO outbox(id,campaign_id,prospect_id,step,status,sent_at,approved_by)
            VALUES (?,?,'p',?,?,?,?)
        """, [
            ("a", "older", 1, "pending_review", None, ""),
            ("b", "older", 2, "approved_draft_only", None, "owner"),
            ("c", "older", 3, "rejected", None, ""),
            ("d", "new", 1, "sent", "2026-12-02T12:00:00", "you"),
            ("e", "new", 2, "sent", None, ""),  # not silently counted as confirmed
            ("f", "new", 3, "approved", None, "earlier"),  # not a draft-only approval
            ("g", "missing", 1, "pending_review", None, ""),
        ])
        await db.executemany("INSERT INTO meetings(id,prospect_id,status) VALUES (?,'p',?)", [
            ("m1", "booked"), ("m2", "cancelled"),
        ])
        await db.execute("INSERT INTO processed_replies(reply_id) VALUES ('legacy-reply')")
        await db.commit()

    result = await campaign_analytics(dbstate, limit=2)
    assert result["totals"] == {
        "drafts_created": 7, "pending_review": 2, "approved": 1, "rejected": 1,
        "sent": 1, "sent_without_timestamp": 1, "legacy_delivery_queue_records": 1,
        "campaign_count": 3, "meetings_booked": 1, "unassigned_drafts": 1,
        "replies": None,
    }
    assert [campaign["id"] for campaign in result["campaigns"]] == ["zero", "new"]
    empty, new = result["campaigns"]
    assert empty["drafts_created"] == 0
    assert new["drafts_created"] == 3 and new["sent"] == 1
    assert new["approved"] == 0 and new["legacy_delivery_queue_records"] == 1
    assert new["meetings_booked"] is None and new["replies"] is None
    assert result["pagination"] == {"limit": 2, "offset": 0, "total": 3, "has_more": True}
    second = await campaign_analytics(dbstate, limit=2, offset=2)
    assert second["campaigns"][0]["id"] == "older"
    assert second["campaigns"][0]["approved"] == 1
    assert second["campaigns"][0]["rejected"] == 1
    assert second["pagination"]["has_more"] is False
    assert (await campaign_analytics(dbstate, limit=2, offset=5))["campaigns"] == []

    checklist = await onboarding_status(dbstate)
    assert checklist["counts"] == {"companies": 1, "contacts": 1, "campaigns": 3,
                                   "drafts": 7, "approved_drafts": 1}
    assert checklist["completed"] == 5
    assert checklist["next_step"] == "agent"
    agent_checklist = await onboarding_status(dbstate, agent={"connected": True, "status": "recent"})
    assert agent_checklist["completed"] == 6
    assert agent_checklist["next_step"] is None
    # Queries never mutate data, even when obsolete local-delivery records exist.
    assert await campaign_analytics(dbstate, limit=2) == result


@pytest.mark.parametrize("limit,offset", [(0, 0), (201, 0), (1, -1), (True, 0), (1, "0")])
@pytest.mark.asyncio
async def test_page_bounds(limit, offset):
    # Validation runs before DB access, even outside the hosted runtime.
    with pytest.raises(ValueError):
        await campaign_analytics(limit=limit, offset=offset)
