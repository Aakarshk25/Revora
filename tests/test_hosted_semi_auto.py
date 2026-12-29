"""Semi-auto mode: one-tap approve & send, safe opt-out auto-send, cron sync.

No real mail: SMTP/IMAP are fakes. Default (env unset) = no auto-send.
"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
import pytest

from revora.hosted_replies import sync_replies
from revora.hosted_sending import (SendingError, approve_and_send_draft,
                                   auto_send_safe_enabled, sending_status)

HTML = Path("revora/web/hosted.html").read_text()
SMTP_ENV = {"REVORA_SMTP_HOST": "smtp.example.com", "REVORA_SMTP_FROM": "avenqeo.ai@gmail.com",
            "REVORA_SMTP_USERNAME": "avenqeo.ai@gmail.com", "REVORA_SMTP_PASSWORD": "app-pass"}
IMAP_ENV = {"REVORA_IMAP_USERNAME": "avenqeo.ai@gmail.com", "REVORA_IMAP_PASSWORD": "app-pass"}


class FakeSMTP:
    sent = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        assert user and password

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)
        return {}


class FakeState:
    def __init__(self, path):
        self.path = str(path)

    @asynccontextmanager
    async def _connect(self):
        async with aiosqlite.connect(self.path) as db:
            yield db


@pytest.fixture()
def state(tmp_path):
    FakeSMTP.sent = []
    s = FakeState(tmp_path / "semi.db")

    async def setup():
        async with s._connect() as db:
            await db.execute("""CREATE TABLE prospects (id TEXT PRIMARY KEY, company_id TEXT,
                first_name TEXT, email TEXT, company TEXT, status TEXT, updated_at TEXT)""")
            await db.execute("""CREATE TABLE outbox (id TEXT PRIMARY KEY, campaign_id TEXT,
                prospect_id TEXT, kind TEXT, to_email TEXT, subject TEXT, body TEXT,
                status TEXT, in_reply_to TEXT, created_at TEXT, updated_at TEXT,
                sent_at TEXT, provider TEXT)""")
            await db.execute("INSERT INTO prospects VALUES ('p1','c1','Priya',"
                             "'priya@clinic.example','Clinic','contacted','')")
            await db.execute("INSERT INTO prospects VALUES ('p2','c2','Other',"
                             "'other@shop.example','Shop','contacted','')")
            await db.execute("INSERT INTO outbox (id,to_email,subject,body,status) VALUES "
                             "('d1','priya@clinic.example','Hi','Body','pending_review')")
            await db.commit()
    asyncio.run(setup())
    return s


def test_auto_send_flag_default_off():
    assert auto_send_safe_enabled({}) is False
    assert auto_send_safe_enabled({"REVORA_AUTO_SEND_SAFE": "0"}) is False
    assert auto_send_safe_enabled({"REVORA_AUTO_SEND_SAFE": "1"}) is True
    assert sending_status({})["auto_send_safe"] is False


def test_approve_and_send_one_tap(state):
    result = asyncio.run(approve_and_send_draft(state, "d1", env=SMTP_ENV, smtp_factory=FakeSMTP))
    assert result["status"] == "sent" and result["approved_and_sent"] is True
    assert len(FakeSMTP.sent) == 1
    assert FakeSMTP.sent[0]["To"] == "priya@clinic.example"
    # Second call: already sent -> 409, no duplicate mail.
    with pytest.raises(SendingError) as exc:
        asyncio.run(approve_and_send_draft(state, "d1", env=SMTP_ENV, smtp_factory=FakeSMTP))
    assert exc.value.status_code == 409 and len(FakeSMTP.sent) == 1


def test_approve_and_send_blocked_without_smtp(state):
    with pytest.raises(SendingError) as exc:
        asyncio.run(approve_and_send_draft(state, "d1", env={}, smtp_factory=FakeSMTP))
    assert exc.value.status_code == 409 and FakeSMTP.sent == []

    async def check():
        async with state._connect() as db:
            async with db.execute("SELECT status FROM outbox WHERE id='d1'") as cur:
                assert (await cur.fetchone())[0] == "pending_review"  # unchanged
    asyncio.run(check())


def _raw(mid, frm, subject, body):
    return (f"Message-ID: <{mid}>\r\nFrom: {frm}\r\nSubject: {subject}\r\n"
            f"Date: Tue, 29 Dec 2026 12:00:00 +0530\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n").encode()


MSGS = [
    _raw("s1@x", "other@shop.example", "Re: hi", "Not interested, please unsubscribe."),
    _raw("s2@x", "priya@clinic.example", "Re: demo", "What is the price per month?"),
    _raw("s3@x", "priya@clinic.example", "Re: demo", "Yes interested, book a demo."),
]


class FakeIMAP:
    def __init__(self, host, port, timeout=None):
        pass

    def login(self, user, password):
        pass

    def select(self, box, readonly=False):
        return "OK", [b"3"]

    def search(self, charset, criterion):
        return "OK", [b"1 2 3"]

    def fetch(self, msg_id, spec):
        return "OK", [(b"1 (RFC822 {100}", MSGS[int(msg_id) - 1]), b")"]

    def logout(self):
        return "BYE", [b"bye"]


def test_sync_no_auto_send_by_default(state):
    env = {**IMAP_ENV, **SMTP_ENV}  # SMTP ready, but auto-send flag unset
    result = asyncio.run(sync_replies(state, env=env, imap_factory=FakeIMAP,
                                      smtp_factory=FakeSMTP))
    assert result["stored"] == 3 and result["auto_sent"] == 0
    assert result["auto_send_safe"] is False and FakeSMTP.sent == []


def test_sync_auto_sends_opt_out_only_when_enabled(state):
    env = {**IMAP_ENV, **SMTP_ENV, "REVORA_AUTO_SEND_SAFE": "1"}
    result = asyncio.run(sync_replies(state, env=env, imap_factory=FakeIMAP,
                                      smtp_factory=FakeSMTP))
    assert result["stored"] == 3 and result["auto_sent"] == 1
    assert len(FakeSMTP.sent) == 1
    assert FakeSMTP.sent[0]["To"] == "other@shop.example"  # opt-out only
    by_class = {i["classification"]: i["status"] for i in result["items"]}
    assert by_class["not_interested"] == "auto_sent"
    assert by_class["price"] == "pending_review"      # never auto-send
    assert by_class["interested"] == "pending_review"  # never auto-send

    async def check():
        async with state._connect() as db:
            async with db.execute("SELECT status FROM prospects WHERE id='p2'") as cur:
                assert (await cur.fetchone())[0] == "do_not_contact"
            async with db.execute("SELECT status FROM hosted_replies "
                                  "WHERE classification='not_interested'") as cur:
                assert (await cur.fetchone())[0] == "auto_sent"
    asyncio.run(check())


def test_cron_reply_sync_auth(monkeypatch):
    from fastapi.testclient import TestClient
    from revora import hosted
    client = TestClient(hosted.app, raise_server_exceptions=False)
    monkeypatch.delenv("REVORA_CRON_SECRET", raising=False)
    assert client.get("/api/cron/reply-sync").status_code == 409  # unset = disabled
    monkeypatch.setenv("REVORA_CRON_SECRET", "cron-secret-value")
    assert client.get("/api/cron/reply-sync").status_code == 401
    assert client.get("/api/cron/reply-sync",
                      headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_ui_semi_auto():
    assert "Approve & Send" in HTML
    assert "approve-and-send" in HTML
    assert "autoSyncReplies" in HTML and "15*60*1000" in HTML
    assert "REVORA_AUTO_SEND_SAFE=1" in HTML
    assert "REVORA_CRON_SECRET" in HTML
    assert "Approve draft" in HTML  # separate approve kept
