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

3. Configure the backend with `DATABASE_URL` for the restricted application login and `CARGOAI_PILOT_RLS=1`. Use a separate secret for migrations. Repeat provisioning after schema changes that add tenant tables, then restart the application. To rotate a password, update the same application login and replace its backend secret.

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
| `tenants` | Read the active tenant's own row and update its RFQ sender fields, default customer role, quotation presentation and update timestamp. The DBA provisions and activates tenants. |
| `equipment_aliases`, `location_aliases` | Read own and shared aliases. Insert, change and delete only the active tenant's own aliases. |
| `locations`, `equipment_types`, `charge_types` | Read shared reference rows. The maintenance login maintains them. |

The provisioner grants schema usage, installs restrictive policies, and enables and forces RLS on every current tenant table. A missing transaction scope, an incomplete policy set, a privileged login, an owner or an application opened with pilot mode disabled against an already protected database causes business sessions to fail closed. These checks run when the SQLAlchemy session starts its outer transaction. PostgreSQL enforces the row policies on the SQL itself. The infrastructure health endpoint checks database connectivity only.

## Local verification

On Linux or WSL, point `CARGOAI_TEST_PG_BIN` at a directory containing `initdb` and `pg_ctl`. If using extracted server binaries, set `CARGOAI_TEST_PG_SHARE` to the matching PostgreSQL share directory and configure the matching library search path. Run the test as a regular OS user.

```sh
python -m pytest -q tests/test_pilot_rls.py
```

The tests create a temporary, password-protected cluster accessible through its private Unix socket. They migrate it and exercise distinct admin and application logins, two synthetic tenants, shared aliases, connection reuse, policy configuration errors and tenant-scoped service, HTTP, CLI and extraction calls. The tests stop the cluster and remove its temporary files. PostgreSQL describes the role and command exceptions in its [row security documentation](https://www.postgresql.org/docs/current/ddl-rowsecurity.html).
