"""T2: pilot login models and migration 0014 (SQLite)."""
from datetime import datetime, timedelta, timezone
from io import StringIO
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sqlalchemy.dialects import postgresql

from database import pilot_rls
from database.base import Base
from database.models import AuthLoginAttempt, AuthSession, AuthUser
from database.pilot_rls import GLOBAL_TABLES, TENANT_TABLES
from database.repositories.tenant_repository import create_tenant

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
AUTH_TABLES = {"auth_users", "auth_sessions", "auth_login_attempts"}


def _config(connection):
    config = Config("alembic.ini")
    config.attributes["connection"] = connection
    return config


def _user(session, tenant_id, email="ops@example.com", **values):
    user = AuthUser(tenant_id=tenant_id, email=email, password_hash="$argon2id$placeholder", **values)
    session.add(user)
    session.flush()
    return user


def _session_row(user, **values):
    return AuthSession(tenant_id=user.tenant_id, user_id=user.id, token_hash=uuid4().hex * 2,
                       last_seen_at=NOW, expires_at=NOW + timedelta(hours=12), **values)


def test_revision_chain():
    from alembic.script import ScriptDirectory
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision("0014_auth").down_revision == "0013_d2d"
    assert script.get_revision("0015_llm").down_revision == "0014_auth"
    assert script.get_heads() == ["0015_llm"]


def test_upgrade_downgrade_upgrade_on_sqlite(sourcing_engine):
    with sourcing_engine.begin() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0015_llm"
        assert AUTH_TABLES <= set(inspect(connection).get_table_names())
        command.downgrade(_config(connection), "0013_d2d")
        assert not AUTH_TABLES & set(inspect(connection).get_table_names())
        command.upgrade(_config(connection), "head")
        assert AUTH_TABLES <= set(inspect(connection).get_table_names())
        attempts = {c["name"] for c in inspect(connection).get_columns("auth_login_attempts")}
        assert attempts == {"id", "key_kind", "key_hash", "attempted_at"}  # no IP, no tenant, no email


def test_postgresql_offline_sql_creates_auth_tables():
    output = StringIO()
    config = Config("alembic.ini", output_buffer=output)
    config.attributes["database_url"] = "postgresql+psycopg://localhost/cargoai"
    command.upgrade(config, "0013_d2d:0014_auth", sql=True)
    sql = output.getvalue()
    for table in AUTH_TABLES:
        assert f"CREATE TABLE {table}" in sql
    assert "FOREIGN KEY(tenant_id, user_id) REFERENCES auth_users (tenant_id, id)" in sql
    assert "key_kind IN ('EMAIL')" in sql and "'IP'" not in sql


def test_email_is_globally_unique(sourcing_session):
    a = create_tenant(sourcing_session, name="A", slug="auth-a").id
    b = create_tenant(sourcing_session, name="B", slug="auth-b").id
    _user(sourcing_session, a)
    with pytest.raises(IntegrityError):
        _user(sourcing_session, b)


def test_role_check_rejects_admin(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="auth-a").id
    assert _user(sourcing_session, tenant).role == "OPERATOR"
    with pytest.raises(IntegrityError):
        _user(sourcing_session, tenant, email="admin@example.com", role="ADMIN")


def test_session_cannot_reference_user_of_another_tenant(sourcing_session):
    a = create_tenant(sourcing_session, name="A", slug="auth-a").id
    b = create_tenant(sourcing_session, name="B", slug="auth-b").id
    user = _user(sourcing_session, a)
    sourcing_session.add(_session_row(user))
    sourcing_session.flush()
    foreign = _session_row(user)
    foreign.tenant_id = b
    sourcing_session.add(foreign)
    with pytest.raises(IntegrityError):
        sourcing_session.flush()


def test_revoke_reason_check_and_pair(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="auth-a").id
    user = _user(sourcing_session, tenant)
    sourcing_session.add(_session_row(user, revoked_at=NOW, revoke_reason="LOGOUT"))
    sourcing_session.flush()
    for values in ({"revoked_at": NOW, "revoke_reason": "BORED"}, {"revoked_at": NOW}, {"revoke_reason": "LOGOUT"}):
        with pytest.raises(IntegrityError):
            with sourcing_session.begin_nested():
                sourcing_session.add(_session_row(user, **values))
                sourcing_session.flush()


def test_attempt_key_kind_only_email(sourcing_session):
    sourcing_session.add(AuthLoginAttempt(key_hash="a" * 64, attempted_at=NOW))
    sourcing_session.flush()
    with pytest.raises(IntegrityError):
        sourcing_session.add(AuthLoginAttempt(key_kind="IP", key_hash="b" * 64, attempted_at=NOW))
        sourcing_session.flush()


def test_timestamps_are_utc(sourcing_engine):
    with Session(sourcing_engine) as session:
        tenant = create_tenant(session, name="A", slug="auth-a").id
        user = _user(session, tenant)
        session.commit()
        session.expire_all()
        loaded = session.get(AuthUser, user.id)
        assert loaded.password_changed_at.utcoffset() == timedelta(0)
        assert loaded.created_at.utcoffset() == timedelta(0)


