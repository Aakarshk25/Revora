"""Draft-only contact checks. DNS routing is NOT mailbox verification.

Outcomes are kept in an additive hosted-only side table; the original
prospect.email_status / email_verified flags keep their original meaning.
No SMTP connection, provider API, validation email or delivery is attempted.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import ipaddress
import re

import dns.asyncresolver
import dns.exception
import dns.resolver


UNVERIFIED = "unverified"
INVALID = "invalid"
DOMAIN_VALID = "domain_valid_mailbox_unconfirmed"
TEMPORARY_FAILURE = "dns_temporary_failure"
DNS_QUERY_TIMEOUT = 3.0
DNS_TOTAL_TIMEOUT = 7.0
_LOCAL_PART = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+\Z", re.ASCII)
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.ASCII)
_SPECIAL_USE = {"localhost", "local", "internal", "invalid", "test", "example", "onion", "lan", "home"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hosted_email_verification (
    prospect_id TEXT PRIMARY KEY REFERENCES prospects(id) ON DELETE CASCADE,
    email_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'invalid', 'domain_valid_mailbox_unconfirmed', 'dns_temporary_failure'
    )),
    reason TEXT NOT NULL,
    checked_at TEXT NOT NULL
)
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _result(status: str, reason: str, checked_at: str | None = None) -> dict:
    return {
        "verification_status": status,
        "verification_reason": reason,
        "verification_checked_at": checked_at,
        # Not even a positive MX answer means that the local part exists.
        "mailbox_confirmed": False,
    }


def _checked(status: str, reason: str) -> dict:
    return _result(status, reason, _now())


def _domain(email: str) -> str | None:
    """Conservative public-internet mailbox syntax; no quoted/local literals."""
    if not isinstance(email, str) or not email or len(email) > 254 or email.count("@") != 1:
        return None
    local, domain = email.split("@", 1)
    if not local or len(local) > 64 or not _LOCAL_PART.fullmatch(local):
        return None
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return None
    try:
        domain = domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if len(domain) > 253 or len(local) + 1 + len(domain) > 254:
        return None
    labels = domain.split(".")
    if len(labels) < 2 or not all(_DOMAIN_LABEL.fullmatch(label) for label in labels):
        return None
    if labels[-1] in _SPECIAL_USE or labels[-1].isdigit():
        return None
    return domain


async def _query(resolver, domain: str, record_type: str) -> tuple[str, list]:
    """Resolve exactly the supplied public domain, never local search suffixes."""
    try:
        answer = await resolver.resolve(
            domain + ".", record_type, search=False, lifetime=DNS_QUERY_TIMEOUT
        )
        records = list(answer)
        return ("ok" if records else "no_answer", records)
    except dns.resolver.NXDOMAIN:
        return "nxdomain", []
    except dns.resolver.NoAnswer:
        return "no_answer", []
    except (dns.exception.DNSException, OSError):
        # Never expose DNS exceptions, nameserver addresses or network internals.
        return "temporary", []


def _has_public_address(records: list) -> bool:
    for record in records:
        try:
            if ipaddress.ip_address(str(getattr(record, "address", record))).is_global:
                return True
        except ValueError:
            continue
    return False


async def _check_domain(domain: str, resolver) -> dict:
    mx_state, mx = await _query(resolver, domain, "MX")
    if mx_state == "nxdomain":
        return _checked(INVALID, "Email domain does not exist in DNS.")
    if mx_state == "temporary":
        # A timeout or SERVFAIL is not evidence of a missing MX.
        return _checked(TEMPORARY_FAILURE, "DNS could not be checked. Retry later.")
    if mx:
        # RFC 7505: a single priority-0 MX with root exchange declares no mail.
        roots = [record for record in mx if str(getattr(record, "exchange", "")) == "."]
        if roots:
            if len(mx) == 1 and getattr(roots[0], "preference", None) == 0:
                return _checked(INVALID, "Domain explicitly rejects email (null MX).")
            # A null MX mixed with other MX records is invalid configuration.
            return _checked(INVALID, "Domain has conflicting or malformed null MX records.")
        if all(str(getattr(record, "exchange", "")) for record in mx):
            return _checked(DOMAIN_VALID, "Domain advertises MX mail routing; mailbox existence is unconfirmed.")
        return _checked(TEMPORARY_FAILURE, "DNS returned an unexpected MX answer. Retry later.")

    # RFC 5321 §5.1: only an absent MX RRset permits implicit A/AAAA fallback.
    # Resolve concurrently so both families fit within the bounded total time.
    results = await asyncio.gather(
        _query(resolver, domain, "A"),
        _query(resolver, domain, "AAAA"),
    )
    if any(state == "ok" and _has_public_address(records) for state, records in results):
        return _checked(DOMAIN_VALID, "No MX records; domain has a public A/AAAA fallback. Mailbox is unconfirmed.")
    if any(state == "temporary" for state, _ in results):
        return _checked(TEMPORARY_FAILURE, "DNS address fallback could not be checked. Retry later.")
    return _checked(INVALID, "Domain has no MX or public A/AAAA mail route.")


async def check_email(email: str, resolver=None) -> dict:
    """Check conservative syntax and public mail-routing DNS in at most 7s.

    A positive result is only domain_valid_mailbox_unconfirmed, not verified.
    The supplied resolver is injectable for deterministic tests and never stored.
    """
    domain = _domain(email)
    if not domain:
        return _checked(INVALID, "Invalid or unsupported public email address syntax.")
    try:
        async with asyncio.timeout(DNS_TOTAL_TIMEOUT):
            resolver = resolver if resolver is not None else dns.asyncresolver.Resolver()
            return await _check_domain(domain, resolver)
    except (TimeoutError, dns.exception.DNSException, OSError):
        return _checked(TEMPORARY_FAILURE, "DNS could not be checked. Retry later.")


def _digest(email: str | None) -> str:
    return hashlib.sha256((email or "").encode("utf-8")).hexdigest()


async def ensure_verification_schema(s) -> None:
    """Add only the hosted side table; does not mutate the base schema version."""
    async with s._connect() as db:
        await db.execute(_SCHEMA)
        await db.commit()


async def verify_contact(s, prospect_id: str, resolver=None) -> dict:
    """Verify the recorded email and persist only if the address is unchanged.

    Raises LookupError if contact is missing or the email was edited while
    DNS was in progress. No transaction is held during external DNS queries.
    """
    async with s._connect() as db:
        async with db.execute("SELECT email FROM prospects WHERE id = ?", (prospect_id,)) as cur:
            row = await cur.fetchone()
    if row is None:
        raise LookupError("Contact not found.")
    email = row[0]
    result = await check_email(email or "", resolver)
    await ensure_verification_schema(s)
    async with s._connect() as db:
        cursor = await db.execute(
            """INSERT INTO hosted_email_verification
               (prospect_id, email_digest, status, reason, checked_at)
               SELECT id, ?, ?, ?, ? FROM prospects WHERE id = ? AND email IS ?
               ON CONFLICT(prospect_id) DO UPDATE SET
                   email_digest=excluded.email_digest, status=excluded.status,
                   reason=excluded.reason, checked_at=excluded.checked_at""",
            (
                _digest(email), result["verification_status"], result["verification_reason"],
                result["verification_checked_at"], prospect_id, email,
            ),
        )
        if cursor.rowcount == 0:
            await db.rollback()
            raise LookupError("Contact changed; verify the current address again.")
        # Also check current value for drivers that report unknown rowcount.
        async with db.execute("SELECT email FROM prospects WHERE id = ?", (prospect_id,)) as cur:
            current = await cur.fetchone()
        if current is None or current[0] != email:
            await db.rollback()
            raise LookupError("Contact changed; verify the current address again.")
        await db.commit()
    return {"prospect_id": prospect_id, **result}


async def contact_verification_states(s, contacts: list[dict]) -> list[dict]:
    """Return contacts with current, address-specific verification status.

    No unchecked or stale contact becomes verified. Former results are ignored
    whenever its address changes; original email_status is not overwritten.
    """
    if not contacts:
        return []
    await ensure_verification_schema(s)
    by_id = {}
    ids = list(dict.fromkeys(contact["id"] for contact in contacts if contact.get("id")))
    async with s._connect() as db:
        for offset in range(0, len(ids), 500):
            group = ids[offset:offset+500]
            placeholders = ",".join("?" for _ in group)
            async with db.execute(
                f"""SELECT prospect_id,email_digest,status,reason,checked_at
                    FROM hosted_email_verification WHERE prospect_id IN ({placeholders})""",
                tuple(group),
            ) as cur:
                for row in await cur.fetchall():
                    by_id[row[0]] = row
    result = []
    for contact in contacts:
        row = by_id.get(contact.get("id"))
        if row is not None and row[1] == _digest(contact.get("email")):
            verification = _result(row[2], row[3], row[4])
        else:
            verification = _result(UNVERIFIED, "No check for the current address.")
        result.append({**contact, **verification})
    return result
