"""Gated SMTP sending for approved hosted drafts. Default OFF.

Sending works only when REVORA_SMTP_HOST, REVORA_SMTP_FROM and
REVORA_SMTP_USERNAME/REVORA_SMTP_PASSWORD are set in the environment.
No credentials live in code. Only drafts in approved_draft_only state can
be sent, subject to REVORA_SEND_DAILY_LIMIT (default 20).
"""
from __future__ import annotations

import os
import smtplib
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


def sending_status(env=None) -> dict:
    cfg = smtp_config(env)
    env = os.environ if env is None else env
    return {
        "sending_enabled": cfg["configured"],
        "smtp_configured": cfg["configured"],
        "smtp_from": cfg["from"] or None,
        "daily_limit": cfg["daily_limit"],
        "imap_configured": bool((env.get("REVORA_IMAP_HOST") or "").strip()),
        "replies_available": False,
        "note": ("SMTP configured; owner can send approved drafts within the daily limit."
                 if cfg["configured"] else
                 "Sending is OFF. Set REVORA_SMTP_HOST/FROM/USERNAME/PASSWORD to enable."),
    }


async def send_approved_draft(s, draft_id: str, env=None, smtp_factory=None) -> dict:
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
    text = body if OPT_OUT.split(",")[0].lower() in body.lower() else body.rstrip() + "\n\n" + OPT_OUT
    msg = EmailMessage()
    msg["From"] = cfg["from"]
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(text)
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
            "sent_today": sent_today + 1, "daily_limit": cfg["daily_limit"]}
