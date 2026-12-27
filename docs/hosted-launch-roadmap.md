# Revora hosted launch roadmap — draft-only until explicitly enabled

This is the implementation plan for the hosted product after the verified
single-owner pilot. **It is not a certification of market readiness.** It does
not enable sending, add a mailbox, create a paid plan, start a scheduler or
convert the current workspace into a multi-tenant product. The live owner's
data and the original local CLI remain separate and must not be overwritten.

## 1. P0 gate: pilot hardening before onboarding a customer

| Requirement | Acceptance gate |
| --- | --- |
| Discovery, deduplication and source evidence | Run a real industry/city search using an authorized provider; do not promise inventory that the provider does not return. Persist each website, business contact and source URL, distinguish publicly listed addresses from inferred or unverified ones. No message or call to a lead. |
| Agent status | Display recent successful authenticated tool activity, timestamp, action, and safe error classification; a configured token is not a continuously connected agent. Never echo the bearer secret or reveal details to unauthenticated callers. Revoke/rotate the token independently from owner sessions. |
| DB health | `/health` probes the actual database and returns 503 on unavailable or schema mismatch; public response includes no credentials, tenant identifiers or internal exception text. Owner-only health data may include safe latency and last successful write. Liveness must not mutate sales data. |
| Reproducible deployment | Version hosted code, schema changes, and setup instructions in the authorized GitHub repository. Link the deployed commit to Vercel. Preview and production must not share the same sales DB or deployment secrets. Never commit live `.env` files, bearer tokens, passwords, downloaded account credentials or production database dumps. |
| Address verification | A syntax/DNS-domain check is evidence, not proof that a mailbox exists or belongs to a prospect. Keep domain-valid/mailbox-unconfirmed, invalid, temporary-error and unverified states distinct; verification is not consent to contact. No SMTP recipient probing. |
| Draft-only approval | Owner can review, edit, reject and mark an item approved for review (`approved_draft_only`). Maintain revision history. The existing local delivery queue status `approved` is intentionally **not** the hosted approval state, and no sender or mailbox process is mounted. |

Do not label this product market-ready while there is an outstanding P0 gate,
unverified production login or another unresolved change that could expose
customer data. An offline unit-test fixture is not a successful live-provider
acceptance result.

## 2. P1: secure customer identity and workspace isolation

The current pilot uses one owner password, a separate restricted agent token
and the v23 Revora sales schema. A simple new workspace selector on that
database would **not** create tenant isolation. In particular, existing unique
indexes for company domain, prospect email and several other identifiers are
workspace-wide; many queries intentionally have no tenant column.

### Recommended migration: one sales database per workspace

Keep the sales schema and core local store semantics. Introduce a separate
control-plane database (or a managed identity/control-plane service approved by
the owner) with only identity and routing metadata:

| Control-plane record | Purpose / important constraints |
| --- | --- |
| `users` | Stable opaque user ID, unique verified login identity, account state, external OIDC subject or salted password hash; no plaintext password. |
| `workspaces` | Opaque workspace ID, name, owner membership, provisioning state, internal DB reference, schema version. |
| `memberships` | Composite unique `(workspace_id,user_id)`, role, invite/activation state. Server-controlled membership checks on every request. |
| `sessions` | Random bearer/session identifier stored as digest, user ID, created/idle/absolute expiry, revocation time; never use the user's password as the session signing key. |
| `security_tokens` | Hash of short-lived one-use invite, email-verification, or reset tokens; scoped purpose, expiry, consumption, rate limits and audit metadata. |
| `agent_credentials` | Scoped, separately rotatable credential for exactly one workspace. Store digest and safe identifier/prefix; never return full token after issuance. Record last success. |
| `audit_events` | Actor and workspace IDs, allowlisted action/outcome, timestamp and safe target ID. Do not store bearer tokens, passwords, raw draft bodies or customer email in logs. |

Provision a fresh Turso database per workspace. Its database credential must
be accessible only to the server-side routing layer, encrypted using a key or
secret manager not stored alongside database credentials. It must never be
sent to a browser. Route `StateManager` to an already-authorized workspace
database locator on the server; never concatenate an arbitrary incoming DB URL
or trust a workspace ID in a form. The same request context must follow MCP,
background jobs, CSV import/export, search, and health. No global sales query
may accidentally read another workspace or the original owner's DB.

Role policy:

