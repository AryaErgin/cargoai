# CargoAI

CargoAI is an experimental alpha for extracting structured shipment details from freight requests. It supports Spot RFQs and Freight Tender lane entries using GPT-6 Luna with OpenAI Structured Outputs. Extracted information must be reviewed before operational use.

The three-minute Turkish sales demo starts with `.\start-sales-demo.ps1` and uses its own synthetic SQLite database. [Sunum akışı ve örnek fiyatlar](docs/demo-script.md)

## Current benchmark results

- Spot development: **260/260 fields (100.00%)**
- Public validation: **635/650 fields (97.69%)** (latest measured)
- Real company tender: **112/112 fields (100.00%)**, identical across three runs

## Project structure

```text
app/          Spot and tender parser modules
api/          FastAPI backend
frontend/     Next.js web interface
evaluation/   Benchmark evaluators
schemas/      Structured output schemas
data/         Benchmark datasets
database/     Multi-tenant storage and repositories
migrations/   Alembic database migrations
pricing/      Deterministic ocean-FCL quote engine
```

## Setup

Create and activate a Python virtual environment, then install backend dependencies:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

Create a root `.env` file with your OpenAI API key and local frontend origin:

```text
OPENAI_API_KEY=your_api_key_here
CARGOAI_FRONTEND_ORIGIN=http://localhost:3000
DATABASE_URL=sqlite:///./cargoai.db
```

Keep API keys private; never commit them to Git. The frontend uses `NEXT_PUBLIC_API_BASE_URL` in `frontend/.env.local`:

```text
NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8000
```

Start the backend from the repository root:

```bash
python -m uvicorn api.main:app --reload --host 127.0.0.1 --port 8000 --no-proxy-headers --no-access-log
```

In a second terminal, start the frontend:

```bash
cd frontend
npm install
npm run dev
```

