"""Long-lived Temporal Worker process. Do not deploy as a Vercel function."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import sys

import httpx
from temporalio.worker import Worker

from .activities import HTTP_TIMEOUT, RevoraActivities
from .config import ConfigError, RevoraConfig, TemporalConfig
from .workflow import ProspectingWorkflow


async def run_worker() -> None:
    revora = RevoraConfig.from_environment()
    temporal = TemporalConfig.from_environment()
    client = await temporal.connect()
    async with httpx.AsyncClient(
        base_url=revora.base_url,
        headers={"Authorization": "Bearer " + revora.agent_token,
                 "Accept": "application/json", "Content-Type": "application/json"},
        timeout=httpx.Timeout(HTTP_TIMEOUT, connect=10.0, pool=5.0),
        follow_redirects=False, trust_env=False,
        limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
    ) as http:
        activities = RevoraActivities(http)
        worker = Worker(
            client, task_queue=temporal.task_queue, workflows=[ProspectingWorkflow],
            activities=[activities.create_event, activities.process_event],
            max_concurrent_activities=2,
            graceful_shutdown_timeout=timedelta(seconds=30),
            # Send regular activity Heartbeats to receive cancellation.
            max_heartbeat_throttle_interval=timedelta(seconds=8),
            default_heartbeat_throttle_interval=timedelta(seconds=5),
        )
        print("Revora Temporal worker polling draft-only task queue.", flush=True)
        await worker.run()


def main() -> int:
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        return 0
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception:
        print("Unable to run worker. Check Temporal connectivity and private configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
