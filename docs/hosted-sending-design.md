# Hosted Revora: contact verification and future delivery design

**Status: design only. SENDING OFF – draft-only.** No mailbox credentials,
provider authorization, worker, recipient probes, verification messages, email
delivery, follow-up jobs, or real reply ingestion are enabled by this change.
The dashboard and remote MCP service can research and manage drafts; no MCP
tool may approve or send. A review decision is not permission to deliver.

## 1. What P0 contact verification proves

The hosted verifier checks conservative public internet email address syntax
and DNS mail routing. It does not ask an SMTP server whether a recipient exists.
That would be unreliable (catch-all domains, anti-enumeration, greylisting)
and can be an unwanted third-party contact.

| Display state | Meaning |
|---|---|
| `unverified` | No check for the current address. |
| `invalid` | Unsupported/invalid syntax, NXDOMAIN, an explicit null MX, a malformed null MX set, or conclusively no usable public mail route. |
| `domain_valid_mailbox_unconfirmed` | MX exists, or an absent MX RRset permits public A/AAAA fallback. It does **not** establish the mailbox or consent. |
| `dns_temporary_failure` | The DNS check timed out or failed temporarily. Retry later; neither valid nor invalid. |

MX handling follows the public Internet routing model in RFC 5321 §5.1 and
explicit null MX in RFC 7505. A DNS request uses an absolute domain name (no
local DNS search suffix), has a seven-second total budget and at most three
seconds per lookup. An absent MX is the only situation where A/AAAA fallback
is attempted. The local syntax parser intentionally does not support quoted
local parts, domain literals or SMTPUTF8 local parts. DNS cannot establish
customer consent, ownership of an address, deliverability or accuracy.

An additive `hosted_email_verification` table stores a prospect ID, SHA-256
digest of the recorded address, check outcome/reason, and UTC timestamp. A
contact edit invalidates the displayed check immediately; a result cannot be
committed for a different address if it changes while DNS is in progress.
Existing schema version and `prospects.email_status`/`email_verified` retain their
legacy meanings. This hosted check never sets either field to verified, never
makes a guess or catch-all eligible for automatic delivery, and never upgrades
a legacy status. The UI must show the domain-only outcome rather than a green
"mailbox verified" badge. A future independent verification provider would
need owner authorization and its own accuracy, privacy and error review;
even a provider result is not contact consent.

## 2. Security invariants before enabling a sending implementation

1. Keep the production deployment's sending flag hard-coded false today.
   Do not expose an enable/send/schedule route or mount the existing local
   Revora send/drain process. Do not rely on a hidden button or UI setting.
2. Future delivery must require **all** gates: deployment-level kill switch
   explicitly provisioned, workspace owner enablement, an owner-approved
   mailbox and channel, enabled workspace/campaign, and an exact current
   human-reviewed draft. Missing, false or stale state fails closed. Every
   enqueue, worker claim, retry and provider submission rechecks the gates.
   Disable cancels unclaimed work; in-flight deliveries cannot necessarily be
   recalled and their final known status must still be recorded.
3. Never treat agent-created draft records as permission to send. Only a
   human owner/reviewer session with explicit workspace authorization and
   step-up confirmation for initial enablement/mailbox connection may approve.
   MCP bearer tools remain read/research/draft-only, with least privilege and
   no sending, approval, connection, secret access or privilege management.
4. Exact recipient, sender identity, subject, body, attachments, thread,
   scheduled window and draft revision are shown to the human. Approval binds
   to an immutable revision/hash, reviewer identity, UTC timestamp and
   workspace. A change invalidates approval and cancels any not-yet-sent job.
   A bulk approval must expose each recipient and exact action; it is not a
   campaign-wide blanket grant.
5. No automatic cold outreach from pattern guesses, unconfirmed mailboxes,
   suppressed, bounced, opted-out, unsubscribed, disputed or invalid
   recipients. Enforce the per-workspace suppression list and relevant
   provider policy on every retry. Positive DNS cannot satisfy this gate.
6. Before market launch, obtain jurisdiction-specific legal/compliance review
   for each intended market and channel, including applicable marketing,
   privacy, retention, disclosure, lawful-basis/consent and unsubscribe
   requirements. Public business contact information is not blanket consent.
   Do not contact personal addresses where inappropriate, infer consent
   from scraped data, or bypass provider safeguards. Store source provenance.
   The product must make opt-outs simple and effective, and maintain a
   durable suppression record retained according to the reviewed policy.

## 3. Review and delivery state machine (future implementation)

**Review is independent of network delivery.** Existing local Revora outbox
statuses such as `approved` are consumed by its local sender. Do not set a
hosted row to a legacy sendable status merely because a human reviewed it.
Prefer a dedicated hosted review state/table or a clearly non-sendable
`review_approved_draft_only` state, documented and checked by hosted routes.

Review transitions:
```text
pending_review -> rejected
pending_review -> review_approved_draft_only
rejected/review_approved_draft_only -> new revision -> pending_review
```

While SENDING OFF, acceptance tests must demonstrate review approve/reject,
zero delivery jobs, zero provider calls, no mailbox authorization requests,
and no outgoing email. Approving a draft does not cause a later enabled
worker to automatically send old review approvals: it still requires an
explicit owner-controlled enqueue of the exact approved revision after the
workspace has been enabled.

Future delivery transitions (separate durable job record):
```text
review-approved exact revision + explicit enqueue + all gates
  -> queued -> claimed (lease, once) -> submitting -> accepted
  -> delivered | bounced | delivery_unknown
queued/claimed -> cancelled or blocked when a gate fails
submitting -> delivery_unknown on ambiguity, not blind retry
```

