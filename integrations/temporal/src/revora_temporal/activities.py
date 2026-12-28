"""Official Temporal I/O Activities; authenticated Revora draft-only calls."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import asdict
from datetime import timedelta
import json
from typing import Awaitable

import httpx
from temporalio import activity
from temporalio.exceptions import ApplicationError

from .models import EventResult, InputError, ProspectingRequest, parse_event_result, parse_request, valid_event_id

MAX_RESPONSE = 64 * 1024
HTTP_TIMEOUT = 90.0


def _failure(message: str, kind: str, *, permanent: bool = False,
             delay: int | None = None) -> ApplicationError:
    # All messages/type names below are static and safe for Temporal history.
    return ApplicationError(message, type=kind, non_retryable=permanent,
                            next_retry_delay=timedelta(seconds=delay) if delay else None)


def _retry_after(response: httpx.Response) -> int | None:
    value = response.headers.get("Retry-After", "")
    if value.isdigit() and len(value) <= 6:
        return max(1, min(120, int(value)))
    return None


async def _heartbeat_request(request: Awaitable[EventResult]) -> EventResult:
    # Activity runs outside the deterministic Workflow. Heartbeats carry a
    # fixed non-sensitive token; they make cancel/worker loss visible quickly.
    task = asyncio.create_task(request)
    try:
        while True:
            activity.heartbeat("revora_request")
            done, _ = await asyncio.wait({task}, timeout=4.0)
            if task in done:
                return task.result()
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


class RevoraActivities:
    """One HTTP client shared by a Worker. Secrets stay in HTTP headers only."""
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _post(self, path: str, payload: dict, expected_event_id: str | None = None) -> EventResult:
        try:
            async with self.client.stream("POST", path, json=payload) as response:
                code = response.status_code
                if code == 408 or code == 425 or code == 429 or 500 <= code <= 599:
                    raise _failure("Revora temporarily unavailable", "RevoraRetryableHTTP",
                                   delay=_retry_after(response))
                if code in (401, 403):
                    raise _failure("Revora automation authorization refused",
                                   "RevoraAuthorization", permanent=True)
                if code == 409:
                    raise _failure("Revora event idempotency conflict",
                                   "RevoraConflict", permanent=True)
                if not 200 <= code <= 299:
                    # Redirects are explicitly refused too (no bearer forwarding).
                    raise _failure("Revora rejected the automation request",
                                   "RevoraRequestRejected", permanent=True)
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > MAX_RESPONSE:
                        raise _failure("Revora response exceeded safe size",
                                       "RevoraProtocol", permanent=True)
                    body.extend(chunk)
                try:
                    return parse_event_result(json.loads(body), expected_event_id=expected_event_id)
                except (ValueError, UnicodeError, InputError):
                    raise _failure("Revora returned an unexpected event response",
                                   "RevoraProtocol", permanent=True) from None
        except asyncio.CancelledError:
            raise
        except ApplicationError:
            raise
        except httpx.RequestError:
            # Never chain raw HTTP errors, which can include URLs/request data.
            raise _failure("Revora network request interrupted", "RevoraNetwork") from None
        except Exception:
            # Do not let an unexpected HTTP/decoder exception put private
            # request or credential details into Temporal failure history.
            raise _failure("Revora request could not be completed",
                           "RevoraUnexpectedFailure", permanent=True) from None

    @activity.defn(name="revora_create_prospecting_event")
    async def create_event(self, request: ProspectingRequest) -> EventResult:
        try:
            validated = parse_request(asdict(request))
        except (InputError, TypeError, ValueError):
            raise _failure("Invalid prospecting request", "RevoraRequestRejected", permanent=True) from None
        return await _heartbeat_request(self._post("/api/automation/events", asdict(validated)))

    @activity.defn(name="revora_process_prospecting_event")
    async def process_event(self, event_id: str) -> EventResult:
        if not valid_event_id(event_id):
            raise _failure("Invalid Revora event identifier", "RevoraProtocol", permanent=True)
        return await _heartbeat_request(
            self._post(f"/api/automation/events/{event_id}/process", {}, event_id))
