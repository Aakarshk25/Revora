"""Durable event-driven discovery and draft preparation for the hosted pilot.

External orchestrators (n8n, Temporal) request short steps; the database owns
the event, discovery snapshot, progress, retry schedule and lease. No worker
can send, approve, change an existing draft or accept a caller-supplied lead.
All candidate content comes from the existing licensed discovery provider.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
import unicodedata

from revora import hosted_discovery as discovery
from revora import hosted_records as records


MAX_LEADS = 20
STEP_TIMEOUT_SECONDS = 35
LEASE_SECONDS = 90
MAX_FAILURES = 4
MAX_RUNS = 100
TERMINAL = frozenset({"succeeded", "failed"})
ACTORS = frozenset({"owner", "agent"})

DDL = (
    """CREATE TABLE IF NOT EXISTS hosted_automation_events (
      id TEXT PRIMARY KEY, requester TEXT NOT NULL CHECK(requester IN ('owner','agent')),
      idempotency_key TEXT NOT NULL, payload_hash TEXT NOT NULL,
      campaign_id TEXT NOT NULL, industry TEXT NOT NULL, city TEXT NOT NULL,
      requested INTEGER NOT NULL CHECK(requested BETWEEN 1 AND 20), offer TEXT NOT NULL,
      status TEXT NOT NULL CHECK(status IN ('queued','processing','succeeded','retryable','failed')),
      phase TEXT NOT NULL CHECK(phase IN ('discover','apply')), discovery_status TEXT NOT NULL DEFAULT '',
      discovered INTEGER NOT NULL DEFAULT 0, snapshot_skipped INTEGER NOT NULL DEFAULT 0,
      failures INTEGER NOT NULL DEFAULT 0, run_count INTEGER NOT NULL DEFAULT 0,
      retry_at INTEGER NOT NULL DEFAULT 0, lease_until INTEGER NOT NULL DEFAULT 0,
      lease_token TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '', error_code TEXT NOT NULL DEFAULT '',
      created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
      UNIQUE(requester,idempotency_key)
    )""",
    """CREATE TABLE IF NOT EXISTS hosted_automation_items (
      id TEXT PRIMARY KEY, event_id TEXT NOT NULL, ordinal INTEGER NOT NULL, payload_json TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','done','skipped','failed')),
      company_id TEXT NOT NULL DEFAULT '', contact_id TEXT NOT NULL DEFAULT '', draft_id TEXT NOT NULL DEFAULT '',
      company_created INTEGER NOT NULL DEFAULT 0, contact_created INTEGER NOT NULL DEFAULT 0,
      draft_created INTEGER NOT NULL DEFAULT 0, draft_ready INTEGER NOT NULL DEFAULT 0,
      duplicate INTEGER NOT NULL DEFAULT 0, error_code TEXT NOT NULL DEFAULT '',
      UNIQUE(event_id,ordinal)
    )""",
    """CREATE TABLE IF NOT EXISTS hosted_automation_runs (
      id TEXT PRIMARY KEY, event_id TEXT NOT NULL, phase TEXT NOT NULL, item_id TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL, error_code TEXT NOT NULL DEFAULT '', started_at INTEGER NOT NULL,
      finished_at INTEGER
    )""",
    "CREATE INDEX IF NOT EXISTS idx_hosted_automation_events ON hosted_automation_events(updated_at,id)",
    "CREATE INDEX IF NOT EXISTS idx_hosted_automation_items ON hosted_automation_items(event_id,status,ordinal)",
    "CREATE INDEX IF NOT EXISTS idx_hosted_automation_runs ON hosted_automation_runs(event_id,started_at,id)",
)

_ERRORS = {
    "discovery_not_configured": "The licensed discovery catalogue is not configured.",
    "discovery_invalid_catalog": "The licensed discovery catalogue is invalid.",
    "discovery_unsupported_city": "This city is not in the licensed discovery catalogue.",
    "discovery_invalid_response": "Discovery returned an invalid result.",
    "campaign_unavailable": "Campaign is missing or not in draft status.",
    "retry_exhausted": "The bounded retry budget was exhausted; review the event.",
    "step_timeout": "A step timed out; retry after the indicated delay.",
    "temporary_failure": "A temporary step failure occurred; retry later.",
    "company_conflict": "Existing company attribution conflicts; owner review required.",
    "contact_conflict": "Existing contact attribution conflicts; owner review required.",
    "record_invalid": "A sourced record could not be stored safely.",
    "suppressed_contact": "Contact is suppressed or opted out; no draft was prepared.",
    "existing_nonreview_draft": "An existing draft is not pending review and was left unchanged.",
    "item_errors": "Some sourced records could not be processed; review the aggregate counts.",
}


class AutomationError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(message)


class _RetryStep(Exception):
    pass


class _LostLease(Exception):
    pass


def _now():
    return int(time.time())


def _safe_text(value, length, minimum=1):
    if not isinstance(value, str) or len(value) > length:
        raise AutomationError(422, "Invalid automation input")
    value = value.strip()
    if len(value) < minimum or any(unicodedata.category(ch).startswith("C") or ch in "<>" for ch in value):
        raise AutomationError(422, "Use bounded plain text without markup or control characters")
    return value


def _payload(data):
    required = {"campaign_id", "industry", "city", "offer", "idempotency_key"}
    if not isinstance(data, dict) or not required <= set(data) <= required | {"limit"}:
        raise AutomationError(422, "Provide campaign, industry, city, offer, limit and idempotency key")
    campaign_id = data["campaign_id"]
    key = data["idempotency_key"]
    limit = data.get("limit", MAX_LEADS)
    if (not isinstance(campaign_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", campaign_id)
            or not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{7,99}", key)
            or type(limit) is not int or not 1 <= limit <= MAX_LEADS):
        raise AutomationError(422, "Invalid campaign, idempotency key or lead limit (1–20)")
    offer = _safe_text(data["offer"], 600, 10)
    if re.search(r"(?i)\bbearer\s+\S{16,}|\b(?:api[_ -]?key|password|secret|token)\s*[:=]\s*\S+", offer):
        raise AutomationError(422, "Do not include credentials in an offer")
    result = {"campaign_id": campaign_id, "industry": _safe_text(data["industry"], 100),
              "city": _safe_text(data["city"], 100), "requested": limit, "offer": offer}
    digest = hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False,
                                       separators=(",", ":")).encode()).hexdigest()
    return result, key, digest


async def _one(db, sql, args=()):
    async with db.execute(sql, args) as cursor:
        row = await cursor.fetchone()
    return dict(row) if row is not None else None


async def _all(db, sql, args=()):
    async with db.execute(sql, args) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


async def _ensure(db):
    row = await _one(db, "SELECT COUNT(*) AS n FROM sqlite_master WHERE name IN ("
                     "'hosted_automation_events','hosted_automation_items','hosted_automation_runs',"
                     "'idx_hosted_automation_events','idx_hosted_automation_items','idx_hosted_automation_runs')")
    if row["n"] != len(DDL):
        for statement in DDL:
            await db.execute(statement)


async def ensure_schema(s):
    # Share the existing short local/remote transaction guard. Never hold a
    # DB write lock during discovery network calls or an existing record API.
    async with records._write(s) as db:
        await _ensure(db)


def _authorize_actor(actor):
    if actor not in ACTORS:
        raise AutomationError(403, "Automation authorization required")


async def _event(db, event_id, actor):
    _authorize_actor(actor)
    if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{32}", event_id):
        raise AutomationError(404, "Automation event not found")
    row = await _one(db, "SELECT * FROM hosted_automation_events WHERE id=?", (event_id,))
    if not row or (actor == "agent" and row["requester"] != "agent"):
        raise AutomationError(404, "Automation event not found")
    return row


async def _campaign_valid(db, campaign_id):
    return bool(await _one(db, "SELECT id FROM campaigns WHERE id=? AND status='draft'", (campaign_id,)))


async def _summary(db, event, *, owner=False):
    item_counts = await _one(db, """SELECT
        COALESCE(SUM(company_created),0) AS companies_saved,
        COALESCE(SUM(contact_created),0) AS contacts_saved,
        COALESCE(SUM(draft_created),0) AS drafts_created,
        COALESCE(SUM(draft_ready),0) AS drafts_ready,
        COALESCE(SUM(duplicate),0) AS duplicates,
        COALESCE(SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END),0) AS skipped,
        COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END),0) AS errors,
        COALESCE(SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END),0) AS remaining
        FROM hosted_automation_items WHERE event_id=?""", (event["id"],))
    remaining = event["requested"] if event["phase"] == "discover" else item_counts.pop("remaining")
    item_counts.pop("remaining", None)
    counts = {"discovered": event["discovered"], **item_counts}
    counts["skipped"] += event["snapshot_skipped"]
    if event["status"] == "failed" and not counts["errors"]:
        counts["errors"] = 1
    result = {"event_id": event["id"], "status": event["status"], "counts": counts,
              "remaining": remaining, "sending_enabled": False}
    if event["status"] == "processing":
        result["retry_after_seconds"] = max(1, event["lease_until"] - _now())
    elif event["status"] == "retryable":
        result["retry_after_seconds"] = max(1, event["retry_at"] - _now())
    if event["error_code"]:
        result["error"] = _ERRORS.get(event["error_code"], _ERRORS["temporary_failure"])
    if owner:
        result.update({"campaign_id": event["campaign_id"], "industry": event["industry"],
                       "city": event["city"], "requested": event["requested"],
                       "requester": event["requester"], "phase": event["phase"],
                       "discovery_status": event["discovery_status"], "run_count": event["run_count"],
                       "created_at": event["created_at"], "updated_at": event["updated_at"]})
    return result


async def enqueue_event(s, data, *, actor):
    _authorize_actor(actor)
    payload, key, digest = _payload(data)
    async with records._write(s) as db:
        await _ensure(db)
        row = await _one(db, "SELECT * FROM hosted_automation_events WHERE requester=? AND idempotency_key=?",
                         (actor, key))
        if row:
            if row["payload_hash"] != digest:
                raise AutomationError(409, "Idempotency key already used for a different request")
            return await _summary(db, row)
        if not await _campaign_valid(db, payload["campaign_id"]):
            raise AutomationError(404, "Draft campaign not found")
        event_id = secrets.token_hex(16)
        now = _now()
        await db.execute("""INSERT INTO hosted_automation_events
          (id,requester,idempotency_key,payload_hash,campaign_id,industry,city,requested,offer,status,phase,created_at,updated_at)
          VALUES (?,?,?,?,?,?,?,?,?,'queued','discover',?,?)""",
          (event_id, actor, key, digest, payload["campaign_id"], payload["industry"], payload["city"],
           payload["requested"], payload["offer"], now, now))
        return await _summary(db, await _event(db, event_id, actor))


async def get_event(s, event_id, *, actor="owner", details=True):
    if details and actor != "owner":
        raise AutomationError(403, "Owner only")
    await ensure_schema(s)
    async with s._connect() as db:
        # The normal read path needs named columns in both SQLite and Turso.
        import aiosqlite
        db.row_factory = aiosqlite.Row
        row = await _event(db, event_id, actor)
        result = await _summary(db, row, owner=details)
        if details:
            result["runs"] = await _all(db, """SELECT phase,status,error_code,started_at,finished_at
                FROM hosted_automation_runs WHERE event_id=? ORDER BY started_at DESC,id DESC LIMIT 20""", (event_id,))
        return result


async def list_events(s, *, actor="owner", page=1, page_size=25):
    if actor != "owner":
        raise AutomationError(403, "Owner only")
    if type(page) is not int or type(page_size) is not int or not 1 <= page <= 10000 or not 1 <= page_size <= 50:
        raise AutomationError(422, "Invalid event page")
    await ensure_schema(s)
    async with s._connect() as db:
        import aiosqlite
        db.row_factory = aiosqlite.Row
        total = (await _one(db, "SELECT COUNT(*) AS n FROM hosted_automation_events"))["n"]
        rows = await _all(db, "SELECT * FROM hosted_automation_events ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?",
                          (page_size, (page - 1) * page_size))
        return {"items": [await _summary(db, row, owner=True) for row in rows], "total": total,
                "page": page, "page_size": page_size, "sending_enabled": False}


async def _claim(s, event_id, actor):
    async with records._write(s) as db:
        await _ensure(db)
        event = await _event(db, event_id, actor)
        now = _now()
        if (event["status"] in TERMINAL or
                (event["status"] == "processing" and event["lease_until"] > now) or
                (event["status"] == "retryable" and event["retry_at"] > now)):
            return None, await _summary(db, event)
        if event["status"] == "processing":
            # An interrupted invocation's durable lease has expired. A new
            # execution resumes the same discovery snapshot and record IDs.
            await db.execute("UPDATE hosted_automation_runs SET status='interrupted',finished_at=? WHERE id=? AND status='processing'",
                             (now, event["run_id"]))
        if not await _campaign_valid(db, event["campaign_id"]):
            error = "campaign_unavailable"
        elif event["run_count"] >= MAX_RUNS:
            error = "retry_exhausted"
        else:
            error = ""
        if error:
            await db.execute("""UPDATE hosted_automation_events SET status='failed',error_code=?,updated_at=?,
                lease_token='',lease_until=0 WHERE id=?""", (error, now, event_id))
            return None, await _summary(db, await _event(db, event_id, actor))
        item = None
        if event["phase"] == "apply":
            item = await _one(db, "SELECT * FROM hosted_automation_items WHERE event_id=? AND status='pending' ORDER BY ordinal LIMIT 1", (event_id,))
            if not item:
                await db.execute("""UPDATE hosted_automation_events SET status='succeeded',error_code='',updated_at=?,
                    lease_token='',lease_until=0 WHERE id=?""", (now, event_id))
                return None, await _summary(db, await _event(db, event_id, actor))
        lease = secrets.token_hex(24)
        run_id = secrets.token_hex(16)
        await db.execute("""UPDATE hosted_automation_events SET status='processing',lease_token=?,lease_until=?,
            run_id=?,run_count=run_count+1,updated_at=?,error_code='' WHERE id=?""",
                         (lease, now + LEASE_SECONDS, run_id, now, event_id))
        await db.execute("""INSERT INTO hosted_automation_runs (id,event_id,phase,item_id,status,started_at)
            VALUES (?,?,?,?,'processing',?)""", (run_id, event_id, event["phase"], item["id"] if item else "", now))
        return {"event": event, "item": item, "lease": lease, "run_id": run_id, "actor": actor}, None


async def _claimed_event(db, claim):
    event = await _event(db, claim["event"]["id"], claim["event"]["requester"])
    if event["status"] != "processing" or event["lease_token"] != claim["lease"]:
        raise _LostLease()
    return event


async def _finish_run(db, claim, status, error=""):
    await db.execute("UPDATE hosted_automation_runs SET status=?,error_code=?,finished_at=? WHERE id=? AND status='processing'",
                     (status, error, _now(), claim["run_id"]))


def _lead_snapshot(raw):
    """Allowlist only the current discovery provider's licensed source fields."""
    if not isinstance(raw, dict) or raw.get("email_verified") is not False or raw.get("email_status") != "unverified":
        return None
    if raw.get("listing_license") != "CDLA-Permissive-2.0" or raw.get("license_url") != discovery.LICENSE_URL:
        return None
    evidence = raw.get("email_evidence")
    if evidence not in {"published_listing", "website_confirmed"}:
        return None
    website = discovery._url(raw.get("website", ""), business=True)
    email = discovery._email(raw.get("email", ""))
    listing = discovery._url(raw.get("listing_source", ""))
    source = discovery._url(raw.get("email_source_url", ""))
    if not all((website, email, listing, source)):
        return None
    if evidence == "published_listing" and source != listing:
        return None
    if evidence == "website_confirmed" and discovery._domain(source) != discovery._domain(website):
        return None
    identifier = raw.get("listing_id")
    release = raw.get("listing_release")
    if (not isinstance(identifier, str) or not re.fullmatch(r"[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}", identifier)
            or not isinstance(release, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release)):
        return None
    try:
        clean = {key: _safe_text(raw.get(key, ""), bound) for key, bound in
                 (("name", 200), ("location", 200), ("industry", 200), ("source_dataset", 100))}
    except AutomationError:
        return None
    return {**clean, "website": website, "email": email, "listing_source": listing,
            "listing_id": identifier.lower(), "listing_release": release, "email_source_url": source,
            "email_evidence": evidence, "listing_license": "CDLA-Permissive-2.0", "license_url": discovery.LICENSE_URL}