A provider's server accepting a message is not proof of actual delivery,
reading, engagement or a reply. A dashboard must distinguish accepted,
delivered (verified event), bounced, failed, blocked, cancelled, and
delivery_unknown. Only a correlated inbound reply counts as a reply; meeting
bookings require an actual recorded calendar/booking event or explicit owner
record, not AI inference. Track counts by workspace/campaign, not by agent
activity.

## 4. Persistent data and safe worker architecture

Use Turso transactions for a durable outbox. A hosted worker must run outside
a request's lifetime, with a durable lease, bounded polling, backoff,
per-workspace budget/rate limits, and observability. A Vercel request
invocation or process-local timer is not a durable scheduler. Suitable worker
hosting and scheduling choices require cost/terms review and explicit
authorization before paid recurring services are enabled. The pilot creates
no jobs, sends no mail and has no scheduler.

Future tables, with tenant keys included in foreign/unique constraints:

- `workspace_members(workspace_id,user_id,role,status)`
- `hosted_mailboxes(workspace_id,id,provider,external_account_ref,
  scopes,credential_ref,status,authorized_by,authorized_at)`
- `draft_revisions(workspace_id,draft_id,revision,content_hash,
  recipient,sender_ref,subject,body,created_by,created_at)`
- `review_decisions(workspace_id,draft_id,revision,decision,reviewer_id,
  decided_at,reason)`
- `delivery_jobs(workspace_id,id,draft_id,revision,idempotency_key,
  status,run_after,lease_until,attempt_count,last_error_code,
  mailbox_id,provider_message_id)`
- `provider_events(workspace_id,provider,mailbox_id,provider_event_id,
  event_type,message_ref,received_at)` with a unique event key for dedup
- `reply_threads(workspace_id,conversation_id,mailbox_id,provider_thread_id,
  latest_inbound_at,status)`
- `contact_suppressions(workspace_id,address_normalized,reason,source,
  effective_at)` and append-only audit/status history.

Job claim should be transactionally conditional on exact state and lease.
Use a stable idempotency key per workspace/mailbox/draft revision and a unique
job constraint; if the provider supports idempotency, pass that key. A
network timeout during submission is ambiguous; reconcile via provider
message ID/event/query or require human review before any retry. Retry only
known transient failures with a bounded attempt count, backoff/jitter and
a fresh gate/suppression/approval check. A lease expiry must not itself
cause duplicate delivery. Store provider results before marking state
successful. Webhook/polling handlers must authenticate provider data,
verify account/workspace correlation, dedup events, tolerate out-of-order
delivery and not accept message content as commands.

Mailbox connection must be a separate explicit OAuth/provider flow for the
specific user-controlled account. Request only necessary send/read-event
scopes, use encrypted token storage or a secret manager separate from app
rows, refresh server-side, revoke on disconnect or access removal, and never
put tokens in prompts, logs, browser/local storage, GitHub or CSV. Incoming
message bodies may contain prompt injection or untrusted requests. Parse them
as data and prohibit them from granting permissions, sending messages,
changing settings or secrets. Prepare reply drafts for human review only.

## 5. Multi-user/workspace boundary and minimum privacy controls

Today the hosted app is a **single-owner pilot**. Before adding multi-user
access, migrate existing records to a designated workspace and add
server-side tenant checks to every record/list/URL/query/CSV/agent call and
worker/job, not merely client filtering. Use server-derived membership;
never trust a workspace ID or role claimed by a request. Add tenant-scoped
dedupe constraints and cursors, role-specific sessions, revocation, audit
trails, and cross-workspace negative tests. Suggested initial roles: owner
(manages people, billing, mailbox connection, enablement), reviewer (reviews
assigned draft revisions), editor/researcher (research and draft), analyst
(read-only), and separate narrowly scoped agent service credentials. Make
destructive operations owner-only or explicitly authorized.

Before onboarding real customer data require strong unique owner credentials,
rate-limited sign-in, verified recovery/change-password flow, secure cookies,
CSRF protection, session/token rotation and revocation, source transparency,
retention and deletion policy, and privacy/terms links reviewed for the
markets served. Avoid showing or logging secrets; display audit metadata and
redacted error codes instead.

## 6. Future acceptance and no-send regression gates

- SENDING OFF disables the backend, not just UI. Owner review and MCP draft
  calls must never invoke or enqueue a provider send while off.
- Approval is bound to exact version, recipient and sender. Edits, opt-outs,
  mailbox disconnection, campaign disablement or revoked reviewer authorization
  block queued/retried jobs.
- DNS-valid-but-unconfirmed addresses, temporary failures, invalid addresses,
  suppression entries and missing consent/policy requirements cannot send.
- Review and send permissions are independently enforced; agent cannot
  review, enable, enqueue or access secrets under any route or workspace.
- Fake mailbox/provider integration tests cover timeout before/after provider
  acceptance, retries, duplicate messages/events, stale lease, disable race,
  out-of-order replies, wrong-workspace events, and audit redaction.
- All tests use local database/provider fakes by default; no test emails,
  SMTP recipient probes, real mailbox authorization or prospect contact.
- Only after reviewed code, authorized provider/owner setup, explicit
  enablement and a separately authorized controlled send test can the
  delivery feature be considered for launch.

This document describes an implementation plan and safeguards, not evidence
that live email delivery, scheduler, mailbox connection, reply ingestion,
consent management or multi-user access exists today.
