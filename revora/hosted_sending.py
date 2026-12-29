"""Gated SMTP sending for approved hosted drafts. Default OFF.

Sending works only when REVORA_SMTP_HOST, REVORA_SMTP_FROM and
REVORA_SMTP_USERNAME/REVORA_SMTP_PASSWORD are set in the environment.
No credentials live in code. Only drafts in approved_draft_only state can
be sent, subject to REVORA_SEND_DAILY_LIMIT (default 20).
"""
from __future__ import annotations

import os
import smtplib
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage

OPT_OUT = "If this isn't relevant, reply and we won't follow up."


class SendingError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def smtp_config(env=None) -> dict:
    env = os.environ if env is None else env
    host = (env.get("REVORA_SMTP_HOST") or "").strip()
    sender = (env.get("REVORA_SMTP_FROM") or "").strip()
    username = (env.get("REVORA_SMTP_USERNAME") or "").strip()
    password = env.get("REVORA_SMTP_PASSWORD") or ""
    try:
        port = int(env.get("REVORA_SMTP_PORT") or 587)
    except ValueError:
        port = 587
    try:
        limit = max(1, min(200, int(env.get("REVORA_SEND_DAILY_LIMIT") or 20)))
    except ValueError:
        limit = 20
    configured = bool(host and sender and username and password)
    return {"configured": configured, "host": host, "port": port, "from": sender,
            "username": username, "password": password, "daily_limit": limit,
            "use_tls": (env.get("REVORA_SMTP_TLS") or "1") != "0"}


def attachment_config(env=None) -> dict:
    env = os.environ if env is None else env
    url = (env.get("REVORA_ATTACHMENT_URL") or "").strip()
    name = (env.get("REVORA_ATTACHMENT_NAME") or "Avenqeo-AI.pdf").strip() or "Avenqeo-AI.pdf"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return {"configured": bool(url), "url": url, "name": name}


MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024


def fetch_attachment(cfg: dict, opener=None) -> bytes:
    """Fetch the configured PDF; raise SendingError instead of sending without it."""
    request = urllib.request.Request(cfg["url"], headers={"User-Agent": "Revora/1.0"})
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=15) as resp:
            data = resp.read(MAX_ATTACHMENT_BYTES + 1)
    except Exception as exc:
        raise SendingError(502, f"Attachment fetch failed ({type(exc).__name__}); email not sent.") from None
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise SendingError(502, "Attachment is larger than 5MB; email not sent.")
    if not data.startswith(b"%PDF"):
        raise SendingError(502, "Attachment URL did not return a PDF; email not sent.")
    return data


def build_message(cfg: dict, to_email: str, subject: str, body: str,
                  attachment: bytes | None = None, attachment_name: str = "Avenqeo-AI.pdf") -> EmailMessage:
    text = body if OPT_OUT.split(",")[0].lower() in body.lower() else body.rstrip() + "\n\n" + OPT_OUT
    msg = EmailMessage()
    msg["From"] = cfg["from"]
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(text)
    if attachment is not None:
        msg.add_attachment(attachment, maintype="application", subtype="pdf",
                           filename=attachment_name)
    return msg


def auto_send_safe_enabled(env=None) -> bool:
    """Semi-auto: only explicit REVORA_AUTO_SEND_SAFE=1 enables safe auto-send."""
    env = os.environ if env is None else env
    return (env.get("REVORA_AUTO_SEND_SAFE") or "").strip() == "1"


def sending_status(env=None) -> dict:
    cfg = smtp_config(env)
    env = os.environ if env is None else env
    return {
        "sending_enabled": cfg["configured"],
        "smtp_configured": cfg["configured"],
        "smtp_from": cfg["from"] or None,
        "daily_limit": cfg["daily_limit"],
        "auto_send_safe": auto_send_safe_enabled(env),
        "imap_configured": bool((env.get("REVORA_IMAP_USERNAME") or "").strip() and (env.get("REVORA_IMAP_PASSWORD") or "")),
        "attachment_configured": attachment_config(env)["configured"],
        "attachment_name": attachment_config(env)["name"] if attachment_config(env)["configured"] else None,
        "replies_available": bool((env.get("REVORA_IMAP_USERNAME") or "").strip() and (env.get("REVORA_IMAP_PASSWORD") or "")),
        "note": ("SMTP configured; owner can send approved drafts within the daily limit."
                 if cfg["configured"] else
                 "Sending is OFF. Set REVORA_SMTP_HOST/FROM/USERNAME/PASSWORD to enable."),
    }


