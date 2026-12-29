import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
import pytest

from revora.hosted_replies import (ReplyError, classify_reply, imap_config,
                                   list_replies, parse_message, replies_status,
                                   sync_replies)

HTML = Path("revora/web/hosted.html").read_text()
ENV = {"REVORA_IMAP_USERNAME": "avenqeo.ai@gmail.com", "REVORA_IMAP_PASSWORD": "app-pass"}


def raw(mid, frm, subject, body):
    return (f"Message-ID: <{mid}>\r\nFrom: {frm}\r\nSubject: {subject}\r\n"
            f"Date: Tue, 29 Dec 2026 12:00:00 +0530\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n").encode()


MESSAGES = [
    raw("m1@x", "Priya <priya@clinic.example>", "Re: demo", "Yes, interested. Please book a demo."),
    raw("m2@x", "priya@clinic.example", "Re: demo", "What is the price per month?"),
    raw("m3@x", "Other <other@shop.example>", "Re: hi", "Not interested, please unsubscribe."),
    raw("m4@x", "new@lead.example", "Question", "How does it handle Hindi enquiries?"),
]


class FakeIMAP:
    def __init__(self, host, port, timeout=None):
        assert host == "imap.gmail.com" and port == 993
        self.searched = []

    def login(self, user, password):
        assert user == ENV["REVORA_IMAP_USERNAME"] and password

    def select(self, box, readonly=False):
        assert box == "INBOX" and readonly is True
        return "OK", [b"4"]

    def search(self, charset, criterion):
        self.searched.append(criterion)
        return "OK", [b"1 2 3 4"]

    def fetch(self, msg_id, spec):
        return "OK", [(b"1 (RFC822 {100}", MESSAGES[int(msg_id) - 1]), b")"]

    def logout(self):
        return "BYE", [b"bye"]


class FakeState:
    def __init__(self, path):
        self.path = str(path)

    @asynccontextmanager
    async def _connect(self):
        async with aiosqlite.connect(self.path) as db:
            yield db


@pytest.fixture()
def state(tmp_path):
    s = FakeState(tmp_path / "replies.db")

    async def setup():
        async with s._connect() as db:
            await db.execute("""CREATE TABLE prospects (id TEXT PRIMARY KEY, company_id TEXT,
                first_name TEXT, email TEXT, company TEXT, status TEXT, updated_at TEXT)""")
            await db.execute("""CREATE TABLE outbox (id TEXT PRIMARY KEY, campaign_id TEXT,
                prospect_id TEXT, kind TEXT, to_email TEXT, subject TEXT, body TEXT,
                status TEXT, in_reply_to TEXT, created_at TEXT, updated_at TEXT)""")
            await db.execute("INSERT INTO prospects VALUES ('p1','c1','Priya',"
                             "'priya@clinic.example','Clinic','contacted','')")
            await db.execute("INSERT INTO prospects VALUES ('p2','c2','Other',"
                             "'other@shop.example','Shop','contacted','')")
            await db.commit()
    asyncio.run(setup())
    return s


def test_config_defaults_and_status():
    assert imap_config({})["configured"] is False
    assert imap_config({})["host"] == "imap.gmail.com"
    assert imap_config(ENV)["configured"] is True
    assert replies_status(ENV)["replies_available"] is True
    assert replies_status({})["imap_configured"] is False


def test_classify_and_parse():
    assert classify_reply("Re", "please unsubscribe me") == "not_interested"
    assert classify_reply("Re", "interested, what is the cost?") == "price"
    assert classify_reply("Re", "Yes please book a demo") == "interested"
    assert classify_reply("Re", "Does it work on WhatsApp?") == "question"
    parsed = parse_message(MESSAGES[0])
    assert parsed["message_id"] == "m1@x"
    assert parsed["from_email"] == "priya@clinic.example"
    assert "interested" in parsed["body"]


def test_sync_stores_classifies_drafts_and_dedupes(state):
    result = asyncio.run(sync_replies(state, env=ENV, imap_factory=FakeIMAP))
    assert result["fetched"] == 4 and result["stored"] == 4
    assert result["drafts_created"] == 4 and result["marked_do_not_contact"] == 1
    assert result["sending_enabled"] is False
    classes = {i["from_email"]: i["classification"] for i in result["items"]}
    assert classes["other@shop.example"] == "not_interested"
    assert classes["new@lead.example"] == "question"

    again = asyncio.run(sync_replies(state, env=ENV, imap_factory=FakeIMAP))
    assert again["stored"] == 0 and again["duplicates"] == 4

    async def check():
        listed = await list_replies(state, env=ENV)
        assert len(listed["items"]) == 4 and listed["imap_configured"] is True
        price = [i for i in listed["items"] if i["classification"] == "price"][0]
        assert "₹" not in price["suggested_body"]
        assert "Aakarsh Kumar" in price["suggested_body"]
        async with state._connect() as db:
            async with db.execute("SELECT status,kind FROM outbox") as cur:
                rows = await cur.fetchall()
            assert len(rows) == 4
            assert all(r == ("pending_review", "reply") for r in rows)  # never auto-sent
            async with db.execute("SELECT status FROM prospects WHERE id='p2'") as cur:
                assert (await cur.fetchone())[0] == "do_not_contact"
    asyncio.run(check())


def test_sync_blocked_without_imap(state):
    with pytest.raises(ReplyError) as exc:
        asyncio.run(sync_replies(state, env={}))
    assert exc.value.status_code == 409


def test_ui_sync_button_and_approval_note():
    assert "Sync replies" in HTML
    assert "replies/sync" in HTML
    assert "nothing auto-sends" in HTML
    assert "Suggested reply (pending your approval" in HTML
