# Tenant LLM consent (Q1) and auth-table RLS (Q8)

Status: owner (data controller) decisions of 2026-12-12 are binding: Q1 (LLM on real data off by default, per-tenant
consent), Q7 and Q9 (accepted as implemented), Q8 (strictest option: RLS on the auth tables). Q2, Q3, Q4, Q5, Q6 and
Q10 to Q13 of `docs/plans/2026-12-12-pilot-password-login.md` section 12 stay open (section 9 below).

## 1. Goal and out of scope

**Goal.** No tenant content reaches OpenAI unless that tenant's administrator has explicitly consented. Consent is
recorded on the host, enforced on the server before any provider call, and shown in the browser as a clear disabled
state. Separately, the pilot can run password login together with PostgreSQL RLS: the runtime role sees zero auth
rows unless a transaction-local setting names exactly the row it needs.

Out of scope (do not build):
- A role system, a tenant-admin login or any browser switch that turns LLM use **on** (Q2 stays open). The browser
  only shows the state. Turning LLM use off from the browser is also not built; the host CLI does both directions.
- Any change to `app/` prompts, `schemas/`, `evaluation/`, `data/` or to the evaluators. The evaluators call the
  parsers directly on synthetic benchmark data with no tenant. They are not tenant call sites.
- A global LLM kill switch environment flag, per-feature consent (extraction vs. images), consent expiry.
- Storing IP data (Q5), MFA (Q3), a persistent auth audit table (Q12), a pepper (Q11).
- SECURITY DEFINER functions and new database roles (section 6.4 explains why).
- Changing the SQLite path. SQLite has no policies, and its behaviour stays as it is today. The only SQLite-visible
  changes are the new `0015` schema and the LLM gate, which apply in every mode.

## 2. Decisions (summary)

| Topic | Decision |
| --- | --- |
| Where the setting lives | `tenants.llm_usage_enabled` (bool, NOT NULL, default false) plus an append-only `tenant_llm_consents` table. Effective state = column is true **and** the latest consent row is `enabled=true` with an accepted consent version. Anything else counts as OFF, including a missing row, an unknown version, an inactive or missing tenant, or a DB error. |
| Who may change it | Only the host CLI (`python -m auth.cli llm-enable / llm-disable`). It requires the consenting admin's name and, for enabling, the consent text shown plus a typed confirmation. Under pilot RLS it needs `CARGOAI_DB_MAINTENANCE=1`. The runtime DB role gets **no** UPDATE grant on the column and no INSERT on the consent table, so even a compromised API cannot switch LLM use on. |
| "Tenant administrator" | No new role. The host operator (CargoAI staff) records the named tenant admin who gave written consent (`--admin-name`, optional `--admin-title`, optional `--evidence-ref` such as "signed form 2026-12-15"). |
| Central guard | `sourcing.llm_budget.charge_llm_call` is already called right before **every** metered provider call (document extraction, image transcription, tariff and haulage column mapping, carrier reply extraction). It becomes the single enforcement point: after it locks the tenant row, it raises `LlmDisabled` (409 `LLM_DISABLED`) when the effective state is OFF. `/parse/spot` and `/parse/tender` are brought under the same charge. Every provider call is then preceded by the gate, inside the transaction that holds the tenant lock. |
| Early (route) gate | `api/llm_access.py` dependencies stop LLM-only routes before any work, and the provider factories return a refusing sentinel when OFF. This is for UX and defence in depth. The central guard still applies when a factory is overridden. |
| Immediate OFF | The CLI flips the column and appends the row in one transaction that holds `SELECT ... FOR UPDATE` on the tenant row. Every charge takes the same lock, so no provider call starts after the OFF commit. A call already sent cannot be recalled. Multi-page or multi-sheet jobs stop at the next page or sheet. |
| Demo tenant | `database.seed.seed_demo` turns the `demo-forwarder` tenant ON with a recorded `SEED` consent row (version `demo-synthetic-v1`). It does this on create **and** on the existing-tenant branch, so `start-backend.ps1`, `start-sales-demo.ps1` and existing demo DBs keep working. The guard has no demo-mode exemption. |
| `/parse/*` | The routes get tenant resolution: in pilot mode the session cookie (401 without it), otherwise `local_demo_tenant` (loopback + `CARGOAI_LOCAL_DEMO=1`). After tenant resolution they need the LLM gate and one budget charge each. `/parse/` joins the pilot Origin/body-size middleware prefixes. |
| Error shape | 409 `{"detail": {"status": "LLM_DISABLED", "error": "...", "metadata": {}}}`, the same shape as `LLM_DAILY_BUDGET_EXHAUSTED`. **Not 403**, because the frontend treats 403 as "operator mode disabled". |
| Q8 approach | New `AUTH_TABLES` RLS category with setting-keyed restrictive policies, a new `auth_session_scope()` that sets the settings with `set_config(..., true)`, and narrow column grants. Cross-tenant cleanup moves to a maintenance CLI command (`auth.cli purge`). The startup refusal is removed. No schema change. Policies are installed by the provisioner, as all RLS policies are today. |

## 3. Data model and migration (Q1)

