# Pilot password login (decision 6.E.1)

Status: approved by the owner on 2026-12-12 ("pilot için e-posta + şifre girişi"), with the rule that any
security decision the implementer is not sure about is left out and logged as a question. Scope cuts made at
approval (they become open questions, see section 12):
- **T3 is not built.** Excluding the auth tables from tenant RLS (accepted cost: the runtime role reads all
  password hashes) is exactly Q8. Instead, the API refuses to start with `CARGOAI_PASSWORD_LOGIN=1` together
  with `CARGOAI_PILOT_RLS=1` until Q8 is decided. Password login therefore runs only without pilot RLS for now.
  **Superseded 2026-12-12:** Q8 was decided (strictest option) and T3 is replaced by section 6 of
  `docs/plans/2026-12-12-tenant-llm-consent-and-auth-rls.md`. The auth tables now have their own RLS policies and
  the startup refusal is removed; password login runs together with pilot RLS.
- **No IP data is stored (Q5).** The per-IP limit is kept in process memory only (lost on restart, per worker);
  the database keeps only the hashed-email failure rows.

## 1. Goal and scope

Pilot users log in with email and password. Each user belongs to exactly one tenant. The server keeps the
session, and the session decides which tenant the `/internal/*` operator routes use. Without a valid session,
no operator route can be reached in pilot mode. The local demo (`start-sales-demo.ps1`, `start-backend.ps1`
with `CARGOAI_LOCAL_DEMO=1` / `CARGOAI_LOCAL_INTERNAL_OPERATOR=1`) behaves exactly as it does today.

Out of scope (do not build):
- Self-registration, invitations, any email sending (password reset by email, lockout notices).
- OIDC/SSO (decision 6.E.1: later), MFA/TOTP, "remember me".
- Roles beyond a single `OPERATOR` role. `/admin/rates` (`internal_access`) stays 403.
- Customer-facing routes (`/quote/spot`, `/quote/lookups`, `/sourcing`, `/email/*`, `/parse/*`) keep using
  `local_demo_tenant` unchanged. In pilot mode they stay 403 because the demo flags are absent.
- Self-service password change in the browser.
- Model A organizations (SHIPPER/CARRIER logins). The user to tenant binding must not assume
  `tenant_type == FORWARDER`.
- Everything listed in section 12 (open security questions).

## 2. Modes (core decision)

New flag `CARGOAI_PASSWORD_LOGIN` (`0`/`1`, anything else raises, same pattern as `pilot_rls.enabled()`).

| Mode | Flags | `/internal/*` tenant source |
| --- | --- | --- |
| Local demo (today) | `CARGOAI_PASSWORD_LOGIN` unset/0, `CARGOAI_LOCAL_INTERNAL_OPERATOR=1` | loopback check + `CARGOAI_DEMO_TENANT_ID`, slug must be `demo-forwarder` (unchanged) |
| Disabled (today, no flags) | none | 403 (unchanged) |
| Pilot | `CARGOAI_PASSWORD_LOGIN=1`, no demo flags | session cookie only; 401 without a valid session |

- `internal_operator_access` checks the session first, but only when password login is enabled. Otherwise
  it uses the existing demo path. A startup guard in `api/main.py` makes the two modes mutually exclusive:
  the API refuses to start if `CARGOAI_PASSWORD_LOGIN=1` is set together with `CARGOAI_LOCAL_DEMO=1` or
  `CARGOAI_LOCAL_INTERNAL_OPERATOR=1`. So only one path is ever live, and a misconfigured pilot can never
  fall back to the env tenant.
- Why a separate flag instead of "login whenever no demo flag is set": with no flags, today's behaviour
  (403, so the frontend shows "operator mode disabled") and the existing tests stay valid. Pilot mode is an
  explicit opt-in, so access fails closed.
