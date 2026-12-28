"""Contract and security tests; entirely fixture-based."""
from dataclasses import asdict
from datetime import timedelta
import json

import httpx
import pytest

pytest.importorskip("temporalio", reason="Install the standalone Temporal integration test extra")
pytest.importorskip("revora_temporal", reason="Install the standalone Temporal integration package")
from fastapi.testclient import TestClient
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from revora_temporal.activities import RevoraActivities
from revora_temporal.config import ConfigError, RevoraConfig, TemporalConfig, trigger_secret
from revora_temporal.gateway import create_app
from revora_temporal.models import InputError, parse_event_result, parse_request, workflow_id_for

SECRET = "fixture-agent-token-" + "a" * 40
TRIGGER = "fixture-trigger-token-" + "t" * 40
EVENT = "a" * 32
PAYLOAD = {
    "campaign_id": "fixture-campaign",
    "industry": "salons",
    "city": "Bengaluru",
    "limit": 3,
    "offer": "Scheduling and customer support automation",
    "idempotency_key": "fixture.source.event.123",
}


def response(**kwargs):
    return {"event_id": EVENT, "status": "queued", "counts": {"discovered": 2},
            "remaining": 2, "sending_enabled": False, **kwargs}


def test_strict_request_and_stable_opaque_id():
    req = parse_request(PAYLOAD)
    assert workflow_id_for(req) == workflow_id_for(parse_request(dict(reversed(list(PAYLOAD.items())))))
    assert PAYLOAD["idempotency_key"] not in workflow_id_for(req)
    assert workflow_id_for(req) != workflow_id_for(parse_request({**PAYLOAD, "limit": 4}))
    for invalid in ({**PAYLOAD, "limit": True}, {**PAYLOAD, "limit": 21},
                    {**PAYLOAD, "idempotency_key": "bad key"}, {**PAYLOAD, "offer": "short"},
                    {**PAYLOAD, "secret": SECRET}, {**PAYLOAD, "campaign_id": "../path"}):
        with pytest.raises(InputError) as e:
            parse_request(invalid)
        assert SECRET not in str(e.value)


def test_response_only_allowlisted_aggregates_and_strict_sending_off():
    result = parse_event_result(response(
        error=SECRET, raw_customer_email="private@example.com",
        counts={"discovered": 2, "drafts_ready": 1, "secret": SECRET},
        retry_after_seconds=200,
    ))
    assert result.retry_after_seconds == 120
    assert result.counts == {"discovered": 2, "drafts_ready": 1}
    assert result.remaining == 2
    assert SECRET not in json.dumps(asdict(result))
    assert "private@example.com" not in json.dumps(asdict(result))
    for invalid in (response(sending_enabled=True), response(sending_enabled=None),
                    response(event_id="not-an-event"), response(status="sending"),
                    response(counts={"drafts_created": True}), response(remaining=21),
                    response(retry_after_seconds=0)):
        with pytest.raises(InputError):
            parse_event_result(invalid)
    with pytest.raises(InputError):
        parse_event_result(response(), expected_event_id="b" * 32)


def test_config_uses_https_distinct_secrets_redacted_repr(monkeypatch):
    monkeypatch.setenv("REVORA_AGENT_TOKEN", SECRET)
    monkeypatch.setenv("REVORA_TEMPORAL_TRIGGER_TOKEN", TRIGGER)
    monkeypatch.setenv("REVORA_BASE_URL", "https://revora.example")
    assert SECRET not in repr(RevoraConfig.from_environment())
    assert trigger_secret() == TRIGGER
    for bad in ("http://remote.example", "https://someone:pass@revora.example",
                "https://revora.example/a", "https://revora.example?secret=q"):
        monkeypatch.setenv("REVORA_BASE_URL", bad)
        with pytest.raises(ConfigError):
            RevoraConfig.from_environment()
    monkeypatch.setenv("REVORA_ALLOW_LOCAL_HTTP", "1")
    monkeypatch.setenv("REVORA_BASE_URL", "http://127.0.0.1:8010")
    assert RevoraConfig.from_environment().base_url == "http://127.0.0.1:8010"
    monkeypatch.setenv("REVORA_TEMPORAL_TRIGGER_TOKEN", SECRET)
    with pytest.raises(ConfigError):
        trigger_secret()
    monkeypatch.setenv("TEMPORAL_ADDRESS", "remote.example:7233")
    monkeypatch.setenv("TEMPORAL_TLS", "0")
    with pytest.raises(ConfigError):
        TemporalConfig.from_environment()