def _record_id(event_id, item_id, kind):
    return hashlib.sha256(f"revora-automation-v1:{event_id}:{item_id}:{kind}".encode()).hexdigest()[:32]


async def _finish_discovery(s, claim, result):
    raw_leads = result.get("leads") if isinstance(result, dict) else None
    status = result.get("status") if isinstance(result, dict) else None
    if status not in {"ok", "partial"}:
        code = {"not_configured": "discovery_not_configured", "invalid_catalog": "discovery_invalid_catalog",
                "unsupported_city": "discovery_unsupported_city"}.get(status, "discovery_invalid_response")
        return await _finish_event_failure(s, claim, code)
    if not isinstance(raw_leads, list) or len(raw_leads) > claim["event"]["requested"]:
        return await _finish_event_failure(s, claim, "discovery_invalid_response")
    items = []
    seen = set()
    domains, emails, names = set(), set(), set()
    for raw in raw_leads:
        lead = _lead_snapshot(raw)
        if not lead:
            continue
        identity = lead["listing_id"]
        domain, email, name = discovery._domain(lead["website"]), lead["email"], lead["name"].casefold()
        if identity in seen or domain in domains or email in emails or name in names:
            continue
        seen.add(identity); domains.add(domain); emails.add(email); names.add(name)
        items.append(lead)
    async with records._write(s) as db:
        event = await _claimed_event(db, claim)
        for ordinal, lead in enumerate(items):
            item_id = _record_id(event["id"], str(ordinal), "item")
            await db.execute("""INSERT INTO hosted_automation_items (id,event_id,ordinal,payload_json)
                VALUES (?,?,?,?)""", (item_id, event["id"], ordinal, json.dumps(lead, ensure_ascii=False, separators=(",", ":"))))
        finished = "queued" if items else "succeeded"
        await db.execute("""UPDATE hosted_automation_events SET phase='apply',status=?,discovery_status=?,discovered=?,
            snapshot_skipped=?,failures=0,retry_at=0,lease_token='',lease_until=0,updated_at=? WHERE id=?""",
                         (finished, status, len(raw_leads), len(raw_leads) - len(items), _now(), event["id"]))
        await _finish_run(db, claim, "succeeded")
        return await _summary(db, await _event(db, event["id"], event["requester"]))


