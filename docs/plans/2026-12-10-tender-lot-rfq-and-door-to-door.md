# Tender/lot special-rate RFQs (phase A) and door-to-door quote assembly (phase B)

Status: Phase B APPROVED (2026-12-10); implementation in small groups (section 4.1 has the decisions). Phase A
starts only after a separate user approval. Branch `tedarik-ajani`. All rules in AGENTS.md section 2 and the decisions in
section 6 bind. Builds on `docs/plans/2026-11-09-carrier-sourcing-agent.md` sections 17-19 (2a/2b reply
ingestion, validation, comparison, customer drafts).

Input: user feedback from a PSA BDP Turkiye operator who uses cargo.one. cargo.one is strong port-to-port
(API/EDI freight, sailings). Its gaps are door-to-door quotes, inland haulage tariffs that arrive as Excel and
are updated by hand when fuel prices change, tender/lot special rates that are negotiated by e-mail, and
carriers without an API. Positioning: CargoAI complements cargo.one for large forwarders and is the main tool
for small and mid-size forwarders.

## 0. Recommended order and findings that shape the design

**Order: phase B first, then phase A.** Door-to-door quoting happens every day, so a 4-week pilot can measure
time saved on it. Tenders come a few times a year. Phase B also builds the inland tariffs and the component
model that tender lanes with door legs can reuse later.
Migration numbers follow this order: B = `0012`/`0013`, A = `0014`/`0015` (current head is
`0011_offer_selection`, `revision="0011_selection"`). If the user reverses the order, swap the numbers.

Verified facts in the code (2026-12-10):
| Area | Finding | Consequence |
| --- | --- | --- |
| Tender parser | `app/tender_parser.py` + `schemas/freight_tender.schema.json` return **one lane**: mode, pickup, POL, POD, unloading location, equipment, quantity, incoterm. There are no lots, volumes or validity fields. The UI calls it "tender / lane entry". | Phase A builds lots and lanes around the parser. The operator pastes one lane entry per parser call (unchanged `/parse/tender`) or imports a deterministic lane XLSX, then adds the volume. Parser output is stored verbatim as a lane snapshot. |
| Carrier reply extractor | `app/carrier_reply_parser.py` takes a **single-lane** context. | For multi-lane replies the primary path is a deterministic bid sheet. A **new** adapter handles free-text multi-lane replies. The existing prompt is not changed. |
| `carrier_rfqs` | `quote_request_id` NOT NULL, unique `(tenant, quote_request_id, supplier_contact_id)`. Many paths assume it (status counts, `quote_context`, comparison, reminders). | 0014 makes it nullable with an exactly-one-parent CHECK. Every caller gets a guard (main risk of phase A). |
| Charge scope | `pricing/charge_scope.charge_scope()` returns PICKUP/ORIGIN/FREIGHT/DESTINATION. Export clearance is inside ORIGIN. There is no on-carriage component. | B adds the `DELIVERY` component as an additive keyword argument. Defaults stay unchanged, so v1-v6 behaviour does not change. |
| Tariff reading | `sourcing/tariff_xlsx.workbook_grid`, `sourcing/inbound_files` (sniffing/limits), `parse_amount_text`, `sourcing/turkiye_tariff.header_token`, and the column-mapper protocol in `sourcing/tariff_mapping` all exist. | Reused for haulage Excel and bid sheets. |
| Rates | `rates` are keyed by `Location` rows (ports). There are no district-level inland places. | Haulage tariffs get their own versioned tables (keyed by province/district text + port), **not** `rates`. This also keeps `rate_selector` blind to haulage rows. `rate_management.versioning` diff/audit helpers are reused. |
| Customer draft | `customer_quotation_drafts.carrier_quote_id` NOT NULL. `render_customer_draft` supports the GROUPED/TOTAL_ONLY/ITEMIZED presentations. | 0013 makes it nullable (a D2D quote can come only from stored tariffs). Groups are extended. |
| RLS | `database/pilot_rls.TENANT_TABLES` picks up every table with `tenant_id` automatically. | Re-run the pilot RLS apply after the migrations. The isolation test covers the new tables. |

---

## PHASE B - Door-to-door quote assembly

### B.1 Goal and scope
Goal: for one quote request, the operator gets a deterministic Decimal door-to-door buy/sell breakdown:
pre-carriage, origin incl. export customs clearance, ocean freight, destination, and on-carriage. Each component
shows its source: stored tariff, carrier offer, stored rate, or missing. Missing components can either go to an
RFQ or become "Hariç" with an ACK. Inland haulage Excel tariffs are uploaded as versions. Each new version shows
a diff against the active version and needs operator approval before it becomes active.

Out of scope: customs duties/taxes (always the line "Hariç: gümrük vergi ve harçları"); LTL/part-load tiered
pricing (LTL stays quote-collection only, user decision); automatic fuel-index formulas (see Q5); overseas
inland tariffs (overseas legs come from carrier offers/RFQs); air/LCL; sending anything; Model A.

