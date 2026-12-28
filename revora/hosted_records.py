"""Hosted-only record management. No sending, no mailbox access, no network.

All mutation/export routes must enforce owner authorization at their caller.
Existing agent save endpoints may use the create-only functions. Approval is
deliberately a *draft review* state that the original mail sender never queues.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import secrets
import sqlite3
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit

import aiosqlite

MAX_BATCH = 100
MAX_CSV_BYTES = 512_000
MAX_EXPORT_ROWS = 2_000
MAX_EXPORT_BYTES = 2_000_000
APPROVED_DRAFT_ONLY = "approved_draft_only"
EDITABLE_DRAFT_STATES = {"pending_review", APPROVED_DRAFT_ONLY, "rejected"}

DDL = (
    """CREATE TABLE IF NOT EXISTS hosted_contact_details (
      prospect_id TEXT PRIMARY KEY, whatsapp TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS hosted_draft_history (
      id TEXT PRIMARY KEY, draft_id TEXT NOT NULL, action TEXT NOT NULL,
      from_status TEXT NOT NULL, to_status TEXT NOT NULL,
      actor TEXT NOT NULL DEFAULT 'owner', created_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_hosted_draft_history
      ON hosted_draft_history(draft_id, created_at, id)""",
)

# All SELECT columns, orders and table aliases come from static allowlists.
RECORDS = {
    "companies": {
        "table": "companies", "from": "companies c", "alias": "c",
        "fields": ("id", "name", "website", "domain", "location", "industry", "phone",
                   "notes", "source", "source_url", "created_at", "updated_at"),
        "search": ("c.name", "c.domain", "c.website", "c.location", "c.industry", "c.notes"),
        "sort": {"created_at": "c.created_at", "updated_at": "c.updated_at", "name": "c.name",
                 "website": "c.website", "location": "c.location", "industry": "c.industry"},
        "status": None,
    },
    "contacts": {
        "table": "prospects", "from": "prospects c LEFT JOIN hosted_contact_details h ON h.prospect_id=c.id",
        "alias": "c",
        "fields": ("id", "company_id", "first_name", "last_name", "email", "title", "company",
                   "phone", "email_status", "status", "source", "source_url", "personalization_notes",
                   "created_at", "updated_at"),
        "extra_select": ", COALESCE(h.whatsapp,'') AS whatsapp",
        "search": ("c.first_name", "c.last_name", "c.email", "c.company", "c.title", "c.phone",
                   "h.whatsapp", "c.personalization_notes"),
        "sort": {"created_at": "c.created_at", "updated_at": "c.updated_at", "first_name": "c.first_name",
                 "last_name": "c.last_name", "email": "c.email", "company": "c.company",
                 "status": "c.status", "email_status": "c.email_status"},
        "status": "c.status",
    },
    "drafts": {
        "table": "outbox", "from": "outbox c", "alias": "c",
        "fields": ("id", "prospect_id", "campaign_id", "to_email", "subject", "body", "status",
                   "created_at", "updated_at"),
        "search": ("c.to_email", "c.subject", "c.body"),
        "sort": {"created_at": "c.created_at", "updated_at": "c.updated_at", "subject": "c.subject",
                 "to_email": "c.to_email", "status": "c.status"},
        "status": "c.status",
    },
}

COMPANY_FIELDS = {
    "name": 200, "website": 500, "location": 200, "industry": 200,
    "notes": 5000, "source": 100, "source_url": 500, "phone": 50,
}
CONTACT_FIELDS = {
    "company_id": 100, "first_name": 100, "last_name": 100, "email": 254,
    "title": 200, "source_url": 500, "notes": 5000, "source": 100,
    "phone": 50, "whatsapp": 50,
}
DRAFT_FIELDS = {"subject": 300, "body": 15000}


class RecordError(Exception):
    """Expected client-facing failure with no private driver error text."""
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        self.detail = message
        super().__init__(message)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def _id():
    return secrets.token_hex(16)


def _creation_id(record_id=None):
    # Trusted internal automation may supply a deterministic record ID so a
    # retry after a commit can identify its own write. Public API input fields
    # never include this keyword; all existing callers generate random IDs.
    if record_id is None:
        return _id()
    if not isinstance(record_id, str) or not re.fullmatch(r"[a-f0-9]{32}", record_id):
        raise RecordError(422, "Invalid internal creation identifier")
    return record_id


def _data(input_, fields):
    if hasattr(input_, "model_dump"):
        input_ = input_.model_dump(exclude_unset=True)
    if not isinstance(input_, dict) or set(input_) - set(fields):
        raise RecordError(422, "Invalid or unsupported record fields")
    cleaned = {}
    for key, value in input_.items():
        if not isinstance(value, str) or len(value) > fields[key] or "\x00" in value:
            raise RecordError(422, f"Invalid {key}")
        cleaned[key] = value.strip()
    return cleaned


def _url(value, field="website"):
    try:
        u = urlsplit(value)
        if (u.scheme not in ("http", "https") or not u.hostname or u.username is not None
                or u.password is not None or u.port == 0 or any(x.isspace() or ord(x) < 32 for x in value)):
            raise ValueError()
        return u.hostname.rstrip(".").encode("idna").decode().lower().removeprefix("www.")
    except (ValueError, UnicodeError):
        raise RecordError(422, f"Provide a valid {field} URL") from None


def _email(value):
    value = value.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise RecordError(422, "Provide a valid email address")
    return value


def _phone(value):
    # This records published contact information only; it does not assert
    # WhatsApp registration, consent, or verification.
    if value and (not re.fullmatch(r"[+0-9() .-]{7,50}", value) or
                  not 7 <= sum(ch.isdigit() for ch in value) <= 18):
        raise RecordError(422, "Provide a phone number with 7–18 digits")
    return value


async def _one(db, sql, params=()):
    async with db.execute(sql, params) as cur:
        row = await cur.fetchone()
    return dict(row) if row is not None else None


async def _all(db, sql, params=()):
    async with db.execute(sql, params) as cur:
        return [dict(row) for row in await cur.fetchall()]


async def _ensure(db):
    # Avoid obtaining a write lock on every paginated GET once these objects
    # exist. Initial multi-instance bootstrapping remains idempotent.
    async with db.execute("""SELECT name FROM sqlite_master WHERE name IN
        ('hosted_contact_details','hosted_draft_history','idx_hosted_draft_history')""") as cursor:
        names = await cursor.fetchall()
    if len(names) == 3:
        return
    for sql in DDL:
        await db.execute(sql)


_LOCKS = weakref.WeakKeyDictionary()


def _lock(s):
    # SQLite-compatible remote clients can return busy errors if several
    # local worker threads issue transactions simultaneously. Serialize within
    # one request-serving loop, without relying on a process lock for cross-
    # instance correctness (BEGIN IMMEDIATE remains the cross-process guard).
    return _LOCKS.setdefault(asyncio.get_running_loop(), weakref.WeakValueDictionary()).setdefault(s.db_path, asyncio.Lock())


def _busy(exc):
    return ("database is locked" in str(exc).lower() or
            "database is busy" in str(exc).lower() or "sqlite_busy" in str(exc).lower())


async def ensure_records_schema(s):
    """Create additive side tables; never modify base schema or migration number."""
    async with _lock(s):
        async with s._connect() as db:
            try:
                await _ensure(db)
                await db.commit()
            except Exception as exc:
                if _busy(exc):
                    raise RecordError(503,"Database is busy; retry in a moment") from None
                raise


@asynccontextmanager
async def _write(s):
    # Begin before a duplicate or dependency check so simultaneous writers do
    # not both pass the check. No record or event mutation occurs outside this
    # transaction, including metadata and draft history.
    async with _lock(s):
        async with s._connect() as db:
            db.row_factory = aiosqlite.Row
            try:
                await _ensure(db)
                await db.commit()
                await db.execute("BEGIN IMMEDIATE")
            except Exception as exc:
                if _busy(exc):
                    raise RecordError(503,"Database is busy; retry in a moment") from None
                raise
            try:
                yield db
                await db.commit()
            except BaseException as exc:
                await db.rollback()
                if _busy(exc):
                    raise RecordError(503,"Database is busy; retry in a moment") from None
                raise


def _config(kind):
    if kind not in RECORDS:
        raise RecordError(422, "Unsupported record type")
    return RECORDS[kind]


def _select(conf):
    return ", ".join(f"c.{col}" for col in conf["fields"]) + conf.get("extra_select", "")


def _where(conf, q, status, email_status, filters=None):
    clauses, params = [], []
    if not isinstance(q, str) or len(q) > 200 or not isinstance(status, str) or len(status) > 100:
        raise RecordError(422, "Invalid search or filter")
    q = q.strip()
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clauses.append("(" + " OR ".join(f"COALESCE({col},'') LIKE ? ESCAPE '\\'" for col in conf["search"]) + ")")
        params.extend(["%" + escaped + "%"] * len(conf["search"]))
    if status:
        if not conf["status"]:
            raise RecordError(422, "This record type does not have a status")
        clauses.append(conf["status"] + "=?")
        params.append(status)
    if email_status:
        if conf is not RECORDS["contacts"] or not isinstance(email_status, str) or len(email_status) > 100:
            raise RecordError(422, "Invalid email status filter")
        clauses.append("c.email_status=?")
        params.append(email_status)
    # Additional exact-match filters, with fixed columns per record type.
    allowed = ({"location":"c.location","industry":"c.industry"} if conf is RECORDS["companies"] else
               {"company_id":"c.company_id","title":"c.title"} if conf is RECORDS["contacts"] else
               {"campaign_id":"c.campaign_id","prospect_id":"c.prospect_id"})
    if filters is not None:
        if not isinstance(filters,dict) or set(filters)-set(allowed):
            raise RecordError(422,"Invalid record filters")
        for field,value in filters.items():
            if not isinstance(value,str) or len(value)>200:
                raise RecordError(422,"Invalid filter value")
            if value.strip():
                clauses.append(f"LOWER(COALESCE({allowed[field]},''))=LOWER(?)")
                params.append(value.strip())
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


async def list_records(s, kind, q="", status="", sort="created_at", direction="desc",
                       page=1, page_size=50, email_status="", filters=None):
    conf = _config(kind)
    if sort not in conf["sort"] or direction not in ("asc", "desc"):
        raise RecordError(422, "Invalid sort")
    if type(page) is not int or type(page_size) is not int or not 1 <= page <= 100_000 or not 1 <= page_size <= 100:
        raise RecordError(422, "Invalid page or page size")
    where, params = _where(conf, q, status, email_status, filters)
    ordering = f" ORDER BY {conf['sort'][sort]} {direction.upper()}, c.id {direction.upper()}"
    await ensure_records_schema(s)
    async with s._connect() as db:
        db.row_factory = aiosqlite.Row
        # Stable tie-breaker prevents rows randomly moving between pages.
        total = (await _one(db, f"SELECT COUNT(*) AS total FROM {conf['from']}{where}", params))["total"]
        items = await _all(db, f"SELECT {_select(conf)} FROM {conf['from']}{where}{ordering} LIMIT ? OFFSET ?",
                           (*params, page_size, (page - 1) * page_size))
    return {"items": items, "total": total, "page": page, "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size}


async def get_record(s, kind, record_id):
    conf = _config(kind)
    await ensure_records_schema(s)
    async with s._connect() as db:
        db.row_factory = aiosqlite.Row
        result = await _one(db, f"SELECT {_select(conf)} FROM {conf['from']} WHERE c.id=?", (record_id,))
    if result is None:
        raise RecordError(404, "Record not found")
    return result


async def _company_dupe(db, name, domain, exclude=""):
    match = await _one(db, "SELECT id,domain FROM companies WHERE LOWER(TRIM(domain)) IN (?,?) AND id<>?",
                       (domain, "www." + domain, exclude))
    if match:
        return match["id"], "website"
    match = await _one(db, "SELECT id,domain FROM companies WHERE LOWER(TRIM(name))=LOWER(TRIM(?)) AND id<>?",
                       (name, exclude))
    if match:
        # Never auto-merge same names with different websites. Owner decides
        # whether two similarly named businesses are genuinely different.
        raise RecordError(409, "A company with this name already exists; review the existing business first")
    return None, None


async def create_company_record(s, data, *, record_id=None):
    data = _data(data, COMPANY_FIELDS)
    name, website = data.get("name", ""), data.get("website", "")
    if not name or not website:
        raise RecordError(422, "Company name and website are required")
    domain = _url(website)
    source_url = data.get("source_url") or website
    _url(source_url, "source")
    phone = _phone(data.get("phone", ""))
    try:
        async with _write(s) as db:
            existing, reason = await _company_dupe(db, name, domain)
            if existing:
                return {"id": existing, "duplicate": True, "duplicate_by": reason}
            id_ = _creation_id(record_id)
            now = _now()
            await db.execute("""INSERT INTO companies
                (id,name,domain,website,location,industry,notes,source,source_url,phone,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (id_, name, domain, website, data.get("location", ""), data.get("industry", ""),
                 data.get("notes", ""), data.get("source") or "hosted_manual", source_url, phone, now, now))
    except sqlite3.IntegrityError:
        raise RecordError(409, "A duplicate company was recorded; refresh and retry") from None
    return {"id": id_, "duplicate": False}


async def create_contact_record(s, data, *, record_id=None):
    data = _data(data, CONTACT_FIELDS)
    company_id = data.get("company_id", "")
    if not company_id:
        raise RecordError(422, "Company is required")
    email = _email(data.get("email", ""))
    phone, whatsapp = _phone(data.get("phone", "")), _phone(data.get("whatsapp", ""))
    source_url = data.get("source_url", "")
    if source_url:
        _url(source_url, "source")
    try:
        async with _write(s) as db:
            company = await _one(db, "SELECT id,name FROM companies WHERE id=?", (company_id,))
            if not company:
                raise RecordError(404, "Company not found")
            existing = await _one(db, "SELECT id,email_status FROM prospects WHERE LOWER(TRIM(email))=?", (email,))
            if existing:
                return {"id": existing["id"], "email_status": existing["email_status"] or "guess",
                        "duplicate": True, "duplicate_by": "email"}
            id_, now = _creation_id(record_id), _now()
            first, last, title = data.get("first_name", ""), data.get("last_name", ""), data.get("title", "")
            source = data.get("source") or "hosted_manual"
            await db.execute("""INSERT INTO prospects
              (id,company_id,company,first_name,last_name,email,email_verified,email_status,
               phone,phone_verified,title,source,source_url,personalization_notes,created_at,updated_at)
              VALUES (?,?,?,?,?,?,0,'guess',?,0,?,?,?,?,?,?)""",
              (id_, company_id, company["name"], first, last, email, phone, title, source,
               source_url, data.get("notes", ""), now, now))
            if whatsapp:
                await db.execute("INSERT INTO hosted_contact_details (prospect_id,whatsapp) VALUES (?,?)", (id_, whatsapp))
            await s._insert_event(db, "lead.created", {"person": {
                "id": id_, "email": email, "name": " ".join(x for x in (first,last) if x),
                "title": title, "company": company["name"], "stage": "new",
                "source": "cold_email"}, "found_via": source})
    except sqlite3.IntegrityError:
        raise RecordError(409, "A duplicate contact was recorded; refresh and retry") from None
    return {"id": id_, "email_status": "guess", "duplicate": False}


async def _history(db, record_id, action, before, after, actor="owner"):
    if actor not in {"owner", "agent"}:
        raise RecordError(403, "Invalid review actor")
    await db.execute("""INSERT INTO hosted_draft_history
                       (id,draft_id,action,from_status,to_status,actor,created_at)
                       VALUES (?,?,?,?,?,?,?)""",
                     (_id(), record_id, action, before, after, actor, _now()))


async def review_draft(s, record_id, action, data=None):
    """Owner approval marks only draft review. The sender NEVER sees approved."""
    if action not in {"approve", "reject", "edit"}:
        raise RecordError(422, "Unsupported review action")
    changes = _data(data or {}, DRAFT_FIELDS) if action == "edit" else {}
    if data and action != "edit":
        raise RecordError(422, "Review action does not accept record fields")
    if action == "edit" and (not changes or any(not v for v in changes.values())):
        raise RecordError(422, "Supply a nonempty subject or body")
    async with _write(s) as db:
        old = await _one(db, "SELECT id,status,sent_at,provider,message_id,conversation_id,thread_ref FROM outbox WHERE id=?", (record_id,))
        if not old:
            raise RecordError(404, "Draft not found")
        before = old["status"]
        if (old["sent_at"] or old["provider"] or old["message_id"] or old["conversation_id"]
                or old["thread_ref"] or before not in EDITABLE_DRAFT_STATES):
            raise RecordError(409, "This draft has delivery history or is not editable")
        if action == "approve":
            if before != "pending_review":
                raise RecordError(409, "Only a pending draft may be approved")
            after = APPROVED_DRAFT_ONLY
        elif action == "reject":
            if before not in {"pending_review", APPROVED_DRAFT_ONLY}:
                raise RecordError(409, "Only pending or draft-approved items may be rejected")
            after = "rejected"
        else:
            after = "pending_review"
        # Approved draft still has no delivery scheduling/queue status. Clear
        # any stale send/approval field rather than inviting the local sender.
        changes.update(status=after, updated_at=_now(), send_at=None, approved_by="")
        sql = ", ".join(f"{field}=?" for field in changes)
        await db.execute(f"UPDATE outbox SET {sql} WHERE id=? AND status=?",
                         (*changes.values(),record_id,before))
        await _history(db, record_id, action, before, after)
    return {"id": record_id, "status": after, "sent": False, "sending_enabled": False}


async def get_draft_history(s, record_id):
    await ensure_records_schema(s)
    async with s._connect() as db:
        db.row_factory = aiosqlite.Row
        return await _all(db, """SELECT id,draft_id,action,from_status,to_status,actor,created_at
                                FROM hosted_draft_history WHERE draft_id=? ORDER BY created_at,id""",
                          (record_id,))


async def update_record(s, kind, record_id, data):
    _config(kind)
    if kind == "drafts":
        return await review_draft(s, record_id, "edit", data)
    fields = COMPANY_FIELDS if kind == "companies" else CONTACT_FIELDS
    data = _data(data, fields)
    if not data:
        raise RecordError(422, "No changes supplied")
    try:
        async with _write(s) as db:
            table = RECORDS[kind]["table"]
            old = await _one(db, f"SELECT * FROM {table} WHERE id=?", (record_id,))
            if not old:
                raise RecordError(404, "Record not found")
            if kind == "companies":
                name = data.get("name", old["name"])
                website = data.get("website", old["website"])
                if not name or not website:
                    raise RecordError(422, "Company name and website are required")
                domain = _url(website)
                if "source_url" in data and data["source_url"]:
                    _url(data["source_url"], "source")
                if "phone" in data:
                    _phone(data["phone"])
                if ("name" in data or "website" in data):
                    existing, _ = await _company_dupe(db, name, domain, record_id)
                    if existing:
                        raise RecordError(409, "A company with this website already exists")
                data["domain"] = domain
                if "name" in data:
                    await db.execute("UPDATE prospects SET company=?,updated_at=? WHERE company_id=?",
                                     (name, _now(), record_id))
            else:
                if "source_url" in data and data["source_url"]:
                    _url(data["source_url"], "source")
                if "phone" in data:
                    _phone(data["phone"])
                    if data["phone"] != old["phone"]:
                        data["phone_verified"] = 0
                if "whatsapp" in data:
                    whatsapp = _phone(data.pop("whatsapp"))
                    await db.execute("""INSERT INTO hosted_contact_details(prospect_id,whatsapp) VALUES (?,?)
                                      ON CONFLICT(prospect_id) DO UPDATE SET whatsapp=excluded.whatsapp""",
                                     (record_id, whatsapp))
                if "notes" in data:
                    data["personalization_notes"] = data.pop("notes")
                changed_email = False
                if "email" in data:
                    data["email"] = _email(data["email"])
                    changed_email = data["email"] != old["email"]
                    duplicate = await _one(db,"SELECT id FROM prospects WHERE LOWER(TRIM(email))=? AND id<>?",
                                           (data["email"],record_id))
                    if duplicate:
                        raise RecordError(409, "A contact with this email already exists")
                changed_company = "company_id" in data and data["company_id"] != old["company_id"]
                if changed_email or changed_company:
                    if await _one(db, "SELECT id FROM outbox WHERE prospect_id=? LIMIT 1", (record_id,)):
                        raise RecordError(409, "Remove or resolve this contact's drafts before changing its email or company")
                if changed_email:
                    data.update(email_status="guess", email_verified=0)
                    # Verification side table can exist (P0) or be absent. A
                    # previous email digest is stale regardless; erase old result
                    # so changing away and back cannot silently restore it.
                    exists = await _one(db,"SELECT name FROM sqlite_master WHERE type='table' AND name='hosted_email_verification'")
                    if exists:
                        await db.execute("DELETE FROM hosted_email_verification WHERE prospect_id=?", (record_id,))
                if "company_id" in data:
                    company = await _one(db, "SELECT id,name FROM companies WHERE id=?", (data["company_id"],))
                    if not company:
                        raise RecordError(404, "Company not found")
                    data["company"] = company["name"]
            data["updated_at"] = _now()
            await db.execute(f"UPDATE {table} SET " + ", ".join(f"{key}=?" for key in data) + " WHERE id=?",
                             (*data.values(),record_id))
    except sqlite3.IntegrityError:
        raise RecordError(409, "Record conflicts with an existing entry") from None
    return {"id": record_id, "updated": True}


async def delete_record(s, kind, record_id):
    conf = _config(kind)
    table = conf["table"]
    async with _write(s) as db:
        old = await _one(db, f"SELECT * FROM {table} WHERE id=?", (record_id,))
        if not old:
            raise RecordError(404, "Record not found")
        # Do not cascade. Check explicit logical relationships as well as the
        # handful of declared foreign keys in the original state schema.
        dependencies = {
            "companies": (("prospects", "company_id"), ("observations", "company_id")),
            "contacts": (("outbox","prospect_id"), ("conversations","prospect_id"),
                         ("observations","prospect_id"), ("leads","prospect_id"),
                         ("meetings","prospect_id"), ("mentions","prospect_id"),
                         ("stage_events","prospect_id"), ("consents","prospect_id"), ("texts","prospect_id")),
            "drafts": (("leads","outbox_id"),),
        }[kind]
        for target, column in dependencies:
            if await _one(db, f"SELECT 1 AS linked FROM {target} WHERE {column}=? LIMIT 1", (record_id,)):
                raise RecordError(409, f"Cannot delete: related {target} records exist")
        if await _one(db,"SELECT 1 AS linked FROM feedback WHERE entity_id=? LIMIT 1",(record_id,)):
            raise RecordError(409,"Cannot delete: related feedback exists")
        if kind == "contacts":
            if await _one(db, "SELECT id FROM campaigns WHERE INSTR(prospect_ids_json,?)>0 LIMIT 1",
                          (json.dumps(record_id),)):
                raise RecordError(409, "Cannot delete: related campaign records exist")
            exists = await _one(db,"SELECT name FROM sqlite_master WHERE type='table' AND name='hosted_email_verification'")
            if exists:
                await db.execute("DELETE FROM hosted_email_verification WHERE prospect_id=?", (record_id,))
            await db.execute("DELETE FROM hosted_contact_details WHERE prospect_id=?", (record_id,))
        if kind == "drafts":
            if (old["status"] not in EDITABLE_DRAFT_STATES or old["sent_at"] or old["provider"]
                    or old["message_id"] or old["conversation_id"] or old["thread_ref"]):
                raise RecordError(409, "Cannot delete a draft with delivery or conversation history")
            await _history(db, record_id, "delete", old["status"], "deleted")
        await db.execute(f"DELETE FROM {table} WHERE id=?", (record_id,))
    return {"id": record_id, "deleted": True}


async def create_draft_record(s,data, *, actor="owner", record_id=None):
    data = _data(data, {**DRAFT_FIELDS, "prospect_id": 100, "campaign_id": 100})
    if not all(data.get(key) for key in ("prospect_id","campaign_id","subject","body")):
        raise RecordError(422, "Contact, campaign, subject and body are required")
    # Use original state queue's uniqueness logic, but never queue a send.
    async with _write(s) as db:
        person = await _one(db,"SELECT id,email FROM prospects WHERE id=?", (data["prospect_id"],))
        if not person:
            raise RecordError(404,"Contact not found")
        campaign = await _one(db,"SELECT id FROM campaigns WHERE id=? AND status='draft'", (data["campaign_id"],))
        if not campaign:
            raise RecordError(404,"Draft campaign not found")
        existing = await _one(db,"SELECT id FROM outbox WHERE campaign_id=? AND prospect_id=? AND step=1 AND kind='sequence'",
                              (campaign["id"],person["id"]))
        if existing:
            raise RecordError(409,"A draft already exists for this contact and campaign")
        id_, now = _creation_id(record_id), _now()
        await db.execute("""INSERT INTO outbox (id,campaign_id,prospect_id,to_email,subject,body,status,created_at,updated_at)
                             VALUES (?,?,?,?,?,?,'pending_review',?,?)""",
                         (id_,campaign["id"],person["id"],_email(person["email"]),data["subject"],data["body"],now,now))
        await _history(db,id_,"create","","pending_review",actor=actor)
    return {"id":id_,"status":"pending_review","sent":False}


async def bulk_add(s, kind, records):
    _config(kind)
    if not isinstance(records,list) or not 1 <= len(records) <= MAX_BATCH:
        raise RecordError(422,f"Supply 1–{MAX_BATCH} records")
    create = {"companies":create_company_record,"contacts":create_contact_record,"drafts":create_draft_record}[kind]
    results = []
    for i, data in enumerate(records,start=1):
        try:
            result = await create(s,data)
            if "status" in result:
                result["record_status"] = result.pop("status")
            results.append({**result,"row":i,"status":"duplicate" if result.get("duplicate") else "created"})
        except RecordError as exc:
            results.append({"row":i,"status":"error","error":exc.message})
    return {**{status:sum(r["status"]==status for r in results)
               for status in ("created","duplicate","error")},"results":results}


async def import_csv(s, kind, csv_text):
    _config(kind)
    if not isinstance(csv_text,str) or len(csv_text.encode("utf-8")) > MAX_CSV_BYTES:
        raise RecordError(422,"CSV is missing or too large")
    allowed = {"companies": COMPANY_FIELDS, "contacts": CONTACT_FIELDS,
               "drafts": {**DRAFT_FIELDS,"prospect_id":100,"campaign_id":100}}[kind]
    try:
        reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"), newline=""), strict=True)
        header = reader.fieldnames or []
        readable = set(RECORDS[kind]["fields"]) | ({"whatsapp"} if kind=="contacts" else set())
        if not header or len(header)!=len(set(header)) or set(header) - (set(allowed) | readable):
            raise RecordError(422,"CSV has missing, duplicate or unsupported column headers")
        rows = []
        for row in reader:
            if None in row or any(v is None for v in row.values()):
                raise RecordError(422,"CSV row does not match its headers")
            if kind=="contacts" and "personalization_notes" in row and "notes" not in row:
                row["notes"] = row["personalization_notes"]
            # Read-only columns (id, email status, timestamps, approvals) from
            # an export are accepted but never imported or trusted.
            rows.append({key:value for key,value in row.items() if key in allowed})
            if len(rows)>MAX_BATCH:
                raise RecordError(422,f"CSV may contain at most {MAX_BATCH} rows")
    except (csv.Error, UnicodeError):
        raise RecordError(422,"Malformed CSV") from None
    return await bulk_add(s,kind,rows)


def _safe_cell(value):
    value = "" if value is None else str(value)
    # Spreadsheet formula injection: guard even leading whitespace and
    # control chars before Excel/Sheets formula prefixes.
    if value and (value[0] in "\t\r\n" or value.lstrip().startswith(("=","+","-","@"))):
        return "'" + value
    return value


async def export_csv(s, kind, q="", status="", email_status="", filters=None):
    conf = _config(kind)
    where, params = _where(conf,q,status,email_status,filters)
    await ensure_records_schema(s)
    async with s._connect() as db:
        db.row_factory = aiosqlite.Row
        records = await _all(db, f"SELECT {_select(conf)} FROM {conf['from']}{where} ORDER BY c.created_at DESC,c.id DESC LIMIT ?",
                             (*params,MAX_EXPORT_ROWS+1))
    if len(records)>MAX_EXPORT_ROWS:
        raise RecordError(422,f"Export exceeds {MAX_EXPORT_ROWS} records; narrow your filters")
    headers = list(conf["fields"]) + (["whatsapp"] if kind=="contacts" else [])
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=headers)
    writer.writeheader()
    for record in records:
        writer.writerow({field:_safe_cell(record.get(field)) for field in headers})
        # Character count is a cheap early guard; final UTF-8 size is checked
        # separately without materializing the whole text on each row.
        if out.tell() > MAX_EXPORT_BYTES:
            raise RecordError(422,"Export is too large; narrow your filters")
    result = out.getvalue()
    if len(result.encode("utf-8")) > MAX_EXPORT_BYTES:
        raise RecordError(422,"Export is too large; narrow your filters")
    return result
