"""Deterministic durable workflow: business state, timers, no direct I/O."""
from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

# Only deterministic dataclasses/validation pass through the sandbox.
with workflow.unsafe.imports_passed_through():
    from .models import EventResult, ProspectingRequest, WorkflowProgress

WORKFLOW_NAME = "RevoraProspectingWorkflow"
MAX_STEPS = 80
MAX_WORKFLOW_MINUTES = 30
_RETRIES = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=4,
)


async def _activity(name: str, argument) -> EventResult:
    # No secret/environment reading or network in Workflow code. The activity
    # names are stable across deployments, so replay remains deterministic.
    return await workflow.execute_activity(
        name, argument,
        result_type=EventResult,
        start_to_close_timeout=timedelta(seconds=100),
        schedule_to_close_timeout=timedelta(minutes=6),
        heartbeat_timeout=timedelta(seconds=20),
        cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        retry_policy=_RETRIES,
    )


@workflow.defn(name=WORKFLOW_NAME)
class ProspectingWorkflow:
    def __init__(self) -> None:
        self.phase = "creating_event"
        self.steps_requested = 0
        self.event: EventResult | None = None

    @workflow.query(name="progress")
    def progress(self) -> WorkflowProgress:
        return WorkflowProgress(self.phase, self.steps_requested, self.event)

    @workflow.run
    async def run(self, request: ProspectingRequest) -> EventResult:
        deadline = workflow.now() + timedelta(minutes=MAX_WORKFLOW_MINUTES)
        retryable_streak = 0
        try:
            self.event = await _activity("revora_create_prospecting_event", request)
            while True:
                if self.event.sending_enabled:
                    self.phase = "failed"
                    raise ApplicationError("Revora sending safety contract violated",
                                           type="RevoraSafetyContract", non_retryable=True)
                status = self.event.status
                if status == "succeeded":
                    self.phase = "succeeded"
                    return self.event
                if status == "failed":
                    self.phase = "failed"
                    raise ApplicationError("Revora event reported a terminal failure",
                                           type="RevoraEventFailed", non_retryable=True)
                if self.steps_requested >= MAX_STEPS or workflow.now() >= deadline:
                    self.phase = "failed"
                    raise ApplicationError("Revora event processing budget exhausted; review before resuming",
                                           type="RevoraBudgetExceeded", non_retryable=True)
                # Durable timers, including backend busy hints. Never spin.
                if status == "retryable":
                    retryable_streak += 1
                    delay = self.event.retry_after_seconds or min(120, 2 ** min(retryable_streak + 1, 7))
                else:
                    retryable_streak = 0
                    delay = self.event.retry_after_seconds or 2
                wait = max(1, min(120, delay))
                if workflow.now() + timedelta(seconds=wait) >= deadline:
                    self.phase = "failed"
                    raise ApplicationError("Revora event processing budget exhausted; review before resuming",
                                           type="RevoraBudgetExceeded", non_retryable=True)
                self.phase = "waiting"
                await workflow.sleep(wait)
                self.phase = "processing"
                self.steps_requested += 1
                self.event = await _activity("revora_process_prospecting_event", self.event.event_id)
        except asyncio.CancelledError:
            # No compensation or new processing requests. Already committed
            # Revora steps are deliberately preserved; owner may resume later.
            self.phase = "cancelled"
            raise
        except ActivityError:
            self.phase = "failed"
            raise
