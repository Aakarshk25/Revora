"""Small validated business inputs; no credentials or lead records in payloads."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import re
from typing import Any

EVENT_STATUSES = frozenset({"queued", "processing", "retryable", "succeeded", "failed"})
COUNT_FIELDS = ("discovered", "companies_saved", "contacts_saved", "drafts_created",
                "drafts_ready", "duplicates", "skipped", "errors")
# Both workflow and HTTP boundaries validate IDs before routing.
_ID_CHARS = re.compile(r"[A-Za-z0-9._:-]{1,100}\Z")
_KEY_CHARS = re.compile(r"[A-Za-z0-9._:-]{8,100}\Z")
_EVENT_CHARS = re.compile(r"[0-9a-f]{32}\Z")
_WORKFLOW_CHARS = re.compile(r"revora-prospecting-[0-9a-f]{40}-[0-9a-f]{24}\Z")


class InputError(ValueError):
    """Error deliberately contains only a fixed field label, not user data."""


@dataclass(frozen=True)
class ProspectingRequest:
    campaign_id: str
    industry: str
    city: str
    limit: int
    offer: str
    idempotency_key: str


def _plain_text(item: object, label: str, minimum: int, maximum: int,
                multiline: bool = False) -> str:
    if not isinstance(item, str):
        raise InputError("Invalid " + label)
    text = item.strip()
    if (not minimum <= len(text) <= maximum or
            any((ord(ch) < 32 and not (multiline and ch in "\r\n\t")) or
                ord(ch) == 127 for ch in text)):
        raise InputError("Invalid " + label)
    return text


def parse_request(value: object) -> ProspectingRequest:
    expected = {"campaign_id", "industry", "city", "limit", "offer", "idempotency_key"}
    if type(value) is not dict or set(value) != expected:
        raise InputError("Invalid prospecting request fields")
    campaign = _plain_text(value["campaign_id"], "campaign ID", 1, 100)
    key = _plain_text(value["idempotency_key"], "idempotency key", 8, 100)
    if not _ID_CHARS.fullmatch(campaign):
        raise InputError("Invalid campaign ID")
    if not _KEY_CHARS.fullmatch(key):
        raise InputError("Invalid idempotency key")
    limit = value["limit"]
    if type(limit) is not int or not 1 <= limit <= 20:
        raise InputError("Limit must be 1–20")
    return ProspectingRequest(
        campaign, _plain_text(value["industry"], "industry", 1, 100),
        _plain_text(value["city"], "city", 1, 100), limit,
        _plain_text(value["offer"], "offer", 10, 600, multiline=True), key,
    )


def workflow_id_for(request: ProspectingRequest) -> str:
    """Exact-input duplicate starts map to the same opaque workflow ID.

    Different payloads sharing a source key receive distinct workflow IDs but
    the unchanged backend key: Revora rejects the conflicting event (HTTP
    409) before creating data. No raw IDs, offer or key appear in Workflow ID.
    """
    key = hashlib.sha256(request.idempotency_key.encode()).hexdigest()[:40]
    payload = json.dumps(asdict(request), sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode()
    fingerprint = hashlib.sha256(payload).hexdigest()[:24]
    return f"revora-prospecting-{key}-{fingerprint}"


def valid_workflow_id(value: object) -> bool:
    return isinstance(value, str) and bool(_WORKFLOW_CHARS.fullmatch(value))


def valid_event_id(value: object) -> bool:
    return isinstance(value, str) and bool(_EVENT_CHARS.fullmatch(value))


@dataclass(frozen=True)
class EventResult:
    event_id: str
    status: str
    counts: dict[str, int] = field(default_factory=dict)
    remaining: int | None = None
    retry_after_seconds: int | None = None
    error_code: str | None = None
    sending_enabled: bool = False


def parse_event_result(value: object, *, expected_event_id: str | None = None) -> EventResult:
    """Return only allow-listed aggregate values and fixed error codes.

    Raw backend bodies, error messages, request text, URLs and contact data
    are never returned to Temporal's recorded Activity history.
    """
    if type(value) is not dict:
        raise InputError("Invalid Revora event response")
    event_id = value.get("event_id")
    status = value.get("status")
    if (not valid_event_id(event_id) or
            (expected_event_id is not None and event_id != expected_event_id) or
            not isinstance(status, str) or status not in EVENT_STATUSES):
        raise InputError("Invalid Revora event response")
    # An explicit true value is a safety contract failure. The Worker only accepts explicitly draft-only responses.
    if value.get("sending_enabled") is not False:
        raise InputError("Revora sending safety contract violated")
    raw_counts = value.get("counts", {})
    if not isinstance(raw_counts, dict):
        raise InputError("Invalid Revora aggregate counts")
    counts = {}
    for key in COUNT_FIELDS:
        if key not in raw_counts:
            continue
        count = raw_counts[key]
        if type(count) is not int or not 0 <= count <= 100000:
            raise InputError("Invalid Revora aggregate counts")
        counts[key] = count
    remaining = value.get("remaining")
    if remaining is not None and (type(remaining) is not int or not 0 <= remaining <= 20):
        raise InputError("Invalid Revora remaining count")
    retry = value.get("retry_after_seconds")
    if retry is not None:
        if type(retry) is not int or not 1 <= retry <= 86400:
            raise InputError("Invalid Revora retry interval")
        # Bound backend-provided delays to a useful durable retry window.
        retry = min(120, retry)
    error = ("revora_event_failed" if status == "failed" else
             "revora_event_retryable" if status == "retryable" else None)
    return EventResult(event_id=event_id, status=status, counts=counts, remaining=remaining,
                       retry_after_seconds=retry, error_code=error, sending_enabled=False)


@dataclass(frozen=True)
class WorkflowProgress:
    phase: str
    steps_requested: int
    event: EventResult | None = None
    sending_enabled: bool = False
