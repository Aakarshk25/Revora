"""IMAP reply ingestion for the hosted pilot. Read-only, never auto-sends.

Configured only when REVORA_IMAP_USERNAME and REVORA_IMAP_PASSWORD are set
(host defaults to imap.gmail.com, port 993, SSL). Sync fetches recent mail,
stores it in the additive hosted_replies table (deduped by Message-ID),
matches the sender to a saved contact, classifies intent, and creates a
pending_review reply draft in outbox for human approval. Nothing is sent.
"""
from __future__ import annotations

import asyncio
import email
import hashlib
import imaplib
import os
import re
import secrets
from datetime import datetime, timezone
from email.header import decode_header
from email.utils import parseaddr
from types import SimpleNamespace

from revora.hosted_drafting import build_reply_draft
from revora import hosted_sending as sending

MAX_SYNC = 20
MAX_BODY = 10000

# Automated/transactional senders are never lead replies.
_AUTOMATED_LOCAL = re.compile(
    r"(?i)(^|[._+-])(no[._-]?reply|do[._-]?not[._-]?reply|notifications?|"
    r"messages[._-]?noreply|updates[._-]?noreply|onboarding|transactional)([._+-]|$)")
_REPLY_SUBJECT = re.compile(r"(?i)^\s*re\s*:")


def is_automated_sender(from_email: str) -> bool:
    local = (from_email or "").strip().lower().split("@")[0]
    return bool(_AUTOMATED_LOCAL.search(local))


def is_reply_subject(subject: str) -> bool:
    return bool(_REPLY_SUBJECT.match(subject or ""))


class ReplyError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def imap_config(env=None) -> dict:
    env = os.environ if env is None else env
    host = (env.get("REVORA_IMAP_HOST") or "imap.gmail.com").strip() or "imap.gmail.com"
    username = (env.get("REVORA_IMAP_USERNAME") or "").strip()
    password = env.get("REVORA_IMAP_PASSWORD") or ""
    try:
        port = int(env.get("REVORA_IMAP_PORT") or 993)
    except ValueError:
        port = 993
    return {"configured": bool(username and password), "host": host, "port": port,
            "username": username, "password": password}


def replies_status(env=None) -> dict:
    cfg = imap_config(env)
    return {"imap_configured": cfg["configured"],
            "replies_available": cfg["configured"],
            "imap_host": cfg["host"] if cfg["configured"] else None,
            "note": ("Reply inbox connected (read-only). Sync fetches recent mail and "
                     "prepares suggested replies for your approval. Safe auto-send "
                     "(opt-out close only) is on only if REVORA_AUTO_SEND_SAFE=1."
                     if cfg["configured"] else
                     "Reply inbox is not connected. Set REVORA_IMAP_USERNAME/PASSWORD "
                     "(host defaults to imap.gmail.com) to enable sync.")}


_OPT_OUT = re.compile(
    r"(?i)\b(unsubscribe|opt[\s-]?out|remove me|stop (emailing|contacting|messaging)|"
    r"do not (contact|email|message)|not interested|no thanks|please stop)\b")
_PRICE = re.compile(r"(?i)\b(price|pricing|cost|charges?|how much|fees?|plans?|₹|rs\.?|inr)\b")
_INTERESTED = re.compile(
    r"(?i)\b(interested|yes|demo|book|schedule|call me|let'?s talk|sounds good|"
    r"send (me )?(details|more)|tell me more|go ahead)\b")


def classify_reply(subject: str, body: str) -> str:
    """Keyword intent for build_reply_draft; opt-out always wins."""
    text = f"{subject or ''}\n{(body or '')[:2000]}"
    if _OPT_OUT.search(text):
        return "not_interested"
    if _PRICE.search(text):
        return "price"
    if _INTERESTED.search(text):
        return "interested"
    return "question"


def _header(msg, name: str) -> str:
    raw = msg.get(name, "") or ""
    parts = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return " ".join("".join(parts).split())


def _plain_body(msg) -> str:
    candidates = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and \
                    "attachment" not in str(part.get("Content-Disposition") or ""):
                candidates.append(part)
    else:
        candidates.append(msg)
    for part in candidates:
        payload = part.get_payload(decode=True)
        if payload:
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            return text.strip()[:MAX_BODY]
    return ""


