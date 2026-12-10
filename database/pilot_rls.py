"""Explicit PostgreSQL provisioning and transaction checks for authenticated pilot tenants."""
import argparse
import os
from uuid import UUID

from sqlalchemy import text

from database.base import Base
import database.models  # register all current business tables


class PilotIsolationError(RuntimeError):
    pass


TENANT_TABLES = tuple(sorted(t.name for t in Base.metadata.tables.values() if "tenant_id" in t.c or t.name == "tenants"))
SHARED_ALIASES = frozenset(t.name for t in Base.metadata.tables.values() if "tenant_id" in t.c and t.c.tenant_id.nullable)
GLOBAL_TABLES = tuple(sorted(set(Base.metadata.tables) - set(TENANT_TABLES)))
SETTING = "nullif(pg_catalog.current_setting('cargoai.tenant_id', true), '')::uuid"
FENCE = "cargoai_scope_v1"
ACCESS = "cargoai_access_v1"


def enabled():
    value = os.environ.get("CARGOAI_PILOT_RLS", "0")
    if value not in ("0", "1", ""):
        raise PilotIsolationError("CARGOAI_PILOT_RLS must be 0 or 1")
    return value == "1"


def maintenance():
    """Maintenance mode: backups, tenant onboarding, seed and reference imports by the maintenance role."""
    value = os.environ.get("CARGOAI_DB_MAINTENANCE", "0")
    if value not in ("0", "1", ""):
        raise PilotIsolationError("CARGOAI_DB_MAINTENANCE must be 0 or 1")
    return value == "1"


MAINTENANCE_ALLOWED_MEMBERSHIPS = ("pg_read_all_data", "pg_read_all_settings", "pg_read_all_stats",
                                   "pg_stat_scan_tables", "pg_monitor")


def _maintenance_problem(connection, role):
    """Why `role` is not a valid maintenance role, or None.

    The maintenance role bypasses row security (BYPASSRLS) but holds no other elevated attribute, owns
    no application table and is a member of no other role (only read-only predefined roles are allowed;
    `pg_execute_server_program` and the file roles would reach the server OS). It can read and change rows
    of every tenant but cannot change the schema, the policies or the grants."""
    row = connection.execute(text("""
        SELECT r.rolbypassrls AS bypass,
               (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication) AS elevated,
               EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname='public' AND c.relname=ANY(CAST(:tables AS text[]))
                         AND pg_catalog.pg_has_role(r.oid, c.relowner, 'MEMBER')) AS owner,
               EXISTS (SELECT 1 FROM pg_catalog.pg_roles m
                       WHERE m.oid <> r.oid AND pg_catalog.pg_has_role(r.oid, m.oid, 'MEMBER')
                         AND m.rolname <> ALL(CAST(:allowed AS text[]))) AS inherits,
               pg_catalog.has_schema_privilege(r.oid, 'public', 'CREATE')
                 OR pg_catalog.has_database_privilege(r.oid, pg_catalog.current_database(), 'CREATE') AS creates
        FROM pg_catalog.pg_roles r WHERE r.rolname=:role
    """), {"role": role, "tables": list(TENANT_TABLES + GLOBAL_TABLES),
          "allowed": list(MAINTENANCE_ALLOWED_MEMBERSHIPS)}).mappings().first()
    if row is None:
        return "Create the maintenance role first"
    if not row["bypass"]:
        return "The maintenance role needs BYPASSRLS"
    if row["elevated"] or row["inherits"] or row["owner"] or row["creates"]:
        return "The maintenance role must not be a superuser, owner, schema creator or member of another role"
    return None


