"""Follow-up due list for hosted Revora. Drafts only, never sends."""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import aiosqlite

from revora.hosted_drafting import append_signature

DEFAULT_FOLLOW_UP_DAYS = 3


class FollowUpError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def parse_dt(value):
    if not value:
        return None
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


async def _table_exists(db, name):
    async with db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)) as cur:
        return await cur.fetchone() is not None


async def _due_rows(state, now):
    async with state._connect() as db:
        # Same pattern as hosted.rows()/hosted_analytics: a truthy row_factory
        # makes Turso return NamedRow (keys()+__getitem__), aiosqlite returns
        # Row; dict(row) works for both. A lambda factory is ignored by Turso.
        db.row_factory = aiosqlite.Row
        has_meta = await _table_exists(db, "hosted_campaign_meta")
        has_replies = await _table_exists(db, "hosted_replies")
        meta_join = ("LEFT JOIN hosted_campaign_meta m ON m.campaign_id=o.campaign_id"
                     if has_meta else "")
        days_expr = "m.follow_up_days" if has_meta else "NULL"
        async with db.execute(f"""
            SELECT o.id AS draft_id, o.campaign_id, o.prospect_id, o.to_email,
                   o.subject, o.sent_at, p.first_name, p.last_name, p.email,
                   p.company, p.status AS contact_status, c.name AS campaign_name,
                   {days_expr} AS follow_up_days
            FROM outbox o
            LEFT JOIN prospects p ON p.id=o.prospect_id
            LEFT JOIN campaigns c ON c.id=o.campaign_id
            {meta_join}
            WHERE o.status='sent' AND o.sent_at IS NOT NULL AND o.sent_at<>''
            ORDER BY o.sent_at ASC LIMIT 500""") as cur:
            sent = [dict(r) for r in await cur.fetchall()]
        replies = []
        if has_replies:
            async with db.execute(
                    "SELECT prospect_id, from_email, received_at FROM hosted_replies") as cur:
                replies = [dict(r) for r in await cur.fetchall()]
    due = []
    for r in sent:
        if (r.get("contact_status") or "").strip().lower() == "do_not_contact":
            continue
        sent_at = parse_dt(r.get("sent_at"))
        if sent_at is None:
            continue
        try:
            days = int(r.get("follow_up_days") or DEFAULT_FOLLOW_UP_DAYS)
        except (TypeError, ValueError):
            days = DEFAULT_FOLLOW_UP_DAYS
        days = min(max(days, 1), 30)
        due_at = sent_at + timedelta(days=days)
        if due_at > now:
            continue
        email = (r.get("to_email") or r.get("email") or "").strip().lower()
        replied = False
        for rep in replies:
            same = (rep.get("prospect_id") and rep["prospect_id"] == r.get("prospect_id")) or \
                   (email and (rep.get("from_email") or "").strip().lower() == email)
            if not same:
                continue
            received = parse_dt(rep.get("received_at"))
            if received is None or received > sent_at:
                replied = True
                break
        if replied:
            continue
        name = " ".join(x for x in [(r.get("first_name") or "").strip(),
                                    (r.get("last_name") or "").strip()] if x)
        due.append({
            "draft_id": r["draft_id"], "prospect_id": r.get("prospect_id") or "",
            "campaign_id": r.get("campaign_id") or "",
            "campaign_name": r.get("campaign_name") or "",
            "contact_name": name, "company": r.get("company") or "",
            "to_email": r.get("to_email") or r.get("email") or "",
            "subject": r.get("subject") or "",
            "sent_at": sent_at.isoformat(), "due_at": due_at.isoformat(),
            "follow_up_days": days,
            "days_overdue": max(0, (now - due_at).days),
        })
    return due


async def list_follow_ups(state, now=None):
    now = now or datetime.now(timezone.utc)
    items = await _due_rows(state, now)
    return {"items": items, "total": len(items),
            "note": "Follow-ups are due when no reply arrived after the sent email. "
                    "Generating a follow-up creates a pending-review draft only; nothing is sent."}


async def generate_follow_up_draft(state, draft_id, now=None):
    now = now or datetime.now(timezone.utc)
    due = {i["draft_id"]: i for i in await _due_rows(state, now)}
    item = due.get(draft_id)
    if item is None:
        raise FollowUpError(409, "Follow-up is not due (not sent yet, already replied, "
                                 "opted out, or waiting period not over)")
    first = (item["contact_name"].split() or ["there"])[0]
    subject = item["subject"].strip()
    if not subject.lower().startswith("re:"):
        subject = "Re: " + (subject or "Following up")
    body = append_signature(
        f"Dear {first},\n\n"
        "Just following up on my previous email. Avenqeo AI helps businesses reply to "
        "customer enquiries faster with human-approved AI support, so no enquiry is missed.\n\n"
        "Would a free 15-minute demo this week be useful? Reply YES and I will share a time.\n\n"
        "If this is not relevant, please reply and I will not follow up again.")
    new_id = secrets.token_hex(8)
    stamp = now.isoformat()
    async with state._connect() as db:
        await db.execute(
            "INSERT INTO outbox (id,campaign_id,prospect_id,kind,to_email,subject,body,"
            "status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (new_id, item["campaign_id"], item["prospect_id"], "follow_up",
             item["to_email"], subject, body, "pending_review", stamp, stamp))
        await db.commit()
    return {"id": new_id, "status": "pending_review", "subject": subject, "body": body,
            "to_email": item["to_email"], "original_draft_id": draft_id,
            "note": "Pending your approval. Nothing was sent."}
