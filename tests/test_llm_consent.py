"""Q1: per-tenant LLM consent (model, migration 0015, repository, seed; CLI in T1.5)."""
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, inspect, select, text, update
from sqlalchemy.orm import Session

from auth.llm_consent import CONSENT_TEXTS, CURRENT_VERSION, DEMO_VERSION, text_sha256
from database.models import Tenant, TenantLlmConsent
from database.repositories import llm_consent_repository as repo
from database.repositories.tenant_repository import create_tenant
from database.seed import seed_demo

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)


def _config(connection):
    config = Config("alembic.ini")
    config.attributes["connection"] = connection
    return config


def _change(session, tenant_id, enabled=True, *, version=CURRENT_VERSION, channel="CLI", now=NOW, **extra):
    return repo.record_change(session, tenant_id, enabled=enabled, channel=channel, admin_name="Ayse Admin",
                              consent_version=version, consent_text_sha256=text_sha256(CURRENT_VERSION), now=now,
                              **extra)


def _demo(session):
    return session.scalar(select(Tenant).where(Tenant.slug == "demo-forwarder"))


# --- migration ------------------------------------------------------------------------------------------------

def test_upgrade_downgrade_upgrade_on_sqlite(sourcing_engine):
    with sourcing_engine.begin() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0015_llm"
        assert "llm_usage_enabled" in {c["name"] for c in inspect(connection).get_columns("tenants")}
        command.downgrade(_config(connection), "0014_auth")
        assert "tenant_llm_consents" not in inspect(connection).get_table_names()
        assert "llm_usage_enabled" not in {c["name"] for c in inspect(connection).get_columns("tenants")}
        command.upgrade(_config(connection), "head")
        assert "tenant_llm_consents" in inspect(connection).get_table_names()


def test_downgrade_keeps_seed_rows_droppable_but_refuses_cli_consent(sourcing_engine):
    with Session(sourcing_engine) as session:
        seed_demo(session)  # SEED row only: synthetic, may be dropped
        session.commit()
    with sourcing_engine.begin() as connection:
        command.downgrade(_config(connection), "0014_auth")
        command.upgrade(_config(connection), "head")
    with Session(sourcing_engine) as session:
        tenant = create_tenant(session, name="Real", slug="real-co").id
        _change(session, tenant)
        session.commit()
    with pytest.raises(RuntimeError, match="CLI LLM consent"):
        with sourcing_engine.begin() as connection:
            command.downgrade(_config(connection), "0014_auth")
    with sourcing_engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0015_llm"
        assert connection.execute(text("SELECT count(*) FROM tenant_llm_consents WHERE channel = 'CLI'")).scalar() == 1


def test_postgresql_offline_sql():
    from io import StringIO
    output = StringIO()
    config = Config("alembic.ini", output_buffer=output)
    config.attributes["database_url"] = "postgresql+psycopg://localhost/cargoai"
    command.upgrade(config, "0014_auth:0015_llm", sql=True)
    sql = output.getvalue()
    assert "ALTER TABLE tenants ADD COLUMN llm_usage_enabled BOOLEAN DEFAULT false NOT NULL" in sql
    assert "CREATE TABLE tenant_llm_consents" in sql
    assert "channel IN ('CLI', 'SEED')" in sql


# --- model and repository -------------------------------------------------------------------------------------

