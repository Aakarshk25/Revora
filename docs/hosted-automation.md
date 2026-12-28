# Hosted Revora event-driven automation (draft-only)

Revora persists the campaign automation event and its progress. n8n or a
Temporal worker can drive the same bounded HTTP steps. The hosted application
does not start a daemon, rely on an in-memory queue, or require an external
worker to remain connected to the dashboard. **Sending stays OFF.** An
automation prepares pending-review drafts only, never approves or queues mail,
never changes an existing draft, and never sends or contacts a lead.

## Requirements

- Use the tested hosted deployment and its initialized Turso database. The
  additive `hosted_automation_*` tables are created idempotently; the existing
  Revora schema version and local application stay intact.
- Configure a licensed open Places catalogue using the existing discovery
  settings and coverage rules. Missing/invalid catalogue or unsupported city
  is an explicit failed event, never a fabricated prospect result.
- Create a **draft** campaign in Revora. The campaign remains draft-only.
- For a worker, configure the Revora base HTTPS origin and the restricted
  agent bearer token in its secret store. Do not put actual tokens, private
  catalogue data, or personal records into workflow exports, source control,
  chat, URLs or logs. The dashboard never reveals the token.
- n8n and Temporal are alternative drivers of this same event API. Choose
  one per scheduled run; leases safely reject overlapping processing but
  running duplicate drivers is unnecessary. Importing workflow code or
  exposing endpoints does not activate a worker or schedule a campaign.

## HTTP contract

Use `Content-Type: application/json` for POST requests. Agent callers use the
existing `Authorization: Bearer <restricted-agent-token>` header. Authenticated
owner browser calls use same-origin cookie authentication and the existing
origin check. Never disable that origin check for a worker: workers use the
agent bearer token. All responses are non-cacheable.

### 1. Enqueue — `POST /api/automation/events`

Example **synthetic** request (replace campaign ID and offer with authorized
workspace values):

```json
{
  "campaign_id": "example-draft-campaign-id",
  "industry": "salons",
  "city": "Bengaluru",
  "limit": 5,
  "offer": "AI appointment booking and reminders for local businesses",
  "idempotency_key": "avenqeo-salons-example-run-001"
}
```

Limit is an integer 1–20 (default 20). Campaign ID is an existing draft
campaign; industry/city are bounded plain text; offer is 10–600 characters of
plain text, not a secret or instruction to send. Caller may not provide leads,
approval or sending flags. Idempotency key is 8–100 characters from letters,
digits, `.`, `_`, `:` and `-`, starting with a letter/digit. Reuse the same key
and exact normalized payload when retrying or resuming the same run. A changed
payload under the same key returns 409. A deliberate new run needs a new key.

Response (example immediately after enqueue):

```json
{
  "event_id": "0123456789abcdef0123456789abcdef",
  "status": "queued",
  "remaining": 5,
  "counts": {
    "discovered": 0,
    "companies_saved": 0,
    "contacts_saved": 0,
    "drafts_created": 0,
    "drafts_ready": 0,
    "duplicates": 0,
    "skipped": 0,
    "errors": 0
  },
  "sending_enabled": false
}
```

Agent and owner idempotency namespaces are separate. An agent can process only
agent-enqueued events. The owner may inspect/process any event; an agent cannot
list events or obtain owner detail. Agent enqueue/process responses contain
only event ID, state, aggregate counts, remaining, safe error and retry advice;
no company/contact/draft IDs, emails, message text, offer, private catalogue
content, credentials or lease tokens are returned by those routes.

### 2. Advance — `POST /api/automation/events/{event_id}/process`

Send exactly `{}`. First processing step snapshots the existing licensed
discovery result. Each subsequent step attempts **one** sourced lead. A 5-lead
successful event usually needs 6 process calls, one discovery snapshot plus
five lead steps; at 20 leads, up to 21. Processing is bounded per invocation
with an internal 35-second step deadline and a 90-second durable claim lease.
The Vercel invocation limit still applies; a killed invocation is resumed
after its lease expires rather than repeating an uncontrolled batch.

