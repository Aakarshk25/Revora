"""Operator entry point: start, status, cancel, explicit failed-run resume."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from .config import ConfigError, TemporalConfig
from .control import ControlError, WorkflowControl
from .models import InputError, parse_request


def _load(path: Path):
    try:
        with path.open("rb") as f:
            data = f.read(8193)
        if len(data) > 8192:
            raise InputError("Input file exceeds safe size")
        value = json.loads(data)
    except InputError:
        raise
    except (OSError, ValueError):
        raise InputError("Could not read event JSON file") from None
    return parse_request(value)


async def execute(args):
    cfg = TemporalConfig.from_environment()
    control = WorkflowControl(await cfg.connect(), cfg.task_queue)
    if args.command in {"start", "resume"}:
        return await control.start(_load(args.input), resume=args.command == "resume")
    if args.command == "status":
        return await control.status(args.workflow_id)
    return await control.cancel(args.workflow_id)


def main() -> int:
    parser = argparse.ArgumentParser(description="Revora draft-only Temporal operator")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("start", "resume"):
        p = sub.add_parser(command, help="Start or explicitly resume a failed/cancelled run")
        p.add_argument("input", type=Path, help="Private JSON event request (never credentials)")
    for command in ("status", "cancel"):
        p = sub.add_parser(command)
        p.add_argument("workflow_id", help="Opaque workflow ID returned by start")
    args = parser.parse_args()
    try:
        result = asyncio.run(execute(args))
        print(json.dumps(result, indent=2))
        return 0
    except (InputError, ConfigError, ControlError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Temporal operator request unavailable; check service configuration.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