| Role | Permitted actions (before sending is ever enabled) |
| --- | --- |
| Owner | All workspace records, roles/invitations, token rotation, workspace export/deletion, draft-only approval and security settings. |
| Admin | Workspace management and record CRUD; cannot transfer ownership, reveal secrets, purchase plans or enable delivery without owner authorization. |
| Member | Research/import records, create and edit unapproved drafts, request human review. |
| Viewer | Read authorized records and reports; no mutations or default export of prospect PII. |
| Agent | Workspace-scoped allowlisted research/read, saved companies/contacts and draft creation; never user management, credentials, bulk export or final approval. |

Implementation sequence:

1. Inventory all mounted routes, MCP tools, scheduled tasks and storage calls;
   assign an explicit role policy, workspace binding and audit event to each.
2. Back up the current owner sales database and verify a restore in an isolated
   environment. Provision the control plane and a single owner identity and
   membership for the existing database. Do not move production records merely
   to prove this feature; use an independently authorized migration window.
3. Add identity and workspace resolution with deny-by-default authorization.
   Keep legacy owner authentication confined to the existing pilot while a new
   control plane is tested; never let legacy credentials select arbitrary
   workspaces. Complete owner enrollment before disabling the old path.
4. Add staged invites and workspace creation. Provision each new DB using
   trusted server-side schema migrations, validate ownership, initialize and
   verify it, then mark ready. Failure leaves a recoverable pending workspace,
   not an unguarded shared database. Repeated provisioning is idempotent.
5. Run two-workspace integration tests with identical domains and addresses,
   including cross-tenant object IDs, search, pagination, CSV, exports, cache,
   MCP tokens, deleted membership and expired sessions. Confirm a user in
   workspace A cannot read, mutate, infer counts from or schedule work for B.
6. Switch traffic after owner approval, drain old sessions, rotate the legacy
   agent credential, and keep a documented, tested rollback plan that preserves
   records created after migration. Verify the GitHub commit, deployment alias
   and both database schema versions before announcing success.

If a row-level shared sales database is later needed to reduce cost, redesign
every table, foreign key, uniqueness constraint, ID lookup, search/index and
storage query first. For example, `UNIQUE(workspace_id, domain)`, composite
tenant-aware relationships and tests applying the tenant scope on every path
are prerequisites; a `workspace_id` column on the five main tables is not
enough. A pricing decision must not drive an unsafe shortcut.

## 3. Password change, forgotten password and account recovery

Until verified-identity recovery is implemented, the pilot uses its administrator's
secure secret-management workflow. The standalone `revora.hosted_credentials`
helper supports single-owner rotation with a salted PBKDF2 verifier and monotonic
generation, plus an optional **administrator-provisioned, one-time** recovery
token. This is not customer self-service identity recovery, and it never sends
passwords, reset links or email. The Show/Hide control remains only a local
browser convenience. Rotation and recovery require a separate
`REVORA_SESSION_SECRET` (a random, independent key, at least 32 bytes). Merely
changing a Vercel owner-password variable no longer resets an existing custom
database verifier. Never fall back to a disclosed bootstrap password on a
storage or verifier error.

**Before making in-app rotation available to customer data**, retire or restrict
direct access to obsolete Vercel deployments that still authenticate the old
environment password, including deployment URLs that are not the production
alias. Rotate exposed passwords/session credentials as appropriate; verify the
current and formerly served URLs actually reject old credentials. A production
alias switch alone does not prove immutable old deployments are inaccessible.

### Pilot administrator one-time recovery

Recovery is OFF by default. Only enable it for the known owner and exact Vercel
project/database, after independently verifying administration access:

1. Verify the deployment includes the tested, token-protected recovery route
   and the database supports explicit transactions. Confirm an independent
   production `REVORA_SESSION_SECRET` is already safely configured and that old
   deployment URLs cannot bypass new authentication.
2. Generate a fresh independently random token of at least 32 printable ASCII
   characters with a trusted private password manager (a 32-byte random
   URL-safe token is suitable). It must not equal the owner password, agent
   token or session secret. Do not use an existing password, send the token in
   chat/email, include it in source, paste it into a terminal that logs commands,
   or put it into a recovery URL.
3. In the verified Vercel project's Production environment variables, add
   `REVORA_RECOVERY_TOKEN` as a **sensitive, write-only** secret using the fresh
   token. Keep access restricted to the administrator and redeploy the tested
   version. The real app must treat a missing, invalid or consumed token as
   unavailable. Do not set this token in Preview or a shared test deployment.