- `execute()` in `api/internal_sourcing.py` currently requires `tenant.slug == "demo-forwarder"`. New rule:
  `tenant.is_active and (password_login_enabled() or tenant.slug == "demo-forwarder")`. This lifts the
  demo-only lock only for session-authenticated tenants, as decision 6.C.4 allows ("real tenants once
  login/security work is done"). The same pattern does NOT change `api/main.py`, `api/lookups.py` or
  `api/sourcing.py`.

## 3. Data model and migration

Migration `migrations/versions/0014_pilot_password_auth.py`, revision `0014_auth`, down_revision `0013_d2d`.
If the tender/lot plan lands first and takes 0014, rebase this one onto that head. Downgrade drops the three
tables. New model file `database/models/auth.py`, registered in `database/models/__init__.py`.

`auth_users`
- `id` UUID PK, `tenant_id` UUID FK `tenants.id` NOT NULL (index), `UniqueConstraint(tenant_id, id)`.
- `email` String(320) NOT NULL, **globally unique**. Stored normalized: strip, NFKC, lowercase. One email
  maps to one tenant, so login needs no tenant selector.
- `password_hash` String(255) NOT NULL (argon2 PHC string).
- `role` String(16) CHECK IN (`'OPERATOR'`), default `OPERATOR`.
- `is_active` bool default true, `password_changed_at`, `last_login_at` (nullable), `created_at`/`updated_at`.
- No name, phone or other personal fields (data minimization).

`auth_sessions`
- `id` UUID PK, `tenant_id` + `user_id` with composite FK to `auth_users(tenant_id, id)` (`tenant_fk`).
- `token_hash` String(64) unique: hex SHA-256 of the opaque token. The raw token is never stored.
- `created_at`, `last_seen_at`, `expires_at` (absolute), `revoked_at` nullable,
  `revoke_reason` CHECK IN (`LOGOUT`,`LOGIN_ROTATION`,`USER_DISABLED`,`PASSWORD_RESET`,`ADMIN_REVOKE`) nullable.
- Index on `user_id`.

`auth_login_attempts` (failures only, retained 24 h)
- `id` UUID PK, `key_kind` CHECK IN (`'EMAIL'`,`'IP'`), `key_hash` String(64) (SHA-256 of the normalized
  email or the client IP), `attempted_at`. Index `(key_kind, key_hash, attempted_at)`.
- No `tenant_id`, because the attempt happens before any tenant is known and may use an unknown email.

The schema drift test must pass, and the migration must run up and down on SQLite.

## 4. Email lookup before the tenant is known (PostgreSQL RLS)

> **Superseded 2026-12-12 (Q8 decided).** The design below (auth tables without RLS, runtime role reads every
> hash) was never built. The implemented design is section 6 of
> `docs/plans/2026-12-12-tenant-llm-consent-and-auth-rls.md`: setting-keyed restrictive policies on the auth tables,
> `auth_session_scope` with transaction-local settings, and the `auth.cli purge` maintenance command.

Problem: `pilot_rls.TENANT_TABLES` includes every table that has a `tenant_id` column, and
`begin_tenant_transaction` refuses a pilot transaction that has no verified tenant UUID. Login and session
lookup happen before a tenant is known.

Decision: introduce an explicit third table category, `AUTH_TABLES = ("auth_users", "auth_sessions",
"auth_login_attempts")`, in `database/pilot_rls.py`.
- These tables are excluded from both `TENANT_TABLES` and `GLOBAL_TABLES`. They get no tenant RLS policy,
  only narrow column grants for the runtime role:
  - `auth_users`: `SELECT`, `UPDATE (last_login_at, updated_at)`.
  - `auth_sessions`: `SELECT, INSERT, DELETE`, `UPDATE (last_seen_at, revoked_at, revoke_reason)`.
  - `auth_login_attempts`: `SELECT, INSERT, DELETE`.
  - Maintenance role: full DML (user CLI). Owner: DDL only, as today.
- `_role_is_unsafe` also fails if the runtime role can `INSERT/DELETE` on `auth_users`, can `UPDATE` its
  `email`, `password_hash`, `tenant_id`, `role` or `is_active`, or has `TRUNCATE` on any auth table.
- New `auth_session_scope(engine)` in `database/session.py` sets `session.info["cargoai_auth"] = True`.
  In pilot mode, `begin_tenant_transaction` runs the same role and policy-set checks but sets
  `cargoai.tenant_id` to `''`. As a result, any tenant table touched inside an auth transaction returns zero
  rows (fail closed). Auth code uses only auth tables in this scope. Tenant checks (`tenants.is_active`)
  run in a separate `session_scope(engine, tenant_id)` after the password is verified.
- Reason: this is the smallest change that keeps every business table under RLS. It avoids SECURITY DEFINER
  functions, which FORCE RLS would bind anyway, and avoids a second database login.
- Accepted cost: the application login can read every pilot user's password hash. See open question Q8 for
  the stricter alternative.
- Real PostgreSQL verification belongs in `tests/test_pilot_rls.py` (skipped on Windows; run under WSL
  with `CARGOAI_TEST_PG_BIN`).

## 5. Security decisions

**Password hashing:** use argon2id via `argon2-cffi`. This is a new dependency: add
`argon2-cffi>=25.1,<26` to `requirements.txt`, following the existing range-pin style. Use
`PasswordHasher.from_parameters(argon2.profiles.RFC_9106_LOW_MEMORY)` (t=3, m=64 MiB, p=4).
- Why not `hashlib.scrypt`: it would need hand-rolled encoding and parameter versioning. argon2id is the
  OWASP first choice, and argon2-cffi ships Windows wheels and handles salt and constant-time verify.
- `argon2` is imported **lazily** inside `auth/passwords.py`, and only on the login/CLI path. An existing
  venv without the package (the import check in `start-sales-demo.ps1` does not list it) therefore still
  starts the demo. `start-sales-demo.ps1` stays unchanged.
- Tests inject `argon2.profiles.CHEAP` through a parameter. Production code never selects it.
- No automatic rehash on login: the runtime role cannot update `password_hash`. Hash parameter upgrades go
  through `reset-password`.

**Password policy** (NIST 800-63B style, enforced only in the CLI, where passwords are set):
- 12 to 128 characters after NFKC normalization. No composition rules.
- Rejected if it contains the email local part, or appears in a small bundled offline common-password list
  (`auth/common_passwords.txt`, about 1,000 entries). No network breach check.
- Login applies the same NFKC normalization. Login inputs are bounded (email at most 320 characters,
  password at most 128).

**Sessions:**
- Token: `secrets.token_urlsafe(32)`. The database stores only its SHA-256 hash.
- Cookie `__Host-cargoai_session`: `HttpOnly; Secure; SameSite=Strict; Path=/`, no `Domain`,
  `Max-Age` = remaining absolute lifetime.
- Lifetime: idle 2 h, absolute 12 h (one working day). These are module constants, not env flags.
- `last_seen_at` is updated at most once per 60 s.
- Rotation: every successful login issues a new token. If the login request already carries a session
  cookie, that old row is revoked (`LOGIN_ROTATION`). Mid-session rotation is not needed, because
  privileges never change during a session.
- Logout (`POST /auth/logout`) revokes the row and clears the cookie. It is idempotent.
- `disable-user`, `reset-password` and `revoke-sessions` (CLI) revoke all of the user's sessions.
- A session is invalid if any of these hold: revoked, idle-expired, absolute-expired, user inactive, or
  tenant inactive (tenant checked in `execute()` and `/auth/session`).
- Expired rows older than 7 days are purged at login.
- Why SameSite=Strict works across ports: cookies ignore ports, and same host on a different port counts
  as same-site. This requires the frontend and API to use the **same hostname** (see risks).
- `Secure` requires HTTPS. Browsers treat `http://localhost` as a secure context, so local login testing
  works. Backend tests use `TestClient(base_url="https://testserver")`.

**CSRF** (cookie-authenticated, cross-port fetch):
- CORS keeps the exact single origin `CARGOAI_FRONTEND_ORIGIN` and sets `allow_credentials=True`
  **in all modes**.
  - Reason: the frontend always sends `credentials: "include"` on `/internal` and `/auth` fetches. A
    credentialed fetch fails in the browser if the response lacks `Access-Control-Allow-Credentials`, which
    would break the demo.
  - The demo has no cookies, so this changes nothing there.
  - Startup refuses `*` and multiple origins. In pilot mode it also refuses non-`https` origins, except
    `http://localhost:3000` / `http://127.0.0.1:3000`.
- Origin check middleware (pilot mode only): every `POST/PUT/PATCH/DELETE` to `/internal/*` or `/auth/*`
  must carry an `Origin` header exactly equal to `CARGOAI_FRONTEND_ORIGIN`. A missing or different Origin
  gets 403 `{"status":"ORIGIN_REJECTED"}`. This also covers login CSRF.
- No CSRF token. SameSite=Strict, the exact-origin check and exact-origin CORS together cover same-site
  sibling hosts and cross-site pages. Raw-body uploads (image, inland Excel) cannot use a custom-header
  scheme without extra preflight changes.
- GET routes must stay free of side effects. A test enumerates `/internal` GET routes.

**Attempt limiting** (stored in the database, so it works across workers):
- Per email key: 5 failures in a sliding 15 min window lead to 429 until the window frees up.
- Per IP key: 30 failures in 15 min lead to 429.
- The email key uses the normalized email whether or not the account exists. Unknown and known emails
  therefore lock identically, so lockout does not reveal which accounts exist.
- Order: check the limits (429 without verifying the hash). Then look up the user. Always run
  `argon2.verify`, against a precomputed dummy hash for an unknown email, using the same parameters.
  Disabled users and inactive tenants also run verify and then fail.
- Every failure returns the same 401 `{"detail":"Invalid email or password"}`. Every lockout returns the
  same 429 `{"detail":"Too many attempts. Try again later."}` with no `Retry-After`.
- On failure, insert one EMAIL row and one IP row. On success, delete that email key's failure rows. Rows
  older than 24 h are deleted on each login.
- Client IP = `request.client.host` only. Forwarded headers are never parsed in the app; see Q4.
- Known pilot risk: an attacker can lock out a known account for 15 minutes. CLI `unlock` clears it.

**422 redaction:** FastAPI's default validation error echoes `input`, which could include the password.
`/auth/login` returns a fixed `422 {"detail":"Invalid login request"}`. The password field is `SecretStr`.

**Cache:** extend the `Cache-Control: no-store` middleware from `/internal/` to `/auth/`.

## 6. API

New router `api/auth_routes.py` (prefix `/auth`, tag "Pilot login"), included in `api/main.py`.

| Method/path | Request | Response | Rules |
| --- | --- | --- | --- |
| `POST /auth/login` | `{email: str<=320, password: SecretStr<=128}` | 200 `{user:{email, role, tenant_name}, expires_at}` + Set-Cookie | Pilot mode only (otherwise 403 `PASSWORD_LOGIN_DISABLED`). Origin check, 401/429 generic as in section 5. |
| `POST /auth/logout` | none | 204 + expired cookie | Origin check. Idempotent (204 without a cookie too). |
| `GET /auth/session` | cookie | 200 `{mode:"password", user:{email, role, tenant_name}, idle_expires_at, expires_at}`; 401 `LOGIN_REQUIRED` without a valid session; in non-pilot mode 200 `{mode:"local", user:null}` | Read-only, does not extend the absolute lifetime. |

`/internal/*` (all current routers: `internal_sourcing`, `operator_offers`, `operator_reminders`,
`operator_road`, `operator_inland`):
- Pilot mode without a valid session: 401 `{"status":"LOGIN_REQUIRED"}`.
- Wrong Origin on an unsafe method: 403. Inactive tenant: 403.
- Responses never contain the token or the hash.
- The frontend treats 401 as "go to login" and 403 as "operator mode disabled", which is its current
  meaning.

## 7. LLM vs deterministic

No LLM anywhere in this feature. Hashing, token generation, attempt limiting, tenant resolution and
cookie handling are deterministic standard-library or argon2 code. Existing LLM operator routes (reply
extraction, document parse, column mapper) become reachable for real tenants in pilot mode. See Q1.

## 8. Audit logging

- Logger `uvicorn.error.cargoai.auth`, one compact JSON line per event, in the same style as
  `api/request_logging.py`.
- Events: `login_succeeded`, `login_failed` (reason `BAD_CREDENTIALS|USER_INACTIVE|TENANT_INACTIVE`, logged
  server-side only and never returned to the client), `login_throttled` (key kind), `logout`,
  `session_rejected` (reason `EXPIRED_IDLE|EXPIRED_ABSOLUTE|REVOKED|UNKNOWN`), and CLI `user_created`,
  `user_disabled`, `user_enabled`, `password_reset`, `sessions_revoked`, `user_unlocked`.
- Fields: `event`, `user_id` (UUID or null), `tenant_id` (or null), `reason`, `session_id`
  (row UUID, never the token).
- **Never logged:** password, token, token hash, cookie, raw email, IP, user agent. Unknown-email failures
  log `user_id: null`.
- Not persisted in the database (Q14).

## 9. Files

New:
- `auth/__init__.py`. New package, kept outside `api/` so the CLI can use it without FastAPI.
- `auth/config.py`: `password_login_enabled()`, lifetimes, limits, cookie name, origin validation.
- `auth/passwords.py`: normalization, policy check, lazy argon2 hasher, dummy hash, verify.
- `auth/common_passwords.txt`: offline deny list.
- `auth/service.py`: `login()`, `resolve_session()`, `logout()`, `revoke_user_sessions()`, attempt
  limiting, purge. Takes an injectable `now` and hasher.
- `auth/audit.py`: event logger with an allow-listed field set.
- `auth/cli.py`: `python -m auth.cli` with subcommands.
- `database/models/auth.py`: the three models.
- `migrations/versions/0014_pilot_password_auth.py`: the migration.
- `api/auth_routes.py`: `/auth` endpoints.
- `frontend/app/login/page.tsx`: login screen.
- `frontend/lib/session.ts`: `login`, `logout`, `getSession`, `redirectToLogin`, `safeNext`.
- `frontend/app/internal/SessionBar.tsx`: email and "Log out" in the header (pilot mode only).
- Tests: `tests/test_auth_passwords.py`, `tests/test_auth_service.py`, `tests/test_auth_api.py`,
  `tests/test_auth_cli.py`, `tests/test_auth_migration.py`; frontend `app/login/page.test.tsx`,
  `lib/session.test.ts`, `app/internal/SessionBar.test.tsx`.

Modified:
- `requirements.txt`: argon2-cffi pin.
- `database/models/__init__.py`: register the auth models.
- `database/session.py`: `auth_session_scope`.
- `database/pilot_rls.py`: `AUTH_TABLES`, auth transaction branch, grants, unsafe-role checks.
- `api/access.py`: `internal_operator_access` session path (returns the tenant UUID, so route
  signatures are unchanged). Sets `request.state.cargoai_user_id`.
- `api/internal_sourcing.py`: `execute()` tenant rule from section 2.
- `api/main.py`: startup guards, CORS `allow_credentials=True`, Origin middleware, `/auth` router,
  no-store for `/auth/`.
- `frontend/lib/internalSourcing.ts`: `credentials:"include"`; 401 throws `LoginRequired` and redirects;
  403 unchanged.
- `frontend/app/internal/road/page.tsx`: same for its two direct fetches.
- `frontend/app/internal/sourcing/state.tsx`: ignore `LoginRequired` (redirect already in progress).
- `frontend/app/internal/{sourcing,tariffs,road}/page.tsx`: `<SessionBar/>` beside `<LanguageSwitch/>`.
- `frontend/lib/operatorMessages.ts`: TR entries for every new login/logout text.
- `README.md`, `docs/pilot-postgres-rls.md`, `docs/pilot-data-map.md`, `AGENTS.md` section 2: document
  pilot login setup, auth tables and grants, retention of attempt rows, and the "no auth yet" rule update.

## 10. Tasks (one commit each)

Run only the related tests per task. After T12, run the full backend and frontend suites once each, plus
tsc, `next build` and `.\start-sales-demo.ps1 -Check`.

1. **T1 Password module.** Add the dependency, `auth/config.py` (flag parsing only) and
   `auth/passwords.py`.
   Accept: hash/verify round trip; NFKC normalization (composed and decomposed forms of the same password
   both verify); the policy rejects 11 characters, 129 characters, a password containing the email local
   part, and a deny-list entry; the dummy hash has the production parameters; importing `api.main` with
   `sys.modules["argon2"] = None` still succeeds.
2. **T2 Models and migration 0014.**
   Accept: upgrade and downgrade on SQLite; schema drift test green; email unique; role CHECK rejects
   `ADMIN`; a session cannot reference a user of another tenant (composite FK).
3. **T3 RLS category and auth scope.** `AUTH_TABLES`, `auth_session_scope`, grants, unsafe-role checks.
   Accept: `TENANT_TABLES` and `GLOBAL_TABLES` exclude the auth tables (unit test); on SQLite the auth
   scope works with `CARGOAI_PILOT_RLS=0`. Gated PostgreSQL tests: the auth scope reads `auth_users` but
   sees zero rows of a tenant table; the runtime role cannot update `password_hash` or insert users; the
   provisioner refuses a runtime role with extra auth grants.
4. **T4 Auth service: login and attempts.**
   Accept: correct login creates a session row whose stored hash is not the token; wrong password, unknown
   email, disabled user and inactive tenant all raise the same error, and verify is called once in each
   case (spy); the 6th failure for an email returns throttled without calling verify; the unknown email
   also throttles after 5; the 31st failure from one IP across different emails throttles; success clears
   that email's failures; rows older than 24 h are purged.
5. **T5 Auth service: sessions.**
   Accept: valid within idle 2 h; rejected after idle; rejected after 12 h absolute despite activity;
   `last_seen_at` is not rewritten within 60 s; logout revokes; login with an old cookie revokes it
   (`LOGIN_ROTATION`); revoked, disabled-user and unknown tokens are rejected.
6. **T6 CLI.** `create-user --tenant-slug --email`, `disable-user`, `enable-user`, `reset-password`,
   `revoke-sessions`, `unlock`, `list-users --tenant-slug`. Passwords come only from `getpass`, entered
   twice. There are no password flags, environment variables or stdin options. Under pilot RLS the CLI
   requires `CARGOAI_DB_MAINTENANCE=1`.
   Accept (`getpass` monkeypatched): mismatch aborts; a policy failure aborts with no row written; a
   duplicate email aborts; disable and reset revoke sessions; the password never appears in stdout,
   stderr or logs (capsys and caplog).
7. **T7 API `/auth` routes and main wiring.** Startup guards, CORS, Origin middleware, no-store, 422
   redaction.
   Accept:
   - login sets a cookie with `HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/`, no Domain, and the
     `__Host-` prefix;
   - generic 401 bodies are identical for unknown email and wrong password, and 429 is generic;
   - a 422 body never contains the submitted password;
   - a POST without Origin or with a foreign Origin returns 403;
   - with demo flags set, login returns 403 `PASSWORD_LOGIN_DISABLED`;
   - startup fails with `CARGOAI_PASSWORD_LOGIN=1` plus either demo flag, and with `*` or a non-https
     origin in pilot mode;
   - `/auth/session` works in both modes;
   - a demo-mode preflight from `http://localhost:3000` still succeeds.
8. **T8 Operator access via session.** `internal_operator_access` plus the `execute()` tenant rule.
   Accept:
   - pilot mode: no cookie returns 401 on a sample route of each of the 5 routers; a valid cookie returns
     200 scoped to the user's tenant;
   - tenant isolation: users of tenants A and B each list only their own requests, and A gets 404 on B's
     ids;
   - an inactive tenant returns 403; an expired session returns 401;
   - a route-coverage test: every route under `/internal` depends on `internal_operator_access`;
   - demo mode: all existing operator tests stay green and are not edited;
   - `test_sales_demo` stays green.
9. **T9 Audit events.**
   Accept: each event type is emitted once with allow-listed fields; across the login, CLI and logout
   tests, caplog never contains the password, the token, its hash, the raw email or the cookie value.
10. **T10 Frontend client.** `lib/session.ts`, `credentials:"include"` in `internalSourcing.ts` and the
    road page, `LoginRequired` on 401.
    Accept (Vitest, fetch mocked):
    - internal fetches pass `credentials:"include"`; customer-facing pricing fetches do not change;
    - 401 calls `redirectToLogin` with `next` set to the current path;
    - 403 still produces `OperatorModeDisabled` and the disabled card;
    - `safeNext` accepts only same-site paths starting with `/internal/` (rejects `//evil`, `https://...`
      and `/\evil`).
11. **T11 Login page.** `/login` with `LanguageProvider` and `LanguageSwitch`; email
    (`autocomplete="username"`) and password (`autocomplete="current-password"`); submit disabled while
    busy; the password field is cleared after each attempt.
    Accept:
    - success navigates to `safeNext(next) ?? "/internal/sourcing"`;
    - 401, 429, 403 and network errors each show their generic message in EN and TR;
    - every new text has a TR entry (tsc enforces this through `Message`).
12. **T12 SessionBar, logout and docs.**
    Accept:
    - SessionBar renders nothing for `{mode:"local"}` or on a fetch error, so existing page tests stay
      green;
    - in pilot mode it shows the email and "Log out" / "Çıkış yap";
    - logout POSTs, then navigates to `/login`;
    - the docs are updated;
    - `.\start-sales-demo.ps1 -Check` passes unchanged.

## 11. Risks and edge cases

- **Hostname mismatch:** the pilot must serve the frontend and API on the same hostname (for example
  `https://pilot.example:443` and `https://pilot.example:8100`, or one origin through a proxy).
  `localhost` vs `127.0.0.1` would make the cookie cross-site, and it would not be sent. The demo is
  unaffected because it uses no cookies.
- **CORS credentials change** in demo mode: covered by the T7 preflight test. Existing frontend tests that
  assert exact `fetch` init objects may need a `credentials` field. That is an intended behaviour change,
  not a test weakening.
- **Extra `/auth/session` fetch** from SessionBar could disturb tests whose mocks count calls. It must fail
  silently.
- **Dependency cache:** `internal_operator_access` is declared at both router level and parameter level.
  FastAPI caches it per request, so it runs once. A test asserts a single `last_seen_at` write per request.
- **Clock:** all comparisons use timezone-aware UTC (`UTCDateTime`). Tests inject `now`.
- **Duplicate or ambiguous emails:** global uniqueness means one email belongs to one tenant. Case and
  Unicode variants collapse through normalization.
- **Concurrent failures** can exceed the limit by a few attempts (no row lock). Acceptable for the pilot.
- **Migration numbering** may conflict with the tender/lot plan (see section 3).
- **Session table growth:** purge at login. There is no background job.

## 12. Open security questions (do NOT build without the owner's decision)

Decided by the owner on 2026-12-12: Q1, Q7, Q8 and Q9 (implemented in
`docs/plans/2026-12-12-tenant-llm-consent-and-auth-rls.md`). Still open: Q2, Q3, Q4, Q5, Q6, Q10, Q11, Q12, Q13.

- **Q1 LLM on real pilot data.** In pilot mode, operator routes can send real tenant content (reply text,
  documents, images) to OpenAI. KVKK cross-border transfer and controller authorization are unresolved.
  Not building a pilot LLM kill-switch or changing these routes. The owner decides before real data enters.
  **Decided 2026-12-12 (owner):** per-tenant LLM setting, default OFF. While OFF no LLM call is made and the
  operator enters values by hand. Turning it on needs the tenant administrator's explicit consent, recorded via the
  host CLI (`auth.cli llm-enable`).
- **Q2 More roles.** Quote user, rate administrator, tenant admin (`docs/plans/pilot-access-and-road.md`
  item 1). Only `OPERATOR` exists; `/admin/rates` stays 403.
- **Q3 MFA / TOTP.** Not built.
- **Q4 Deployment topology.** TLS termination, reverse proxy, and whether uvicorn trusts
  `X-Forwarded-For` (`--forwarded-allow-ips`). Until decided, per-IP limiting sees the proxy IP. The app
  never parses forwarded headers itself.
- **Q5 IP and attempt data.** Whether hashed IPs may be stored (planned: SHA-256, deleted after 24 h) and
  whether the audit log may include the IP (planned: no). This needs a controller decision for the data map.
- **Q6 Password reset and change.** CLI only. No browser self-service and no email reset flow.
- **Q7 Lockout policy.** Acceptance of the 15-minute DoS lockout, the thresholds (5 per email, 30 per IP),
  and whether users should be notified.
  **Decided 2026-12-12 (owner):** accepted as implemented: 15-minute window, 5 failures per email, 30 per IP
  (memory only), generic 429, no user notification.
- **Q8 Stricter auth-table RLS.** Planned: the runtime role can read all pilot users' hashes. The
  alternative is a policy on `auth_users` limited to a transaction-local `cargoai.login_email` setting
  plus session-row policies. More complex; owner and DBA decide.
  **Decided 2026-12-12 (owner):** the strictest option, RLS on the auth tables as well (setting-keyed policies,
  maintenance-role purge). Password login may run with `CARGOAI_PILOT_RLS=1` once the real-PostgreSQL auth tests
  pass on WSL/Linux.
- **Q9 Session lifetimes.** Idle 2 h, absolute 12 h, unlimited concurrent sessions per user. Confirm or
  set other values.
  **Decided 2026-12-12 (owner):** accepted as implemented: idle 2 h, absolute 12 h, unlimited concurrent sessions.
- **Q10 Breached-password check.** Online HIBP-style checking needs the network, so only the offline list
  is planned.
- **Q11 Pepper / HMAC secret** for password or attempt hashes (a new backend secret). Not built.
- **Q12 Persistent audit trail.** Planned as log lines only. A database audit table (append-only, like
  `sourcing_events`) needs retention and grant decisions.
- **Q13 Real-tenant enablement.** The code lifts the demo-only lock in pilot mode under decision 6.C.4.
  Actually onboarding a real tenant still needs the controller details and authorization listed in
  `docs/plans/pilot-access-and-road.md`. This is a deployment step, not code.