def test_auth_tables_have_their_own_rls_category():
    # Plan 2026-12-12 tenant-llm-consent-and-auth-rls, Q8 / T3.1: the auth tables left the tenant and global
    # categories (intended change) and get setting-keyed fences instead.
    assert set(pilot_rls.AUTH_TABLES) == AUTH_TABLES
    assert not AUTH_TABLES & set(TENANT_TABLES) and not AUTH_TABLES & set(GLOBAL_TABLES)
    assert "tenant_llm_consents" in TENANT_TABLES and "tenants" in TENANT_TABLES
    assert set(TENANT_TABLES) | set(GLOBAL_TABLES) | AUTH_TABLES == set(Base.metadata.tables)


class RecordingConnection:
    """Enough of a PostgreSQL connection for `provision`: records every DDL/DCL statement it is given."""

    def __init__(self):
        self.dialect = postgresql.dialect()
        self.statements = []

    def scalar(self, *args, **kwargs):
        return True  # the role exists

    def exec_driver_sql(self, sql, *args):
        self.statements.append(" ".join(sql.split()))


@pytest.fixture
def provisioned(monkeypatch):
    monkeypatch.setattr(pilot_rls, "_role_is_unsafe", lambda *a: False)
    monkeypatch.setattr(pilot_rls, "_state", lambda *a: [None] * len(pilot_rls.PROTECTED_TABLES))
    connection = RecordingConnection()
    pilot_rls.provision(connection, "cargoai_app")
    return connection.statements


def _setting(name, cast=""):
    return f"nullif(pg_catalog.current_setting('cargoai.{name}', true), ''){cast}"


T, USER = _setting("tenant_id", "::uuid"), _setting("auth_user_id", "::uuid")
EMAIL, TOKEN, KEY = _setting("login_email"), _setting("session_token_hash"), _setting("login_key")


def test_auth_policy_sql_matches_plan_section_6_1(provisioned):
    users = (f'CREATE POLICY "cargoai_auth_v1" ON public."auth_users" AS RESTRICTIVE FOR ALL '
             f"USING (({T} IS NULL AND email = {EMAIL}) OR (tenant_id = {T} AND id = {USER})) "
             f"WITH CHECK (tenant_id = {T} AND id = {USER})")
    session_scope_expr = f"({T} IS NULL AND token_hash = {TOKEN}) OR (tenant_id = {T} AND user_id = {USER})"
    sessions = (f'CREATE POLICY "cargoai_auth_v1" ON public."auth_sessions" AS RESTRICTIVE FOR ALL '
                f"USING ({session_scope_expr}) WITH CHECK ({session_scope_expr})")
    session_insert = (f'CREATE POLICY "cargoai_auth_v1_insert" ON public."auth_sessions" AS RESTRICTIVE FOR INSERT '
                      f"WITH CHECK (tenant_id = {T} AND user_id = {USER})")
    attempt = f"key_kind = 'EMAIL' AND key_hash = {KEY}"
    attempts = (f'CREATE POLICY "cargoai_auth_v1" ON public."auth_login_attempts" AS RESTRICTIVE FOR ALL '
                f"USING ({attempt}) WITH CHECK ({attempt})")
    for statement in (users, sessions, session_insert, attempts):
        assert statement in provisioned
    for name in AUTH_TABLES:
        table = f'public."{name}"'
        assert (f'CREATE POLICY "cargoai_access_v1" ON {table} AS PERMISSIVE FOR ALL TO "cargoai_app" '
                "USING (true) WITH CHECK (true)") in provisioned
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in provisioned
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in provisioned
        # Old tenant-category fences are dropped and never recreated; direct grants are reset first.
        for old in ("cargoai_scope_v1", "cargoai_scope_v1_update", "cargoai_scope_v1_delete"):
            assert f'DROP POLICY IF EXISTS "{old}" ON {table}' in provisioned
            assert not any(s.startswith(f'CREATE POLICY "{old}" ON {table}') for s in provisioned)
        revoke = provisioned.index(f'REVOKE ALL ON {table} FROM "cargoai_app"')
        grant, = [i for i, s in enumerate(provisioned) if s.startswith("GRANT") and f" ON {table} " in s]
        assert revoke < grant
    # Every auth fence reads the settings with nullif(current_setting(name, true), ''), never a bare setting.
    auth_sql = " ".join(s for s in provisioned if "auth_" in s)
    assert "current_setting('cargoai.login_email')" not in auth_sql