def parse_message(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw or b"")
    from_name, from_email = parseaddr(_header(msg, "From"))
    from_email = from_email.strip().lower()
    subject = _header(msg, "Subject")
    date = _header(msg, "Date")
    message_id = _header(msg, "Message-ID").strip("<> ")
    if not message_id:
        digest = hashlib.sha256(f"{from_email}|{subject}|{date}".encode()).hexdigest()
        message_id = f"generated-{digest[:32]}"
    return {"message_id": message_id, "from_email": from_email,
            "from_name": from_name.strip(), "subject": subject[:300],
            "body": _plain_body(msg), "received_at": date}


def fetch_messages(cfg: dict, limit: int = MAX_SYNC, imap_factory=None) -> list[dict]:
    """Recent unseen mail first, else most recent; read-only mailbox."""
    limit = max(1, min(MAX_SYNC, int(limit or MAX_SYNC)))
    factory = imap_factory or imaplib.IMAP4_SSL
    try:
        conn = factory(cfg["host"], cfg["port"], timeout=20)
    except Exception as exc:
        raise ReplyError(502, f"IMAP connect failed: {type(exc).__name__}") from None
    try:
        conn.login(cfg["username"], cfg["password"])
        conn.select("INBOX", readonly=True)
        _typ, data = conn.search(None, "UNSEEN")
        ids = (data[0].split() if data and data[0] else [])
        if not ids:
            _typ, data = conn.search(None, "ALL")
            ids = (data[0].split() if data and data[0] else [])
        messages = []
        for msg_id in ids[-limit:]:
            _typ, fetched = conn.fetch(msg_id, "(RFC822)")
            for item in fetched or []:
                if isinstance(item, tuple) and len(item) > 1 and item[1]:
                    messages.append(parse_message(item[1]))
                    break
        return messages
    except ReplyError:
        raise
    except Exception as exc:
        raise ReplyError(502, f"IMAP sync failed: {type(exc).__name__}") from None
    finally:
        try:
            conn.logout()
        except Exception:
            pass


async def _ensure_table(db):
    await db.execute("""CREATE TABLE IF NOT EXISTS hosted_replies (
        id TEXT PRIMARY KEY, message_id TEXT UNIQUE NOT NULL,
        from_email TEXT DEFAULT '', from_name TEXT DEFAULT '',
        subject TEXT DEFAULT '', body TEXT DEFAULT '', received_at TEXT DEFAULT '',
        prospect_id TEXT DEFAULT '', company_id TEXT DEFAULT '',
        classification TEXT DEFAULT 'question',
        suggested_subject TEXT DEFAULT '', suggested_body TEXT DEFAULT '',
        reply_draft_id TEXT DEFAULT '', status TEXT DEFAULT 'pending_review',
        created_at TEXT DEFAULT '')""")


def _row_dict(row, cols):
    return {c: row[i] for i, c in enumerate(cols)}


_COLS = ("id", "message_id", "from_email", "from_name", "subject", "body",
         "received_at", "prospect_id", "company_id", "classification",
         "suggested_subject", "suggested_body", "reply_draft_id", "status", "created_at")


async def list_replies(s, env=None, limit: int = 50) -> dict:
    limit = max(1, min(100, int(limit or 50)))
    async with s._connect() as db:
        await _ensure_table(db)
        await db.commit()
        async with db.execute(
                f"SELECT {','.join(_COLS)} FROM hosted_replies "
                "ORDER BY created_at DESC LIMIT ?", (limit,)) as cur:
            items = [_row_dict(r, _COLS) for r in await cur.fetchall()]
    return {"items": items, **replies_status(env)}