4. If the account recovery page is available, the administrator enters the
   token and chosen new password directly into the first-party HTTPS form. It
   posts JSON to a same-origin, origin-checked endpoint; no recovery token or
   password may appear in a URL, response, analytics, log or audit payload.
   No MCP tool may recover the owner password. No email is sent.
5. Recovery compares the token in constant time, writes only a SHA-256 token
   digest receipt (unique across all prior tokens) and a new salted verifier,
   increments the credential generation, and atomically commits both records
   on the same DB connection. A duplicate, stale generation, or failed write
   cannot consume a token without changing credentials, and a successful token
   cannot be used again. The UI requires a fresh login; old cookie generations
   and the old password fail. Do not automatically retry ambiguous database
   failures: check whether the token was consumed and the new login works.
6. Verify the new login, old-password rejection and session invalidation, then
   remove `REVORA_RECOVERY_TOKEN` from Vercel and redeploy to close the recovery
   surface. Retain the digest receipts (not the raw token) so accidental
   reconfiguration of an old token cannot authorize a second reset. Remove the
   raw token from temporary private storage once it is consumed. Never restore
   a database snapshot that predates consumption while an old recovery token
   remains configured; revoke the token and rotate session credentials before
   restoring. A receipt status must not reveal the digest or other credentials.

If the database is corrupt/unavailable, recovery fails closed rather than
falling back to the old bootstrap password. A manual control-plane recovery
requires a secure backup, verified administration access and an explicit
maintenance window; no public self-service reset or silent verifier deletion
is supported. Rotating the session secret is mandatory if a controlled
administrator procedure resets the credential generation to zero. Recovery
involving customer data requires explicit owner approval, backup/restore
validation and a documented audit record.

Prefer a managed identity service with verified-email, MFA, recovery controls,
revocable sessions and audited callbacks, once its access, cost and terms are
approved. An alternative first-party implementation needs the following:

* Store password hashes using a maintained memory-hard password-hashing
  library (for example Argon2id), per-user random salt, and reviewed parameters.
  Use independent random session keys / opaque server sessions, never HMAC the
  session with a guessable password. The pilot's eight-character minimum is not
  a production hardening decision: require a production password policy,
  breached-password checks and MFA based on the agreed identity solution.
* Change password requires a fresh authenticated session and re-authentication
  with current password/MFA. Validate new credentials server-side, rate-limit
  failures across stateless instances, rotate/reset authentication state, revoke
  existing sessions and recovery tokens, and record an audit event. Do not put
  passwords, hashes, reset tokens or credential payloads into app/edge logs.
* The standalone `revora.hosted_auth_limits` helper implements a shared,
  atomic per-client budget to reserve an attempt **before** computing a costly
  password KDF: 15 attempts per 10-minute fixed window for each of login and
  Basic authentication, and 8 for recovery. Successful credential proof can
  refund exactly its own reservation, not earlier failures or a later window.
  Ordinary authenticated session-cookie requests and agent bearer requests
  must not spend this budget. When `VERCEL=1`, the helper trusts exactly one
  edge-overwritten `x-vercel-forwarded-for` IP and rejects an absent/ambiguous
  identity; it never accepts ordinary caller-supplied forwarding headers.
  Outside Vercel, use the trusted ASGI peer and ensure the web server itself
  does not rewrite the peer from untrusted proxy headers. Client digests are
  HMACed under the independent session secret, domain-separated by purpose,
  with one row per client/purpose, saturated counters and bounded pruning of
  rows older than two windows on subsequent requests. No raw IP, secret or
  forwarding header is stored; public outcomes contain only safe status and
  retry delay. Missing production identity/session key or unavailable storage
  fails closed. A local-only explicit fixture opt-out must never be set in a
  deployed customer app. Verify the limiter through the real Vercel entrypoint
  and schema before claiming it protected; a local test is not that proof.
* This single-client fixed-window limiter is not sufficient to characterize
  a market-ready identity system: distributed IP rotation, IPv6 rotation,
  near-boundary bursts, shared NAT, idle-row retention and deliberate resource
  exhaustion still need threat testing. It intentionally avoids an account-
  wide owner lockout, and does not impose a hard global row cap that could deny
  unrelated legitimate clients; expiry and bounded pruning control retention,
  not a distributed attack's instantaneous cardinality. Before opening
  customer signup, add approved edge abuse/traffic controls, bounded KDF
  concurrency, risk-based identity controls and MFA, while preserving safe
  owner recovery. Cap body length and use generic 429/retry responses without
  revealing account details. Test multiple instances, spoofed identity headers,
  shared networks/NAT, distributed abuse, limiter unavailability and safe owner
  recovery. Do not enable a paid edge plan or identity provider without owner
  approval.