Migration `migrations/versions/0015_tenant_llm_consent.py`, revision `0015_llm`, down_revision `0014_auth`.
Use `checked_batch` as 0014 does.

`tenants.llm_usage_enabled`: Boolean NOT NULL, `server_default=false()`. The column is **not** added to the runtime
`UPDATE (...)` column list in `pilot_rls.provision`.

`tenant_llm_consents` (new model `database/models/llm_consent.py`, registered in `database/models/__init__.py`):
- `UUIDPrimaryKey`, `TenantOwned` (FK `tenants.id`, `owned()`), `CreatedAt`.
- `sequence_no` int NOT NULL, `UniqueConstraint(tenant_id, sequence_no)`. It is computed as max+1 under the tenant
  row lock, so "latest" is deterministic without relying on timestamp order.
- `enabled` bool NOT NULL.
- `channel` String(8) CHECK IN (`'CLI'`, `'SEED'`).
- `admin_name` String(200) NOT NULL. `admin_title` String(100) NULL. `evidence_ref` String(200) NULL.
- `consent_version` String(32) NOT NULL. `consent_text_sha256` String(64) NOT NULL: hex SHA-256 of the exact text
  shown. For OFF rows it records the version in force.
- `reason` String(500) NULL (optional, mainly for OFF).
- Index `(tenant_id, sequence_no)` (covered by the unique constraint).

Append-only: extend `database/session.py` `preserve_rate_history` (dirty/deleted rows) and
`reject_historical_bulk_changes` (bulk UPDATE/DELETE) to reject changes to `TenantLlmConsent` /
`tenant_llm_consents`, in the same way as `sourcing_events`.

Downgrade: refuses with a clear error if any row has `channel='CLI'`, because the consent audit must not be
destroyed silently. Otherwise it drops the table and the column. This follows the 0013 "refuse on data loss" pattern.

Tests that assert the head revision (`0014_auth`) move to `0015_llm`. This is an intended change. `test_database.TABLES`
gains the new table.

Personal data: `admin_name` and `admin_title` belong to the tenant admin. They are never returned to the browser and
never written to log lines. They are kept for the tenant's lifetime as accountability evidence (data map, T4.1).

Consent texts: `auth/llm_consent.py` holds `CONSENT_TEXTS = {"llm-consent-v1": "<EN paragraph>\n\n<TR paragraph>"}`
and `CURRENT_VERSION`. Texts are never edited. A wording change means a new version. The draft v1 content says:
carrier replies, pasted text, PDF text, screenshots and spreadsheet headers of this company are sent to OpenAI
(USA) only to extract fields; the LLM never calculates prices; the operator reviews every value; the setting can be
turned off at any time and takes effect immediately. The owner may replace the wording before the first real
enablement by adding `llm-consent-v2`; this does not block the work. `ACCEPTED_VERSIONS` (repository) =
`set(CONSENT_TEXTS) | {"demo-synthetic-v1"}`. A test asserts the CLI versions are a subset.

## 4. Modules and files

New:
- `database/models/llm_consent.py`: `TenantLlmConsent`.
- `migrations/versions/0015_tenant_llm_consent.py`: column and table.
- `database/repositories/llm_consent_repository.py`: `ACCEPTED_VERSIONS`, `llm_enabled(session, tenant_id) -> bool`
  (fail closed), `current_state(session, tenant_id) -> {enabled, changed_at, consent_version}`,
  `record_change(session, tenant_id, *, enabled, channel, admin_name, ..., now)`. `record_change` locks the tenant
  row, then writes the column and the row.
- `auth/llm_consent.py`: consent texts, `text_sha256(version)`, and the CLI-facing `enable()` / `disable()` /
  `status()` built on the repository.
- `api/llm_access.py`: `llm_allowed` (bool dependency on `internal_operator_access`), `require_llm` (409),
  `parse_tenant` (pilot session or local demo), `LLM_DISABLED_DETAIL`, `DisabledProvider` sentinel (its
  `extract`, `map_columns` and `transcribe` raise `LlmDisabled`; `model = "disabled"`).
- `frontend/app/internal/LlmState.tsx`: `LlmStateProvider`, `useLlm()` (`"on" | "off" | "loading"`, error = off),
  `LlmOffNotice` banner.
- Tests: `tests/test_llm_consent.py` (model, repository, seed, CLI), `tests/test_llm_gate.py` (central gate, routes,
  `/parse`), `tests/test_llm_call_site_sweep.py` (sweep), `tests/pilot_pg.py` (shared disposable cluster helper),
  `tests/test_pilot_rls_auth.py` (real-PostgreSQL auth isolation), `frontend/app/internal/LlmState.test.tsx`.

Modified:
- `database/models/tenant.py`, `database/models/__init__.py`: new column and model.
- `database/session.py`: append-only guard for consents; `auth_session_scope(...)` (Q8).
- `database/seed.py`: demo SEED consent (create and existing branches, idempotent).
- `sourcing/llm_budget.py`: `LlmDisabled` and the consent check in `charge_llm_call`. This imports only
  `database.repositories`, no LLM code, so `test_llm_isolation` stays green.
