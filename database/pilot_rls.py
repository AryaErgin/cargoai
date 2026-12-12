"""Explicit PostgreSQL provisioning and transaction checks for authenticated pilot tenants."""
import argparse
import logging
import os
import re
from uuid import UUID

from sqlalchemy import text

from database.base import Base
import database.models  # register all current business tables


logger = logging.getLogger(__name__)


class PilotIsolationError(RuntimeError):
    pass


def _refuse_stale(message):
    # The API maps this to a generic 503; the server log names the fix (no tenant data in the line).
    logger.error("Pilot RLS check failed: %s", message)
    raise PilotIsolationError(message)


# Pilot login tables: own category with setting-keyed fences (plan 2026-12-12 tenant-llm-consent-and-auth-rls, 6.1).
AUTH_TABLES = ("auth_login_attempts", "auth_sessions", "auth_users")
TENANT_TABLES = tuple(sorted(t.name for t in Base.metadata.tables.values()
                             if ("tenant_id" in t.c or t.name == "tenants") and t.name not in AUTH_TABLES))
SHARED_ALIASES = frozenset(t.name for t in Base.metadata.tables.values()
                           if "tenant_id" in t.c and t.c.tenant_id.nullable and t.name not in AUTH_TABLES)
GLOBAL_TABLES = tuple(sorted(set(Base.metadata.tables) - set(TENANT_TABLES) - set(AUTH_TABLES)))
PROTECTED_TABLES = TENANT_TABLES + AUTH_TABLES
# Append-only audit tables: no UPDATE/DELETE for any login. The runtime role may not even insert consent rows
# (only the host CLI under the maintenance role records LLM consent).
APPEND_ONLY_TABLES = frozenset({"sourcing_events", "rate_events", "tenant_llm_consents"})
RUNTIME_READ_ONLY_TABLES = frozenset({"tenant_llm_consents"})
# Column-level SELECT for the runtime role on the consent table: the state only (the LLM gate and the browser
# settings read these). Never the admin name, title, evidence reference, reason or text digest.
CONSENT_RUNTIME_COLUMNS = ("tenant_id", "sequence_no", "enabled", "channel", "consent_version", "created_at")
CONSENT_PRIVATE_COLUMNS = ("admin_name", "admin_title", "evidence_ref", "reason")
REPROVISION_HINT = ("rerun `python -m database.pilot_rls --runtime-role ROLE --apply` (and --maintenance-role) "
                    "after `alembic upgrade head`")


def _setting(name, cast=""):
    return f"nullif(pg_catalog.current_setting('cargoai.{name}', true), ''){cast}"


SETTING = _setting("tenant_id", "::uuid")
AUTH_USER_SETTING = _setting("auth_user_id", "::uuid")
LOGIN_EMAIL_SETTING = _setting("login_email")
TOKEN_SETTING = _setting("session_token_hash")
LOGIN_KEY_SETTING = _setting("login_key")
FENCE = "cargoai_scope_v1"
ACCESS = "cargoai_access_v1"
AUTH_FENCE = "cargoai_auth_v1"
AUTH_INSERT_FENCE = AUTH_FENCE + "_insert"
AUTH_FENCES = {"auth_users": {AUTH_FENCE}, "auth_sessions": {AUTH_FENCE, AUTH_INSERT_FENCE},
               "auth_login_attempts": {AUTH_FENCE}}
_SESSION_SCOPE = (f"({SETTING} IS NULL AND token_hash = {TOKEN_SETTING}) "
                  f"OR (tenant_id = {SETTING} AND user_id = {AUTH_USER_SETTING})")