* Request recovery only for a verified login identity; respond with the same
  message and status whether an account exists or not. Enforce per-account and
  per-client rate limits, CAPTCHA/abuse mitigation as appropriate, short TTL and
  cryptographically random, single-use purpose-bound tokens. Store only token
  digests. Confirm server-side ownership/expiry and consume atomically in the
  same transaction as the password update. A reused, expired or cross-account
  token must fail without changing credentials.
* Do not construct reset URLs from caller-supplied `Host` headers. Use a fixed
  allowlisted HTTPS origin, no tracking links, minimal referrer policy and no
  third-party scripts on recovery pages. Prevent tokens from appearing in
  proxy/request logs (e.g. a fragment received by the first-party page and
  submitted in a protected POST, not a query string). CSRF protection, secure
  cookies, session expiry and account-enumeration tests are mandatory.
* A reset email is a transactional identity-service message, not sales outreach.
  Choose and authorize that service before any transactional delivery is enabled.
  It must not share the sales sender or bypass the separate SENDING OFF gate.
  Without a verified identity/contact channel, do not send a reset message;
  offer a secure documented administrator recovery path instead.

Account security QA: invalid/cross-origin sessions, fixation, replay and
revocation; reused/expired recovery tokens; concurrent reset attempts; account
enumeration; password-change invalidation of sessions; role changes/revocation
while a session is active; no secret/PII in logs, JSON errors or telemetry.

## 4. P1 onboarding and analytics

Single-owner pilot improvement: `revora.hosted_analytics` derives progress and
real database counts without writes or external activity. It can be mounted as
owner-only `/api/onboarding` and `/api/analytics`. It is never an assurance that
all launch gates passed. A customer onboarding flow should additionally require
verified account identity, workspace name, role/invite setup, token setup/rotation,
data-source disclosure/versioned acceptance, an explicit draft-only education
screen, and a first researched lead and draft review. Mailbox and paid plan steps
remain disabled; do not tell customers they are configured when they are not.

Analytics semantics in the implemented helper:

* `drafts_created` is the count of retained outbox records, not a lifetime event
  counter. Deleted records disappear from that figure. `pending_review`,
  `approved` (only `approved_draft_only`) and `rejected` are current status
  counts. For a lifetime funnel, add immutable event IDs with campaign ID,
  revision ID, event time and deduplication for created/edited/approval events.
* `sent` counts records marked sent with `sent_at`; historical imports may
  contribute. `sent_without_timestamp` and `legacy_delivery_queue_records`
  expose ambiguous/unsafe legacy data separately. Hosted sending stays OFF,
  and these counts never trigger delivery.
* `replies` is unavailable (`null`) until there is reliable inbound ingestion
  and a campaign-attributed deduplicated provider message ledger, not zero.
* `meetings_booked` counts actual stored booked meetings at workspace level.
  Campaign attribution is unavailable (`null`) because a prospect may exist in
  more than one campaign. Do not multiply the same meeting across campaigns.
  Capture a nullable campaign attribution explicitly on future booked events
  and keep unknown-source meetings separate.
* Per-campaign rows are paginated and include empty campaigns. Unassigned
  outbox records have a separate count, so totals do not overstate campaign
  attribution. Metrics are private workspace data and must remain authorized.

## 5. Draft-only scheduler and later sending gate

The Vercel FastAPI functions are request-bound; an in-memory timer, daemon or
heartbeat inside the web handler is not a durable scheduler. Before enabling a
job service, verify its current plan limits, execution time, frequency and cost
with the provider and get the owner's approval for any paid feature.

Proposed persistent draft-only job tables:

* `jobs(id, workspace_id, kind, due_at_utc, state, attempts, idempotency_key,
  payload_ref, lease_until, next_attempt_at, result_ref)` with unique
  `(workspace_id, idempotency_key)`, bounded retry/backoff and a dead-letter state.
* `job_runs(id, job_id, started_at, ended_at, outcome, safe_error_code)` and
  workspace-level quota counters. Never include credentials, draft bodies or
  lead PII in operational logs.