- `api/internal_sourcing.py`: `get_extractor` depends on `llm_allowed`; `/quotes/{id}/extract` depends on
  `require_llm`; new `GET /internal/sourcing/settings/llm`.
- `api/operator_offers.py`: `get_mapper` / `get_transcriber` depend on `llm_allowed`. When OFF, document parse passes
  `mapper=None` and sentinels for the extractor and transcriber. XLSX stays deterministic; PDF and IMAGE get 409 and
  the document stays `PENDING`.
- `api/operator_inland.py`: `get_haulage_mapper` depends on `llm_allowed`; `/map-columns` depends on `require_llm`.
- `api/main.py`: `/parse/*` tenant dependency, gate and charge; `/parse/` added to the pilot-protected prefixes.
- `api/access.py`: expose `session_tenant(request)` (rename of `_session_tenant`) for `parse_tenant`.
- `auth/cli.py`: `llm-status`, `llm-enable`, `llm-disable`, `purge` (Q8).
- `auth/audit.py`: allow-listed events `llm_enabled`, `llm_disabled` (fields `tenant_id` only, never the admin name).
- `auth/config.py`: remove the Q8 startup refusal; comments mark Q7/Q9 as decided.
- `auth/service.py`, `database/repositories/auth_repository.py`: every query runs in a correctly keyed auth scope;
  cleanup is split (section 6.3).
- `database/pilot_rls.py`: `AUTH_TABLES`, auth policies, grants and revokes, state and unsafe-role checks, consent
  table and column grants.
- `tests/conftest.py`: `sourcing_world.enable_llm(tenant_id)` helper (writes a `CLI` consent through the repository).
- Frontend: `frontend/lib/internalSourcing.ts` (`operator.llmSettings`), `frontend/lib/parser.ts`
  (`credentials:"include"`, `LLM_DISABLED` message), `QuoteReview.tsx`, `Attachments.tsx`, `tariffs/page.tsx`,
  `sourcing/page.tsx`, `frontend/lib/operatorMessages.ts`.
- Docs (group 4): `README.md`, `docs/pilot-data-map.md`, `docs/pilot-postgres-rls.md`, the password-login plan
  (header, section 4, section 12), `AGENTS.md` section 6 (new decision block 6.F).

## 5. API

| Method / path | Request | Response | Access |
| --- | --- | --- | --- |
| `GET /internal/sourcing/settings/llm` | none | 200 `{"enabled": bool, "changed_at": iso8601 \| null, "consent_version": str \| null}` | `internal_operator_access` (demo or pilot session). Read-only; never returns the admin name, title or evidence. |
| `POST /internal/sourcing/quotes/{id}/extract` | unchanged | unchanged; 409 `LLM_DISABLED` when OFF | as today + `require_llm` |
| `POST /internal/sourcing/documents/{id}/parse` | unchanged | XLSX unchanged (deterministic, no mapper); PDF/IMAGE 409 `LLM_DISABLED` when OFF, document stays `PENDING`, attempt counter unchanged | as today; factories gated |
| `POST /internal/inland-tariffs/versions/{id}/map-columns` | unchanged | 409 `LLM_DISABLED` when OFF | as today + `require_llm` |
| `POST /parse/spot`, `POST /parse/tender` | unchanged `{text}` | unchanged; 400 for empty/oversized text; 401 `LOGIN_REQUIRED` (pilot, no session); 403 (no demo flag, not pilot); 409 `LLM_DISABLED`; 409 `LLM_DAILY_BUDGET_EXHAUSTED` | **new**: `parse_tenant` + gate + one charge (`SPOT_PARSE` / `TENDER_PARSE`, channel `API`) after text validation and before the provider call. Pilot: Origin check, body bound. |

The manual paths that remain available when LLM use is OFF are unchanged: quote line add and edit (`/quotes/{id}/lines`),
the inland column mapping editor (`/versions/{id}/mapping`), deterministic XLSX parse, and manual transcription of a
screenshot by adding lines by hand.

## 6. Q8 design: RLS on the auth tables

### 6.1 Settings and policies (installed by `python -m database.pilot_rls --apply`)

Transaction-local settings, all read with `nullif(pg_catalog.current_setting(name, true), '')`:
`cargoai.tenant_id` (existing), `cargoai.auth_user_id` (uuid), `cargoai.login_email` (normalized email),
`cargoai.session_token_hash` (64 hex), `cargoai.login_key` (64 hex, SHA-256 of the normalized email).

The column is `auth_users.email` (normalized), not `email_normalized`. Each table gets a restrictive fence and the
existing permissive `cargoai_access_v1 TO runtime USING (true) WITH CHECK (true)`:

```
auth_users          cargoai_auth_v1 RESTRICTIVE FOR ALL
  USING ((T IS NULL AND email = LOGIN_EMAIL) OR (tenant_id = T AND id = USER_ID))
  WITH CHECK (tenant_id = T AND id = USER_ID)
auth_sessions       cargoai_auth_v1 RESTRICTIVE FOR ALL
  USING ((T IS NULL AND token_hash = TOKEN) OR (tenant_id = T AND user_id = USER_ID))
  WITH CHECK (same expression)              -- lets the pre-tenant revoke-by-token UPDATE pass
auth_sessions       cargoai_auth_v1_insert RESTRICTIVE FOR INSERT
  WITH CHECK (tenant_id = T AND user_id = USER_ID)   -- no session insert without a resolved tenant and user
auth_login_attempts cargoai_auth_v1 RESTRICTIVE FOR ALL
  USING (key_kind = 'EMAIL' AND key_hash = LOGIN_KEY) WITH CHECK (same)
```