async def _finish_event_failure(s, claim, code):
    async with records._write(s) as db:
        event = await _claimed_event(db, claim)
        await db.execute("""UPDATE hosted_automation_events SET status='failed',error_code=?,lease_token='',
            lease_until=0,retry_at=0,updated_at=? WHERE id=?""", (code, _now(), event["id"]))
        await _finish_run(db, claim, "failed", code)
        return await _summary(db, await _event(db, event["id"], event["requester"]))


_OUTCOME_FIELDS = ("company_id", "contact_id", "draft_id", "company_created", "contact_created",
                   "draft_created", "draft_ready", "duplicate")


async def _item_checkpoint(db, item, outcome, status, code=""):
    values = [outcome.get(field, item[field]) for field in _OUTCOME_FIELDS]
    await db.execute(f"""UPDATE hosted_automation_items SET {','.join(field+'=?' for field in _OUTCOME_FIELDS)},
        status=?,error_code=? WHERE id=? AND status='pending'""", (*values, status, code, item["id"]))


async def _finish_retry(s, claim, code, outcome):
    async with records._write(s) as db:
        event = await _claimed_event(db, claim)
        failures = event["failures"] + 1
        exhausted = failures >= MAX_FAILURES or event["run_count"] >= MAX_RUNS
        status, error = ("failed", "retry_exhausted") if exhausted else ("retryable", code)
        if claim["item"]:
            await _item_checkpoint(db, claim["item"], outcome, "failed" if exhausted else "pending", error)
        retry_at = 0 if exhausted else _now() + min(60, 2 ** (failures + 1))
        await db.execute("""UPDATE hosted_automation_events SET status=?,error_code=?,failures=?,retry_at=?,
            lease_token='',lease_until=0,updated_at=? WHERE id=?""",
                         (status, error, failures, retry_at, _now(), event["id"]))
        await _finish_run(db, claim, status, error)
        return await _summary(db, await _event(db, event["id"], event["requester"]))