def test_new_tenant_is_off(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a")
    sourcing_session.flush()
    sourcing_session.expire_all()
    assert sourcing_session.get(Tenant, tenant.id).llm_usage_enabled is False
    assert repo.llm_enabled(sourcing_session, tenant.id) is False
    assert repo.current_state(sourcing_session, tenant.id) == {"enabled": False, "changed_at": None,
                                                               "consent_version": None}


def test_enable_then_disable(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a").id
    row = _change(sourcing_session, tenant)
    assert row.sequence_no == 1 and row.consent_text_sha256 == text_sha256(CURRENT_VERSION)
    assert repo.llm_enabled(sourcing_session, tenant) is True
    state = repo.current_state(sourcing_session, tenant)
    assert state == {"enabled": True, "changed_at": NOW, "consent_version": CURRENT_VERSION}
    _change(sourcing_session, tenant, False, now=NOW + timedelta(minutes=1), reason="Paused")
    assert repo.llm_enabled(sourcing_session, tenant) is False
    assert sourcing_session.get(Tenant, tenant).llm_usage_enabled is False


def test_column_true_without_row_is_off(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a")
    tenant.llm_usage_enabled = True
    sourcing_session.flush()
    assert repo.llm_enabled(sourcing_session, tenant.id) is False


def test_latest_row_disabled_is_off_even_with_column_true(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a")
    _change(sourcing_session, tenant.id)
    _change(sourcing_session, tenant.id, False)
    tenant.llm_usage_enabled = True  # out-of-band column write
    sourcing_session.flush()
    assert repo.llm_enabled(sourcing_session, tenant.id) is False


def test_latest_row_with_unknown_version_is_off(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a")
    sourcing_session.add(TenantLlmConsent(tenant_id=tenant.id, sequence_no=1, enabled=True, channel="CLI",
                                          admin_name="X", consent_version="llm-consent-v0",
                                          consent_text_sha256="0" * 64))
    tenant.llm_usage_enabled = True
    sourcing_session.flush()
    assert repo.llm_enabled(sourcing_session, tenant.id) is False


def test_latest_is_by_sequence_not_timestamp(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a").id
    _change(sourcing_session, tenant, now=NOW)
    _change(sourcing_session, tenant, False, now=NOW - timedelta(days=1))  # clock skew: older timestamp, newer row
    assert repo.llm_enabled(sourcing_session, tenant) is False


def test_inactive_and_missing_tenant_are_off(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a")
    _change(sourcing_session, tenant.id)
    tenant.is_active = False
    sourcing_session.flush()
    assert repo.llm_enabled(sourcing_session, tenant.id) is False
    assert repo.llm_enabled(sourcing_session, uuid4()) is False
    assert repo.llm_enabled(sourcing_session, "not-a-uuid") is False


def test_query_error_is_off(sourcing_session, monkeypatch, caplog):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a").id
    _change(sourcing_session, tenant)

    def broken(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(repo, "_latest", broken)
    assert repo.llm_enabled(sourcing_session, tenant) is False
    assert repo.current_state(sourcing_session, tenant)["enabled"] is False
    assert str(tenant) not in caplog.text


def test_sequence_increments_per_tenant(sourcing_session):
    a = create_tenant(sourcing_session, name="A", slug="llm-a").id
    b = create_tenant(sourcing_session, name="B", slug="llm-b").id
    assert [_change(sourcing_session, a, flag).sequence_no for flag in (True, False, True)] == [1, 2, 3]
    assert _change(sourcing_session, b).sequence_no == 1
    assert repo.llm_enabled(sourcing_session, a) and repo.llm_enabled(sourcing_session, b)


def test_tenant_isolation(sourcing_session):
    a = create_tenant(sourcing_session, name="A", slug="llm-a").id
    b = create_tenant(sourcing_session, name="B", slug="llm-b").id
    _change(sourcing_session, a)
    assert repo.llm_enabled(sourcing_session, a) is True
    assert repo.llm_enabled(sourcing_session, b) is False


@pytest.mark.parametrize("values, message", [
    ({"admin_name": ""}, "Admin name"), ({"admin_name": "   "}, "Admin name"),
    ({"admin_name": "x" * 201}, "Admin name"), ({"admin_name": "a\nb"}, "Admin name"),
    ({"admin_title": "x" * 101}, "Admin title"), ({"evidence_ref": "x" * 201}, "Evidence"),
    ({"reason": "x" * 501}, "Reason"), ({"channel": "API"}, "channel"),
    ({"consent_version": "llm-consent-v0"}, "version"), ({"consent_text_sha256": "ABC"}, "digest"),
])
def test_record_change_validation(sourcing_session, values, message):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a").id
    arguments = {"enabled": True, "channel": "CLI", "admin_name": "Ayse Admin", "consent_version": CURRENT_VERSION,
                 "consent_text_sha256": text_sha256(CURRENT_VERSION), **values}
    with pytest.raises(ValueError, match=message):
        repo.record_change(sourcing_session, tenant, **arguments)
    assert sourcing_session.scalar(select(TenantLlmConsent)) is None


def test_record_change_unknown_tenant(sourcing_session):
    with pytest.raises(LookupError):
        _change(sourcing_session, uuid4())


def test_consent_rows_are_append_only(sourcing_session):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a").id
    row = _change(sourcing_session, tenant)
    sourcing_session.commit()
    row.admin_name = "Someone else"
    with pytest.raises(ValueError, match="append-only"):
        sourcing_session.flush()
    sourcing_session.rollback()
    sourcing_session.delete(sourcing_session.get(TenantLlmConsent, row.id))
    with pytest.raises(ValueError, match="append-only"):
        sourcing_session.flush()
    sourcing_session.rollback()
    with pytest.raises(ValueError, match="append-only"):
        sourcing_session.execute(update(TenantLlmConsent).values(enabled=False))
    with pytest.raises(ValueError, match="append-only"):
        sourcing_session.execute(delete(TenantLlmConsent))


def test_accepted_versions():
    assert set(CONSENT_TEXTS) <= repo.ACCEPTED_VERSIONS
    assert CURRENT_VERSION in CONSENT_TEXTS
    assert DEMO_VERSION in repo.ACCEPTED_VERSIONS and DEMO_VERSION not in CONSENT_TEXTS
    assert len(text_sha256(CURRENT_VERSION)) == 64


# --- seed -----------------------------------------------------------------------------------------------------

def test_seed_turns_demo_on_once(sourcing_session):
    tenant_id = UUID(seed_demo(sourcing_session)["tenant_id"])
    assert repo.llm_enabled(sourcing_session, tenant_id) is True
    rows = list(sourcing_session.scalars(select(TenantLlmConsent)))
    assert [(r.channel, r.consent_version, r.enabled) for r in rows] == [("SEED", DEMO_VERSION, True)]
    assert rows[0].consent_text_sha256 == text_sha256(DEMO_VERSION)
    seed_demo(sourcing_session)
    assert sourcing_session.scalar(select(text("count(*)")).select_from(TenantLlmConsent)) == 1


def test_seed_existing_demo_without_consent_row(sourcing_engine):
    with Session(sourcing_engine) as session:
        seed_demo(session)
        session.commit()
    # An existing demo DB migrated to 0015 but not reseeded: no row, column false (fail closed).
    with sourcing_engine.begin() as connection:
        command.downgrade(_config(connection), "0014_auth")
        command.upgrade(_config(connection), "head")
    with Session(sourcing_engine) as session:
        demo = _demo(session)
        assert repo.llm_enabled(session, demo.id) is False
        assert seed_demo(session)["created"] is False
        assert repo.llm_enabled(session, demo.id) is True
        session.commit()
        seed_demo(session)
        assert len(list(session.scalars(select(TenantLlmConsent)))) == 1