def _role_is_unsafe(connection, role):
    return connection.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles r
            WHERE pg_catalog.pg_has_role(:role, r.oid, 'MEMBER')
              AND (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication)
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname=ANY(CAST(:tables AS text[]))
              AND (pg_catalog.pg_has_role(:role, c.relowner, 'MEMBER')
                   OR pg_catalog.has_table_privilege(:role, c.oid, 'TRUNCATE,REFERENCES,TRIGGER'))
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname=ANY(CAST(:globals AS text[]))
              AND (pg_catalog.has_any_column_privilege(:role, c.oid, 'INSERT,UPDATE')
                   OR pg_catalog.has_table_privilege(:role, c.oid, 'DELETE'))
        ) OR pg_catalog.has_schema_privilege(:role, 'public', 'CREATE')
          OR pg_catalog.has_database_privilege(:role, pg_catalog.current_database(), 'CREATE')
    """), {"role": role, "tables": list(TENANT_TABLES + GLOBAL_TABLES), "globals": list(GLOBAL_TABLES)})


def _state(connection):
    # Read catalogs even in ordinary PostgreSQL mode so an active pilot cannot silently use an owner
    # connection if an environment flag is missing. The RLS flag and fence are independent sentinels.
    return connection.execute(text("""
        SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
               pg_catalog.row_security_active(c.oid) AS active,
               ARRAY(SELECT p.polname FROM pg_catalog.pg_policy p WHERE p.polrelid=c.oid
                     AND NOT p.polpermissive) AS fences
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname=ANY(CAST(:tables AS text[]))
    """), {"tables": list(TENANT_TABLES)}).mappings().all()


def begin_tenant_transaction(connection, tenant_id):
    required = enabled()
    if connection.dialect.name != "postgresql":
        if required:
            raise PilotIsolationError("Pilot RLS requires PostgreSQL")
        return
    if maintenance():
        role, login = connection.exec_driver_sql("SELECT current_user, session_user").one()
        problem = "SET ROLE is not allowed in maintenance mode" if role != login else _maintenance_problem(connection, role)
        if problem:
            raise PilotIsolationError(problem)
        return
    state = _state(connection)
    active_database = any(row["relrowsecurity"] or FENCE in row["fences"] for row in state)
    if not required:
        if active_database:
            raise PilotIsolationError("The protected database requires CARGOAI_PILOT_RLS=1 for the application "
                                      "or CARGOAI_DB_MAINTENANCE=1 with the maintenance role")
        return
    if not isinstance(tenant_id, UUID):
        raise PilotIsolationError("A verified tenant UUID is required for a pilot transaction")
    role, login = connection.exec_driver_sql("SELECT current_user, session_user").one()
    if role != login or _role_is_unsafe(connection, role):
        raise PilotIsolationError("The application needs a dedicated non-owner role without elevated privileges")
    if len(state) != len(TENANT_TABLES):
        raise PilotIsolationError("The pilot tenant policy set is incomplete")
    for row in state:
        expected = {FENCE}
        if row["relname"] in SHARED_ALIASES:
            expected.update({FENCE + "_update", FENCE + "_delete"})
        if not row["relforcerowsecurity"] or not row["active"] or not expected.issubset(row["fences"]):
            raise PilotIsolationError("The pilot tenant policy set is incomplete")
    connection.execute(text("""
        SELECT pg_catalog.set_config('search_path','pg_catalog,public,pg_temp',true),
               pg_catalog.set_config('cargoai.tenant_id',:tenant,true)
    """), {"tenant": str(tenant_id)})


def provision(connection, role):
    """Install version-one policies on a migrated, dedicated PostgreSQL database using an admin connection."""
    if connection.dialect.name != "postgresql":
        raise PilotIsolationError("Pilot provisioning requires PostgreSQL")
    if not connection.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=:role)"), {"role": role}):
        raise PilotIsolationError("Create the application role first")
    if _role_is_unsafe(connection, role):
        raise PilotIsolationError("Refusing to grant application access to a privileged role")
    if len(_state(connection)) != len(TENANT_TABLES):
        raise PilotIsolationError("Apply all database migrations before provisioning")
    quote = connection.dialect.identifier_preparer.quote_identifier
    runtime = quote(role)
    for name in TENANT_TABLES:
        table = "public." + quote(name)
        own = ("id" if name == "tenants" else "tenant_id") + " = " + SETTING
        visible = own if name not in SHARED_ALIASES else f"({own}) OR (tenant_id IS NULL AND {SETTING} IS NOT NULL)"
        # A restrictive fence also applies when a future grant adds a permissive policy.
        policies = [(FENCE, f"AS RESTRICTIVE FOR ALL USING ({visible}) WITH CHECK ({own})"),
                    (ACCESS, f"AS PERMISSIVE FOR ALL TO {runtime} USING (true) WITH CHECK (true)")]
        if name in SHARED_ALIASES:
            policies.extend([(FENCE + "_update", f"AS RESTRICTIVE FOR UPDATE USING ({own}) WITH CHECK ({own})"),
                             (FENCE + "_delete", f"AS RESTRICTIVE FOR DELETE USING ({own})")])
        for policy, body in policies:
            connection.exec_driver_sql(f"DROP POLICY IF EXISTS {quote(policy)} ON {table}")
            connection.exec_driver_sql(f"CREATE POLICY {quote(policy)} ON {table} {body}")
        connection.exec_driver_sql(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        connection.exec_driver_sql(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        if name == "tenants":
            grants = "SELECT, UPDATE (rfq_sender_name,rfq_sender_email,rfq_sender_phone,default_customer_role,quote_presentation,inland_fees_vat_display,updated_at)"
        elif name in {"sourcing_events", "rate_events"}:
            grants = "SELECT, INSERT"
        else:
            grants = "SELECT, INSERT, UPDATE, DELETE"
        connection.exec_driver_sql(f"GRANT {grants} ON {table} TO {runtime}")
    for name in GLOBAL_TABLES:
        connection.exec_driver_sql(f"GRANT SELECT ON public.{quote(name)} TO {runtime}")
    connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {runtime}")


def provision_maintenance(connection, role, runtime_role=None):
    """Grant the maintenance role data access to every application table (no DDL, no policy changes)."""
    if connection.dialect.name != "postgresql":
        raise PilotIsolationError("Pilot provisioning requires PostgreSQL")
    problem = _maintenance_problem(connection, role)
    if problem:
        raise PilotIsolationError(problem)
    if runtime_role and connection.scalar(text("SELECT pg_catalog.pg_has_role(:a, :b, 'MEMBER') "
                                               "OR pg_catalog.pg_has_role(:b, :a, 'MEMBER')"),
                                          {"a": role, "b": runtime_role}):
        raise PilotIsolationError("The maintenance and application roles must be unrelated")
    quote = connection.dialect.identifier_preparer.quote_identifier
    maint = quote(role)
    connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {maint}")
    for name in TENANT_TABLES + GLOBAL_TABLES:
        # Audit tables stay append-only for every login.
        grants = "SELECT, INSERT" if name in {"sourcing_events", "rate_events"} else "SELECT, INSERT, UPDATE, DELETE"
        connection.exec_driver_sql(f"GRANT {grants} ON public.{quote(name)} TO {maint}")
    # pg_dump reads alembic_version and sequences as well.
    connection.exec_driver_sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {maint}")
    connection.exec_driver_sql(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {maint}")


def main():
    from database.session import build_engine, database_url
    parser = argparse.ArgumentParser(description="Install CargoAI pilot v1 PostgreSQL tenant policies")
    parser.add_argument("--runtime-role", required=True)
    parser.add_argument("--maintenance-role", help="BYPASSRLS login for backups, onboarding and reference imports")
    parser.add_argument("--apply", action="store_true", required=True)
    args = parser.parse_args()
    if args.maintenance_role == args.runtime_role:
        parser.error("Use a separate maintenance role")
    engine = build_engine(database_url())
    try:
        with engine.begin() as connection:
            provision(connection, args.runtime_role)
            if args.maintenance_role:
                provision_maintenance(connection, args.maintenance_role, args.runtime_role)
    finally:
        engine.dispose()
    print(f"Applied pilot RLS v1 to {len(TENANT_TABLES)} tenant tables"
          + (f" and maintenance grants for {args.maintenance_role}." if args.maintenance_role else "."))


if __name__ == "__main__":
    main()