Consequences:
- An ordinary business transaction (tenant set, no `auth_user_id`) sees **zero** auth rows, even of its own tenant.
- With no setting at all (a raw pooled connection), the runtime role sees zero rows in all three tables.

Grants (runtime). The provisioner first runs `REVOKE ALL` on these tables for the runtime role and drops the old
`cargoai_scope_v1*` policies, because existing pilot DBs gave auth tables the tenant or global grants:
- `auth_users`: `SELECT`, `UPDATE (last_login_at, updated_at)`.
- `auth_sessions`: `SELECT, INSERT, DELETE`, `UPDATE (last_seen_at, revoked_at, revoke_reason)`.
- `auth_login_attempts`: `SELECT, INSERT, DELETE`.
- `tenant_llm_consents` (an ordinary tenant table with the standard policy): `SELECT` only. `tenants`: column list
  unchanged (no `llm_usage_enabled`).
- Maintenance: full DML on the auth tables (user CLI, purge). `SELECT, INSERT` on `tenant_llm_consents`, which is
  append-only like `sourcing_events`.

`_role_is_unsafe` also fails if the runtime role has any of:
- `INSERT` or `DELETE` on `auth_users`;
- `UPDATE` on `auth_users(id, tenant_id, email, password_hash, role, is_active)`;
- `UPDATE` on `auth_sessions(id, tenant_id, user_id, token_hash, expires_at, created_at)`;
- `UPDATE` on `auth_login_attempts`;
- `INSERT`, `UPDATE` or `DELETE` on `tenant_llm_consents`;
- `UPDATE` on `tenants(llm_usage_enabled)`;
- `TRUNCATE`, `REFERENCES` or `TRIGGER` on any auth table.

Use `has_column_privilege` and `has_table_privilege`.

`_state` and the policy-set check cover `TENANT_TABLES + AUTH_TABLES`, with the expected fences per auth table. A
pilot DB provisioned before this change therefore fails closed until provisioning is rerun. This is a documented
upgrade step.

### 6.2 `auth_session_scope` and `begin_tenant_transaction`

`database/session.py`:

```
auth_session_scope(engine, *, tenant_id=None, user_id=None, login_email=None, login_key=None, token_hash=None)
```

- Validates inputs **before** opening a session, in all modes including SQLite. `tenant_id` and `user_id` must be
  UUIDs and come together. `login_email` is a str of at most 320 characters with no NUL. `login_key` and
  `token_hash` must match `^[0-9a-f]{64}$`. At least one key must be set. Otherwise it raises `PilotIsolationError`.
- Stores `session.info["cargoai_tenant"]` and `session.info["cargoai_auth"] = {...}`.

`set_database_tenant` passes the auth dict to `begin_tenant_transaction(connection, tenant_id, auth=None)`:
- Non-PostgreSQL and maintenance mode: unchanged (no-op / maintenance check).
- Pilot RLS with `auth`: the tenant may be `None`. It runs the same role and policy-set checks, then runs one
  `SELECT set_config('search_path',...,true), set_config('cargoai.tenant_id', :t, true), set_config('cargoai.auth_user_id', :u, true), set_config('cargoai.login_email', :e, true), set_config('cargoai.session_token_hash', :h, true), set_config('cargoai.login_key', :k, true)`.
  Unset keys are passed as `''`, so nothing leaks between transactions on a pooled connection.
- Pilot RLS without `auth`: unchanged. A tenant UUID is required, and the auth settings are not set.

### 6.3 Every auth query and its scope