async def test_activity_real_sdk_context_safe_heartbeat_and_exact_routes():
    seen = []
    async def handler(request):
        seen.append((request.url.path, json.loads(request.content)))
        assert request.headers["Authorization"] == "Bearer " + SECRET
        return httpx.Response(200, json=response(error=SECRET))

    async with httpx.AsyncClient(base_url="https://revora.example",
            headers={"Authorization": "Bearer " + SECRET},
            transport=httpx.MockTransport(handler), follow_redirects=False) as http:
        activities = RevoraActivities(http)
        env = ActivityEnvironment()
        heartbeats = []
        env.on_heartbeat = lambda *details: heartbeats.append(details)
        request = parse_request(PAYLOAD)
        result = await env.run(activities.create_event, request)
        assert result.event_id == EVENT
        assert SECRET not in json.dumps(asdict(result))
        await env.run(activities.process_event, EVENT)
    assert seen == [("/api/automation/events", PAYLOAD),
                    (f"/api/automation/events/{EVENT}/process", {})]
    assert heartbeats and all(h == ("revora_request",) for h in heartbeats)


@pytest.mark.parametrize("code,kind,permanent", [
    (429, "RevoraRetryableHTTP", False), (503, "RevoraRetryableHTTP", False),
    (401, "RevoraAuthorization", True), (403, "RevoraAuthorization", True),
    (409, "RevoraConflict", True), (302, "RevoraRequestRejected", True),
    (422, "RevoraRequestRejected", True),
])
async def test_http_retries_and_static_redacted_errors(code, kind, permanent):
    async def handler(request):
        return httpx.Response(code, text=SECRET, headers={"Retry-After": "5",
                                                          "Location": "https://untrusted.example"})
    async with httpx.AsyncClient(base_url="https://revora.example",
            transport=httpx.MockTransport(handler), follow_redirects=False) as http:
        with pytest.raises(ApplicationError) as e:
            await RevoraActivities(http)._post("/api/automation/events", PAYLOAD)
    assert e.value.type == kind and e.value.non_retryable == permanent
    assert SECRET not in str(e.value)
    if not permanent:
        assert e.value.next_retry_delay == timedelta(seconds=5)


async def test_network_and_protocol_failures_never_echo_payload():
    async def network(request):
        raise httpx.ReadTimeout(SECRET, request=request)
    async with httpx.AsyncClient(base_url="https://revora.example",
            transport=httpx.MockTransport(network)) as http:
        with pytest.raises(ApplicationError) as e:
            await RevoraActivities(http)._post("/api/automation/events", PAYLOAD)
        assert not e.value.non_retryable and SECRET not in str(e.value)
    for body in (SECRET, "x" * 70000, json.dumps(response(sending_enabled=True))):
        async def handler(request):
            return httpx.Response(200, text=body)
        async with httpx.AsyncClient(base_url="https://revora.example",
                transport=httpx.MockTransport(handler)) as http:
            with pytest.raises(ApplicationError) as e:
                await RevoraActivities(http)._post("/api/automation/events", PAYLOAD)
            assert e.value.non_retryable and SECRET not in str(e.value)


class FixtureControl:
    def __init__(self):
        self.started = []
        self.cancelled = []

    async def start(self, request):
        identifier = workflow_id_for(request)
        duplicate = identifier in self.started
        self.started.append(identifier)
        return {"workflow_id": identifier, "run_id": "fixture-run",
                "status": "already_started" if duplicate else "started",
                "sending_enabled": False}

    async def status(self, identifier):
        return {"workflow_id": identifier, "status": "running", "sending_enabled": False}

    async def cancel(self, identifier):
        self.cancelled.append(identifier)
        return {"workflow_id": identifier, "status": "cancellation_requested", "sending_enabled": False}


def test_gateway_distinct_auth_validation_idempotent_receipt():
    control = FixtureControl()
    with TestClient(create_app(control=control, token=TRIGGER)) as client:
        assert client.get("/healthz").json()["sending_enabled"] is False
        assert client.post("/v1/workflows", json=PAYLOAD).status_code == 401
        assert client.post("/v1/workflows", json=PAYLOAD,
                           headers={"Authorization": "Bearer " + SECRET}).status_code == 401
        headers = {"Authorization": "Bearer " + TRIGGER}
        bad = client.post("/v1/workflows", json={**PAYLOAD, "unknown": SECRET}, headers=headers)
        assert bad.status_code == 422 and SECRET not in bad.text
        started = client.post("/v1/workflows", json=PAYLOAD, headers=headers)
        assert started.status_code == 202
        identifier = started.json()["workflow_id"]
        assert client.post("/v1/workflows", json=PAYLOAD, headers=headers).json()["status"] == "already_started"
        assert client.get(f"/v1/workflows/{identifier}", headers=headers).status_code == 200
        assert client.post(f"/v1/workflows/{identifier}/cancel", json={}, headers=headers).status_code == 202
        assert control.cancelled == [identifier]