async def _finish_item(s, claim, outcome, status, code=""):
    async with records._write(s) as db:
        event = await _claimed_event(db, claim)
        await _item_checkpoint(db, claim["item"], outcome, status, code)
        remaining = (await _one(db, "SELECT COUNT(*) AS n FROM hosted_automation_items WHERE event_id=? AND status='pending'", (event["id"],)))["n"]
        errors = (await _one(db, "SELECT COUNT(*) AS n FROM hosted_automation_items WHERE event_id=? AND status='failed'", (event["id"],)))["n"]
        next_status = "queued" if remaining else ("failed" if errors else "succeeded")
        error = "item_errors" if not remaining and errors else ""
        await db.execute("""UPDATE hosted_automation_events SET status=?,error_code=?,failures=0,retry_at=0,
            lease_token='',lease_until=0,updated_at=? WHERE id=?""", (next_status, error, _now(), event["id"]))
        await _finish_run(db, claim, "succeeded" if status != "failed" else "failed", code)
        return await _summary(db, await _event(db, event["id"], event["requester"]))


async def _existing_draft(s, campaign_id, prospect_id):
    import aiosqlite
    async with s._connect() as db:
        db.row_factory = aiosqlite.Row
        return await _one(db, """SELECT id,status,sent_at FROM outbox WHERE campaign_id=? AND prospect_id=?
            AND step=1 AND kind='sequence'""", (campaign_id, prospect_id))