A scheduler invocation must authenticate with a dedicated signed cron/service
credential (not an owner password or MCP agent token) and lease a bounded batch
of due jobs transactionally. Run only a fixed allowlist (e.g. discovery with an
authorized source, generating a **new pending-review draft**, checking for
outstanding work). Enforce workspace quotas and rate limits, check current job
revision before writing, and release leases on success/failure. Idempotency and
lease expiry prevent duplicate drafts on serverless retries. Pause controls,
audit history and failure messages are visible to the owner.

**No scheduler route may send, enqueue delivery, auto-approve, contact leads,
configure a mailbox or mark messages replied.** Until separately approved,
follow-ups are suggestions or new draft-only records. Future delivery requires
an explicit owner-controlled workspace setting, an independent global kill
switch that defaults OFF, a reviewed draft revision / recipient hash, verified
recipient and consent/legal checks, suppression list, bounded frequency, timezone
and provider settings, encrypted mailbox credentials, an outbox worker with
atomic claim and provider idempotency, authenticated inbound reply webhooks,
unsubscribe handling and a separate audit/reconciliation ledger. See the
dedicated sending design. No launch test should send a real prospect email.

## 6. P2 privacy, terms, limits and billing

The privacy/terms links and copy must reflect **actual** data collection, use,
processing locations, subprocessors, retention, deletion/export mechanisms,
security limitations, lawful-contact obligations and contact details. Before
opening customer signup, verify applicable jurisdiction and requirements with
the owner and appropriate legal review; do not imply certification or legal
compliance that has not been assessed. The public login page's terms links
must lead to published, versioned, owner-approved content; placeholder pages
should say they are draft rather than misleading users.

Implement server-side per-workspace quota checks and consumption counters for
prospect storage, discovery, model calls, import batch size and scheduled jobs.
Treat hard limits as a security and cost control, independent of billing. A
transactional reservation prevents concurrent requests from exceeding quotas;
measure actual usage and reconcile failures, retries and overage behavior.
Use preview/load tests to determine sensible limits. Do not charge, attach a
payment method, enable an external provider subscription or advertise pricing
until the owner explicitly approves pricing, limits, currency, billing terms
and the provider. The initial plan page can say billing not enabled, without a
fake price or invented usage allowance.

## 7. CI, redeploy verification and release checklist

1. On every PR, install the project's dev dependencies and run hosted tests
   against an isolated local fixture with the real v23 schema and Turso adapter.
   Include all `tests/test_hosted*.py` present on the branch, then the complete
   `python -m pytest -q` suite. Report skips, timeouts, fixtures and failed tests
   honestly; do not hide failures or rely only on a targeted regression run.
2. Run browser tests against a disposable local/preview DB: authenticated owner
   and agent roles, sign-in/out, mobile layout, Show/Hide, origin/CSRF validation,
   discovery errors, CSV adversarial input, dedup/CRUD, edit/approve/reject,
   status/health including injected DB failure, analytics and empty-state/error
   guidance. Disable real provider calls in CI by default; opt-in provider
   integration tests use approved credentials and real data only as needed.
3. Test concurrent imports, duplicate discoveries, agent token rejection,
   pagination/filter boundaries, no cross-workspace access (when tenant
   migration is introduced), and retry/idempotency for jobs. Confirm no sending
   route or delivery worker is reachable while the gate is OFF. For example, a
   draft approved for review is still never deliverable by hosted routes.
4. Build a Vercel preview from the Git commit using a separate disposable
   initialized Turso database. Verify schema versions, migration and rollback
   with realistic existing records. Run owner/agent authorization and session
   smoke tests, `/health` DB probe, and one complete draft-only workflow. Delete
   disposable test records only in the isolated DB after tests complete.
5. For the production alias, identify the exact Git commit deployed, verify
   `/health` and protected route 401/403 responses, test authenticated reads and
   MCP read-only status using securely injected dedicated test credentials.
   Do not create, edit, delete or send anything in customer production as a
   generic CI smoke test. Keep secrets out of command lines and stdout; use
   masked CI secret inputs, strict output redaction and restricted scopes.
   Redact failure payloads rather than printing arbitrary provider or login
   responses. A failing health check blocks release/promotion; record the
   deployed commit, preview verification, production check and rollback target.

The live pilot's existing deployment and the launch backlog are distinct.
Report which changes are coded, locally tested, preview-tested, deployed and
verified on the public production alias. Mark each gate complete only when its
own acceptance proof exists; a plan, a mock provider, or a successful local unit
test does not by itself fulfill the live acceptance test.
