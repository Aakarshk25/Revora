"""Read-only metrics and onboarding for the single-owner hosted pilot.

Counts refer to records actually present in this workspace's database. The
hosted runtime neither sends email nor imports replies. A missing capability
is represented by ``None`` and metadata, not a fabricated zero. No tables,
external requests, scheduled jobs, or sending paths are created here.
"""
from __future__ import annotations

from typing import Any

import aiosqlite

from revora.state import StateManager


APPROVED_DRAFT_STATUS = "approved_draft_only"
MAX_PAGE = 200
MAX_OFFSET = 1_000_000


def _workspace_state(state: StateManager | None) -> StateManager:
    if state is not None:
        return state
    # The hosted application registers its backend. Do not fall back to a
    # process-local home database if the hosted backend is not configured.
    from revora.turso_backend import LOCATOR
    return StateManager(LOCATOR)


def _page_bounds(limit: int, offset: int) -> tuple[int, int]:
    if (type(limit) is not int or not 1 <= limit <= MAX_PAGE or
            type(offset) is not int or not 0 <= offset <= MAX_OFFSET):
        raise ValueError(f"limit must be 1-{MAX_PAGE}; offset must be 0-{MAX_OFFSET}")
    return limit, offset


_OUTBOX_COUNTS = """
    COUNT(o.id) AS drafts_created,
    COALESCE(SUM(CASE WHEN o.status = 'pending_review' THEN 1 ELSE 0 END), 0)
        AS pending_review,
    COALESCE(SUM(CASE WHEN o.status = ? THEN 1 ELSE 0 END), 0)
        AS approved,
    COALESCE(SUM(CASE WHEN o.status = 'rejected' THEN 1 ELSE 0 END), 0)
        AS rejected,
    COALESCE(SUM(CASE WHEN o.status = 'sent' AND
        length(trim(COALESCE(o.sent_at, ''))) > 0 THEN 1 ELSE 0 END), 0) AS sent,
    COALESCE(SUM(CASE WHEN o.status = 'sent' AND
        length(trim(COALESCE(o.sent_at, ''))) = 0 THEN 1 ELSE 0 END), 0)
        AS sent_without_timestamp,
    COALESCE(SUM(CASE WHEN o.status IN ('approved', 'sending', 'queued')
        THEN 1 ELSE 0 END), 0) AS legacy_delivery_queue_records
"""


async def campaign_analytics(state: StateManager | None = None, *,
                             limit: int = 100, offset: int = 0) -> dict[str, Any]:
    """Return real current workspace and per-campaign counts, with pagination.

    ``drafts_created`` is the number of retained outbox records, not a
    lifetime counter. ``approved`` counts current draft-only approvals (not
    the original local delivery queue's approved status). ``sent`` counts
    recorded sends with a timestamp; it may include historical imported data,
    but hosted sending remains disabled. Campaign meetings cannot be safely
    attributed through prospect membership because a prospect can belong to
    multiple campaigns. Replies do not have a hosted ingestion ledger.
    """
    limit, offset = _page_bounds(limit, offset)
    s = _workspace_state(state)
    async with s._connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(f"SELECT {_OUTBOX_COUNTS} FROM outbox o",
                              (APPROVED_DRAFT_STATUS,)) as cursor:
            totals = dict(await cursor.fetchone())
        async with db.execute("""
            SELECT
                (SELECT COUNT(*) FROM campaigns) AS campaign_count,
                (SELECT COUNT(*) FROM meetings WHERE status = 'booked') AS meetings_booked,
                (SELECT COUNT(*) FROM outbox o LEFT JOIN campaigns c
                    ON c.id = o.campaign_id WHERE c.id IS NULL) AS unassigned_drafts
        """) as cursor:
            totals.update(dict(await cursor.fetchone()))
        async with db.execute(f"""
            WITH page AS (
                SELECT id, name, status, created_at FROM campaigns
                ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
            )
            SELECT p.id, p.name, p.status, p.created_at, {_OUTBOX_COUNTS}
            FROM page p LEFT JOIN outbox o ON o.campaign_id = p.id
            GROUP BY p.id, p.name, p.status, p.created_at
            ORDER BY p.created_at DESC, p.id DESC
        """, (limit, offset, APPROVED_DRAFT_STATUS)) as cursor:
            campaigns = [dict(row) for row in await cursor.fetchall()]

    totals["replies"] = None
    for campaign in campaigns:
        campaign["replies"] = None
        campaign["meetings_booked"] = None

    total = totals["campaign_count"]
    return {
        "mode": "draft-only",
        "sending_enabled": False,
        "counts_basis": "retained_database_records_current_status",
        "totals": totals,
        "campaigns": campaigns,
        "pagination": {"limit": limit, "offset": offset, "total": total,
                       "has_more": offset + len(campaigns) < total},
        "capabilities": {
            "drafts_created": {"supported": True,
                               "note": "Retained outbox records; not lifetime creations."},
            "approved": {"supported": True,
                         "note": "Current human-approved drafts only; no delivery authorization."},
            "sent": {"supported": True, "live_tracking": False,
                     "note": "Recorded sends with sent_at; hosted delivery is disabled."},
            "replies": {"supported": False,
                        "note": "No hosted reply ingestion or campaign-attributed ledger."},
            "meetings_booked": {"supported": True, "scope": "workspace_only",
                                "note": "Booked meeting records; no reliable campaign attribution."},
        },
    }


async def onboarding_status(state: StateManager | None = None, agent: dict | None = None) -> dict[str, Any]:
    """A non-persistent, truthful checklist for the single-owner pilot."""
    s = _workspace_state(state)
    async with s._connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT
                (SELECT COUNT(*) FROM companies) AS companies,
                (SELECT COUNT(*) FROM prospects) AS contacts,
                (SELECT COUNT(*) FROM campaigns) AS campaigns,
                (SELECT COUNT(*) FROM outbox) AS drafts,
                (SELECT COUNT(*) FROM outbox WHERE status = ?) AS approved_drafts
        """, (APPROVED_DRAFT_STATUS,)) as cursor:
            counts = dict(await cursor.fetchone())

    steps = [
        {"id": "company", "title": "Add your first company", "complete": counts["companies"] > 0},
        {"id": "contact", "title": "Add a sourced business contact", "complete": counts["contacts"] > 0},
        {"id": "campaign", "title": "Create a draft campaign", "complete": counts["campaigns"] > 0},
        {"id": "draft", "title": "Create your first draft", "complete": counts["drafts"] > 0},
        {"id": "review", "title": "Review and approve a draft (no sending)",
         "complete": counts["approved_drafts"] > 0},
        {"id": "agent", "title": "Connect ChatGPT as agent",
         "complete": bool(agent and (agent.get("connected") or agent.get("last_seen"))),
         "detail": (agent or {}).get("status", "unknown")},
    ]
    complete = sum(step["complete"] for step in steps)
    return {
        "mode": "single-owner-pilot",
        "sending_enabled": False,
        "counts": counts,
        "steps": steps,
        "completed": complete,
        "total": len(steps),
        "next_step": next((step["id"] for step in steps if not step["complete"]), None),
        "note": "Progress is derived from current records; it is not a launch or delivery-readiness certificate.",
    }
