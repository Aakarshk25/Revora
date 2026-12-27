# Revora pilot launch checklist

The current project is a **single-owner, prelaunch, draft-only workspace**. No automatic sending, mailbox integration, customer signup, or paid billing is enabled. Do not interpret a draft-only approval or a DNS check as permission to contact a prospect.

## P0

| Requirement | Status |
|---|---|
| Built-in discovery | Implemented: owner-triggered, openly licensed Overture Places catalog, Bengaluru initial coverage; business website, publicly listed email and original source link saved. Unsupported cities and insufficient results are reported honestly. |
| Agent activity | Implemented: token configuration, recent last seen/action/success, redacted rejected-token/failure information and audit history. A recent stateless tool call is not a persistent socket. |
| Database health | Implemented: public read-only readiness probe checks actual Turso schema and measures latency; owner status includes last tracked write. |
| GitHub reproducibility | Hosted code and deployment docs in main; Vercel production configured through Git. Credentials and the privately configured listings catalog are kept outside Git. |
| Contact verification | Implemented: public DNS syntax/routing check, stale-address invalidation; domain-valid still means mailbox unconfirmed. No SMTP probes, no send. |
| Future delivery path | Designed in [gated sending design](hosted-sending-design.md); not enabled. Human review, exact-revision approval, suppression/consent, mailbox authorization, delivery and reply tracking must be implemented and tested before enabling. |

## P1

- CRM: CSV import/export, bulk add, search/filter/sort, pagination, duplicate detection, guarded edit/delete, phone and WhatsApp fields, draft status/history and source-based draft generation. No claim of WhatsApp registration or permission to message.
- Account: show/hide, change password with independent session key and salted verifier, single-use administrator recovery when a separate Vercel secret is configured. Email-based recovery is **not** available. Bounded authentication attempt windows use hashed client identity from the trusted Vercel edge and never log raw IP addresses, credentials or token values.
- Analytics: retained draft counts, pending, draft-only approvals/rejections, real recorded historical sends/meetings when present; unsupported response and attributable-meeting metrics are unavailable, not invented.
- Review reminders: owner-created and bounded, daily heartbeat marks review tasks due; owner can run the check manually. No delivery or automated outreach.
- Tenant isolation and roles: tested standalone foundation, **not mounted in the current single-owner deployment**. Provision isolated per-customer databases, durable identity/memberships, route-level enforcement and migration tests before customer onboarding.

## P2

- Responsive layouts, loading/error/empty states, onboarding checklist and redacted agent audit.
- Hosted regression and browser acceptance workflow plus public production smoke test checks the Git revision and rejects anonymous data requests.
- Pricing/billing remains off until the owner approves; no plan upgrades or paid subscriptions have been activated. Pilot load caps include 20 discovery leads per query, 100 CSV rows per import, 2,000 rows per export, 20 review reminders per scheduler tick, and bounded audit history.

## Release gates

The pilot still needs the owner to rotate any previously shared test password; email recovery/real multi-user signup, commercial hosting, customer terms/privacy review, and compliant sending/reply infrastructure must be completed before customer launch. [Vercel's Hobby plan is personal/noncommercial](https://vercel.com/legal/terms). Catalog coverage is deliberately scoped; add more city exports or a properly licensed provider before claiming global discovery.
