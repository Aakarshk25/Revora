# Revora + n8n + Temporal (draft-only)

This is an independently runnable worker and optional private HTTP trigger bridge. It **does not send messages, approve drafts, create delivery queues, schedule real outreach, or access a mailbox**. It processes the authenticated Revora automation event API, whose server-side steps own deduplication, discovery, sourced contact persistence and draft creation. Human review remains inside Revora. Do not activate direct n8n→Revora processing and the Temporal path for the same event concurrently.

## Architecture

```text
Owner/n8n trigger
    | POST /v1/workflows + independent trigger bearer
    v
Private trigger bridge ---- Start/Query/Cancel ---- Temporal service
                                                    |
                                               task queue
                                                    |
                                                    v
                                         Revora Temporal worker
                                  (durable workflow + retrying HTTPS activities)
                                                    |
                           POST /api/automation/events (stable idempotency key)
                           POST /api/automation/events/{event_id}/process
                                                    |
                                                    v
                          Revora hosted API + Turso event/record state
                                  sourced leads + draft-only items
                                                    |
                                                    v
                                           Owner review in Revora
```

- A Workflow is the deterministic process controller: it uses Temporal's recorded event history and durable timers, bounded at **80 process requests / 30 minutes** (a 36-minute whole execution timeout). It does not read environment variables, invoke models, query Turso, or make direct network requests.
- Activities call only the two fixed Revora endpoints. They have separate 100-second attempt, 6-minute schedule-to-close and 20-second heartbeat timeouts, with four attempts and bounded exponential backoff for timeouts, connection interruptions, HTTP 408/425/429 and 5xx. A numeric Retry-After is bounded and respected. Auth errors, conflicting keys, malformed responses and other permanent rejections fail without automatic retries. No raw response bodies or driver diagnostics are stored in history.
- Each request sends the existing scoped **agent** bearer token only in the configured HTTPS request header. TLS verification stays enabled, redirects are refused. The worker requires Revora to explicitly report `sending_enabled:false`.
- Exact-input duplicate starts get the same opaque Workflow ID (hash of source idempotency key and normalized request), and a rejected duplicate-start response is handled as an existing run. Revora separately enforces its stable source idempotency key against the original input. Different input reusing a key may create a distinct, failing Temporal run; Revora rejects the conflict without another event or draft. Treat a trigger receipt as **accepted, not completed**.
- The process endpoint advances a single bounded, idempotent event step. It can be repeated after a lost response; Revora persists which candidate steps already completed. The Workflow stores only the event ID, aggregate counts, remaining count and redacted status. Terminal backend failure fails the Temporal execution; it does not report a successful sale.

