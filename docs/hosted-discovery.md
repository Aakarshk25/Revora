# Hosted lead discovery (P0)

This pilot uses **Overture Maps Places**, an openly licensed business/place index, plus optional first-party public website enrichment. It searches locally on each authenticated owner request against a **configured, versioned city export**. It does not depend on an external ChatGPT research prompt, does not place calls or send email, and does not use a fake generated or hard-coded lead list. No sends, SMTP checks, or guessed addresses occur. Every candidate is explicitly unverified for deliverability until a separate verification step.

## Configuration and coverage

The initial test export covers Bengaluru (also recognized as Bangalore), based on the Overture release **2026-12-16.0**, downloaded 28 December 2026. In the bbox `77.44,12.83,77.78,13.15`, the official STAC + Parquet query returned 48,868 places with populated website and email arrays, including 582 dental-clinic listings. The installed private pilot export contains 98 matching city listings across several categories, including 32 dental listings. Restrict results to matching locality, non-closed records, official business website, explicitly published business mailbox (usually a generic address on the website's own domain; two business-branded public mailboxes independently appeared on official clinic pages), and records licensed under CDLA-Permissive-2.0. A local acceptance query on the actual export returned 20 unique dental businesses with 20 first-party website-confirmed contact emails, 20 source links, and 20 Overture listing IDs; no email was sent or tested for deliverability. Remove duplicates by website domain, email and normalized name. These restrictions intentionally exclude some legitimate businesses; no result is fabricated to fill a quota.

Deploy with `REVORA_DISCOVERY_CATALOG_JSON` (a small UTF-8 JSON snapshot kept as a secret in Vercel Production environment variables), **or** `REVORA_DISCOVERY_CATALOG_PATH` (server-side packaged JSON path). The path must be an administrator-controlled deployment setting, never submitted by a web client. Do not commit the actual prospect data, credentials or configured catalogue contents to a public source repository. The pilot accepts at most 5,000 records and 2 MB; Vercel has its own lower environment-variable limits, so keep a pilot snapshot comfortably under the configured limit. Larger catalogs should be loaded into a dedicated indexed private data store or appropriately licensed query service in a later deployment, not downloaded in a serverless web request.

Example format (illustrative values only, not actual leads):

```json
{
  "format": "revora-overture-v1",
  "release": "2026-12-16.0",
  "records": [{
    "name": "Illustrative Dental",
    "city": "Bengaluru",
    "category": "dental_clinic",
    "website": "https://sample-clinic.example.org/",
    "email": "info@sample-clinic.example.org",
    "listing_id": "00000000-0000-4000-8000-000000000001",
    "listing_url": "https://explore.overturemaps.org/",
    "source_dataset": "meta",
    "license": "CDLA-Permissive-2.0",
    "email_evidence": "published_listing"
  }]
}
```

For a first-party corroborated address, include `email_source_url` pointing to the actual website page containing the email and `email_evidence` = `website_confirmed`. A listing-only email retains the listing source and must not be labeled website-confirmed. Business contact details can change independently of dataset freshness. The user sees the original listing GERS ID, snapshot release and source links. GERS IDs may be looked up at the official [Overture Explorer](https://explore.overturemaps.org/), and Meta-source record URLs use the public Facebook page ID from Overture's source record (see [GERS tutorial](https://docs.overturemaps.org/blog/2025/06/25/getting-started-gers/)). Listing IDs and source links support checking each result, not promises of business validity or a deliverable mailbox.

## Refresh / cities

Download a city snapshot offline using the official [Overture Python client](https://docs.overturemaps.org/getting-data/overturemaps-py/), or [DuckDB query guide](https://docs.overturemaps.org/getting-data/duckdb/). Pick the city bounding box from the official Overture Explorer and query the desired release Places dataset (2026-12-16.0 example):

```bash
uvx overturemaps download --release=2026-12-16.0 \
  --bbox=77.44,12.83,77.78,13.15 --type=place -f geojsonseq -o bengaluru.geojsonseq
```

Normalize each feature's `names.primary`, `addresses[].locality`, `basic_category`, `websites`, `emails`, `id` and `sources` into the JSON structure above. Include only explicitly licensed `CDLA-Permissive-2.0` records. Keep source attribution and exact source identifier, prefer business-domain role addresses, and omit personally named contacts, inferred addresses and social links as websites. When the source is Meta, use the numeric Meta source `record_id` to create `https://www.facebook.com/<record_id>`. Otherwise preserve the original source URL/identifier. Record snapshot date and modifications and maintain the required license. Append catalogues for additional covered cities; unsupported cities return an explicit unsupported coverage message rather than pretend to search globally. The `ListingProvider` protocol allows additional appropriately licensed providers.

## Source, licence and cost

- Data from Overture Maps Foundation Places release, see [official attribution and licensing](https://docs.overturemaps.org/attribution/) and [Places schema](https://docs.overturemaps.org/schema/reference/places/place/). The included seed is filtered, transformed, deduplicated, and optionally independently website-corroborated. Source dataset: Meta via Overture; [CDLA Permissive 2.0](https://cdla.dev/permissive-2-0/) (license text). Display the license link and source attribution wherever results are shown and preserve them on export. Apache-licensed Foursquare-source rows are intentionally excluded by this pilot to avoid silently dropping required NOTICE obligations.
- Overture's cloud-hosted raw data is available free and does not require a listings API key ([official quickstart](https://docs.overturemaps.org/getting-data/)). Offline extraction avoids adding pyarrow/DuckDB native binaries or long running downloads to Vercel requests.
- The commercial Foursquare Places API is intentionally **not** used for lead generation: its [PAYG EULA](https://foursquare.com/legal/terms/apilicenseagreement/) §2.5.4 prohibits contacting listed businesses as prospective customers. Its separate open dataset is not the commercial API.
- [Google Places API policy](https://developers.google.com/maps/documentation/places/web-service/policies) restricts storing Places content; [Brave Search API terms](https://api-dashboard.search.brave.com/terms-of-service) prohibit creating a persistent search result database without suitable rights. Neither is used to persist CRM leads. An independently licensed service could be configured via a future provider.

## Safety and testing

Discovery is owner-initiated and read-only; saving requires a separate owner action, with company and contact duplicate checks. All public website enrichment is optional, bounded at 24 candidates / four concurrent / 14 seconds total. It obeys robots.txt, fetches only the listed site and at most one same-domain contact link, refuses offsite redirects, uses the existing DNS-pinned public HTTP transport, and limits response sizes. It never follows links to localhost/private networks, never sends to listed businesses, and never examines content behind sign-in. Do not use public provider data to represent consent or email deliverability. No auto-filling of a missing email address.

`pytest -q tests/test_hosted_discovery.py` exercises deterministic 20-lead query, dedupe, malformed catalog, missing/unsupported city, source evidence, public URL boundary, robots exclusion, contact enrichment and private redirect refusal. Fixture tests use synthetic names and mock network transport only; the configured Bengaluru export must separately be tested on the deployed owner route. An honest partial result is always preferable to fabricated completion.