States:

| `status` | Meaning | Driver action |
|---|---|---|
| `queued` | Event or intermediate step is ready | Call process again. |
| `processing` | A valid claim lease is held | Wait `retry_after_seconds` (positive integer), then try again. |
| `retryable` | A step hit a transient failure | Wait `retry_after_seconds`, then try again. A bounded server-side budget applies. |
| `succeeded` | All usable snapshot candidates have been attempted | Stop; inspect actual counts. Partial discovery and duplicates/skips may reduce results. |
| `failed` | Configuration/campaign/retry exhaustion or terminal processing error | Stop and show a safe failure summary to the operator. Do not automatically create a new event. |

Every successful enqueue/process response includes `sending_enabled:false`;
a driver should fail closed if it is missing or `true`. On a network/HTTP 5xx
error, wait and retry the **same** event/key (never create a fresh key on each
transport retry); an ambiguous commit must be reconciled by replay. Limit the
driver's total retries and duration. No cancellation route is mounted: stopping
the driver stops further steps, not an already executing HTTP request. Its
committed progress remains resumable.

### 3. Owner review — GET `/api/automation/events?page=1&page_size=25`

Only an authenticated owner can list events, or GET
`/api/automation/events/{event_id}` for recent run outcomes. The dashboard's
Automation tab provides the same list, a campaign/industry/city/offer queue
form, and manual one-step or bounded remaining-step execution. It makes no
claim of continuously running when an external scheduler is not active.

`remaining` is requested lead count before discovery, and pending snapshot
items after discovery. Counts are historical event processing measures:

- `discovered`: provider-returned candidates, before defensive snapshot
  validation/deduplication. Invalid/duplicate snapshot rows count as skipped.
- `companies_saved`, `contacts_saved`, `drafts_created`: confirmed **new**
  event-created records, including recovered deterministic IDs after a lost
  checkpoint. Existing records are not counted as creations.
- `drafts_ready`: pending-review drafts observed by the event at the checkpoint,
  including an existing pending draft; this is not a live send-ready status.
- `duplicates`: candidate items that reused at least one existing record;
  `skipped`: invalid/suppressed/conflicting candidates or an existing draft that
  was not pending review. `errors`: terminal failed items or event failure.

## Safety and retry model

The event table stores a normalized private payload and idempotency hash; the
item table stores a bounded allowlist of sourced public business leads from the
discovery snapshot. The run table records claim phase, start/finish time and
safe fixed error labels. The SQL claim/lease and transaction prevent concurrent
workers from replacing the current progress checkpoint. A local connection
guard reduces contention but does not substitute for database constraints.

One candidate is processed through existing company/contact/draft create APIs.
Internal deterministic creation IDs identify the event's own committed record
if a serverless invocation stops before checkpointing, while the original
domain/email/campaign+contact uniqueness guards prevent duplicate records and
drafts. A globally duplicated email assigned to a different company is skipped
rather than used for a misattributed draft. Existing records/drafts stay intact;
known suppressed/opted-out contacts are skipped. New records retain the
listing/release/license and public email source; email deliverability and
outreach consent remain unconfirmed. Draft copy uses bounded plain-text
source-derived names and the campaign offer in a deterministic template, not
a model call or unsupported personalized claim.

Only `pending_review` is written by automation for new drafts. A pre-existing
approved, rejected, sent or otherwise non-review draft is left unchanged.
Actual market use still requires owner review, lawful contact/consent checks,
email verification and separately authorized future sending infrastructure.

## Test scope

The isolated test suite uses synthetic licensed-discovery responses, real base
schema and SQLite/libSQL adapter fixtures. Run `python -m pytest -q
tests/test_hosted_automation.py` plus existing hosted regressions. Verify the
actual Vercel entrypoint with a dedicated approved no-send test campaign before
claiming live automation success; synthetic tests alone are not proof of
production Turso or licensed catalogue access. Do not use live customer
records as generic QA fixtures.