| Step (`auth/service.py`) | Scope (one transaction each) | Queries |
| --- | --- | --- |
| login 1: limits + lookup | `login_email=normalized, login_key=key` | `purge_key_failures(key, before=now-24h)` (new, key-scoped), `count_failures`, `find_user_by_email` |
| login failure (`_fail`) | `login_key=key` | `record_failure` |
| login 2: tenant step | `tenant_id, user_id` | `get_tenant` (tenant policy), `get_user`, set `last_login_at`, `purge_user_sessions(tenant, user, before=now-7d)` (new), `create_session` (INSERT check B) |
| login 3: clear + rotation | `login_key=key`, plus `token_hash=sha256(old_token)` only if a plausible old cookie was sent | `clear_failures`, `_revoke_presented` (may be another tenant's session, visible through the token branch) |
| resolve 1 | `token_hash` | `find_session_by_token_hash` |
| resolve 2 | `tenant_id, user_id` (from the row) | `get_user`, `get_tenant`, `get_session` + `last_seen_at` |
| logout | `token_hash` | find + revoke (`LOGOUT`) |
| `revoke_user_sessions` | `tenant_id, user_id` | bulk update of that user's sessions |
| global `_purge` | **only when `pilot_rls.enabled()` is false** (SQLite and non-RLS PostgreSQL, identical to today) | `purge_failures`, `purge_sessions` |
| CLI (all commands) | unchanged `session_scope`, maintenance role under RLS | includes the new `purge` |

Cross-tenant cleanup under RLS: the new `python -m auth.cli purge` command (`CARGOAI_DB_MAINTENANCE=1`) deletes
attempt rows older than 24 h and sessions past `SESSION_PURGE_AFTER`, across tenants. It prints the counts and emits
no personal data. The docs recommend a daily scheduled task on the admin host. Without that task, growth stays small:
each login already purges its own key's attempts and its own user's old sessions.

### 6.4 Why a maintenance CLI and not a SECURITY DEFINER function

FORCE RLS binds the function owner, who is the table owner. A definer function would therefore need either a
BYPASSRLS owner, which is a new privileged object the provisioner must verify and protect from `CREATE`, or its own
setting-keyed policy branch, which any runtime SQL could also set. Neither adds protection over the policies. The
maintenance role already exists and is verified, and it is how backups, seed and onboarding run today.

### 6.5 Residual risk (document it, do not hide it)

Setting-keyed RLS stops bulk and accidental reads: application bugs, missing predicates, and casual queries with the
runtime credential. A party that can run **arbitrary SQL** as the runtime role can call `set_config` itself and read
one known email's hash at a time. This is the same trust boundary as the existing tenant RLS. Bulk `SELECT * FROM
auth_users` returns nothing. Argon2id (RFC 9106 low-memory) remains the last line of defence.

### 6.6 Startup

Remove the `CARGOAI_PASSWORD_LOGIN=1` + `CARGOAI_PILOT_RLS=1` refusal from `auth.config.check_startup`. The other
guards stay: demo flags, maintenance, origin. If policies are missing, the first auth transaction fails closed with
"incomplete", and login answers 503.

## 7. LLM vs deterministic

- LLM (OpenAI, unchanged prompts): carrier reply extraction, document extraction, image transcription, tariff and
  haulage column mapping, and the spot and tender parsers. They are reachable only after `charge_llm_call` confirms
  the effective consent.
- Deterministic (no LLM, ever): consent state and gate, CLI, audit, budget counting, all of Q8 (policies, settings,
  hashing, purge), XLSX reading with known headers or saved mappings, pricing and D2D. Decimal arithmetic is
  unaffected. `pricing/`, `rate_management/` and `sourcing/` gain no LLM import (`test_llm_isolation`).

## 8. Tasks

Per task, run only the related tests. At the end of each group, run the full backend suite, then the frontend suite
plus `tsc`, once each in sequence. Then follow the AGENTS.md section 8 checklist, add a Devir günlüğü row, commit and
push.

### Group 1: Q1 backend

**T1.1 (M) Consent model, migration 0015, repository, seed.**
Files: `database/models/llm_consent.py`, `database/models/tenant.py`, `database/models/__init__.py`,
`migrations/versions/0015_tenant_llm_consent.py`, `database/repositories/llm_consent_repository.py`,
`database/session.py` (append-only guard), `database/seed.py`; head-revision and `TABLES` test updates.
Accept:
- Upgrade and downgrade on SQLite, with the drift test green. Downgrade refuses when a `CLI` row exists.
- A new tenant has `llm_enabled == False`.
- `llm_enabled` is False in each of these cases: column true but no row; latest row disabled; latest row with an
  unknown version; tenant inactive; tenant missing; repository query raising (patched).
- Updating or deleting a consent row, by ORM or in bulk, raises.
- `sequence_no` increments per tenant.
- `seed_demo` leaves demo-forwarder ON on both a fresh DB and an existing DB without a consent row. Rerunning seed
  adds no second row.
Tests: `tests/test_llm_consent.py` (model, repository, seed parts).

**T1.2 (S) Central gate in `charge_llm_call`.**
Files: `sourcing/llm_budget.py`, `tests/conftest.py` (`enable_llm` helper). The existing tests that run mocked LLM
paths on non-demo tenants now need `enable_llm(...)`, for example `test_should_fix_group.py` and
`test_inland_tariffs_b2.py`. Find them by running the suite. This is an intended change; do not weaken assertions.
Accept:
- `LlmDisabled(LlmBudgetExhausted)` with code `LLM_DISABLED` and status 409. It subclasses `LlmBudgetExhausted` so
  `tariff_pdf` and `tariff_xlsx` propagate it rather than converting it to a per-page ACK.
- The check runs after the tenant lock and before `record_event`. When OFF, no `LLM_BUDGET` event is written.
- `run_extraction`, `parse_document` (PDF, IMAGE, XLSX with mapper) and `inland_tariffs.map_columns`, each with fake
  providers on an OFF tenant, raise 409. The fake provider is never called, the attempt counters are unchanged, and
  the document stays `PENDING`.
- OFF committed between page 1 and page 2 of a two-page PDF: the fake extractor is called once and the request
  ends with 409.
Tests: `tests/test_llm_gate.py` (central part).

**T1.3 (M) Route gates, provider factories and state endpoint.**
Files: `api/llm_access.py`, `api/internal_sourcing.py`, `api/operator_offers.py`, `api/operator_inland.py`.
Accept:
- With the tenant OFF and the real factories (no overrides), these routes return 409 `LLM_DISABLED` without
  constructing a provider (`openai.OpenAI.__init__` tripwire count 0): `/extract`, `/map-columns`, PDF parse and
  IMAGE parse.
- XLSX parse on an OFF tenant still succeeds deterministically with `mapper=None`.
- With providers overridden (route gate bypassed), the central gate still returns 409.
- The settings endpoint returns `{enabled, changed_at, consent_version}` for demo and pilot sessions, and the body
  never contains `admin_name` or `evidence_ref`.
- The settings endpoint is covered by the existing "every `/internal` route has `internal_operator_access`" sweep
  and the GET-no-side-effects test.
- Tenant isolation: tenant A ON, tenant B OFF, each sees its own state, and B's extract returns 409.
Tests: `tests/test_llm_gate.py` (route part).

**T1.4 (M) `/parse/*` tenant resolution, gate and budget.**
Files: `api/main.py`, `api/access.py`, `api/llm_access.py`; intended test updates in `tests/test_database.py`,
`tests/test_frontend_api_contract.py` and `tests/test_pricing.py` (set the demo flag and tenant, seed with consent).
Accept:
- No flags: 403. Local demo with demo-forwarder ON: 200, and one `LLM_BUDGET` event with purpose `SPOT_PARSE`.
- Empty or oversized text: 400 with no charge.
- Demo tenant switched OFF: 409 and the patched parser is not called.
- Pilot mode: no cookie returns 401 `LOGIN_REQUIRED`; a valid session for an OFF tenant returns 409; for an ON
  tenant, 200.
- Pilot POST to `/parse/spot` without the exact Origin returns 403 `ORIGIN_REJECTED`; an oversized Content-Length
  returns 413.
- Daily budget exhausted: 409 `LLM_DAILY_BUDGET_EXHAUSTED`.
- The CORS preflight test still passes.
Tests: `tests/test_llm_gate.py` (parse part) and the updated files.

**T1.5 (M) Admin CLI with audit.**
Files: `auth/llm_consent.py`, `auth/cli.py`, `auth/audit.py`.
Commands: `llm-status --tenant-slug`, `llm-enable --tenant-slug --admin-name [--admin-title] [--evidence-ref]`,
`llm-disable --tenant-slug --admin-name [--reason]`.
Accept (prompt monkeypatched):
- Enable prints the tenant name, the slug and the full current consent text with its version, then requires typing
  `ENABLE <slug>` exactly. Any other input aborts with no row written. There is no `--yes` flag or environment
  bypass.
- Enable when already ON with the current version is refused ("already enabled"). Disable when already OFF prints
  "already off" and writes no row.
- Enable writes the column and a row with the text SHA-256. Disable does the same with no confirmation prompt, and
  the next `llm_enabled` call returns False.
- An empty or overlong `--admin-name` (over 200 characters) is refused.
- Under `CARGOAI_PILOT_RLS=1` without maintenance mode, the command is refused (existing rule).
- Audit lines `llm_enabled` / `llm_disabled` carry only `event` and `tenant_id`. caplog never contains the admin name.
- `llm-status` shows the state, the version, the time and the admin name. This is a host-only command.
Tests: `tests/test_llm_consent.py` (CLI part).

**T1.6 (S) Call-site sweep test.**
Files: `tests/test_llm_call_site_sweep.py`.
Accept:
- **Static:** an AST scan of every `.py` outside `tests/`, `evaluation/`, `migrations/`, `.venv/` and `frontend/`
  finds the modules that import `openai` or the LLM modules listed in `test_llm_isolation.FORBIDDEN_MODULES`. Within
  `app/`, only the LLM modules themselves are exempt; `app/*_cli.py` is scanned. The set found must equal the
  registry `{api/main.py, api/internal_sourcing.py, api/operator_offers.py, api/operator_inland.py,
  app/carrier_reply_cli.py}`. A new importer fails with "register and gate this LLM call site".
- **Routes:** walking `app.routes` and the dependant trees, every route that uses a provider factory, or is
  `parse_spot` / `parse_tender`, depends on `llm_allowed` or `require_llm`. That route set equals the expected five.
- **Runtime:** parametrized over the five routes plus the `sourcing.cli extract` path (`app/carrier_reply_cli`
  style, with an injected fake). With the tenant OFF: status 409 (CLI: non-zero exit with `LLM_DISABLED` on stderr),
  and zero calls on the tripwires `openai.OpenAI.__init__`, `app.spot_parser.client.responses.create`,
  `app.tender_parser.client.responses.create`, `app.document_model.request_structure` and the fake providers. With
  the tenant ON and fakes: success and exactly one charge per provider call.

### Group 2: Q1 frontend

**T2.1 (S) State client and provider.**
Files: `frontend/lib/internalSourcing.ts` (`operator.llmSettings(signal)`), `frontend/app/internal/LlmState.tsx`,
`frontend/lib/operatorMessages.ts`, `frontend/lib/parser.ts`.
Accept:
- `useLlm()` returns `loading`, then `on` or `off`. A fetch error or an unexpected shape gives `off` (fail closed).
  A 401 follows the existing login redirect.
- `LlmOffNotice` renders only when the state is `off`.
- `TR_CODES.LLM_DISABLED` exists.
- `parser.ts` sends `credentials:"include"`. A 409 whose `detail.status` is `LLM_DISABLED` throws "AI extraction is
  turned off for this company. Enter the shipment details manually." The main page is English-only, as today.
- `parser.test.ts` and `page.test.tsx` exact-init assertions gain `credentials` (an intended change).
Tests: `LlmState.test.tsx`, `parser.test.ts`.

**T2.2 (M) Disabled buttons and banners.**
Files: `sourcing/page.tsx` and `tariffs/page.tsx` (wrap in `LlmStateProvider`, show `LlmOffNotice`),
`QuoteReview.tsx`, `Attachments.tsx`, `tariffs/page.tsx` `VersionView`, `frontend/lib/operatorMessages.ts`.
Accept:
- When the state is `off` or `loading`:
  - Extract / Re-extract is disabled, with the hint "AI extraction is off. Add charge lines manually below."
  - Parse is disabled for PDF and IMAGE with the hint "AI reading is off for this company. Add the lines by hand."
  - XLSX "Parse attachment" stays enabled.
  - "Propose column mapping (AI…)" is disabled, with the hint "AI is off. Use Edit column mapping."
- The banner text is "AI features are off for this company. No content is sent to an AI service. A company
  administrator can ask CargoAI to turn them on."
- A server 409 `LLM_DISABLED` on any action refreshes the state, so the buttons become disabled.
- The EN default and the TR texts come from the single dictionary; tsc enforces this through `Message`.
- Existing operator tests stay green; their mocks answer the settings fetch with `enabled:true`.
- New tests cover OFF in EN and TR.
Tests: `Operator.test.tsx`, `OfferTools.test.tsx`, `tariffs/page.test.tsx`, plus a new OFF case in each.

### Group 3: Q8 auth-table RLS

**T3.1 (M) Provisioner: auth category, policies, grants, checks.**
Files: `database/pilot_rls.py`, `tests/test_auth_migration.py` (category assertions move to `AUTH_TABLES`: intended).
Accept (SQLite and unit level):
- `AUTH_TABLES` is disjoint from `TENANT_TABLES` and `GLOBAL_TABLES`, and `tenant_llm_consents` is in
  `TENANT_TABLES`.
- The generated policy SQL matches section 6.1. A string test on the statements issued to a recording connection
  covers this.
- `tenants` grants still exclude `llm_usage_enabled`.
Real-PostgreSQL assertions are in T3.5.

**T3.2 (M) `auth_session_scope` and the transaction auth branch.**
Files: `database/session.py`, `database/pilot_rls.py`.
Accept:
- Invalid inputs raise before any connection is opened: non-hex token, uppercase hex, 321-character email, a
  `tenant_id` without a `user_id`, no key at all. This holds on SQLite too.
- On SQLite the scope is a plain session.
- A pilot transaction without `auth` and without a tenant is still refused ("verified tenant").
Tests: `tests/test_auth_service.py` or a new section in `tests/test_pilot_rls.py` (the non-PG part).

**T3.3 (M) Service and repository scoping, purge command.**
Files: `auth/service.py`, `database/repositories/auth_repository.py` (`purge_key_failures`,
`purge_user_sessions`), `auth/cli.py` (`purge`), docstrings.
Accept:
- Each service step uses exactly the scope in section 6.3. A spy on `auth_session_scope` records the keyword
  sets per call for login success, login failure, rotation with a foreign-tenant cookie, resolve and logout.
- All existing `test_auth_service`, `test_auth_api` and `test_auth_cli` tests stay green on SQLite without edits,
  except the startup tests (T3.4).
- With pilot RLS off, the global purge behaves as today. `auth.cli purge` deletes old rows of two tenants and old
  attempt rows, and prints counts only.

**T3.4 (S) Remove the startup refusal.**
Files: `auth/config.py`, `tests/test_auth_api.py` (the two Q8 refusal tests become "starts with both flags": an
intended change).
Accept:
- `check_startup()` succeeds with `CARGOAI_PASSWORD_LOGIN=1` + `CARGOAI_PILOT_RLS=1` and a valid https origin.
- The demo-flag and maintenance refusals are unchanged.

**T3.5 (M) Real-PostgreSQL isolation tests.**
Files: `tests/pilot_pg.py` (move the cluster setup out of the `test_pilot_rls.py` fixture, parameterize the port, and
keep `test_pilot_rls.py` behaviour identical), `tests/test_pilot_rls_auth.py`.
- Skip on Windows and when `CARGOAI_TEST_PG_BIN` is unset, as today. Run under WSL.
- Set up users, sessions and attempts for tenants A and B **before** provisioning, or through a maintenance login,
  because FORCE RLS binds the owner afterwards.
Accept:
- A raw runtime connection with no setting gets `count(*)` = 0 on all three auth tables. A normal tenant-A business
  transaction also sees 0 auth rows.
- A scope with `login_email` set to A1 returns exactly one row, and `password_hash` returns only A1's hash. Other
  users' hashes are unreadable: B1's email in the predicate returns 0 rows.
- A scope with tenant A and user A1 sees only A1 in `auth_users` and only A1's sessions. A predicate on
  `tenant_id = B` returns 0.
- A scope with B's `token_hash` sees and can revoke exactly that session. An INSERT of a session in that pre-tenant
  scope fails.
- A scope with `login_key` sees only that key. Inserting another key fails, and deleting all rows affects only that
  key.
- The runtime role cannot `UPDATE auth_users SET password_hash`, `INSERT INTO auth_users`,
  `UPDATE tenants SET llm_usage_enabled` or `INSERT INTO tenant_llm_consents`. Each attempt is a DBAPIError.
- End to end with `CARGOAI_PILOT_RLS=1`: `service.login`, `resolve_session`, `logout`, and rotation of a tenant-B
  cookie at a tenant-A login all succeed.
- HTTP `TestClient` with both flags: login, then `/internal/sourcing/requests` returns only tenant A's data.
- A maintenance login runs `auth.cli purge` across tenants and `create-user`.
- Rerunning provisioning on a DB provisioned the old way drops the old policies and revokes the broader grants.
- Removing FORCE on `auth_users` makes auth scopes and business transactions fail with "incomplete".
- `provision` refuses a runtime role granted `UPDATE (password_hash)`.

### Group 4: docs

**T4.1 (S) README, data map, RLS guide.**
Files: `README.md`, `docs/pilot-data-map.md`, `docs/pilot-postgres-rls.md`.
Accept:
- README: an "LLM usage per company" section (default OFF, CLI commands, demo seed, what stays manual). The pilot
  login section says it now runs with pilot RLS and needs the daily `auth.cli purge`.
- Data map:
  - `tenant_llm_consents` (admin name and title, evidence reference, retention for the tenant's lifetime, never in
    the browser or the logs);
  - OpenAI transfer only for ON tenants;
  - auth tables now under RLS;
  - Q7/Q9 values: 15-minute window, 5 per email, 30 per IP (memory only), idle 2 h, absolute 12 h.
- RLS guide:
  - the auth category, the settings and the policy table, plus the grants table rows;
  - upgrade: run `alembic upgrade head`, then rerun provisioning **before** restarting the API;
  - schedule the purge task;
  - the residual risk from section 6.5.

**T4.2 (S) Decision records.**
Files: `docs/plans/2026-12-12-pilot-password-login.md`, `AGENTS.md` (section 6: new block "F. Pilot security
decisions (12 December 2026)"; section 2: the auth line updated to "pilot login exists; LLM per tenant consent,
default OFF"), `auth/config.py` (comments only).
Accept:
- In the password-login plan, the header scope-cut note says T3 is superseded by this plan. Section 4 points to
  section 6 here. Section 12 marks Q1, Q7, Q8 and Q9 as **decided 2026-12-12** with one line each, and lists Q2–Q6
  and Q10–Q13 as still open.
- No code behaviour changes in this task.

## 9. Still open (not decided, not built)

Q2 more roles (tenant admin in the browser), Q3 MFA, Q4 deployment topology and forwarded headers, Q5 IP data, Q6
browser or email password reset, Q10 breached-password check, Q11 pepper, Q12 persistent auth audit table, Q13
real-tenant onboarding (controller details).

## 10. Risks and edge cases

- **Tests on non-demo tenants** that exercise mocked LLM paths break once the gate exists. Fix them with
  `enable_llm`, which is an intended change, and never by loosening the gate.
- **Existing demo databases** have no consent row until the seed runs. Both demo launchers run `seed_demo`, and T1.1
  covers the existing-tenant branch. A DB migrated but not reseeded shows "AI off", which is fail-closed and safe.
- **Race between OFF and an in-flight call:** at most the call already sent completes. It is documented, and the
  two-page test in T1.2 covers it.
- **Frontend 403 semantics:** never use 403 for `LLM_DISABLED`.
- **Pilot DB upgrade order:** new code against a DB that was not reprovisioned fails closed with "incomplete" and
  returns 503 everywhere. The upgrade runbook covers this (T4.1).
- **Pooled connections:** every auth scope sets all five settings, unset ones to `''`, so no value survives into the
  next transaction. The pooled-connection assertion in T3.5 covers this.
- **Email normalization:** the policy compares `auth_users.email` with the setting byte for byte. The service always
  sets the `normalize_email()` output, and a test with a case or NFKC variant logs in under RLS.
- **Cross-tenant rotation revoke:** it runs in the token scope, never in the new tenant's scope (preserves `de2b952`).
- **Model A:** the consent attaches to the tenant regardless of `tenant_type`, with no FORWARDER assumption.
- **Duplicate CLI runs:** enable and disable are idempotent through the state check under the tenant lock, and
  `sequence_no` uniqueness prevents a double write from racing CLIs.

## 11. Blocking questions

None. Defaults chosen: the draft consent text v1 (the owner can supersede it with v2 before the first real
enablement), host-CLI-only switching in both directions, `/parse/*` available to pilot sessions under the gate, and
`/parse/*` counted in the daily LLM budget.
