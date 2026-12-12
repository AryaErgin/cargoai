# Pilot PostgreSQL tenant isolation

CargoAI uses PostgreSQL row-level security (RLS) in a dedicated pilot database. The application opens each business transaction with the tenant UUID supplied by the trusted access layer. The connection receives that UUID through a transaction-local setting. Commit and rollback clear the setting before another request can reuse the connection.

The HTTP access layer must authenticate the operator and authorize the tenant before it returns the UUID. Keep the application credential on the backend. A client with that credential can establish application transaction context. The host CLI is an administrator tool and requires equivalent access controls. Identity-provider setup, role assignment and authorization to use real pilot data are separate deployment decisions.

## Provisioning

Use a dedicated PostgreSQL database and three separate logins: the schema-migration owner, the application login and the maintenance login. Run schema migrations as the owner. Run backups, tenant onboarding, seed and any authorized reference-data import with the maintenance login (see [Maintenance role](#maintenance-role)). Provision only the database selected for the pilot. Keep the SQLite sales demo in its existing local configuration.

1. Have the DBA create an application login with a password from the deployment secret store. In `psql`, use `\password` for interactive password entry.

   ```sql
   CREATE ROLE cargoai_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
   GRANT CONNECT ON DATABASE cargoai_pilot TO cargoai_app;
   ```

   The application role must have no ownership of the database, public schema or application tables, no memberships in privileged or owning roles, and no permission to create schemas or objects in `public`. On older dedicated databases where `PUBLIC` can create in the public schema, the DBA can remove that default with `REVOKE CREATE ON SCHEMA public FROM PUBLIC`. Review inherited grants for the application login.

2. Set the administrator session's `DATABASE_URL` to the dedicated pilot database using its migration credential. Run the following commands from the project root. The provisioning command uses a single database transaction and can be rerun for the same application role.

   ```sh
   python -m alembic upgrade head
   python -m database.pilot_rls --runtime-role cargoai_app --maintenance-role cargoai_maint --apply
   ```

   Create the maintenance login first (step 1 of [Maintenance role](#maintenance-role)). Without `--maintenance-role` only the application policies and grants are installed.

3. Configure the backend with `DATABASE_URL` for the restricted application login and `CARGOAI_PILOT_RLS=1`. Use a separate secret for migrations. Repeat provisioning after schema changes that add tenant tables or change policies, then restart the application (see [Upgrading an existing pilot database](#upgrading-an-existing-pilot-database)). To rotate a password, update the same application login and replace its backend secret.

4. Run tenant-scoped business work with `session_scope(engine, tenant_id)`. For an operation that opens several transactions, use `tenant_session_factory(engine, tenant_id)`. Both accept the tenant UUID established by the caller's trusted access check. A pooled connection starts the next transaction with a fresh tenant context.

## Maintenance role

FORCE ROW LEVEL SECURITY binds the table owner too. After provisioning, the owner and the application login can no longer read other tenants' rows, so `pg_dump`, tenant onboarding, `python -m database.seed` and reference imports need a separate login that bypasses row security.

1. Have the DBA create the login. `BYPASSRLS` requires a superuser. Use a password from the deployment secret store.

   ```sql
   CREATE ROLE cargoai_maint LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION BYPASSRLS;
   GRANT CONNECT ON DATABASE cargoai_pilot TO cargoai_maint;
   ```

   The login must not own any application table, must not be a member of any other role (only the read-only predefined roles `pg_read_all_data`, `pg_read_all_settings`, `pg_read_all_stats`, `pg_stat_scan_tables` and `pg_monitor` are allowed; `pg_execute_server_program` and the server-file roles are refused), and must not be able to create objects in the database or in `public`. PostgreSQL 15 or later is assumed; on older versions first run `REVOKE CREATE ON SCHEMA public FROM PUBLIC`, otherwise every maintenance role is refused. The provisioner refuses a role that breaks these rules and refuses to grant when the maintenance and application roles are related.

2. Grant data access with the provisioning command above (`--maintenance-role cargoai_maint`). It grants schema usage, `SELECT, INSERT, UPDATE, DELETE` on business and reference tables, `SELECT, INSERT` on the append-only `sourcing_events` and `rate_events`, and `SELECT` on every table and sequence for `pg_dump`. It grants no DDL, no ownership and no policy changes. Repeat it after migrations add tables.

3. Run maintenance tools on an administrator host with the maintenance login's `DATABASE_URL` (or `PGUSER` for backups) and `CARGOAI_DB_MAINTENANCE=1`:

   ```sh
   CARGOAI_DB_MAINTENANCE=1 python -m database.seed
   CARGOAI_DB_MAINTENANCE=1 python -m database.turkiye_reference --tenant-id TENANT_UUID --ports
   PGUSER=cargoai_maint python -m database.backup backup --database cargoai_pilot --archive /protected/backups/cargoai-pilot.dump
   ```

   In maintenance mode every session checks that the login is the session user (no `SET ROLE`), has `BYPASSRLS` and holds none of the forbidden attributes, ownerships or memberships. The API refuses to start while `CARGOAI_DB_MAINTENANCE=1` is set, so the bypassing login can never serve HTTP. Keep its secret away from the application host.

4. Schema migrations run as the owner with `row_security = off` (set by `migrations/env.py`). A data migration that would touch tenant rows on a protected database therefore fails with an error instead of silently changing zero rows. For such a migration the DBA grants the owner `BYPASSRLS` for the migration window and removes it afterwards (`ALTER ROLE cargoai_owner BYPASSRLS;` … `ALTER ROLE cargoai_owner NOBYPASSRLS;`).

## Database permissions

| Objects | Application access |
| --- | --- |
| Tenant-owned business tables | Select, insert, update and delete within the active tenant, subject to existing application rules and foreign keys. |
| `sourcing_events`, `rate_events` | Select and append events for the active tenant. |
| `tenant_llm_consents` | Select only, for the active tenant. Only the maintenance login (host CLI `auth.cli llm-enable / llm-disable`) appends consent rows; nobody updates or deletes them. |
| `tenants` | Read the active tenant's own row and update its RFQ sender fields, default customer role, quotation presentation, inland-fee VAT display and update timestamp. Never `llm_usage_enabled`: only the maintenance login switches LLM use. The DBA provisions and activates tenants. |
| `auth_users` | Select, and update only `last_login_at` and `updated_at`, within the auth settings below. No insert or delete. |
| `auth_sessions` | Select, insert and delete, and update only `last_seen_at`, `revoked_at` and `revoke_reason`, within the auth settings below. |
| `auth_login_attempts` | Select, insert and delete within the auth settings below. No update. |
| `equipment_aliases`, `location_aliases` | Read own and shared aliases. Insert, change and delete only the active tenant's own aliases. |
| `locations`, `equipment_types`, `charge_types` | Read shared reference rows. The maintenance login maintains them. |

The provisioner grants schema usage, installs restrictive policies, and enables and forces RLS on every current tenant table and auth table. Before granting, it revokes the application login's direct grants on the auth tables and `tenant_llm_consents`, and drops the old tenant policies on the auth tables, so a database provisioned before the auth category is tightened by a rerun. It refuses an application login that holds any forbidden privilege (directly, through a membership or through `PUBLIC`): insert or delete on `auth_users`; update of `auth_users` identity, email, password hash, role or active flag; update of `auth_sessions` identity, tenant, user, token hash, expiry or creation time; update on `auth_login_attempts`; insert, update or delete on `tenant_llm_consents`; update of `tenants.llm_usage_enabled`. The maintenance login gets full DML on the auth tables (user CLI, purge) and select and insert on the append-only `tenant_llm_consents`. A missing transaction scope, an incomplete policy set, a privileged login, an owner or an application opened with pilot mode disabled against an already protected database causes business sessions to fail closed. These checks run when the SQLAlchemy session starts its outer transaction. PostgreSQL enforces the row policies on the SQL itself. The infrastructure health endpoint checks database connectivity only.

## Auth tables (pilot login)

Password login (`CARGOAI_PASSWORD_LOGIN=1`) runs together with `CARGOAI_PILOT_RLS=1` (owner decision Q8,
2026-12-12: the strictest option). The auth tables `auth_users`, `auth_sessions` and `auth_login_attempts` form
their own RLS category, separate from tenant and global tables, because login and session lookup happen before the
tenant is known.

> **Not yet verified on a real server.** The real-PostgreSQL auth isolation tests (`tests/test_pilot_rls_auth.py`)
> have **not** run yet: they were written on a Windows machine without WSL or PostgreSQL, where they are skipped.
> They must pass on WSL/Linux (see [Local verification](#local-verification)) before password login is enabled
> together with pilot RLS on a real pilot.

### Settings

Each auth step runs in its own transaction (`database.session.auth_session_scope`), which sets all five
transaction-local settings with `set_config(..., true)`. Unset ones are set to `''`, so nothing survives into the
next transaction on a pooled connection. Policies read each setting as
`nullif(current_setting(name, true), '')`.

| Setting | Value | Used by |
| --- | --- | --- |
| `cargoai.tenant_id` | Tenant UUID (existing setting) | Tenant step, session resolve, revoking a user's sessions |
| `cargoai.auth_user_id` | User UUID; always together with the tenant | Tenant step, session resolve, revoking a user's sessions |
| `cargoai.login_email` | Normalized email being logged in | Login lookup |
| `cargoai.session_token_hash` | SHA-256 hex of the presented session token | Session resolve, logout, cookie rotation |
| `cargoai.login_key` | SHA-256 hex of the normalized email | Failed-attempt counting, recording and clearing |

Inputs are validated before a connection is opened (UUIDs, 64 lowercase hex characters, email at most 320
characters without NUL, at least one key).

### Policies

Each auth table has a restrictive `cargoai_auth_v1` fence plus the permissive `cargoai_access_v1` policy for the
application login. `T` is `cargoai.tenant_id`.

| Table | Visible and writable rows |
| --- | --- |
| `auth_users` | Using: (`T` unset and `email` = `login_email`) or (`tenant_id` = `T` and `id` = `auth_user_id`). Check: `tenant_id` = `T` and `id` = `auth_user_id`. |
| `auth_sessions` | Using and check: (`T` unset and `token_hash` = `session_token_hash`) or (`tenant_id` = `T` and `user_id` = `auth_user_id`). The extra fence `cargoai_auth_v1_insert` allows an insert only with `tenant_id` = `T` and `user_id` = `auth_user_id`. |
| `auth_login_attempts` | Using and check: `key_kind` = `'EMAIL'` and `key_hash` = `login_key`. |

Consequences: a raw connection with no setting sees zero rows in all three tables, and an ordinary business
transaction (tenant set, no auth user) sees zero auth rows, even of its own tenant. Each login, resolve or logout
step sees only the one email, token, key or user it names. Revoking another tenant's session at login (cookie
rotation) runs in the token scope, never in the new tenant's scope.

If the auth policies or FORCE RLS are missing, the first auth transaction fails closed with "incomplete" and login
answers 503. The API no longer refuses to start with both flags; the demo-flag, maintenance and origin startup
guards are unchanged.

### Purge task

Under pilot RLS the API cannot delete other keys' or tenants' rows: each login purges only its own email key's old
attempts and its own user's old sessions. Schedule the cross-tenant cleanup daily on the admin host with the
maintenance login:

```sh
CARGOAI_DB_MAINTENANCE=1 python -m auth.cli purge
```

It deletes failed-attempt rows older than 24 hours and sessions expired, idle or revoked more than 7 days ago, and
prints only the counts. All other `auth.cli` commands (users, `llm-status`, `llm-enable`, `llm-disable`) also run
with `CARGOAI_DB_MAINTENANCE=1` and the maintenance login under pilot RLS. A SECURITY DEFINER function was not used:
FORCE RLS binds its owner, so it would need either a new BYPASSRLS owner or a setting-keyed branch that any
application SQL could also set.

### Residual risk

Setting-keyed RLS stops bulk and accidental reads: application bugs, missing predicates and casual queries with the
application credential. `SELECT * FROM auth_users` as the application login returns nothing. It does **not** stop a
party that can run arbitrary SQL as the application (runtime) role: such a party can call `set_config` itself and
read one known email's password hash at a time (or one known token hash's session). This is the same trust boundary
as the existing tenant RLS, where the same party can set `cargoai.tenant_id`. Argon2id hashing (RFC 9106 low-memory
profile) remains the last line of defence. Keep the application credential on the backend host only.

## Upgrading an existing pilot database

New code against a database that was not reprovisioned fails closed with "incomplete": login and operator routes
answer 503. Upgrade in this order:

1. Stop the API, or accept 503 responses during the upgrade.
2. As the migration owner: `python -m alembic upgrade head`.
3. As the migration owner: rerun
   `python -m database.pilot_rls --runtime-role cargoai_app --maintenance-role cargoai_maint --apply`.
   This must happen **before** restarting the API.
4. Restart the API, then schedule the daily purge task above.

## Local verification

On Linux or WSL, point `CARGOAI_TEST_PG_BIN` at a directory containing `initdb` and `pg_ctl`. If using extracted server binaries, set `CARGOAI_TEST_PG_SHARE` to the matching PostgreSQL share directory and configure the matching library search path. Run the test as a regular OS user.

```sh
python -m pytest -q tests/test_pilot_rls.py tests/test_pilot_rls_auth.py
```

The tests create a temporary, password-protected cluster accessible through its private Unix socket. They migrate it and exercise distinct admin and application logins, two synthetic tenants, shared aliases, connection reuse, policy configuration errors and tenant-scoped service, HTTP, CLI and extraction calls. `tests/test_pilot_rls_auth.py` checks the auth-table policies: zero rows without settings, single-row visibility per email, token, key or user, refused writes outside the scope, the forbidden privileges, end-to-end login, resolve, logout and cookie rotation with both flags, the maintenance purge and the reprovisioning of an old-style database. These auth tests have not yet run on a real server. The tests stop the cluster and remove its temporary files. PostgreSQL describes the role and command exceptions in its [row security documentation](https://www.postgresql.org/docs/current/ddl-rowsecurity.html).