See the [Temporal Python SDK guide](https://docs.temporal.io/develop/python), [Activity execution](https://docs.temporal.io/develop/python/activities/execution), [retry policies](https://docs.temporal.io/encyclopedia/retry-policies), and [Workflow ID/reuse behavior](https://docs.temporal.io/workflow-execution/workflowid-runid).

## Run locally without paid services

Use Python 3.11+ and a local Temporal CLI development service. The [official Temporal CLI setup](https://docs.temporal.io/cli/common-operations) supports:

```bash
temporal server start-dev --db-filename temporal.db
```

The local service listens on port 7233, with development Web UI at port 8233. The SQLite development server is **not** a high-availability production deployment. Use a secured, durable production Temporal service/namespace for a real business system; see the [self-hosted guide](https://docs.temporal.io/self-hosted-guide).

From the Revora repository:

```bash
cd integrations/temporal
python -m venv .venv
source .venv/bin/activate
pip install -e '.[test]'
```

On Windows activate `.venv\Scripts\activate` instead. Supply configuration through private environment variables or a trusted secret manager. See [the example environment file](.env.example); it deliberately contains no real token. The app **does not automatically load a .env file**. If you use one locally, keep file permissions private, load it into the worker/gateway processes with your environment tooling, and never commit it.

Required worker variables:

| Variable | Purpose |
|---|---|
| `REVORA_BASE_URL` | Authorized Revora HTTPS origin only, no path/query/credentials. |
| `REVORA_AGENT_TOKEN` | Restricted Revora agent bearer token, not owner password. |
| `TEMPORAL_ADDRESS` | Local default `127.0.0.1:7233`. |
| `TEMPORAL_NAMESPACE` | Local default `default`; use a dedicated protected namespace in production. |
| `TEMPORAL_TASK_QUEUE` | Default `revora-prospecting-v1`. |
| `TEMPORAL_TLS` / `TEMPORAL_API_KEY` | Remote Temporal connections require TLS; use supported private credentials if applicable. No remote account is created by this software. |

First terminal (with worker environment loaded):

```bash
revora-temporal-worker
```

Second terminal, with Temporal connection variables loaded (does not need Revora token):

```bash
revora-temporal start ./example-event.json
revora-temporal status <workflow_id>
# Explicit owner action only:
revora-temporal cancel <workflow_id>
```

**Replace** all example campaign/offer data with authorized values and an **existing** campaign ID. The idempotency key must come from the original source event and remain unchanged on retries. Do not start a test job against the live database without its owner's explicit permission. For purely local tests use the mock-based tests below.

A configured loopback-only HTTP Revora fixture is allowed only if `REVORA_ALLOW_LOCAL_HTTP=1` is explicitly set; remote HTTP is rejected.

### n8n trigger bridge

Configure a **distinct** random, private 32+ character ASCII token as `REVORA_TEMPORAL_TRIGGER_TOKEN` in the gateway and n8n's credential store. Do not reuse owner password, Revora agent token, cron token, or Temporal API key. The bridge doesn't need the Revora agent token and does not pass its own trigger token to Temporal.

Third terminal:

```bash
revora-temporal-trigger
```

Default endpoint is private loopback port 8091. n8n running on the same host can use an HTTP Request node with:

| Method / resource | Body | Result |
|---|---|---|
| POST `/v1/workflows` | Event JSON (same six fields as `example-event.json`) | HTTP 202, `{workflow_id,run_id,status:"started",sending_enabled:false}`; exact-input replay HTTP 200, `status:"already_started"`. |
| GET `/v1/workflows/{workflow_id}` | None | Actual Temporal execution status, plus aggregate event progress if a worker can answer the query. |
| POST `/v1/workflows/{workflow_id}/cancel` | `{}` | HTTP 202 `status:"cancellation_requested"`; already cancelled returns 200. |

`GET /healthz` is process liveness only; check authenticated Workflow status for actual execution state. Each authenticated route uses `Authorization: Bearer <trigger token>` and JSON for POST. Use an n8n Header Auth credential rather than embedding a bearer token in an exported workflow. Do not put secrets in event payloads, execution logs, URLs, or n8n expressions exported to GitHub. Keep the n8n workflow inactive until the local bridge and worker have been verified and the owner expressly authorizes migration from direct processing.

The n8n host must be able to reach this private service. A cloud n8n instance cannot reach your workstation's localhost. For a real remote connection use a private network, HTTPS reverse proxy and restrictive firewall. The bridge binds loopback by default. A deliberate private-network bind requires both setting `REVORA_TEMPORAL_GATEWAY_HOST` and `REVORA_TEMPORAL_ALLOW_PRIVATE_BIND=1`; this does not create TLS or grant public access. Do not directly expose its port on the public internet.

### Cancellation and explicit recovery

Cancellation requests are delivered to the Worker using Temporal Activity heartbeats. The Workflow stops further processing calls. **A Revora step already committed (or still completing after an HTTP disconnect) cannot be undone by cancellation**. The current server-side event schema has no cancel endpoint. It stays visible/resumable in Revora; no emails are sent.

Regular webhook replays cannot restart a cancelled Workflow. After the owner reviews the existing event, a failed/cancelled/terminated/timed-out run may be explicitly resumed with the **same original request file**:

```bash
revora-temporal resume ./example-event.json
```

This starts a new run under the same stable Workflow ID, and the unchanged Revora idempotency key resumes the existing backend event. It never creates a second campaign or delivers messages. Do not use this command automatically on user cancellation. If the event itself is terminal failed, Revora may return that same terminal state rather than retry a permanent data error; inspect the event and resolve the cause first.

### Optional worker container

`Dockerfile` builds the standalone Python Worker with no input credentials baked into the image. Supply only private runtime variables and connectivity to your authorized Temporal/Revora services. Its default entry point is the worker; overriding with `revora-temporal-trigger` runs the separate bridge. Docker is optional; no Docker daemon or container deployment was used in the tested environment.

```bash
docker build -t revora-temporal-worker .
# Linux development on the same Temporal localhost only:
docker run --rm --network host --env-file .env revora-temporal-worker
```

Use a dedicated container network and TLS-protected remote Temporal service in production. This is not a Vercel function: workers must be long-lived processes.

## Tests and verification

```bash
pytest -q
# Require the real official local Temporal SDK test environment:
REVORA_TEMPORAL_INTEGRATION=1 pytest -q
```

The root Revora test environment does not install the standalone Temporal dependencies; its collection therefore skips these tests until this package is installed explicitly. The opt-in test can download Temporal's official free test-server binary; it creates no paid account, requires no live Revora credentials and uses mocked Revora HTTP responses. Set `TEMPORAL_TEST_DOWNLOAD_DIR` to an approved writable cache directory if needed. The test fails, rather than silently skipping, if explicitly enabled and the server cannot start.

Verified on Python 3.12 with Temporal SDK **1.38.0**:
- **13 contract/security tests** (strict input, opaque IDs, aggregate-only history, draft-only contract, HTTPS and independently scoped authentication, error/backoff semantics, Activity heartbeat, guarded bridge).
- **1 actual local Temporal Workflow/Worker end-to-end test** (official time-skipping test server, mock Revora): lost HTTP response after event/discovery commit, idempotent Activity retries, duplicate Workflow starts, key conflict, terminal backend error, non-retryable auth, full deterministic history replay, cancellation of a heartbeating HTTP Activity, and explicit recovery of the same backend event.

See [Temporal Python SDK testing](https://docs.temporal.io/develop/python/best-practices/testing-suite) and [official WorkflowEnvironment reference](https://python.temporal.io/temporalio.testing.WorkflowEnvironment.html). The tests do not establish production Temporal/n8n connectivity or database performance.

**Privacy:** Temporal stores Workflow inputs and Activity arguments/results in execution history. Inputs here contain campaign ID, sector, city, offer text and an idempotency key; do not include secrets, personal contact records or private attachments, and protect namespace/history access and retention. Activity results are explicitly reduced to safe IDs, status and numeric counts; raw backend messages, lead details and credential headers are not persisted. No paid services are provisioned.
