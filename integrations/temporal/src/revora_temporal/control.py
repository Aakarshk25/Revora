"""Shared Temporal client controls for CLI and private n8n trigger gateway."""
from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
from typing import Any

from temporalio.client import Client, WorkflowHandle
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from .models import (EventResult, ProspectingRequest, WorkflowProgress,
                     valid_workflow_id, workflow_id_for)
from .workflow import WORKFLOW_NAME


class ControlError(Exception):
    """Static safe client error, never the raw Temporal RPC exception."""
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _rpc_error(exc: RPCError) -> ControlError:
    if exc.status == RPCStatusCode.NOT_FOUND:
        return ControlError(404, "Workflow not found")
    if exc.status in {RPCStatusCode.PERMISSION_DENIED, RPCStatusCode.UNAUTHENTICATED}:
        return ControlError(503, "Temporal service authorization unavailable")
    return ControlError(503, "Temporal service temporarily unavailable")


class WorkflowControl:
    def __init__(self, client: Client, task_queue: str):
        self.client = client
        self.task_queue = task_queue

    def _handle(self, identifier: str) -> WorkflowHandle:
        if not valid_workflow_id(identifier):
            raise ControlError(422, "Invalid Revora workflow identifier")
        return self.client.get_workflow_handle(identifier)

    async def _describe(self, handle: WorkflowHandle):
        try:
            desc = await handle.describe(rpc_timeout=timedelta(seconds=10))
        except RPCError as exc:
            raise _rpc_error(exc) from None
        except Exception:
            raise ControlError(503, "Temporal service temporarily unavailable") from None
        # Prevent an otherwise matching prefix from targeting another workflow
        # type/queue in the same namespace. Use a dedicated namespace as well.
        if desc.workflow_type != WORKFLOW_NAME or desc.task_queue != self.task_queue:
            raise ControlError(404, "Revora workflow not found")
        return desc

    async def start(self, request: ProspectingRequest, *, resume: bool = False) -> dict[str, Any]:
        identifier = workflow_id_for(request)
        if resume:
            # Explicit CLI-only recovery after terminal failure/cancellation;
            # routine n8n retries NEVER restart a cancelled workflow.
            desc = await self._describe(self._handle(identifier))
            if desc.status is None or desc.status.name not in {
                "FAILED", "CANCELED", "TERMINATED", "TIMED_OUT"
            }:
                raise ControlError(409, "Only a failed or cancelled workflow can be resumed")
        try:
            handle = await self.client.start_workflow(
                WORKFLOW_NAME, request, id=identifier, task_queue=self.task_queue,
                result_type=EventResult,
                execution_timeout=timedelta(minutes=36),
                id_reuse_policy=(WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY if resume
                                 else WorkflowIDReusePolicy.REJECT_DUPLICATE),
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
                rpc_timeout=timedelta(seconds=15),
                static_summary="Revora prospecting (draft-only)",
            )
        except WorkflowAlreadyStartedError as exc:
            return {"workflow_id": identifier, "run_id": exc.run_id,
                    "status": "already_started", "sending_enabled": False}
        except RPCError as exc:
            raise _rpc_error(exc) from None
        except Exception:
            raise ControlError(503, "Temporal service temporarily unavailable") from None
        return {"workflow_id": identifier,
                "run_id": handle.first_execution_run_id or handle.run_id,
                "status": "started", "sending_enabled": False}

    async def status(self, identifier: str) -> dict[str, Any]:
        handle = self._handle(identifier)
        desc = await self._describe(handle)
        status = desc.status.name.lower() if desc.status is not None else "unknown"
        result = {"workflow_id": identifier, "run_id": desc.run_id, "status": status,
                  "event": None, "progress": None, "sending_enabled": False}
        # Query is best-effort. Workflow status remains authoritative even
        # while workers are offline or closed-workflow replay is unavailable.
        try:
            progress = await handle.query("progress", result_type=WorkflowProgress,
                                          rpc_timeout=timedelta(seconds=5))
            if isinstance(progress, WorkflowProgress):
                result["progress"] = asdict(progress)
                if progress.event is not None:
                    result["event"] = asdict(progress.event)
        except Exception:
            pass
        return result

    async def cancel(self, identifier: str) -> dict[str, Any]:
        handle = self._handle(identifier)
        desc = await self._describe(handle)
        if desc.status is not None and desc.status.name == "CANCELED":
            return {"workflow_id": identifier, "status": "already_cancelled", "sending_enabled": False}
        if desc.status is None or desc.status.name not in {"RUNNING", "CONTINUED_AS_NEW"}:
            raise ControlError(409, "Workflow is already closed")
        try:
            # Bind to the described run, preventing a cancellation race from
            # accidentally targeting a later, explicitly resumed run.
            run = self.client.get_workflow_handle(identifier, run_id=desc.run_id)
            await run.cancel(reason="Cancelled by authorized Revora operator",
                             rpc_timeout=timedelta(seconds=10))
        except RPCError as exc:
            raise _rpc_error(exc) from None
        except Exception:
            raise ControlError(503, "Temporal service temporarily unavailable") from None
        return {"workflow_id": identifier, "status": "cancellation_requested", "sending_enabled": False}
