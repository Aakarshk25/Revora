# Revora + n8n: Avenqeo draft-only sales automation

Two importable n8n JSON examples, both **inactive** by default. Choose one:
- `revora-avenqeo-n8n-direct.json`: n8n triggers a Revora event and advances its durable checkpoints; Revora remains the source of truth.
- `revora-avenqeo-n8n-temporal.json`: n8n starts a durable Temporal workflow through the authenticated bridge. Temporal performs processing; Revora stores events and records. Do not run both scheduling modes for the same campaign.

## Configure before running
1. Import the JSON into an authorised private n8n workspace. Replace `REPLACE_WITH_REVORA_CAMPAIGN_ID` in the Prepare node with the existing campaign ID shown by Revora. The default scope is Bengaluru salons, maximum five leads, one daily key in Asia/Kolkata.
2. Direct mode: in **Credentials**, create generic HTTP Header Auth with header name `Authorization` and value `Bearer <your Revora agent token>`. Select the credential in the Enqueue and Process nodes. Do not paste tokens into node JSON, URLs, chat, Git or exported workflow files. The existing agent token cannot approve or send. Restrict workspace access and rotate the token if exposed.
3. Temporal mode: deploy the separate Temporal worker and authenticated bridge first, set its private TLS base URL, and select its distinct bearer credential in the bridge node. n8n must not hold the Revora agent token in this mode.
4. Run manually, check Revora's Automation run status/counters and Drafts. A successful run means drafts were created or duplicates skipped, not emails sent. A same-day rerun reuses its event key. If interrupted, run again to resume; the bounded checkpoint loop will fail visibly rather than send or spin indefinitely. Keep sending OFF.
5. Only publish the scheduled workflow when the manual run, account scope, data sources, and duplicates are verified. Both templates use a 10:00 AM IST daily trigger, off by default.

**Consent and delivery**: public listing email evidence does not establish permission or mailbox existence. No Gmail/SMTP send node is included. Use the company's authenticated Gmail only for eligible, consented/explicitly invited communications after a human reviews the exact recipient and draft; separate future sending worker/approval interface required. A Google browser sign-in alone does not grant n8n Gmail OAuth. Never store a Gmail password in n8n. Configure official OAuth via n8n credentials only after confirming the named Google account and scopes, with user approval.

**Deployment**: Vercel serves stateless Revora API functions, not long-running Temporal workers. Temporal requires a reachable service and persistent worker/bridge. Use n8n internally for connector automation; verify n8n's current licensing for commercial/external workflows before exposing the builder to customers. No paid infrastructure is assumed.

## Local checks
`node test_workflows.mjs` validates node references, safe credential placeholders, inactive defaults, bounded loops and fail-closed response guards. It exercises code nodes using mocked backend responses (not a substitute for a real n8n execution). Any live n8n run requires configured credentials, a compatible n8n environment, and deployed Revora event routes.

Official documentation: https://docs.n8n.io/build/manage-workflows/export-and-import/ · https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.httprequest/ · https://docs.temporal.io/workflows · https://support.google.com/mail/answer/16734397