_ATTEMPT_SCOPE = f"key_kind = 'EMAIL' AND key_hash = {LOGIN_KEY_SETTING}"
AUTH_POLICIES = {
    "auth_users": [(AUTH_FENCE, f"AS RESTRICTIVE FOR ALL USING (({SETTING} IS NULL AND email = {LOGIN_EMAIL_SETTING}) "
                                f"OR (tenant_id = {SETTING} AND id = {AUTH_USER_SETTING})) "
                                f"WITH CHECK (tenant_id = {SETTING} AND id = {AUTH_USER_SETTING})")],
    # The FOR ALL check repeats USING so the pre-tenant revoke-by-token UPDATE passes; INSERT needs tenant + user.
    "auth_sessions": [(AUTH_FENCE, f"AS RESTRICTIVE FOR ALL USING ({_SESSION_SCOPE}) WITH CHECK ({_SESSION_SCOPE})"),
                      (AUTH_INSERT_FENCE, f"AS RESTRICTIVE FOR INSERT "
                                          f"WITH CHECK (tenant_id = {SETTING} AND user_id = {AUTH_USER_SETTING})")],
    "auth_login_attempts": [(AUTH_FENCE, f"AS RESTRICTIVE FOR ALL USING ({_ATTEMPT_SCOPE}) WITH CHECK ({_ATTEMPT_SCOPE})")],
}
AUTH_GRANTS = {
    "auth_users": "SELECT, UPDATE (last_login_at, updated_at)",
    "auth_sessions": "SELECT, INSERT, DELETE, UPDATE (last_seen_at, revoked_at, revoke_reason)",
    "auth_login_attempts": "SELECT, INSERT, DELETE",
}
# (table, column or "" for the whole table, privilege) the runtime role must never hold, directly, through a
# role membership or through PUBLIC.
RUNTIME_FORBIDDEN = (
    ("auth_users", "", "INSERT"), ("auth_users", "", "DELETE"),
    *(("auth_users", column, "UPDATE") for column in ("id", "tenant_id", "email", "password_hash", "role", "is_active")),
    *(("auth_sessions", column, "UPDATE")
      for column in ("id", "tenant_id", "user_id", "token_hash", "expires_at", "created_at")),
    ("auth_login_attempts", "", "UPDATE"),
    ("tenant_llm_consents", "", "INSERT"), ("tenant_llm_consents", "", "UPDATE"), ("tenant_llm_consents", "", "DELETE"),
    ("tenants", "llm_usage_enabled", "UPDATE"),
    *(("tenant_llm_consents", column, "SELECT") for column in CONSENT_PRIVATE_COLUMNS),
)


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
    """), {"role": role, "tables": list(PROTECTED_TABLES + GLOBAL_TABLES),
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
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            JOIN unnest(CAST(:f_tables AS text[]), CAST(:f_columns AS text[]), CAST(:f_privileges AS text[]))
                 AS f(relname, colname, privilege) ON f.relname=c.relname
            -- attnum variant: a column missing on a not-yet-migrated database yields NULL instead of an error.
            LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attname=f.colname AND NOT a.attisdropped
            WHERE n.nspname='public'
              AND CASE WHEN f.colname <> ''
                       THEN pg_catalog.has_column_privilege(CAST(:role AS name), c.oid, a.attnum, f.privilege)
                       WHEN f.privilege = 'DELETE'
                       THEN pg_catalog.has_table_privilege(CAST(:role AS name), c.oid, f.privilege)
                       ELSE pg_catalog.has_any_column_privilege(CAST(:role AS name), c.oid, f.privilege) END
        ) OR pg_catalog.has_schema_privilege(:role, 'public', 'CREATE')
          OR pg_catalog.has_database_privilege(:role, pg_catalog.current_database(), 'CREATE')
    """), {"role": role, "tables": list(PROTECTED_TABLES + GLOBAL_TABLES), "globals": list(GLOBAL_TABLES),
          "f_tables": [f[0] for f in RUNTIME_FORBIDDEN], "f_columns": [f[1] for f in RUNTIME_FORBIDDEN],
          "f_privileges": [f[2] for f in RUNTIME_FORBIDDEN]})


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
    """), {"tables": list(PROTECTED_TABLES)}).mappings().all()


def _policy_set_complete(state):
    if len(state) != len(PROTECTED_TABLES):
        return False
    for row in state:
        if row["relname"] in AUTH_FENCES:
            expected = AUTH_FENCES[row["relname"]]
        else:
            expected = {FENCE}
            if row["relname"] in SHARED_ALIASES:
                expected = expected | {FENCE + "_update", FENCE + "_delete"}
        if not row["relforcerowsecurity"] or not row["active"] or not expected.issubset(row["fences"]):
            return False
    return True


_HEX64 = re.compile(r"[0-9a-f]{64}")
MAX_LOGIN_EMAIL_LENGTH = 320
AUTH_SCOPE_KEYS = ("user_id", "login_email", "login_key", "token_hash")


def validate_auth_scope(*, tenant_id=None, user_id=None, login_email=None, login_key=None, token_hash=None):
    """Check an auth scope before any connection is opened (every mode, SQLite included).

    Returns the auth dict stored in `session.info["cargoai_auth"]`; raises PilotIsolationError otherwise."""
    if (tenant_id is None) != (user_id is None):
        raise PilotIsolationError("An auth scope needs the tenant and the user together")
    if tenant_id is not None and not (isinstance(tenant_id, UUID) and isinstance(user_id, UUID)):
        raise PilotIsolationError("The auth scope tenant and user must be UUIDs")
    if login_email is not None and not (isinstance(login_email, str) and 0 < len(login_email) <= MAX_LOGIN_EMAIL_LENGTH
                                        and "\x00" not in login_email):
        raise PilotIsolationError("Invalid login email for an auth scope")
    for value in (login_key, token_hash):
        if value is not None and not (isinstance(value, str) and _HEX64.fullmatch(value)):
            raise PilotIsolationError("Auth scope keys must be 64 lowercase hex characters")
    if tenant_id is None and login_email is None and login_key is None and token_hash is None:
        raise PilotIsolationError("An auth scope needs at least one key")
    return {"user_id": user_id, "login_email": login_email, "login_key": login_key, "token_hash": token_hash}


def begin_tenant_transaction(connection, tenant_id, auth=None):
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
    if auth is not None:
        # Re-checked here: the transaction must never run with settings that were not validated.
        auth = validate_auth_scope(tenant_id=tenant_id, **{key: auth.get(key) for key in AUTH_SCOPE_KEYS})
    elif not isinstance(tenant_id, UUID):
        raise PilotIsolationError("A verified tenant UUID is required for a pilot transaction")
    role, login = connection.exec_driver_sql("SELECT current_user, session_user").one()
    if role != login or _role_is_unsafe(connection, role):
        # A database provisioned by an older release (e.g. table-level SELECT on the consent table) lands here too.
        _refuse_stale("The application needs a dedicated non-owner role without elevated privileges; "
                      "if the role is correct, " + REPROVISION_HINT)
    if not _policy_set_complete(state):
        # Every transaction (the whole API, not only login) fails closed until provisioning is rerun.
        _refuse_stale("The pilot tenant policy set is incomplete; " + REPROVISION_HINT)
    if auth is None:
        connection.execute(text("""
            SELECT pg_catalog.set_config('search_path','pg_catalog,public,pg_temp',true),
                   pg_catalog.set_config('cargoai.tenant_id',:tenant,true)
        """), {"tenant": str(tenant_id)})
        return
    # All five settings every time; unset keys are '' so nothing survives on a pooled connection.
    connection.execute(text("""
        SELECT pg_catalog.set_config('search_path','pg_catalog,public,pg_temp',true),
               pg_catalog.set_config('cargoai.tenant_id',:tenant,true),
               pg_catalog.set_config('cargoai.auth_user_id',:user,true),
               pg_catalog.set_config('cargoai.login_email',:email,true),
               pg_catalog.set_config('cargoai.session_token_hash',:token,true),
               pg_catalog.set_config('cargoai.login_key',:key,true)
    """), {"tenant": str(tenant_id) if tenant_id is not None else "",
          "user": str(auth["user_id"]) if auth["user_id"] is not None else "",
          "email": auth["login_email"] or "", "token": auth["token_hash"] or "", "key": auth["login_key"] or ""})


def provision(connection, role):
    """Install version-one policies on a migrated, dedicated PostgreSQL database using an admin connection."""
    if connection.dialect.name != "postgresql":
        raise PilotIsolationError("Pilot provisioning requires PostgreSQL")
    if not connection.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=:role)"), {"role": role}):
        raise PilotIsolationError("Create the application role first")
    if len(_state(connection)) != len(PROTECTED_TABLES):
        raise PilotIsolationError("Apply all database migrations before provisioning")
    quote = connection.dialect.identifier_preparer.quote_identifier
    runtime = quote(role)
    # Databases provisioned before the auth category gave the auth tables tenant (full DML) or global grants and
    # the consent table full DML. Revoke the runtime role's direct grants first; anything it still holds through
    # PUBLIC or a role membership makes the check below refuse, and the caller's transaction rolls back.
    for name in (*AUTH_TABLES, *sorted(RUNTIME_READ_ONLY_TABLES)):
        connection.exec_driver_sql(f"REVOKE ALL ON public.{quote(name)} FROM {runtime}")
    if _role_is_unsafe(connection, role):
        raise PilotIsolationError("Refusing to grant application access to a privileged role")
    for name in AUTH_TABLES:
        table = "public." + quote(name)
        for policy in (FENCE, FENCE + "_update", FENCE + "_delete"):
            connection.exec_driver_sql(f"DROP POLICY IF EXISTS {quote(policy)} ON {table}")
        policies = [*AUTH_POLICIES[name],
                    (ACCESS, f"AS PERMISSIVE FOR ALL TO {runtime} USING (true) WITH CHECK (true)")]
        for policy, body in policies:
            connection.exec_driver_sql(f"DROP POLICY IF EXISTS {quote(policy)} ON {table}")
            connection.exec_driver_sql(f"CREATE POLICY {quote(policy)} ON {table} {body}")
        connection.exec_driver_sql(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        connection.exec_driver_sql(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        connection.exec_driver_sql(f"GRANT {AUTH_GRANTS[name]} ON {table} TO {runtime}")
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
            # Never llm_usage_enabled: only the host CLI (maintenance role) switches LLM use.
            grants = "SELECT, UPDATE (rfq_sender_name,rfq_sender_email,rfq_sender_phone,default_customer_role,quote_presentation,inland_fees_vat_display,updated_at)"
        elif name == "tenant_llm_consents":
            grants = "SELECT (" + ",".join(CONSENT_RUNTIME_COLUMNS) + ")"
        elif name in RUNTIME_READ_ONLY_TABLES:
            grants = "SELECT"
        elif name in APPEND_ONLY_TABLES:
            grants = "SELECT, INSERT"
        else:
            grants = "SELECT, INSERT, UPDATE, DELETE"
        connection.exec_driver_sql(f"GRANT {grants} ON {table} TO {runtime}")
    for name in GLOBAL_TABLES:
        connection.exec_driver_sql(f"GRANT SELECT ON public.{quote(name)} TO {runtime}")
    connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {runtime}")
    if _role_is_unsafe(connection, role):
        raise PilotIsolationError("Refusing to grant application access to a privileged role")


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
    for name in PROTECTED_TABLES + GLOBAL_TABLES:
        # Audit tables stay append-only for every login (the consent table may have had full DML before 0015's
        # grants were tightened, so it is reset first).
        if name in RUNTIME_READ_ONLY_TABLES:
            connection.exec_driver_sql(f"REVOKE ALL ON public.{quote(name)} FROM {maint}")
        grants = "SELECT, INSERT" if name in APPEND_ONLY_TABLES else "SELECT, INSERT, UPDATE, DELETE"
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
    print(f"Applied pilot RLS v1 to {len(TENANT_TABLES)} tenant tables and {len(AUTH_TABLES)} auth tables"
          + (f" and maintenance grants for {args.maintenance_role}." if args.maintenance_role else "."))


if __name__ == "__main__":
    main()
