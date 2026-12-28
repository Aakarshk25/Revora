"""Actual official Temporal test server + Worker + mocked authenticated Revora.

Opt-in because the SDK may need to download its free local test server binary.
Set REVORA_TEMPORAL_INTEGRATION=1 to require this test; no external service.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
import hashlib
import json
import os
import uuid

import httpx
import pytest

pytest.importorskip("temporalio", reason="Install the standalone Temporal integration test extra")
pytest.importorskip("revora_temporal", reason="Install the standalone Temporal integration package")
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from revora_temporal.activities import RevoraActivities
from revora_temporal.control import WorkflowControl
from revora_temporal.gateway import create_app
from revora_temporal.models import EventResult, parse_request
from revora_temporal.workflow import ProspectingWorkflow
from test_contract import PAYLOAD, SECRET, TRIGGER

pytestmark = pytest.mark.skipif(
    os.environ.get("REVORA_TEMPORAL_INTEGRATION") != "1",
    reason="Opt in to the real, local Temporal SDK test environment",
)


class FakeRevora:
    """Fault-injected mock of the finalized, idempotent draft-only API."""
    def __init__(self):
        self.events = {}
        self.ids = {}
        self.creates = defaultdict(int)
        self.processes = defaultdict(int)
        self.blocking = True
        self.request_started = asyncio.Event()
        self.request_cancelled = asyncio.Event()

    def payload(self, key, event):
        return {"event_id": self.ids[key], "status": event["status"],
                "counts": {"discovered": 2 if event["step"] else 0,
                           "drafts_created": event["drafts"], "drafts_ready": event["drafts"]},
                "remaining": max(0, 2 - event["drafts"]), "sending_enabled": False,
                "retry_after_seconds": 1}

    async def handler(self, request):
        assert request.headers["Authorization"] == "Bearer " + SECRET
        assert request.method == "POST"
        if request.url.path == "/api/automation/events":
            incoming = json.loads(request.content)
            key = incoming["idempotency_key"]
            self.creates[key] += 1
            if key.endswith(".unauthorized"):
                return httpx.Response(401, text=SECRET)
            if key in self.events and self.events[key]["input"] != incoming:
                return httpx.Response(409, text=SECRET)
            if key not in self.events:
                self.ids[key] = hashlib.sha256(key.encode()).hexdigest()[:32]
                self.events[key] = {"input": incoming,
                                    "status": "failed" if key.endswith(".failed") else "queued",
                                    "step": 0, "drafts": 0}
                if key.endswith(".lost"):
                    # Server commits event creation, then the response is lost.
                    raise httpx.ReadTimeout("fixture response lost", request=request)
            return httpx.Response(200, json=self.payload(key, self.events[key]))
        assert request.url.path.startswith("/api/automation/events/")
        assert request.url.path.endswith("/process")
        event_id = request.url.path.split("/")[-2]
        key = next(k for k, v in self.ids.items() if v == event_id)
        event = self.events[key]
        self.processes[key] += 1
        if key.endswith(".cancel") and self.blocking:
            self.request_started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.request_cancelled.set()
                raise
        if event["status"] in {"succeeded", "failed"}:
            return httpx.Response(200, json=self.payload(key, event))
        if event["step"] == 0:
            event["step"] = 1
            if key.endswith(".lost"):
                # Discovery committed; retry can advance next bounded step
                # without redoing or duplicating the committed discovery.
                raise httpx.ReadTimeout("fixture discovery response lost", request=request)
            return httpx.Response(200, json=self.payload(key, event))
        # Sequential bounded work; server idempotency prevents duplicate drafts.
        event["drafts"] += 1
        event["step"] += 1
        event["status"] = "succeeded" if event["drafts"] == 2 else "queued"
        return httpx.Response(200, json=self.payload(key, event))


def event(suffix):
    return {**PAYLOAD, "idempotency_key": "fixture.temporal." + suffix, "limit": 2}


async def test_actual_temporal_durable_workflow_retry_replay_cancel_resume():
    fake = FakeRevora()
    cache = os.environ.get("TEMPORAL_TEST_DOWNLOAD_DIR")
    async with await WorkflowEnvironment.start_time_skipping(download_dest_dir=cache) as env:
        queue = "revora-fixture-" + uuid.uuid4().hex
        async with httpx.AsyncClient(base_url="https://revora.example",
                                     headers={"Authorization": "Bearer " + SECRET},
                                     transport=httpx.MockTransport(fake.handler),
                                     follow_redirects=False) as http:
            activities = RevoraActivities(http)
            async with Worker(env.client, task_queue=queue, workflows=[ProspectingWorkflow],
                              activities=[activities.create_event, activities.process_event],
                              max_cached_workflows=0):
                control = WorkflowControl(env.client, queue)
                # Exercise the real n8n HTTP bridge entry point using ASGI.
                app = create_app(control=control, token=TRIGGER)
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                        base_url="http://fixture.local",
                        headers={"Authorization": "Bearer " + TRIGGER}) as gateway:
                        started = await gateway.post("/v1/workflows", json=event("lost"))
                        assert started.status_code == 202, started.text
                        identifier = started.json()["workflow_id"]
                        handle = env.client.get_workflow_handle(identifier, result_type=EventResult)
                        result = await handle.result()
                        assert result.status == "succeeded", result
                        assert result.counts["drafts_created"] == 2
                        assert fake.creates[event("lost")["idempotency_key"]] == 2
                        assert fake.processes[event("lost")["idempotency_key"]] == 3
                        # Stable workflow ID and duplicate start does not launch
                        # a second event or append extra drafts.
                        again = await gateway.post("/v1/workflows", json=event("lost"))
                        assert again.status_code == 200 and again.json()["status"] == "already_started"
                        assert fake.creates[event("lost")["idempotency_key"]] == 2
                        status = await gateway.get(f"/v1/workflows/{identifier}")
                        assert status.status_code == 200, status.text
                        assert status.json()["status"] == "completed"
                        # Replay full real execution history with sandbox enabled.
                        await Replayer(workflows=[ProspectingWorkflow]).replay_workflow(
                            await handle.fetch_history())

                        collision = await gateway.post("/v1/workflows",
                                                       json={**event("lost"), "offer":"Different offer with same idempotency key"})
                        assert collision.status_code == 202
                        conflicting = env.client.get_workflow_handle(collision.json()["workflow_id"])
                        with pytest.raises(WorkflowFailureError):
                            await conflicting.result()
                        assert fake.events[event("lost")["idempotency_key"]]["drafts"] == 2

                        # A backend terminal failure is visible as a failed
                        # Temporal execution, not a successful delivery.
                        failed = await control.start(parse_request(event("failed")))
                        with pytest.raises(WorkflowFailureError) as exc:
                            await env.client.get_workflow_handle(failed["workflow_id"]).result()
                        assert isinstance(exc.value.cause, ApplicationError)
                        assert (await control.status(failed["workflow_id"]))["status"] == "failed"
                        assert fake.processes[event("failed")["idempotency_key"]] == 0

                        unauthorized = await control.start(parse_request(event("unauthorized")))
                        with pytest.raises(WorkflowFailureError):
                            await env.client.get_workflow_handle(unauthorized["workflow_id"]).result()
                        assert fake.creates[event("unauthorized")["idempotency_key"]] == 1

                        # Cancel an actual activity while an HTTP request is
                        # in progress; heartbeats deliver cancellation.
                        cancelling = await gateway.post("/v1/workflows", json=event("cancel"))
                        cancel_id = cancelling.json()["workflow_id"]
                        await asyncio.wait_for(fake.request_started.wait(), timeout=30)
                        canceled = await gateway.post(f"/v1/workflows/{cancel_id}/cancel", json={})
                        assert canceled.status_code == 202, canceled.text
                        with pytest.raises(WorkflowFailureError) as exc:
                            await env.client.get_workflow_handle(cancel_id).result()
                        assert isinstance(exc.value.cause, CancelledError)
                        await asyncio.wait_for(fake.request_cancelled.wait(), timeout=30)
                        assert (await control.status(cancel_id))["status"] == "canceled"
                        assert fake.processes[event("cancel")["idempotency_key"]] == 1
                        # Retrying the webhook cannot undo a cancellation.
                        duplicate = await gateway.post("/v1/workflows", json=event("cancel"))
                        assert duplicate.status_code == 200 and duplicate.json()["status"] == "already_started"
                        # Deliberate operator recovery resumes the SAME backend
                        # event from its persisted state, not new data.
                        fake.blocking = False
                        resumed = await control.start(parse_request(event("cancel")), resume=True)
                        assert resumed["status"] == "started"
                        done = await env.client.get_workflow_handle(cancel_id, result_type=EventResult).result()
                        assert done.status == "succeeded" and done.counts["drafts_created"] == 2