def test_auth_and_consent_grants_are_narrow(provisioned):
    def grant(name):
        found, = [s for s in provisioned if s.startswith("GRANT") and f' ON public."{name}" ' in s]
        return found
    assert grant("auth_users") == 'GRANT SELECT, UPDATE (last_login_at, updated_at) ON public."auth_users" TO "cargoai_app"'
    assert grant("auth_sessions") == ('GRANT SELECT, INSERT, DELETE, UPDATE (last_seen_at, revoked_at, revoke_reason) '
                                      'ON public."auth_sessions" TO "cargoai_app"')
    assert grant("auth_login_attempts") == 'GRANT SELECT, INSERT, DELETE ON public."auth_login_attempts" TO "cargoai_app"'
    # Group 1 open item: the runtime role reads consent rows only and can never switch LLM use.
    assert 'REVOKE ALL ON public."tenant_llm_consents" FROM "cargoai_app"' in provisioned
    # Review fix: column-level SELECT of the state only, never the admin name, title, evidence or reason.
    assert grant("tenant_llm_consents") == ('GRANT SELECT (tenant_id,sequence_no,enabled,channel,consent_version,'
                                            'created_at) ON public."tenant_llm_consents" TO "cargoai_app"')
    for column in ("admin_name", "admin_title", "evidence_ref", "reason", "consent_text_sha256"):
        assert column not in grant("tenant_llm_consents")
    assert "llm_usage_enabled" not in grant("tenants")
    assert grant("tenants") == ('GRANT SELECT, UPDATE (rfq_sender_name,rfq_sender_email,rfq_sender_phone,'
                                'default_customer_role,quote_presentation,inland_fees_vat_display,updated_at) '
                                'ON public."tenants" TO "cargoai_app"')
    assert grant("sourcing_events") == 'GRANT SELECT, INSERT ON public."sourcing_events" TO "cargoai_app"'


def test_unsafe_role_check_lists_forbidden_auth_and_consent_privileges():
    forbidden = set(pilot_rls.RUNTIME_FORBIDDEN)
    assert {("auth_users", "", "INSERT"), ("auth_users", "", "DELETE"), ("auth_users", "password_hash", "UPDATE"),
            ("auth_users", "email", "UPDATE"), ("auth_users", "is_active", "UPDATE"), ("auth_users", "role", "UPDATE"),
            ("auth_users", "tenant_id", "UPDATE"), ("auth_users", "id", "UPDATE"),
            ("auth_sessions", "token_hash", "UPDATE"), ("auth_sessions", "expires_at", "UPDATE"),
            ("auth_sessions", "user_id", "UPDATE"), ("auth_sessions", "tenant_id", "UPDATE"),
            ("auth_sessions", "id", "UPDATE"), ("auth_sessions", "created_at", "UPDATE"),
            ("auth_login_attempts", "", "UPDATE"), ("tenant_llm_consents", "", "INSERT"),
            ("tenant_llm_consents", "", "UPDATE"), ("tenant_llm_consents", "", "DELETE"),
            ("tenants", "llm_usage_enabled", "UPDATE"),
            ("tenant_llm_consents", "admin_name", "SELECT"), ("tenant_llm_consents", "admin_title", "SELECT"),
            ("tenant_llm_consents", "evidence_ref", "SELECT"), ("tenant_llm_consents", "reason", "SELECT")} == forbidden
    # The runtime SELECT columns and the private consent columns never overlap; the gate reads only granted ones.
    from database.repositories.llm_consent_repository import STATE_COLUMNS
    assert STATE_COLUMNS == pilot_rls.CONSENT_RUNTIME_COLUMNS
    assert not set(pilot_rls.CONSENT_RUNTIME_COLUMNS) & set(pilot_rls.CONSENT_PRIVATE_COLUMNS)
    granted = {name: grants for name, grants in pilot_rls.AUTH_GRANTS.items()}
    # The forbidden columns and the granted UPDATE columns never overlap.
    for table, column, privilege in forbidden:
        if column and table in granted:
            assert column not in granted[table]
    # Every forbidden column exists, so has_column_privilege never errors on a migrated database.
    for table, column, _ in forbidden:
        if column:
            assert column in Base.metadata.tables[table].c


def test_runtime_check_needs_the_auth_fences(monkeypatch):
    def row(name, fences):
        return {"relname": name, "relrowsecurity": True, "relforcerowsecurity": True, "active": True, "fences": fences}
    complete = [row(name, sorted(pilot_rls.AUTH_FENCES[name]) if name in AUTH_TABLES
                    else ["cargoai_scope_v1", "cargoai_scope_v1_update", "cargoai_scope_v1_delete"])
                for name in pilot_rls.PROTECTED_TABLES]
    assert pilot_rls._policy_set_complete(complete)
    # A database provisioned the old way: tenant fence on the auth tables, none on the attempt table.
    old = [row(r["relname"], ["cargoai_scope_v1"]) if r["relname"] in {"auth_users", "auth_sessions"} else r
           for r in complete if r["relname"] != "auth_login_attempts"]
    assert not pilot_rls._policy_set_complete(old)
    no_insert_fence = [row("auth_sessions", ["cargoai_auth_v1"]) if r["relname"] == "auth_sessions" else r
                       for r in complete]
    assert not pilot_rls._policy_set_complete(no_insert_fence)
    unforced = [{**r, "relforcerowsecurity": r["relname"] != "auth_users"} for r in complete]
    assert not pilot_rls._policy_set_complete(unforced)