### B.2 Data model
**Migration `0012_inland_tariffs.py`** (`revision="0012_inland"`, `down_revision="0011_selection"`). It is
hand-written, uses named constraints and composite tenant FKs `fk_<col>_<table>_tenant`. Downgrade raises if
any version is ACTIVE or any D2D quote references a row.
- `inland_tariff_families`: `name` String(255) (unique per tenant), `supplier_id` tenant_fk null (trucker;
  null = own fleet), `direction` enum `PRE_CARRIAGE|ON_CARRIAGE|BOTH`, `country_code` String(2) default `TR`,
  `default_currency`, `archived_at`.
- `inland_tariff_versions`: `family_id` tenant_fk, `version_no` (unique per family), `status` enum
  `DRAFT|ACTIVE|SUPERSEDED|REJECTED` (partial unique index: one ACTIVE per family, on PostgreSQL and SQLite),
  `valid_from/valid_to` Date, `created_from` `UPLOAD|PERCENT_ADJUSTMENT`, `parent_version_id` null,
  `adjustment_percent` Numeric(9,4) null, `adjustment_reason` String(500) null, `content` LargeBinary null
  (<= 5 MB, purgeable, 6.C #9), `checksum` (unique per family), `original_filename`, `column_mapping` JSON,
  `mapping_source` `HEADER_SYNONYMS|PREVIOUS_VERSION|LLM_CONFIRMED|MANUAL`, `header_fingerprint` String(64),
  `vat_included` Boolean null, `parse_issues` JSON, `diff_summary` JSON, `acknowledged_warnings` JSON,
  `activated_at`, `review_channel`, `rejection_reason`, `purged_at`.
- `inland_tariff_rows`: `version_id` tenant_fk, `row_key` String(64) (sha256 of folded place + port + equipment
  + band; unique per version), `place_text`, `province`, `district`, `place_key` (Turkish-folded), `port_location_id`
  FK `locations`, `port_text`, `equipment_type_id`, `weight_max_kg` Numeric(18,3) null (band upper bound),
  `amount` Numeric(18,6) > 0, `currency`, `basis` `PER_CONTAINER|PER_TRIP`, `sheet_name`, `cell_ref`, `row_issues` JSON.
- `service_fees`: `code` (`EXPORT_CUSTOMS_CLEARANCE` now), `port_location_id` null (= all ports), `amount`,
  `currency`, `basis` `PER_SHIPMENT`, `valid_from/to`, `is_active`. Changes create a new row and close the old one
  (pattern from `rate_management.versioning.controlled_edit` + `audit`).

**Migration `0013_door_to_door.py`** (`"0013_d2d"`):
- enum `CHARGE_COMPONENT` += `DELIVERY` (SQLite batch; PostgreSQL `ALTER TYPE ... ADD VALUE`).
- `quote_requests.delivery_address` String(500) null (single line, like `pickup_address`).
- `quotes.quote_kind` enum `PORT_TO_PORT|DOOR_TO_DOOR` default `PORT_TO_PORT`. The D2D snapshot goes in
  `quotes.calculation_json` (component, source kind, source ids incl. tariff version/row ids, source amount and
  currency, FX rate and date, group markup). Components become `quote_lines` (`rate_id` only for stored-rate lines).
- `customer_quotation_drafts.carrier_quote_id` becomes nullable. New CHECK: `carrier_quote_id IS NOT NULL OR`
  the draft's quote is D2D (enforced in the service; DB CHECK on a new `draft_kind` column).

### B.3 Scope rule for on-carriage (pricing/charge_scope.py, additive)
`charge_scope(..., has_delivery_address=False)`. `DELIVERY` is added only when a delivery address exists **and**
the customer pays destination charges: BUYER with DESTINATION in scope (EXW, FCA/FOB, C-terms), SELLER
DAP/DPU/DDP, or UNKNOWN. This mirrors decision 6.C #7 for pickup. It needs user confirmation (Q4). RFQ template
`rfq_ocean_fcl_en_v7` adds `Delivery address:` and the line "On-carriage / delivery from POD to consignee's
premises" only when DELIVERY is requested. `charge_components.legacy_requested_components` maps v7. Without an
address, the output is identical to v6.

### B.4 Backend modules (all deterministic; no LLM in pricing/, sourcing/, rate_management/)
New:
- `sourcing/inland_tariff_xlsx.py` reads the grid via `workbook_grid` and the `inbound_files` limits. Header
  synonyms extend `turkiye_tariff` (IL, ILCE, YUKLEME YERI, TESLIM YERI, LIMAN, 20', 40', 40HC, TONAJ/AGIRLIK,
  DOVIZ). Amounts come only from cell text via `parse_amount_text`, so `1.250` raises
  `AMBIGUOUS_NUMBER_FORMAT` ACK (6.C #6). Ports resolve through the location aliases and the Turkiye reference;
  an unknown port is a BLOCKING row issue. Duplicate `row_key` is BLOCKING `DUPLICATE_TARIFF_ROW`.
- `sourcing/inland_tariff_diff.py` (pure): compares rows keyed by `row_key` with the ACTIVE version: added,
  removed, changed and unchanged. Per changed row: old, new, delta and `pct = (new-old)/old*100` quantized
  0.01 HALF_UP. Summary: counts, min/median/max pct. A currency change is reported as `CURRENCY_CHANGED` with no
  pct. Rows above `CARGOAI_TARIFF_CHANGE_ACK_PCT` (default 15, see Q5) or removed rows raise
  `TARIFF_LARGE_CHANGE` / `TARIFF_ROWS_REMOVED` ACK.
- `sourcing/inland_tariffs.py` (service, `command` wrapper, family row locked):
  - `upload_version`: idempotent on checksum. If the header fingerprint equals the previous version's, its
    mapping is reused.
  - `confirm_mapping`, `activate_version(ack list)`: atomic; the old version becomes SUPERSEDED.
  - `reject_version`.
  - `create_adjusted_version(percent, valid_from, reason)`: copies the ACTIVE rows x (1 + p/100), rounded to
    2 dp HALF_UP. This is a DRAFT and goes through the same diff/activation. It covers the "fuel went up 8%" e-mail
    that comes without a new Excel.
  - Events go to `sourcing_events` (entity `INLAND_TARIFF`).
- `sourcing/service_fees.py`: list, create and close.
- `pricing/door_to_door.py` (pure): `assemble(components, fx, rules) -> D2DResult`. It converts with `FXService`
  on `effective_date`; missing FX is BLOCKING `FX_MISSING`. Quantity: PER_CONTAINER x count, PER_SHIPMENT x 1,
  PER_TRIP x count (one container per truck assumed, shown as INFO). Buy is grouped by component and markup is
  applied per group with the existing rule semantics (19.13 #3). Duties are always EXCLUDED.
- `sourcing/door_to_door.py` resolves sources per scope component, in this priority:
  1. Explicit operator override.
  2. Selected approved carrier offer covering the component (19.4 selection).
  3. Stored source: haulage row for PICKUP/DELIVERY (the place matcher folds Turkish characters and matches
     district+province tokens of the address; port = POL/POD; equipment; band from gross weight per container),
     `price_quote(pinned_rate_id|selector)` for FREIGHT/ORIGIN/DESTINATION, service fee for export clearance.
  4. MISSING.
  Matching outcomes: multiple haulage rows give ACK `HAULAGE_PLACE_AMBIGUOUS` (operator picks); unknown weight
  with banded rows gives `HAULAGE_WEIGHT_UNKNOWN` (pick).
  A component outside the customer_role x incoterm scope is never priced, even when a tariff matches.
  `preview` returns a `preview_token` (hash of the source ids and versions). `assemble` rejects a stale token
  with 409 `STALE_PREVIEW` and persists a D2D `Quote` (DRAFT).
  A MISSING component offers two actions: start/extend the carrier RFQ for that component (existing
  `start_sourcing`, v7), or `EXCLUDED` with ACK `COMPONENT_EXCLUDED` (6.C #2), which produces a "Hariç:" line.

Modify:
- `pricing/charge_scope.py` (B.3); `sourcing/rfq_template.py` v7; `sourcing/charge_components.py` (DELIVERY, v7).
- `sourcing/service.py` + `StartSourcing` input: `delivery_address` and the fingerprint input.
- `sourcing/customer_quote_template.py`: groups Ön taşıma / Pre-carriage, Çıkış masrafları (gümrükleme dahil),
  Navlun, Varış masrafları, Teslimat / On-carriage, Hariç. `sourcing/customer_drafts.py` gets a D2D entry point;
  `assert_customer_safe` forbidden set += haulage buy amounts, trucker supplier names and tariff family names.
- `database/models/*`, `enums.py`, `database/repositories/inland_tariff_repository.py` (new, tenant-scoped).
- LLM mapper fallback: **new** `app/haulage_column_mapper.py` + `app/haulage_mapping.schema.json`
  (`haulage_mapping_v1`: column indexes only, no amount fields). It is injected through the `sourcing/tariff_mapping`
  protocol and called only when header detection fails and the operator clicks "map columns". The mapping
  requires ACK `MAPPING_BY_LLM_CONFIRM` before activation. Add it to `FORBIDDEN_MODULES` in
  `tests/test_llm_isolation.py`. The existing `app/tariff_column_mapper.py` is untouched.

### B.5 API (new router `api/operator_inland.py`, `internal_operator_access`, loopback demo tenant only)
- `POST /internal/inland-tariffs/upload` (multipart: `family_id` | `family_name`, `direction`, `supplier_id?`,
  `valid_from`, `valid_to?`, `vat_included?`; 5 MB cap, 413) returns `{version_id, status, rows_count, issues[],
  mapping, diff_summary}`.
- `GET /internal/inland-tariffs` lists families with the active version.
- `GET /internal/inland-tariffs/versions/{id}?offset&limit` returns rows and issues.
- `GET .../versions/{id}/diff?kind=changed|added|removed` returns paged rows with old/new/pct.
- `POST .../versions/{id}/map-columns` (LLM, explicit); `POST .../versions/{id}/mapping {mapping}` (confirm/edit).
- `POST .../versions/{id}/activate {acknowledged_warnings[]}` (409 `WARNINGS_NOT_ACKNOWLEDGED`); `POST .../reject {reason}`.
- `POST /internal/inland-tariffs/families/{id}/adjust {percent, valid_from, reason}` creates a new DRAFT version.
- `GET /internal/inland-tariffs/rows/{id}/source` returns a cell window (reuses `tariff_xlsx.cell_window`).
- `GET|POST /internal/service-fees`, `POST /internal/service-fees/{id}/close`.
- `POST /internal/sourcing/quote-requests/{id}/door-to-door/preview {overrides{component: {kind, id}},
  excluded[]}` returns `{components[{component, status: PRICED|MISSING|EXCLUDED|OUT_OF_SCOPE, source_kind,
  source_label, buy_amount, currency, converted}], buy_total, sell_by_group, issues[], preview_token}`.
- `POST .../door-to-door/assemble {preview_token, overrides, excluded, acknowledged_warnings}` returns `{quote_id}`.
- `POST .../door-to-door/customer-draft {quote_id, language}` returns the draft (same shape as 19.5).
Customer routes (`/sourcing`, `/quote`) get nothing new; the leak sweep is extended.

### B.6 Frontend (operator only, same demo-tenant gate)
- `frontend/app/internal/tariffs/page.tsx` has a family list, an upload form, and a version view with issues
  and mapping confirmation. The diff table has filters for changed/added/removed, a % column and a summary
  (min/median/max). There is also a % adjustment form, and an Activate button that needs an ACK checkbox per
  warning code.
- D2D panel in `frontend/app/internal/sourcing` request detail: component table with source badges (Tarife,
  Taşıyıcı teklifi, Kayıtlı navlun, Hizmet ücreti, Eksik, Hariç), "Pick tariff row", "Request from carriers",
  "Mark excluded" (ACK), Assemble, customer draft (reuses the 2b draft panel). Amounts are strings. No carrier
  names in the draft preview.

### B.7 Leakage and tenant rules
- The haulage buy amounts, trucker names and tariff family names are internal. The customer draft scan
  (`CUSTOMER_DRAFT_LEAK`, BLOCKING) includes them.
- Tariff rows/versions/fees are never readable cross-tenant. Overrides referencing another tenant's row return 404.
- Uploaded files go through `inbound_files` sniffing (XLSX only for tariffs, no macros, zip-bomb guard,
  defusedxml). Nothing is executed.

### B.8 Test plan
- Unit: reader fixtures built in-test with openpyxl: clean TR tariff, merged headers, TRY `1.250,00`, ambiguous
  `1.250`, formula without cache, weight bands, duplicate rows, unknown port, `.xlsm` renamed. Diff with
  hand-computed pct and a currency change. Adjustment rounding. Assembly golden totals: TRY haulage + USD freight
  + EUR destination with FX; missing FX; BUYER FOB does not price PICKUP even with a matching row; SELLER DDP shows
  the duties "Hariç". DELIVERY rule matrix vs B.3. v6 output is unchanged without an address.
- LLM: fake mapper only. A schema violation (amount field) is rejected. The guard test is extended. Construction
  of the OpenAI client fails session-wide.
- Leakage: sentinel trucker name and buy amounts in all number formats do not appear in TR/EN drafts or on
  customer routes.
- Tenant isolation: two-tenant sweep over every new route/service; PostgreSQL RLS test includes the new tables.
- Concurrency: two simultaneous activations leave exactly one ACTIVE; a stale preview token gives 409.

### B.9 Tasks (one developer pass each; S <= 0.5 day, M ~ 1 day)
- **T-B1 (M)** 0012 models, enums, repositories, table-set test. *Acc:* up/down/up on SQLite; one-ACTIVE
  partial index; downgrade guard; cross-tenant FK rejected.
- **T-B2 (M)** `inland_tariff_xlsx.py` + TR header synonyms + port resolve. *Acc:* B.8 reader fixtures give
  exact Decimal rows with cell refs; no float anywhere.
- **T-B3 (S)** Mapping reuse by header fingerprint + new haulage mapper adapter/schema + guard test.
  *Acc:* fake mapper sees only headers + <= 5 rows; LLM mapping blocks activation until ACK.
- **T-B4 (S)** `inland_tariff_diff.py`. *Acc:* hand-computed diff tables; threshold ACK codes.
- **T-B5 (M)** `inland_tariffs.py` service (upload/activate/reject/adjust, events). *Acc:* idempotent upload;
  activate without ACK 409; supersede atomic; adjusted version diff equals the percent.
- **T-B6 (S)** `service_fees.py`. *Acc:* overlapping active fee for the same code/port is rejected; close keeps history.
- **T-B7 (S)** `api/operator_inland.py`. *Acc:* 403 outside operator mode; 404 cross-tenant; 413 oversize.
- **T-B8 (M)** 0013 + `charge_scope` DELIVERY + RFQ v7 + `delivery_address` input. *Acc:* existing scope and
  template tests unchanged; v7 golden; legacy mapping v7.
- **T-B9 (M)** `pricing/door_to_door.py`. *Acc:* golden Decimal totals, per-group markup, FX_MISSING, duties excluded.
- **T-B10 (M)** `sourcing/door_to_door.py` resolution, preview, assemble. *Acc:* priority order; ambiguity ACKs;
  out-of-scope never priced; stale token 409; snapshot holds version ids.
- **T-B11 (S)** D2D customer draft + groups + leak set. *Acc:* TR/EN golden; leak sentinels caught.
- **T-B12 (S)** D2D routes. *Acc:* response shapes; customer routes unchanged.
- **T-B13 (M)** Frontend tariffs page. **T-B14 (M)** Frontend D2D panel. *Acc:* Vitest per component; customer
  pages import no internal module; `tsc` and build clean.
- **T-B15** Full suite + sweeps (leak, two-tenant, RLS). **T-B16** Review (parsing safety, Decimal, LLM boundary,
  scope gating, migration guards).

---

## PHASE A - Tender/lot to per-lane special-rate RFQs

### A.1 Goal and scope
Goal: the operator turns a customer tender into lots and lanes and picks up to 5 carriers per lane. CargoAI drafts
**one RFQ per carrier** covering that carrier's lanes, with volume per period, equipment and the requested
validity, and attaches a bid sheet. It ingests multi-lane replies and negotiation rounds, compares offers per lane,
and records the operator's award with a recommendation and an award summary. Nothing is sent.

Why one RFQ per carrier and not one per lane: carrier sales reps handle a tender as one negotiation. One mail and
one bid sheet per carrier means fewer threads, one reference code to match, and lane granularity kept inside via
lane refs. Per-lane rounds are still possible (A.5).

Out of scope: changes to `app/` prompts, `schemas/`, `evaluation/`, `data/`; the customer-facing tender response
(sell rates per lane), which is a follow-up that reuses phase B groups; award/decline notices to carriers (Q3);
road/air tenders; DG lanes (BLOCKING as in V1); auto-award; sending.

### A.2 Data model
**Migration `0014_tenders.py`** (`"0014_tenders"`). Downgrade raises if any tender RFQ or disclosure exists.
- `tenders`: `customer_id` tenant_fk null, `name` String(255) (internal only), `source_text` Text null
  (purgeable), `customer_role`, `incoterm` (default for lanes), `requested_validity_from/to` Date,
  `volume_period` `YEAR|QUARTER|MONTH|TENDER_TOTAL`, `requested_currency`, `response_due_at` UTC, `status`
  `DRAFT|RFQS_DRAFTED|NEGOTIATING|AWARDED|CLOSED|CANCELLED`, `purged_at`.
- `tender_lanes`: `tender_id`, `lot_code` String(50), `lane_ref` String(8) (`L001`, unique per tender),
  `origin_location_id`/`destination_location_id` (required before drafting), `origin_text`/`destination_text`,
  `pickup_place`/`delivery_place` String(500) null, `equipment_type_id`, `volume_containers` Integer > 0 null
  (null means "To be advised" + ACK), `commodity`, `avg_gross_weight_kg`, `incoterm` null (override),
  `dangerous_goods`, `status` `OPEN|AWARDED|NOT_AWARDED|WITHDRAWN`, `source_kind` `PARSER|XLSX_IMPORT|MANUAL`,
  `parser_snapshot` JSON (verbatim tender-parser output, purgeable).
- `tender_lane_targets` (separate table, so no lane/RFQ serializer loads it): `lane_id` (unique), `amount`
  Numeric(18,6) > 0, `currency`, `basis` `PER_CONTAINER`, `all_in` Boolean, `set_at`, `channel`.
- `tender_target_disclosures`: `lane_id`, `supplier_id`, `round_no`, `amount/currency/basis` (snapshot of what
  is shown), `confirmed_at`, `channel`, `revoked_at` null. Unique `(tenant, lane, supplier, round_no)`.
  **Default: no row, no disclosure.**
- `carrier_rfqs` (alter): `quote_request_id` nullable; `tender_id` tenant_fk null; CHECK exactly one of the two;
  `round_no` Integer default 1; `parent_rfq_id` tenant_fk null; unique `(tenant, tender_id, supplier_contact_id,
  round_no)`.
- `tender_rfq_lanes`: `carrier_rfq_id`, `lane_id`, `requested_components` JSON (per-lane scope snapshot),
  `target_disclosed` Boolean (snapshot). Unique `(rfq, lane)`.

**Migration `0015_tender_offers.py`** (`"0015_tender_offers"`):
- `carrier_quote_lines` += `tender_lane_id` tenant_fk null, `lane_assignment` `LANE_REF|PORTS|MANUAL` null.
- `tender_lane_offers`: `lane_id`, `supplier_id`, `carrier_quote_id`, `round_no`, `status`
  `CURRENT|SUPERSEDED|DECLINED`, `superseded_by_id` null, `approved_at`. Partial unique: one CURRENT per (lane, supplier).
- `tender_awards`: `lane_id`, `rank` (1 primary, 2 backup), `supplier_id`, `lane_offer_id`, `reason_code`
  `LOWEST_TOTAL|TRANSIT|RELIABILITY|CAPACITY|OTHER`, `note` <= 500, `recommendation_snapshot` JSON, `decided_at`,
  `channel`. Unique `(lane, rank)`.
- Event actions: `TENDER_CREATED, LANE_ADDED, TARGET_SET, TARGET_CLEARED, TARGET_DISCLOSURE_GRANTED,
  TARGET_DISCLOSURE_REVOKED, TENDER_RFQS_DRAFTED, LANE_OFFER_SUPERSEDED, LANE_AWARDED, AWARD_SUMMARY_EXPORTED`.

### A.3 Target freight: storage, default, audit, leakage proof
- Stored only in `tender_lane_targets`. It is read by the target routes, the internal comparison and the
  disclosure service. Nothing else reads it.
- Disclosure is **opt-in per lane x carrier x round**. It needs `POST .../disclosures {lane_id, supplier_id,
  confirm: "SHARE_TARGET"}` and creates an event with the amount. It can be revoked only while the RFQ is DRAFT.
  After `mark-sent` it is immutable.
- The RFQ render context (`TenderLaneContext.disclosed_target`) is filled **only** from disclosure rows; the
  renderer never receives the target table. A disclosed lane prints `Target (all-in per container): USD 1,450`.
- New `assert_carrier_safe(text, forbidden)`, mirroring `assert_customer_safe`, runs on the subject, body, every
  bid-sheet cell and the xlsx docProps. The forbidden set is: customer name/aliases, tender name, `source_text`
  fragments, every **undisclosed** target in all number formats, any sell amount. A hit is BLOCKING
  `CARRIER_DRAFT_LEAK`.
- Leakage tests use sentinel values (customer `ZZ Sentinel Musteri AS`, target `1234.56`) and scan the `.eml`
  bytes and the attachment in `1234.56 / 1,234.56 / 1.234,56 / 1234,56 / 1235`. They check that a disclosure for
  carrier X/lane 1 appears only in X's RFQ, and that a round-2 RFQ without disclosure has no target.

### A.4 Intake and drafting
- Lanes come from three sources. The existing `/parse/tender` (LLM, unchanged; the API layer passes the dict to
  `sourcing/tenders.add_lane_from_parser`, which validates keys against `freight_tender.schema.json`). A
  deterministic XLSX lane-list import (`sourcing/tender_import_xlsx.py`: `workbook_grid` + synonyms LOT, POL,
  POD, EQUIPMENT, VOLUME/ADET/YILLIK; no LLM). Manual entry. Locations are resolved by the operator with the
  existing lookups. Limits: <= 200 lanes per tender, <= 100 lanes per RFQ.
- Carrier picking: `select_carriers` per lane gives suggestions; the operator chooses <= 5 per lane.
  `sourcing/tender_rfq.plan_rfqs` groups the choices by carrier contact into one RFQ each.
- Template `sourcing/tender_rfq_template.py` (`rfq_tender_en_v1`, English): the reference code (existing
  generator), the requested validity, the volume period, the response due time, and a lane table (lane ref, lot,
  POL, POD, equipment, volume/period, incoterm, requested charges from the per-lane `charge_scope`, disclosed
  target). The body lists at most 25 lanes; with more lanes it says "see attached bid sheet". Q5 shared fields
  only.
- `sourcing/tender_bid_sheet.py` writes an xlsx with openpyxl: locked lane columns, empty input columns (freight,
  BAF, other surcharges, origin, destination, currency, valid from/to, transit days, free time, remarks), docProps
  creator `CargoAI`, title = reference code, no hidden sheets. `sourcing/outbound.py` gets additive support for
  `.eml` attachments.

### A.5 Replies (reuses 2a/2b; what changes)
- Matching is unchanged: the reference code and headers identify the tender RFQ, and through it the supplier.
- Extraction paths:
  1. Bid sheet detected (header signature): `read_bid_sheet` is deterministic and keyed by lane ref (no LLM).
     An unknown lane ref is BLOCKING `LANE_NOT_IN_TENDER_RFQ`. Edited locked columns give ACK
     `BID_SHEET_LANE_TEXT_CHANGED`.
  2. Single-lane tender RFQ with a body/PDF/chat reply: the existing extractor with that lane's context.
  3. Multi-lane free text: **new** `app/tender_reply_parser.py` + `app/tender_reply.schema.json`
     (`tender_reply_v1`; lines carry `lane_ref` from the supplied list or null, verbatim evidence). It is
     injected through a new protocol in `sourcing/extraction.py`, called outside transactions (18.3 #6), and
     added to `FORBIDDEN_MODULES`. A new synthetic benchmark goes under `evaluation/tender_replies/` (new files only).
- `sourcing/tender_lane_assignment.py` (deterministic): a valid lane ref is checked against the quoted ports
  with `lane_check`. Without a lane ref, a unique POL/POD+equipment match gives `PORTS`. Otherwise BLOCKING
  `LANE_UNRESOLVED` until the operator assigns the lane (`MANUAL`).
- Validation runs per lane group with the 2a rules (equipment, expiry, requested-scope snapshot, outliers).
  New: ACK `VALIDITY_SHORTER_THAN_TENDER`; INFO `LANES_NOT_QUOTED(n)` for partial replies.
- Approval of a tender quote marks lines ACCEPTED and writes `tender_lane_offers`. It **creates no rates** (rates
  only at award, A.6). The newer approved quote for the same (lane, supplier) sets the previous offer to
  SUPERSEDED with `superseded_by_id`. History is kept. Supersession happens at approval, not ingestion, so an
  unreviewed reply never hides a reviewed offer. An explicit lane decline gives `DECLINED`.
- Negotiation rounds: `POST .../tenders/{id}/rounds {supplier_id, lane_ids[], disclosures?}` drafts round N+1
  (`rfq_tender_round_en_v1`, `parent_rfq_id`, `In-Reply-To` = previous outbound id, new reference code).
  Wording is neutral ("please review your best offer for L003, L007"): never competitor prices, names or rank.
  Follow-ups (reuses 19.6) list only the unquoted lane refs.

### A.6 Comparison, recommendation, award
- `sourcing/tender_comparison.py` (pure core) produces per lane: CURRENT offers (APPROVED; NEEDS_REVIEW shown as
  draft basis as in 19.4), the all-in per container in the tender currency (FX on the comparison date), annual
  value = per container x volume (per period), covered vs requested components, validity coverage of the
  requested period, transit, free time, round count, superseded history, and the delta vs target (internal; only
  when a target is set).
- Recommendation is deterministic: lowest all-in among offers with complete scope, no BLOCKING, and validity
  covering the requested period. Ties go to the shorter max transit, then the supplier name. It is labelled
  "recommendation, not a decision".
- Award is an operator action: `POST .../lanes/{id}/award {supplier_id, rank, reason_code, note}`. It stores a
  snapshot of the recommendation (to measure agreement). Finalizing the award (Q2) creates CONTRACT rate sheets
  for the awarded offers through `create_sourced_rate_sheet` (primary priority > backup).
- Award summary: `GET .../tenders/{id}/award-summary` (JSON) and `.xlsx` export. It contains lanes, primary and
  backup carriers, buy per container, annual value, validity, target delta, and recommendation vs decision. It is
  **internal** (it contains carrier names and buy prices), is never sent, and has no customer route.

### A.7 API (new router `api/operator_tenders.py`, `internal_operator_access`)
`POST|GET /internal/tenders`, `GET /internal/tenders/{id}`, `POST /internal/tenders/{id}/lanes` (manual |
`{parser_result}`), `POST .../lanes/import-xlsx`, `POST /internal/tender-lanes/{id}/update`, `PUT|DELETE
/internal/tender-lanes/{id}/target`, `GET .../carrier-suggestions`, `POST /internal/tenders/{id}/rfqs {lane_id:
[contact_id..5]}` (returns the drafted RFQs), `POST|DELETE .../disclosures`, `GET /internal/sourcing/rfqs/{id}/eml`
(existing; now with the attachment), `GET /internal/tender-lanes/{id}/offers`, `POST /internal/sourcing/quotes/{id}
/lines/{line}/assign-lane`, `POST .../rounds`, `GET /internal/tenders/{id}/comparison`, `POST .../lanes/{id}/award`,
`POST /internal/tenders/{id}/finalize-award`, `GET .../award-summary[.xlsx]`. All are tenant-scoped; cross-tenant
access returns 404. Customer routes are unchanged.

### A.8 Frontend (operator only)
`frontend/app/internal/tenders/page.tsx` has a tender list and an editable lane grid (lot, lane ref, ports,
equipment, volume, period), a "paste lane" box (calls `/parse/tender`), and XLSX import. It also has carrier
picks per lane (max 5), a target column (masked by default), and a "Share target with this carrier" toggle with a
confirm dialog naming the carrier and lane. Then RFQ drafts with `.eml` download. Per-lane comparison shows a
recommendation badge, superseded history, and award primary/backup buttons. There is also an award summary
download.

### A.9 Test plan
- Unit: lane intake from a canned parser dict (no LLM), XLSX lane import, RFQ grouping (carrier on 3 of 5 lanes
  gets one RFQ with 3 lanes), per-lane scope snapshots, template golden, bid-sheet write/read round trip,
  lane assignment matrix, supersession chain over 3 rounds, comparison totals with FX, recommendation ties,
  partial replies.
- Leakage: A.3 sentinels. A sweep of every carrier-bound artefact (subject, body, xlsx cells, docProps, follow-up
  and round drafts). Award summary and targets are absent from customer routes.
- Tenant isolation: two-tenant sweep; disclosure for a foreign supplier gives 404; RLS includes the new tables.
- LLM mocked: fake tender-reply extractor (incl. injection text and an invented lane ref, which is rejected);
  guard test.
- Regression: all 2a/2b tests unchanged with `quote_request_id` RFQs; status counts ignore tender RFQs.

### A.10 Tasks
- **T-A1 (M)** 0014 models/repos + exactly-one-parent CHECK. Guard every `rfq.quote_request_id` caller (grep
  list in the PR). *Acc:* full existing suite green; up/down/up.
- **T-A2 (S)** Tender/lane intake service (parser dict, manual, XLSX import). *Acc:* snapshot verbatim;
  unresolved location and DG block drafting.
- **T-A3 (S)** Targets + disclosures service + events. *Acc:* default none; confirm string required; immutable
  after sent.
- **T-A4 (M)** Carrier plan, tender template, bid-sheet writer, `assert_carrier_safe`, `.eml` attachment.
  *Acc:* golden; A.3 leak tests.
- **T-A5 (M)** 0015 + bid-sheet reader + lane assignment. *Acc:* round trip; `LANE_NOT_IN_TENDER_RFQ`; manual assign.
- **T-A6 (M)** Tender reply adapter (app, new) + protocol wiring + benchmark cases. *Acc:* fake client; evaluator
  1.0 on reference; existing evaluation files untouched.
- **T-A7 (M)** Per-lane validation, tender approval path (no rates), lane offers, supersession. *Acc:* A.9 chain test.
- **T-A8 (S)** Rounds + missing-lane follow-ups. *Acc:* neutral wording; In-Reply-To; leak sweep.
- **T-A9 (M)** Comparison + recommendation + award + summary JSON/xlsx. *Acc:* hand-computed totals; snapshot stored.
- **T-A10 (S)** Finalize award into CONTRACT rates (after Q2). *Acc:* only awarded offers create rates; priority order.
- **T-A11 (S)** `api/operator_tenders.py`. **T-A12 (M)** Frontend lane grid/targets/RFQs. **T-A13 (M)** Frontend
  comparison/award. **T-A14** Full suite + sweeps. **T-A15** Review.

---

## 3. LLM vs deterministic (both phases)
| Step | Engine |
| --- | --- |
| Tender lane text to fields | existing tender parser (LLM, `app/`, unchanged) |
| Messy haulage headers to column indexes | new `app/haulage_column_mapper.py`, injected, operator ACK |
| Free-text multi-lane carrier reply to lines | new `app/tender_reply_parser.py`, injected, evidence-checked |
| XLSX reading, bid sheets, diffs, adjustment, lane assignment, scope, FX, assembly, markup, comparison, recommendation, templates, leak scans, IDs/reference codes | deterministic, Decimal |

## 4. Open questions for the user (business decisions only)
1. **Target disclosure granularity:** per lane x carrier x round (proposed), or per lane for all invited
   carriers? Exact figure (proposed) or only "an indication"?
2. **Rates from tenders:** on "finalize award", create ACTIVE CONTRACT rates for primary (and backup at lower
   priority) and none for non-awarded offers (proposed)?
3. **After award:** award/decline notice drafts to carriers (never with competitor data) in this phase, or later
   (proposed: later)?
4. **On-carriage rule (B.3):** add delivery only when a delivery address exists and the customer pays
   destination (BUYER with destination scope, SELLER DAP/DPU/DDP, UNKNOWN). Confirm?
5. **Fuel changes:** is the manual % adjustment version + diff + approval enough (proposed), or do truckers in
   the pilot use an indexed fuel clause (e.g. EPDK diesel) that we should compute? Is the 15% ACK threshold right?
6. **KDV:** show haulage and customs service fees excluding VAT with a "KDV hariç" note (proposed), or include KDV
   in the customer total?

### 4.1 User decisions (2026-12-10, binding)
Order B then A is approved.
1. Target freight sharing is chosen per lane x carrier x round, with an "apply to all invited carriers" shortcut.
   The shared value is the exact figure and is audited. (Phase A)
2. A tender award creates no active rates automatically: it creates DRAFT contract rates that the operator
   approves. (Phase A)
3. Award/decline notice drafts to carriers: later.
4. On-carriage (DELIVERY) rule as proposed in B.3: delivery address present and the customer pays destination
   (BUYER with destination scope, SELLER DAP/DPU/DDP, UNKNOWN).
5. Fuel: manual percent adjustment version for now; changes above 15% need an operator ACK
   (`TARIFF_LARGE_CHANGE`); EPDK index later.
6. Inland haulage and customs service fees are shown to the customer excluding VAT with a "KDV hariç" /
   "excl. VAT" note. This is a tenant setting (default: excluding VAT with the note).

## 5. Risks and edge cases
- Nullable `carrier_rfqs.quote_request_id` breaks hidden assumptions. Mitigation: T-A1 grep list, CHECK, full
  regression before any other A task.
- Inland place ambiguity ("Gebze" vs "Gebze OSB", Turkish characters): the folded matcher, operator pick,
  never guessed silently.
- Missing gross weight with banded tariffs; PER_TRIP combos (2x20' on one truck): INFO/ACK, operator choice.
- TRY tariffs with stale FX: dated TCMB rates; missing FX is BLOCKING.
- A tariff superseded between preview and assemble gives a stale-token 409. Assembled quotes keep their version
  snapshot.
- Duplicate uploads (same file renamed) are idempotent on checksum. Different files with identical rows give a
  diff of 0 changes (INFO).
- Carriers rewriting the bid sheet layout: fall back to the column mapper (ACK) or text extraction. Lane refs are
  the anchor.
- Partial and repeated replies in one thread: supersession only at approval; history visible.
- Target leakage through commodity/free text typed by the operator: `assert_carrier_safe` scans everything
  rendered.
- Large tenders: lane and RFQ limits; the body is truncated to 25 lanes and the bid sheet carries all.
- Customer data in `source_text`/`parser_snapshot`: purgeable, covered by retention and `erase-contact`.