async def send_approved_draft(s, draft_id: str, env=None, smtp_factory=None, attachment_opener=None) -> dict:
    cfg = smtp_config(env)
    if not cfg["configured"]:
        raise SendingError(409, "Sending is OFF: SMTP is not configured.")
    today = datetime.now(timezone.utc).date().isoformat()
    async with s._connect() as db:
        async with db.execute(
            "SELECT id,to_email,subject,body,status,sent_at FROM outbox WHERE id=?", (draft_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise SendingError(404, "Draft not found")
        _id, to_email, subject, body, status, sent_at = row
        if status != "approved_draft_only" or sent_at:
            raise SendingError(409, "Only an approved, unsent draft can be sent.")
        async with db.execute(
            "SELECT COUNT(*) FROM outbox WHERE sent_at LIKE ?", (today + "%",)
        ) as cur:
            sent_today = (await cur.fetchone())[0]
    if sent_today >= cfg["daily_limit"]:
        raise SendingError(429, f"Daily send limit reached ({cfg['daily_limit']}).")
    if not to_email:
        raise SendingError(422, "Draft has no recipient email.")
    att = attachment_config(env)
    attachment = fetch_attachment(att, opener=attachment_opener) if att["configured"] else None
    msg = build_message(cfg, to_email, subject, body, attachment, att["name"])
    factory = smtp_factory or smtplib.SMTP
    try:
        with factory(cfg["host"], cfg["port"], timeout=20) as server:
            if cfg["use_tls"]:
                server.starttls()
            server.login(cfg["username"], cfg["password"])
            refused = server.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        raise SendingError(502, f"SMTP send failed: {type(exc).__name__}") from None
    if refused:
        raise SendingError(502, "SMTP server refused the recipient.")
    now = datetime.now(timezone.utc).isoformat()
    async with s._connect() as db:
        await db.execute(
            "UPDATE outbox SET status='sent', sent_at=?, provider='smtp', updated_at=? "
            "WHERE id=? AND status='approved_draft_only'",
            (now, now, draft_id),
        )
        await db.commit()
    return {"id": draft_id, "status": "sent", "sent_at": now, "to_email": to_email,
            "sent_today": sent_today + 1, "daily_limit": cfg["daily_limit"],
        "auto_send_safe": auto_send_safe_enabled(env),
            "attachment_name": att["name"] if att["configured"] else None}


async def approve_and_send_draft(s, draft_id: str, env=None, smtp_factory=None,
                                 attachment_opener=None) -> dict:
    """One-tap: approve a pending draft and send it in a single owner action.

    SMTP must be configured first (409 before any state change). If the send
    itself fails, the draft stays approved so the owner can retry Send.
    Daily limit is enforced by send_approved_draft.
    """
    cfg = smtp_config(env)
    if not cfg["configured"]:
        raise SendingError(409, "Sending is OFF: SMTP is not configured.")
    now = datetime.now(timezone.utc).isoformat()
    async with s._connect() as db:
        async with db.execute(
            "SELECT status,sent_at FROM outbox WHERE id=?", (draft_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise SendingError(404, "Draft not found")
        if row[0] != "pending_review" or row[1]:
            raise SendingError(409, "Only a pending, unsent draft can be approved and sent.")
        await db.execute(
            "UPDATE outbox SET status='approved_draft_only', updated_at=? "
            "WHERE id=? AND status='pending_review'", (now, draft_id))
        await db.commit()
    result = await send_approved_draft(s, draft_id, env=env, smtp_factory=smtp_factory,
                                       attachment_opener=attachment_opener)
    result["approved_and_sent"] = True
    return result