async def _apply_lead(s, claim, outcome):
    event, item = claim["event"], claim["item"]
    try:
        lead = _lead_snapshot({**json.loads(item["payload_json"]), "email_verified": False, "email_status": "unverified"})
    except (ValueError, TypeError):
        lead = None
    if not lead:
        return "skipped", "record_invalid"
    if await s.is_suppressed(lead["email"]):
        return "skipped", "suppressed_contact"
    # Attribution is saved only on NEW records; duplicates retain their
    # existing owner-entered notes and sources. Mailbox/consent is unconfirmed.
    note = (f"Overture Maps Places / {lead['source_dataset']}; release {lead['listing_release']}; "
            f"listing ID {lead['listing_id']}; {lead['listing_license']} {lead['license_url']}; "
            f"listing {lead['listing_source']}; email evidence {lead['email_evidence']} {lead['email_source_url']}. "
            "Public business listing; mailbox and outreach consent unconfirmed.")
    company_id = _record_id(event["id"], item["id"], "company")
    try:
        company = await records.create_company_record(s, {"name": lead["name"], "website": lead["website"],
            "location": lead["location"], "industry": lead["industry"], "notes": note,
            "source": "overture_open_places", "source_url": lead["listing_source"]}, record_id=company_id)
    except records.RecordError as error:
        if error.status_code == 422:
            return "skipped", "record_invalid"
        if error.status_code == 409 and "company with this name" in error.message.lower():
            return "skipped", "company_conflict"
        raise _RetryStep() from None
    actual_company = await s.get_company(company["id"])
    if not actual_company or discovery._domain(actual_company.website or "") != discovery._domain(lead["website"]):
        return "skipped", "company_conflict"
    outcome.update(company_id=company["id"], company_created=int(company["id"] == company_id))
    if company["id"] != company_id:
        outcome["duplicate"] = 1

    contact_id = _record_id(event["id"], item["id"], "contact")
    try:
        contact = await records.create_contact_record(s, {"company_id": company["id"],
            "email": lead["email"], "title": "Business contact", "source": "company_inbox",
            "source_url": lead["email_source_url"], "notes": note}, record_id=contact_id)
    except records.RecordError as error:
        if error.status_code == 422:
            return "skipped", "record_invalid"
        raise _RetryStep() from None
    person = await s.get_prospect(contact["id"])
    if (not person or person.company_id != company["id"] or
            (person.email or "").strip().casefold() != lead["email"]):
        # A globally deduplicated address already assigned to another company
        # is not safe to draft against. Leave all existing records untouched.
        outcome["duplicate"] = 1
        return "skipped", "contact_conflict"
    outcome.update(contact_id=contact["id"], contact_created=int(contact["id"] == contact_id))
    if contact["id"] != contact_id:
        outcome["duplicate"] = 1
    if person.status == "opted_out" or await s.is_suppressed(lead["email"]):
        return "skipped", "suppressed_contact"

    draft_id = _record_id(event["id"], item["id"], "draft")
    existing = await _existing_draft(s, event["campaign_id"], contact["id"])
    if not existing:
        # Deterministic source-based copy: no model, outbound call, unsupported
        # claim of research or delivery. Use the source listing's actual name.
        name = " ".join(lead["name"].split())[:180]
        context = f"{lead['industry']} in {lead['location']}"
        subject = f"A quick question for {name}"[:280]
        body = (f"Hi {name} team,\n\nI came across {name} while researching {context} through a public business listing.\n\n"
                f"I'm reaching out from Avenqeo AI about {event['offer']}. Would you be open to a short conversation "
                "to see if it's relevant to your team?\n\nIf this isn't relevant, please let us know and we won't follow up.\n\nAvenqeo AI")
        try:
            made = await records.create_draft_record(s, {"campaign_id": event["campaign_id"],
                "prospect_id": contact["id"], "subject": subject, "body": body},
                actor=claim["actor"], record_id=draft_id)
            existing = {"id": made["id"], "status": made["status"], "sent_at": None}
        except records.RecordError as error:
            if error.status_code != 409:
                raise _RetryStep() from None
            existing = await _existing_draft(s, event["campaign_id"], contact["id"])
            if not existing:
                raise _RetryStep() from None
    outcome.update(draft_id=existing["id"], draft_created=int(existing["id"] == draft_id))
    if existing["id"] != draft_id:
        outcome["duplicate"] = 1
    if existing["status"] != "pending_review" or existing["sent_at"]:
        # Never edit/re-approve/requeue a prior draft, even on retry.
        outcome["draft_ready"] = 0
        return "skipped", "existing_nonreview_draft"
    outcome["draft_ready"] = 1
    return "done", ""


async def process_event(s, event_id, *, actor):
    """Execute at most one leased step; repeat safely until terminal status."""
    claim, current = await _claim(s, event_id, actor)
    if claim is None:
        return current
    outcome = {}
    try:
        async with asyncio.timeout(STEP_TIMEOUT_SECONDS):
            if claim["event"]["phase"] == "discover":
                event = claim["event"]
                found = await discovery.discover_leads(event["industry"], event["city"], event["requested"])
                return await _finish_discovery(s, claim, found)
            status, code = await _apply_lead(s, claim, outcome)
            return await _finish_item(s, claim, outcome, status, code)
    except _LostLease:
        return await get_event(s, event_id, actor=actor, details=False)
    except asyncio.TimeoutError:
        code = "step_timeout"
    except Exception:
        # Do not return/log provider exceptions, request contents, database
        # diagnostics, or lead details. A durable retry handles temporary fails.
        code = "temporary_failure"
    try:
        return await _finish_retry(s, claim, code, outcome)
    except _LostLease:
        return await get_event(s, event_id, actor=actor, details=False)
