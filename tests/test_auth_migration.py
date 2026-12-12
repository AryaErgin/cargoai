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


def test_rls_categories_follow_tenant_column():
    # T3 (dedicated AUTH_TABLES category) is not built: with tenant_id the auth tables fall under tenant RLS,
    # the attempt table (no tenant) is global/read-only for the runtime role. Password login + pilot RLS is
    # refused at API startup until Q8 is decided.
    assert {"auth_users", "auth_sessions"} <= set(TENANT_TABLES)
    assert "auth_login_attempts" in GLOBAL_TABLES
