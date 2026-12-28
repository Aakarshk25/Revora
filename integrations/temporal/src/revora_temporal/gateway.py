"""Private, independently authenticated n8n -> Temporal HTTP trigger bridge."""
from __future__ import annotations

from contextlib import asynccontextmanager
import hmac
import json
import os
import sys

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn

from .config import ConfigError, TemporalConfig, _flag, trigger_secret
from .control import ControlError, WorkflowControl
from .models import InputError, parse_request

MAX_REQUEST = 8192


def _authorized(request: Request, secret: str) -> bool:
    value = request.headers.get("Authorization", "")
    if len(secret) < 32 or len(value) > 8192:
        return False
    scheme, sep, token = value.partition(" ")
    return bool(sep and scheme.lower() == "bearer" and
                hmac.compare_digest(secret.encode(), token.encode()))


async def _body(request: Request):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise ControlError(415, "JSON body required")
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_REQUEST:
                raise ControlError(413, "Request body exceeds safe size")
            raw.extend(chunk)
        return json.loads(raw)
    except ControlError:
        raise
    except Exception:
        raise ControlError(400, "Invalid JSON request") from None


def create_app(*, control: WorkflowControl | None = None,
               token: str | None = None) -> FastAPI:
    # Inject a control + fake secret for local tests. Real app reads config
    # in lifespan and connects once, never from an HTTP request.
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if control is None:
            cfg = TemporalConfig.from_environment()
            app.state.trigger_token = trigger_secret()
            app.state.control = WorkflowControl(await cfg.connect(), cfg.task_queue)
        else:
            if not token or len(token) < 32:
                raise ConfigError("Private trigger token required")
            app.state.trigger_token = token
            app.state.control = control
        yield

    app = FastAPI(title="Private Revora Temporal trigger", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # No unauthenticated start/query/cancel calls. No body parsing first.
        if request.url.path != "/healthz" and not _authorized(request, getattr(app.state, "trigger_token", "")):
            r = JSONResponse({"error": "Trigger authentication required"}, status_code=401,
                             headers={"WWW-Authenticate": "Bearer"})
        else:
            r = await call_next(request)
        r.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                          "X-Frame-Options": "DENY"})
        return r

    @app.exception_handler(ControlError)
    async def safe_control_error(request: Request, exc: ControlError):
        return JSONResponse({"error": exc.message, "sending_enabled": False}, status_code=exc.code)

    @app.exception_handler(InputError)
    async def safe_input_error(request: Request, exc: InputError):
        return JSONResponse({"error": str(exc), "sending_enabled": False}, status_code=422)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "mode": "draft-only", "sending_enabled": False}

    @app.post("/v1/workflows")
    async def start(request: Request):
        data = parse_request(await _body(request))
        result = await app.state.control.start(data)
        return JSONResponse(result, status_code=200 if result["status"] == "already_started" else 202)

    @app.get("/v1/workflows/{identifier}")
    async def status(identifier: str):
        return await app.state.control.status(identifier)

    @app.post("/v1/workflows/{identifier}/cancel")
    async def cancel(identifier: str, request: Request):
        if await _body(request) != {}:
            raise ControlError(422, "Cancellation body must be an empty JSON object")
        result = await app.state.control.cancel(identifier)
        return JSONResponse(result, status_code=200 if result["status"] == "already_cancelled" else 202)

    return app


app = create_app()


def main() -> int:
    try:
        host = os.environ.get("REVORA_TEMPORAL_GATEWAY_HOST", "127.0.0.1")
        if host not in {"127.0.0.1", "localhost", "::1"} and not _flag("REVORA_TEMPORAL_ALLOW_PRIVATE_BIND"):
            raise ConfigError("Gateway defaults to loopback. Explicit private-network bind opt-in required.")
        try:
            port = int(os.environ.get("REVORA_TEMPORAL_GATEWAY_PORT", "8091"))
            if not 1 <= port <= 65535:
                raise ValueError()
        except ValueError:
            raise ConfigError("Invalid gateway port") from None
        # Fail early if secret/TLS config is missing before opening a listener.
        trigger_secret()
        TemporalConfig.from_environment()
        uvicorn.run(app, host=host, port=port, access_log=False, log_level="warning")
        return 0
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception:
        print("Unable to start private Temporal gateway.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