async def sync_replies(s, env=None, imap_factory=None, limit: int = MAX_SYNC,
                       smtp_factory=None) -> dict:
    cfg = imap_config(env)
    if not cfg["configured"]:
        raise ReplyError(409, "Reply inbox is not connected: set "
                              "REVORA_IMAP_USERNAME/PASSWORD to enable sync.")
    messages = await asyncio.to_thread(fetch_messages, cfg, limit, imap_factory)
    stored = duplicates = drafts_created = marked_dnc = skipped = 0
    skipped_automated = skipped_not_reply = 0
    items = []
    now = datetime.now(timezone.utc).isoformat()
    async with s._connect() as db:
        await _ensure_table(db)
        for m in messages:
            if is_automated_sender(m["from_email"]):
                skipped += 1
                skipped_automated += 1
                continue
            prospect = None
            if m["from_email"]:
                async with db.execute(
                        "SELECT id,company_id,first_name,company FROM prospects "
                        "WHERE LOWER(TRIM(email))=?", (m["from_email"],)) as cur:
                    prospect = await cur.fetchone()
            # Only real replies: known contact, or a Re: thread.
            if not prospect and not is_reply_subject(m["subject"]):
                skipped += 1
                skipped_not_reply += 1
                continue
            async with db.execute("SELECT id FROM hosted_replies WHERE message_id=?",
                                  (m["message_id"],)) as cur:
                if await cur.fetchone():
                    duplicates += 1
                    continue
            person = SimpleNamespace(first_name=prospect[2] if prospect else
                                     (m["from_name"].split()[0] if m["from_name"] else ""))
            company = SimpleNamespace(name=prospect[3] if prospect and prospect[3] else "")
            intent = classify_reply(m["subject"], m["body"])
            built = build_reply_draft(intent, person, company, env=env)
            reply_id, draft_id = secrets.token_hex(8), secrets.token_hex(8)
            # Pending reply draft for human approval; never auto-sent.
            await db.execute(
                "INSERT INTO outbox (id,campaign_id,prospect_id,kind,to_email,subject,body,"
                "status,in_reply_to,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (draft_id, "", prospect[0] if prospect else "", "reply", m["from_email"],
                 built["subject"], built["body"], "pending_review", m["message_id"], now, now))
            await db.execute(
                f"INSERT INTO hosted_replies ({','.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})",
                (reply_id, m["message_id"], m["from_email"], m["from_name"], m["subject"],
                 m["body"], m["received_at"], prospect[0] if prospect else "",
                 prospect[1] if prospect else "", intent, built["subject"], built["body"],
                 draft_id, "pending_review", now))
            if built["mark_do_not_contact"] and prospect:
                await db.execute(
                    "UPDATE prospects SET status='do_not_contact', updated_at=? WHERE id=?",
                    (now, prospect[0]))
                marked_dnc += 1
            stored += 1
            drafts_created += 1
            items.append({"id": reply_id, "from_email": m["from_email"],
                          "subject": m["subject"], "classification": intent,
                          "matched_contact": bool(prospect), "reply_draft_id": draft_id,
                          "status": "pending_review"})
        await db.commit()
    # Semi-auto safe auto-send: opt-out/not-interested close only, and only
    # when REVORA_AUTO_SEND_SAFE=1. Price/interested/question never auto-send.
    auto_sent = 0
    auto_send_errors = []
    if sending.auto_send_safe_enabled(env):
        for item in items:
            if item["classification"] != "not_interested":
                continue
            try:
                await sending.approve_and_send_draft(
                    s, item["reply_draft_id"], env=env, smtp_factory=smtp_factory)
                auto_sent += 1
                item["status"] = "auto_sent"
                async with s._connect() as db:
                    await db.execute(
                        "UPDATE hosted_replies SET status='auto_sent' WHERE id=?",
                        (item["id"],))
                    await db.commit()
            except sending.SendingError as exc:
                auto_send_errors.append({"reply_id": item["id"], "error": exc.message})
    return {"fetched": len(messages), "stored": stored, "duplicates": duplicates,
            "auto_sent": auto_sent, "auto_send_errors": auto_send_errors,
            "skipped": skipped, "skipped_automated": skipped_automated,
            "skipped_not_reply": skipped_not_reply,
            "drafts_created": drafts_created, "marked_do_not_contact": marked_dnc,
            "items": items, "sending_enabled": sending.smtp_config(env)["configured"],
            "auto_send_safe": sending.auto_send_safe_enabled(env),
            "note": ("Safe opt-out closes were auto-sent; other suggested replies "
                     "are pending your approval." if auto_sent else
                     "Suggested replies are pending your approval. Nothing was sent.")}
