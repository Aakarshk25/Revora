"""Follow-up due: due/not-due/replied/opt-out. Drafts only, never sends."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite
import pytest

from revora.hosted_follow_ups import (FollowUpError, generate_follow_up_draft,
                                      list_follow_ups)

HTML = Path("revora/web/hosted.html").read_text()
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


class FakeState:
    def __init__(self, path):
        self.path = str(path)

    @asynccontextmanager
    async def _connect(self):
        async with aiosqlite.connect(self.path) as db:
            yield db


@pytest.fixture()
def state(tmp_path):
    s = FakeState(tmp_path / "fu.db")

    async def setup():
        async with s._connect() as db:
            await db.execute("""CREATE TABLE prospects (id TEXT PRIMARY KEY, company_id TEXT,
                first_name TEXT, last_name TEXT, email TEXT, company TEXT, status TEXT)""")
            await db.execute("CREATE TABLE campaigns (id TEXT PRIMARY KEY, name TEXT, status TEXT)")
            await db.execute("""CREATE TABLE hosted_campaign_meta (campaign_id TEXT PRIMARY KEY,
                offer TEXT DEFAULT '', audience TEXT DEFAULT '', follow_up_days INTEGER DEFAULT 3)""")
            await db.execute("""CREATE TABLE outbox (id TEXT PRIMARY KEY, campaign_id TEXT,
                prospect_id TEXT, kind TEXT, to_email TEXT, subject TEXT, body TEXT,
                status TEXT, created_at TEXT, updated_at TEXT, sent_at TEXT)""")
            await db.execute("""CREATE TABLE hosted_replies (id TEXT PRIMARY KEY,
                prospect_id TEXT DEFAULT '', from_email TEXT DEFAULT '', received_at TEXT DEFAULT '')""")
            await db.execute("INSERT INTO campaigns VALUES ('camp1','Clinics','draft')")
            await db.execute("INSERT INTO hosted_campaign_meta VALUES ('camp1','','',3)")
            people = [("p_due", "Priya", "priya@clinic.example", "contacted"),
                      ("p_fresh", "Fresh", "fresh@clinic.example", "contacted"),
                      ("p_replied", "Replied", "replied@clinic.example", "contacted"),
                      ("p_optout", "Opt", "opt@clinic.example", "do_not_contact")]
            for pid, name, email, status in people:
                await db.execute("INSERT INTO prospects VALUES (?,?,?,?,?,?,?)",
                                 (pid, "c1", name, "", email, "Clinic", status))
            old = (NOW - timedelta(days=5)).isoformat()
            fresh = (NOW - timedelta(days=1)).isoformat()
            for did, pid, email, sent in [
                    ("d_due", "p_due", "priya@clinic.example", old),
                    ("d_fresh", "p_fresh", "fresh@clinic.example", fresh),
                    ("d_replied", "p_replied", "replied@clinic.example", old),
                    ("d_optout", "p_optout", "opt@clinic.example", old)]:
                await db.execute(
                    "INSERT INTO outbox VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (did, "camp1", pid, "sequence", email, "Demo for Clinic", "Body",
                     "sent", sent, sent, sent))
            await db.execute("INSERT INTO hosted_replies VALUES ('r1','p_replied',"
                             "'replied@clinic.example',?)",
                             ((NOW - timedelta(days=2)).isoformat(),))
            await db.commit()
    asyncio.run(setup())
    return s


def test_only_due_listed(state):
    result = asyncio.run(list_follow_ups(state, now=NOW))
    assert [i["draft_id"] for i in result["items"]] == ["d_due"]
    item = result["items"][0]
    assert item["days_overdue"] == 2 and item["follow_up_days"] == 3
    assert item["campaign_name"] == "Clinics" and item["contact_name"] == "Priya"


def test_generate_creates_pending_draft_never_sends(state):
    result = asyncio.run(generate_follow_up_draft(state, "d_due", now=NOW))
    assert result["status"] == "pending_review"
    assert result["subject"] == "Re: Demo for Clinic"
    assert "https://avenqeo-ai.in" in result["body"]
    assert "info@avenqeo-ai.in" in result["body"]

    async def check():
        async with state._connect() as db:
            async with db.execute("SELECT status,kind FROM outbox WHERE id=?",
                                  (result["id"],)) as cur:
                assert await cur.fetchone() == ("pending_review", "follow_up")
            async with db.execute(
                    "SELECT count(*) FROM outbox WHERE status='sent'") as cur:
                assert (await cur.fetchone())[0] == 4  # nothing new sent
    asyncio.run(check())


@pytest.mark.parametrize("draft_id", ["d_fresh", "d_replied", "d_optout", "missing"])
def test_generate_blocked_when_not_due(state, draft_id):
    with pytest.raises(FollowUpError) as exc:
        asyncio.run(generate_follow_up_draft(state, draft_id, now=NOW))
    assert exc.value.status_code == 409


def test_turso_named_rows(state):
    """Regression: live Turso returns NamedRow (no .get); lambda row_factory
    was ignored there and Follow-ups 503'd. Drive the real Turso adapter
    over sqlite3 so rows come back as NamedRow exactly like production."""
    import sqlite3

    from revora.turso_backend import Connection

    class TursoState:
        @asynccontextmanager
        async def _connect(self):
            conn = await Connection(
                lambda: sqlite3.connect(state.path),
                row_type=sqlite3.Row,
                integrity=sqlite3.IntegrityError).start()
            try:
                yield conn
            finally:
                await conn.close()

    result = asyncio.run(list_follow_ups(TursoState(), now=NOW))
    assert [i["draft_id"] for i in result["items"]] == ["d_due"]
    generated = asyncio.run(generate_follow_up_draft(TursoState(), "d_due", now=NOW))
    assert generated["status"] == "pending_review"


def test_ui_and_routes_present():
    assert 'data-page="followups"' in HTML and "Generate follow-up draft" in HTML
    src = Path("revora/hosted.py").read_text()
    assert "/api/follow-ups" in src and "require_owner(request)" in src