Open the frontend at [http://localhost:3000](http://localhost:3000). The backend is at [http://127.0.0.1:8000](http://127.0.0.1:8000), with the health endpoint at `/health`.

## API

- `POST /parse/spot` — extract fields from a Spot RFQ
- `POST /parse/tender` — extract fields from a Freight Tender

Both routes call the LLM, so they need a tenant: in pilot mode a signed-in session (401 without it), otherwise the local demo tenant (loopback + `CARGOAI_LOCAL_DEMO=1`). That tenant's LLM usage must be ON (otherwise 409 `LLM_DISABLED`, see "LLM usage per company") and each call counts against its daily LLM budget. The demo processes submitted text for extraction and does not persist it. Spot extraction now opens an editable shipment review form and can calculate a deterministic quote in explicitly configured local demo mode. Booking, tracking, customs automation, and Excel upload are not available.

## Database

CargoAI uses one shared multi-tenant database. New logistics companies do not receive separate codebases or databases by default. Rates, suppliers, aliases, customers, pricing rules, and import mappings are scoped by `tenant_id`; locations, equipment types, and charge types can be shared. Tenant-scoped repositories and composite ownership foreign keys prevent cross-tenant business references. Database connections are lazy, so existing parsing does not require database setup.

For local development, set `DATABASE_URL=sqlite:///./cargoai.db`. Production targets PostgreSQL using `DATABASE_URL=postgresql+psycopg://user:password@host:5432/cargoai`. Never commit database files or credentials.

For PostgreSQL backups, isolated restores, erasure replay and request logs, see the [recovery runbook](docs/postgres-recovery.md).

Apply migrations, then optionally load synthetic demo values:

```bash
alembic upgrade head
python -m database.seed
```

For future model changes, generate and review a migration before applying it:

```bash
alembic revision --autogenerate -m "..."
```

Rates and charges retain separate historical versions. Use `create_rate_sheet_version` to copy a sheet with new rate/charge IDs; existing quote lines retain their original references and stored amounts. Repository methods flush changes; callers commit or roll back their unit of work. Privileged direct SQL is outside the tenant service boundary. There is no public database CRUD API; `GET /health/db` reports connectivity only.

Future onboarding: create tenant → import rates → map columns once → save import profile → configure pricing → start quoting. Import profiles support reusable mappings; import execution is not implemented.

Run local tests without sending RFQs to the API:

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q
cd frontend
npm test -- --run
```

## Pricing engine

Structured RFQ → location/equipment resolver → rate selector → charge calculator → FX conversion → pricing rules → quote.

The engine is shared across tenants; rates, FX, and pricing rules are company-specific tenant data. V1 supports `OCEAN_FCL`, `20GP`/`40GP`/`40HC`, and per-container, per-shipment, flat, and explicitly configured percentage charges. It uses Decimal arithmetic with high-precision intermediates and two-decimal `ROUND_HALF_UP` monetary results. Buy total sums rounded mandatory charge lines; optional charges are reported separately. There are no LLM, carrier, or live FX calls in pricing.

Rates rank by exact/exact → exact/group → group/exact → group/group, then priority, narrower effective validity, later validity start, higher sheet version, and newest rate creation time. Unresolved ties fail. Rules rank by customer, lane, and equipment specificity, then priority. One primary markup, one minimum-margin floor, and one discount may apply; competing ties fail. Discount is a percentage of sell after markup/minimum-margin. Margin percent is final margin divided by sell total.

FX requires one direct stored tenant rate valid on the effective date; identical currencies explicitly use 1. Missing or overlapping FX fails. Percentage-charge bases must be stored as `FREIGHT_SUBTOTAL` or `BUY_SUBTOTAL`, excluding percentage charges themselves. Fixed markup and minimum margin require an explicit currency. V1 rejects dangerous goods because the rate schema has no DG qualification.

Apply the new migration and rerun the demo seed to add synthetic FX examples:

```bash
alembic upgrade head
python -m database.seed
```

Local demo endpoint: `POST /quote/spot`. Legacy structured RFQs remain supported; reviewed shipment IDs are preferred. Example legacy body:

```json
{
  "tenant_id": "<tenant UUID>",
  "rfq": {
    "origin": "Shanghai",
    "destination": "Ambarli",
    "container_type": "40HC",
    "container_count": 2,
    "dangerous_goods": false
  },
  "effective_date": "2026-10-15",
  "requested_currency": "USD",
  "persist": false
}
```

The engine calculates buy **3165.00 USD**, markup **379.80 USD**, and sell **3544.80 USD**. The HTTP response exposes customer sell amounts only. Buy costs, supplier details, and rule/markup metadata remain in internal engine results and historical audit snapshots. `persist` defaults to false; explicit persistence retains original rate/charge references. No authenticated internal user exists yet, so rate administration HTTP routes are disabled (403).

## Local RFQ-to-pricing workflow

There is no authentication. Pricing and lookups fail closed unless `CARGOAI_LOCAL_DEMO=1` and `CARGOAI_DEMO_TENANT_ID` identifies the active seeded `demo-forwarder`. A caller-supplied tenant ID cannot change access. The API requires a loopback client and host, rejects forwarded headers and non-local browser origins, and must run directly on loopback. Keep demo mode disabled for online deployments until authenticated company access and internal roles are implemented. There is no browser shared secret; `OPENAI_API_KEY` and `DATABASE_URL` remain backend-only.

Exact Windows PowerShell startup from the repository root (first stop any running backend with Ctrl+C):

```powershell
. .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
$env:DATABASE_URL = "sqlite:///./cargoai.db"
python -m alembic upgrade head
python -m database.seed
# Copy tenant_id printed by the seed command:
$env:CARGOAI_DEMO_TENANT_ID = "<seeded tenant UUID>"
$env:CARGOAI_LOCAL_DEMO = "1"
python -m uvicorn api.main:app --reload --host 127.0.0.1 --port 8000 --no-proxy-headers --no-access-log
```

In another PowerShell terminal:

```powershell
cd frontend
# frontend/.env.local: NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8000
npm install
npm run dev -- --hostname 127.0.0.1
```

Open `http://localhost:3000`. Paste a synthetic RFQ, extract, review the origin/destination, equipment, positive whole-number quantity, pricing date, currency, DG status and optional customer/incoterm, then calculate. Use pricing date **2026-10-15** for the October demo. Dates outside stored validity are rejected; expired rates never roll forward. Unknown DG status remains unknown and blocks calculation until confirmed. V1 rejects DG and equipment outside 20GP/40GP/40HC.

`GET /quote/lookups` returns shared canonical locations, supported equipment, and active customers scoped to the configured company. `GET /quote/lookups/resolve?kind=location&value=Shanghai` (or `kind=equipment`) reuses exact canonical/alias resolution with private aliases taking precedence over shared aliases. Ambiguity returns 409 and requires user selection; no fuzzy match is selected. Unknown extracted values remain visible.

Reviewed `POST /quote/spot` body (no tenant ID needed):

```json
{
  "origin_location_id": "<location UUID>",
  "destination_location_id": "<location UUID>",
  "equipment_type_id": "<equipment UUID>",
  "container_count": 3,
  "effective_date": "2026-10-15",
  "requested_currency": "USD",
  "dangerous_goods": false,
  "customer_id": null,
  "incoterm": "FOB"
}
```

Customer-facing charges allocate the engine's final sell total proportionally across its included charge lines, with the final line absorbing cent rounding. This is display allocation only; the engine arithmetic, charge bases, FX and rate/rule precedence are unchanged. Supplier amounts are never returned to this unauthenticated browser. The quote shows synthetic-demo labeling, selected rate reference and intersected sheet/rate validity. Editing any reviewed field clears the quote and invalidates pending responses; calculating never calls extraction again.

Offline verification (mocked extraction; no RFQs sent to OpenAI):

```powershell
. .\.venv\Scripts\Activate.ps1
# Tests mock extraction. If no backend key is configured, use a dummy key:
$env:OPENAI_API_KEY = "offline-test-placeholder"
python -m pytest tests -q
cd frontend
npm test -- --run
npx tsc --noEmit
npm run build
```

Backend tests use migrated temporary SQLite databases and seed rates. Tests cover the full mocked extraction → exact resolution → quote flow, quantity validation, unavailable/expired rates, missing FX, ambiguous references/rates, unsupported equipment/DG, company isolation and local-only access. Frontend tests cover review, explicit DG confirmation, calculation without re-extraction, errors and stale-response invalidation.

| Containers | Internal buy USD | Customer sell USD |
| --- | ---: | ---: |
| 1 | 1605.00 | 1797.60 |
| 2 | 3165.00 | 3544.80 |
| 3 | 4725.00 | 5292.00 |
| 10 | 15645.00 | 17522.40 |

## Commercial rates and commitments

Supplier `Rate` records distinguish short-term `SPOT` market rates from negotiated `CONTRACT` rates. Customer-facing `Quote` records also support `CUSTOMER_FIXED`: a forwarder's fixed sell-price commitment to a named tenant-owned customer, never a supplier buy rate. Supplier `valid_from`/`valid_to` and customer `quote_valid_from`/`quote_valid_until` remain independent; a customer commitment can outlast its original supplier rate without extending buy-rate eligibility. The legacy `Quote.valid_until` remains a compatibility alias.

Lanes are directional: China → Türkiye does not imply Türkiye → China. Stored supplier/market rates are the price source of truth; CargoAI does not derive market freight prices from geographic distance. Optional market, capacity, service-frequency, and disruption notes are stored but do not affect current pricing.

Industry-input cadence estimates are operational guidance only: ocean often weeks to about 3 months (special agreements about 6 months); international road weekly/monthly (special annual contracts); air daily/weekly. Rail is a future separate model. Explicit stored validity dates always win; there is no automatic cadence-based expiry.

A forwarder committing a 6- or 12-month customer price while buying at shorter market intervals takes market risk. Future analytics may use historical rates, disruptions, capacity, service frequency, trade imbalance, seasonality, and geopolitical events. Forecasting/risk pricing remains unimplemented and separate from deterministic pricing. See [commercial model details](docs/commercial-rate-model.md).

## Rate management

Internal/dev manual endpoints under `/admin/rates` manage tenant-scoped ocean FCL sheets, directional lanes, charges and versioned replacements. Lifecycle: **DRAFT → ACTIVE → EXPIRED → ARCHIVED**. Historical economics are never silently overwritten or deleted; quotes keep their exact original rate/charge references. Descriptive/status edits are audited, and economic changes create successor IDs with structured diffs. Overlap warnings and duplicate/ambiguity checks reuse existing pricing rules.

Every rate-management service request explicitly requires `tenant_id`. HTTP administration is blocked until authenticated internal access is implemented; service-level workflows and tests remain available. No frontend rate UI or file ingestion exists. Future Excel/CSV imports will use the same validation and service layer rather than bypassing business rules. See [API, versioning and import contract](docs/rate-management.md).

## Reviewing carrier replies locally

Run the migrations and demo seed above. Set `CARGOAI_DEMO_TENANT_ID` to the `tenant_id` printed by the seed. For operator access set `CARGOAI_LOCAL_INTERNAL_OPERATOR=1` in the backend environment and restart the loopback server. Open `http://localhost:3000/internal/sourcing`. The operator API checks the local connection and the active `demo-forwarder` tenant.

Start sourcing for a shipment without a usable stored rate. Export an approved RFQ and mark it sent after sending it yourself. Import the carrier's reply as an EML or paste its text. An RFQ reference or reply header can match the message automatically. Assign an unmatched or ambiguous reply to its RFQ in the queue. Select **Extract** to send the reply text and limited lane context to the configured OpenAI model. The operator can also enter charges manually.

Check the evidence, amount, currency, equipment, charge basis, validity and requested components. Accept the applicable lines and discard alternatives. Resolve blocking issues and acknowledge the displayed warnings before approving the carrier quote. Approval creates a tenant-scoped spot rate for subsequent pricing. A carrier's refusal can be recorded as declined.

The operator CLI uses the same commands as the local review screen. Run these in the backend environment with the demo tenant configured. Both retention commands print a dry-run summary by default. Add `--execute` after reviewing the counts to apply the changes. Contact erasure requires the contact UUID.

```powershell
python -m sourcing.cli --help
python -m sourcing.cli replies
python -m sourcing.cli quotes
python -m sourcing.cli purge
python -m sourcing.cli erase-contact --help
python -m app.carrier_reply_cli extract --help
python -m evaluation.evaluate_carrier_reply
```

The benchmark scores 16 synthetic replies against hand-written reference outputs offline. To evaluate a saved model run, use `--outputs evaluation/carrier_replies/recorded/<run>`. To submit all synthetic cases to the API, set the backend key and run `python -m evaluation.evaluate_carrier_reply --live --record <new-run-name>`. The reference scores measure the evaluator's agreement with its annotations. Model quality is measured on a separately recorded run.

| Backend setting | Default | Purpose |
| --- | --- | --- |
| `CARGOAI_LOCAL_INTERNAL_OPERATOR` | Off | Set to `1` for the local demo operator screen and API. |
| `CARGOAI_PASSWORD_LOGIN` | Off | Set to `1` for pilot email + password login (see "Pilot login"). Cannot be combined with the demo flags; works with `CARGOAI_PILOT_RLS=1`. |
| `CARGOAI_CARRIER_REPLY_MODEL` | `gpt-6-luna` | Model for explicit reply extraction. |
| `CARGOAI_CARRIER_REPLY_TIMEOUT_SECONDS` | 30 | API timeout, 5–120 seconds. |
| `CARGOAI_CARRIER_REPLY_MAX_EXTRACTIONS` | 3 | Attempt limit per quote, 1–10. |
| `CARGOAI_SPOT_MAX_VALIDITY_DAYS` | 92 | Longer spot offers require acknowledgment. |
| `CARGOAI_SOURCING_OUTLIER_LOW_RATIO` | 0.5 | Lower freight-to-benchmark ratio triggering review. |
| `CARGOAI_SOURCING_OUTLIER_HIGH_RATIO` | 2.0 | Upper freight-to-benchmark ratio triggering review. |
| `CARGOAI_SOURCING_RETENTION_MONTHS` | 24 | Age cutoff for eligible sourcing records, 1–120 months. |
| `CARGOAI_INBOUND_MAX_FILE_BYTES` | 5242880 | Maximum bytes in each attachment or screenshot. |
| `CARGOAI_INBOUND_MAX_EML_BYTES` | 10485760 | Maximum bytes in an inbound EML with attachments. |
| `CARGOAI_INBOUND_MAX_DOCUMENTS` | 5 | Maximum attachments per message. |
| `CARGOAI_IMAGE_TRANSCRIBE_MODEL` | Carrier reply model | Vision-capable model for confirmed screenshot transcription. |
| `CARGOAI_IMAGE_TRANSCRIBE_TIMEOUT_SECONDS` | 30 | Screenshot transcription timeout, 5–120 seconds. |

The benchmark and automated tests use synthetic data. A real `OPENAI_API_KEY` belongs only in the local backend environment.

In operator review, select an individual attachment to parse. The workbook reader filters to the requested ports and equipment. Unfamiliar headers can be mapped using a small sample. Text PDFs retain page references. For a scanned page, upload a cropped screenshot and confirm it contains no personal data before transcription. Review the image alongside its proposed charges. To check the four synthetic workbook, PDF, chat and image examples offline, run `python -m evaluation.evaluate_carrier_documents`.

Use **Offer comparison** to compare totals in the request currency and select an approved offer. Create a Turkish or English customer draft from that offer. Acknowledge incomplete coverage first. The draft lists the excluded components and uses the tenant's sell-price presentation. **Reminders** shows overdue requests and expiring offers. Download a follow-up for manual sending and record it as sent separately. Set `CARGOAI_REMINDER_EXPIRY_DAYS` (1–60, default 7) to change the expiry window.

Review corrections with `python -m sourcing.cli extraction-accuracy --since 2026-12-01`. For a reviewed text-based quote, `python -m sourcing.cli export-benchmark-candidate --quote-id UUID` writes an anonymized local candidate under the ignored `evaluation/carrier_replies/candidates/` directory. Inspect each candidate before sharing it. Retention and contact erasure also clear stored attachment bytes, transcripts and correction text. Source coordinates and the amounts behind approved rates remain available for audit.

## Türkiye reference data

The road inquiry link in the internal sourcing workspace opens a Turkey–Europe FTL/LTL form. Enter the lane, dates and cargo details, then preview a Turkish or English draft for a carrier. FTL captures vehicle type and count. LTL captures packages and the measurements supplied by the shipper. The operator copies the preview for manual use.

Install seven UN/LOCODE port and terminal references, import a dated TCMB XML bulletin, or evaluate synthetic bilingual carrier correspondence. [Türkiye reference data and commands](docs/turkiye-reference.md)


## Pilot login

Pilot operators sign in with email and password; the server session decides the tenant for every
`/internal/*` and `/parse/*` route. Plans: `docs/plans/2026-12-12-pilot-password-login.md` and
`docs/plans/2026-12-12-tenant-llm-consent-and-auth-rls.md` (open security questions in section 12 of the first).

1. Backend: `CARGOAI_PASSWORD_LOGIN=1`, no `CARGOAI_LOCAL_DEMO` / `CARGOAI_LOCAL_INTERNAL_OPERATOR`,
   `CARGOAI_FRONTEND_ORIGIN` set to the exact lowercase https frontend origin (`http://localhost:3000` is allowed
   for local testing). Run `alembic upgrade head` (head `0015_llm`). Password login now also runs together with
   `CARGOAI_PILOT_RLS=1`: the auth tables have their own RLS policies ([pilot PostgreSQL guide](docs/pilot-postgres-rls.md)).
   The real-PostgreSQL auth isolation tests have not yet run on a real server; run them on WSL/Linux before
   enabling both flags on a real pilot.
2. Existing pilot PostgreSQL database: after `alembic upgrade head`, rerun
   `python -m database.pilot_rls --runtime-role ... --maintenance-role ... --apply` **before** restarting the API.
   New code against a database that was not reprovisioned fails closed ("incomplete"; login and operator routes
   answer 503).
3. Frontend: build with `NEXT_PUBLIC_PASSWORD_LOGIN=1` so the header shows the signed-in user and "Log out".
   The frontend and the API must use the **same hostname** (the cookie is `SameSite=Strict`).
4. Users (passwords are typed twice via a hidden prompt, never passed as flags):
   `python -m auth.cli create-user --tenant-slug <slug> --email <email>`; also `list-users --tenant-slug`,
   `disable-user`, `enable-user`, `reset-password`, `revoke-sessions`, `unlock` (clears a 15-minute lockout).
   Under pilot RLS run every `auth.cli` command on the admin host with `CARGOAI_DB_MAINTENANCE=1` and the
   maintenance login's `DATABASE_URL`.
5. Housekeeping: schedule `CARGOAI_DB_MAINTENANCE=1 python -m auth.cli purge` daily on the admin host with the
   maintenance login. It deletes failed-attempt rows older than 24 h and sessions expired, idle or revoked more than
   7 days ago, across all tenants, and prints only the counts. Under pilot RLS the API cannot do this cross-tenant
   cleanup (each login only purges its own email key's attempts and its own user's old sessions); without pilot RLS
   the API still purges at login.

Rules: argon2id hashes, 12–128 character passwords not on the bundled common list, sessions idle 2 h / absolute 12 h,
5 failures per email and 30 per client IP (memory only, per worker) in 15 minutes lead to a generic 429 (owner
decisions Q7/Q9, 2026-12-12). Only the SHA-256 of the session token and of the email key are stored; IP addresses
are never stored or logged.

## LLM usage per company

Every tenant's LLM usage is **OFF by default** (owner decision Q1, 2026-12-12). While it is OFF, no tenant content
reaches OpenAI: carrier reply extraction, PDF/document extraction, screenshot transcription, AI column mapping and
`/parse/spot` / `/parse/tender` answer 409 `LLM_DISABLED`, and the operator screen shows an "AI features are off" band with those
buttons disabled. What stays available, entered or checked by the operator by hand: manual charge lines, XLSX parsing
with known headers or saved mappings, the column-mapping editor, review, approval, comparison and quotation drafts.
Pricing never uses the LLM.

Only the host CLI changes the setting, after the tenant administrator's explicit written consent. The browser only
shows the state. Under pilot RLS run these with `CARGOAI_DB_MAINTENANCE=1` and the maintenance login; the API login
cannot switch LLM use on.

```powershell
python -m auth.cli llm-status --tenant-slug <slug>
python -m auth.cli llm-enable --tenant-slug <slug> --admin-name "<name>" [--admin-title "<title>"] [--evidence-ref "signed form 2026-12-15"]
python -m auth.cli llm-disable --tenant-slug <slug> --admin-name "<name>" [--reason "<text>"]
```

`llm-enable` prints the full consent text (version `llm-consent-v1`, English and Turkish) and requires typing
`ENABLE <slug>`; there is no flag or environment bypass. It records the administrator's name, optional title and
evidence reference, the consent version and the SHA-256 of the text shown in the append-only `tenant_llm_consents`
table. `llm-disable` takes effect at once, without confirmation: no new provider call starts after it commits (a
call already sent completes; multi-page jobs stop at the next page). `llm-status` is the only place the admin name
is shown. Both directions are idempotent.

The synthetic `demo-forwarder` tenant is turned ON by `python -m database.seed` with a recorded `SEED` consent
(`demo-synthetic-v1`), so `start-backend.ps1` and `start-sales-demo.ps1` keep working; a demo database that was
migrated but not reseeded shows AI as off. Each tenant also has a daily LLM call budget
(`CARGOAI_LLM_DAILY_CALLS_PER_TENANT`, default 500).
