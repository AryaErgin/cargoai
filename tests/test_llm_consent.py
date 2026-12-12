"""Q1: per-tenant LLM consent (model, migration 0015, repository, seed; CLI in T1.5)."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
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
    monkeypatch.setattr(repo, "_latest_state", broken)  # what the gate reads (state columns only)
    assert repo.llm_enabled(sourcing_session, tenant) is False
    # Review fix 4: the browser state no longer reports a DB error as OFF; the route answers 503 instead.
    with pytest.raises(RuntimeError):
        repo.current_state(sourcing_session, tenant)
    with pytest.raises(RuntimeError):
        repo.llm_enabled_or_raise(sourcing_session, tenant)
    assert str(tenant) not in caplog.text


def test_gate_and_state_select_only_the_runtime_columns(sourcing_engine):
    from sqlalchemy import event
    statements = []
    with Session(sourcing_engine) as session:
        tenant = create_tenant(session, name="A", slug="llm-a").id
        _change(session, tenant, admin_title="CEO", evidence_ref="form 1")
        session.commit()
        listener = lambda conn, cursor, statement, *rest: statements.append(statement)  # noqa: E731
        event.listen(sourcing_engine, "before_cursor_execute", listener)
        try:
            assert repo.llm_enabled(session, tenant) is True
            assert repo.current_state(session, tenant)["enabled"] is True
        finally:
            event.remove(sourcing_engine, "before_cursor_execute", listener)
    consent_sql = [s for s in statements if "tenant_llm_consents" in s]
    assert consent_sql
    for statement in consent_sql:
        for column in ("admin_name", "admin_title", "evidence_ref", "reason", "consent_text_sha256"):
            assert column not in statement, statement


# --- demo version / SEED channel only for the demo tenant (review fix 1) --------------------------------------

def _raw(session, tenant, *, version, channel, enabled=True):
    session.add(TenantLlmConsent(tenant_id=tenant.id, sequence_no=1, enabled=enabled, channel=channel,
                                 admin_name="X", consent_version=version, consent_text_sha256="0" * 64))
    tenant.llm_usage_enabled = True
    session.flush()


@pytest.mark.parametrize("version, channel", [(DEMO_VERSION, "SEED"), (DEMO_VERSION, "CLI"),
                                              (CURRENT_VERSION, "SEED")])
def test_demo_version_or_seed_row_on_another_tenant_is_off(sourcing_session, version, channel):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a")
    _raw(sourcing_session, tenant, version=version, channel=channel)
    assert repo.llm_enabled(sourcing_session, tenant.id) is False
    assert repo.current_state(sourcing_session, tenant.id)["enabled"] is False


def test_demo_version_counts_only_as_the_demo_seed(sourcing_session):
    demo = _demo(sourcing_session) or sourcing_session.get(Tenant, UUID(seed_demo(sourcing_session)["tenant_id"]))
    assert repo.llm_enabled(sourcing_session, demo.id) is True  # SEED + demo tenant
    # A CLI row carrying the demo version is not a recorded admin consent: OFF even on the demo tenant.
    sourcing_session.add(TenantLlmConsent(tenant_id=demo.id, sequence_no=99, enabled=True, channel="CLI",
                                          admin_name="X", consent_version=DEMO_VERSION,
                                          consent_text_sha256=text_sha256(DEMO_VERSION)))
    sourcing_session.flush()
    assert repo.llm_enabled(sourcing_session, demo.id) is False


@pytest.mark.parametrize("version, channel, enabled", [(DEMO_VERSION, "SEED", True), (DEMO_VERSION, "CLI", False),
                                                       (CURRENT_VERSION, "SEED", True)])
def test_record_change_refuses_demo_consent_for_other_tenants(sourcing_session, version, channel, enabled):
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a").id
    with pytest.raises(ValueError, match="demo tenant"):
        _change(sourcing_session, tenant, enabled, version=version, channel=channel)
    assert sourcing_session.scalar(select(TenantLlmConsent)) is None
    assert sourcing_session.get(Tenant, tenant).llm_usage_enabled is False


def test_record_change_refuses_enabling_the_demo_version_outside_the_seed(sourcing_session):
    demo_id = UUID(seed_demo(sourcing_session)["tenant_id"])
    with pytest.raises(ValueError, match="demo seed"):
        _change(sourcing_session, demo_id, True, version=DEMO_VERSION, channel="CLI")
    assert len(list(sourcing_session.scalars(select(TenantLlmConsent)))) == 1


def test_disable_never_writes_the_demo_version_for_another_tenant(sourcing_session):
    from auth import llm_consent
    tenant = create_tenant(sourcing_session, name="A", slug="llm-a")
    _raw(sourcing_session, tenant, version=DEMO_VERSION, channel="SEED")  # legacy row from before the fix
    row = llm_consent.disable(sourcing_session, tenant.id, admin_name="Ayse Admin")
    assert (row.enabled, row.channel, row.consent_version) == (False, "CLI", CURRENT_VERSION)
    assert sourcing_session.get(Tenant, tenant.id).llm_usage_enabled is False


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


def test_reseed_never_overrides_a_cli_decision(sourcing_session):
    """Review fix 2: re-seeding after an explicit CLI OFF (or ON) adds no SEED row."""
    from auth import llm_consent
    demo_id = UUID(seed_demo(sourcing_session)["tenant_id"])
    llm_consent.disable(sourcing_session, demo_id, admin_name="Ayse Admin")
    assert repo.llm_enabled(sourcing_session, demo_id) is False
    seed_demo(sourcing_session)
    assert repo.llm_enabled(sourcing_session, demo_id) is False
    rows = list(sourcing_session.scalars(select(TenantLlmConsent).order_by(TenantLlmConsent.sequence_no)))
    assert [(r.channel, r.enabled) for r in rows] == [("SEED", True), ("CLI", False)]
    llm_consent.enable(sourcing_session, demo_id, admin_name="Ayse Admin")
    seed_demo(sourcing_session)
    assert repo.llm_enabled(sourcing_session, demo_id) is True
    assert [r.channel for r in sourcing_session.scalars(select(TenantLlmConsent)
                                                        .order_by(TenantLlmConsent.sequence_no))] == ["SEED", "CLI", "CLI"]


# --- host CLI (T1.5) ------------------------------------------------------------------------------------------

import builtins  # noqa: E402
import logging  # noqa: E402

from auth import cli  # noqa: E402
from database.session import session_scope  # noqa: E402

ADMIN = "Ayse Yilmaz Secretname"


@pytest.fixture
def cli_engine(sourcing_engine):
    with session_scope(sourcing_engine) as session:
        tenant = create_tenant(session, name="Forwarder A", slug="fwd-a")
        create_tenant(session, name="Forwarder B", slug="fwd-b")
    return sourcing_engine


@pytest.fixture
def typed(monkeypatch):
    answers, prompts = [], []

    def fake_input(prompt=""):
        prompts.append(prompt)
        return answers.pop(0)

    monkeypatch.setattr(builtins, "input", fake_input)
    return SimpleNamespace(answers=answers, prompts=prompts)


def _cli(engine, capsys, *argv):
    code = cli.main(list(argv), engine=engine, now=NOW)
    out, err = capsys.readouterr()
    return code, out, err


def _tenant_id(engine, slug="fwd-a"):
    with session_scope(engine) as session:
        return session.scalar(select(Tenant.id).where(Tenant.slug == slug))


def _rows(engine, slug="fwd-a"):
    with session_scope(engine) as session:
        return [(r.enabled, r.channel, r.consent_version, r.consent_text_sha256, r.admin_name, r.reason)
                for r in session.scalars(select(TenantLlmConsent).where(TenantLlmConsent.tenant_id == _tenant_id(
                    engine, slug)).order_by(TenantLlmConsent.sequence_no))]


def _enabled(engine, slug="fwd-a"):
    tenant = _tenant_id(engine, slug)
    with session_scope(engine, tenant) as session:
        return repo.llm_enabled(session, tenant)


def _enable(engine, capsys, typed, answer="ENABLE fwd-a", *extra):
    typed.answers.append(answer)
    return _cli(engine, capsys, "llm-enable", "--tenant-slug", "fwd-a", "--admin-name", ADMIN, *extra)


def test_enable_shows_the_text_and_requires_the_exact_phrase(cli_engine, capsys, typed, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.cargoai.auth")
    code, out, err = _enable(cli_engine, capsys, typed, "ENABLE fwd-a", "--admin-title", "Managing Director",
                             "--evidence-ref", "signed form 2026-12-15")
    assert code == 0, err
    assert "Forwarder A" in out and "fwd-a" in out and CURRENT_VERSION in out
    assert CONSENT_TEXTS[CURRENT_VERSION] in out
    assert typed.prompts == ['Type "ENABLE fwd-a" to confirm: ']
    assert _rows(cli_engine) == [(True, "CLI", CURRENT_VERSION, text_sha256(CURRENT_VERSION), ADMIN, None)]
    assert _enabled(cli_engine) and not _enabled(cli_engine, "fwd-b")
    audit = [json.loads(r.getMessage()) for r in caplog.records if r.name == "uvicorn.error.cargoai.auth"]
    assert audit == [{"event": "llm_enabled", "user_id": None, "tenant_id": str(_tenant_id(cli_engine)),
                      "reason": None, "session_id": None}]
    assert ADMIN not in caplog.text and "Managing Director" not in caplog.text and "signed form" not in caplog.text


@pytest.mark.parametrize("answer", ["", "enable fwd-a", "ENABLE fwd-b", "ENABLE fwd-a ", "yes", "ENABLE"])
def test_enable_aborts_on_any_other_input(cli_engine, capsys, typed, caplog, answer):
    code, out, err = _enable(cli_engine, capsys, typed, answer)
    assert code == 1 and "nothing changed" in err
    assert _rows(cli_engine) == [] and not _enabled(cli_engine)
    assert "llm_enabled" not in caplog.text


def test_enable_has_no_bypass_flag(cli_engine, capsys):
    with pytest.raises(SystemExit):
        cli.main(["llm-enable", "--tenant-slug", "fwd-a", "--admin-name", ADMIN, "--yes"], engine=cli_engine)


def test_enable_when_already_on_is_refused(cli_engine, capsys, typed):
    assert _enable(cli_engine, capsys, typed)[0] == 0
    code, out, err = _cli(cli_engine, capsys, "llm-enable", "--tenant-slug", "fwd-a", "--admin-name", ADMIN)
    assert code == 1 and "already enabled" in err and typed.prompts == ['Type "ENABLE fwd-a" to confirm: ']
    assert len(_rows(cli_engine)) == 1


def test_disable_is_immediate_and_idempotent(cli_engine, capsys, typed, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.cargoai.auth")
    code, out, err = _cli(cli_engine, capsys, "llm-disable", "--tenant-slug", "fwd-a", "--admin-name", ADMIN)
    assert code == 0 and "already off" in out and _rows(cli_engine) == []
    _enable(cli_engine, capsys, typed)
    code, out, err = _cli(cli_engine, capsys, "llm-disable", "--tenant-slug", "fwd-a", "--admin-name", ADMIN,
                          "--reason", "Board decision")
    assert code == 0, err
    assert "disabled" in out and typed.prompts == ['Type "ENABLE fwd-a" to confirm: ']  # no prompt for OFF
    assert _rows(cli_engine)[-1] == (False, "CLI", CURRENT_VERSION, text_sha256(CURRENT_VERSION), ADMIN,
                                     "Board decision")
    assert not _enabled(cli_engine)
    assert "already off" in _cli(cli_engine, capsys, "llm-disable", "--tenant-slug", "fwd-a",
                                 "--admin-name", ADMIN)[1]
    assert len(_rows(cli_engine)) == 2
    events = [json.loads(r.getMessage())["event"] for r in caplog.records if r.name == "uvicorn.error.cargoai.auth"]
    assert events == ["llm_enabled", "llm_disabled"]
    assert ADMIN not in caplog.text and "Board decision" not in caplog.text


def test_disable_records_the_demo_version_in_force(sourcing_engine, capsys):
    with session_scope(sourcing_engine) as session:
        seed_demo(session)
    code, out, err = _cli(sourcing_engine, capsys, "llm-disable", "--tenant-slug", "demo-forwarder",
                          "--admin-name", ADMIN)
    assert code == 0, err
    assert _rows(sourcing_engine, "demo-forwarder")[-1][:4] == (False, "CLI", DEMO_VERSION, text_sha256(DEMO_VERSION))


@pytest.mark.parametrize("name", ["", "   ", "x" * 201, "two\nlines"])
@pytest.mark.parametrize("command", ["llm-enable", "llm-disable"])
def test_bad_admin_name_is_refused(cli_engine, capsys, typed, command, name):
    typed.answers.append("ENABLE fwd-a")
    code, out, err = _cli(cli_engine, capsys, command, "--tenant-slug", "fwd-a", "--admin-name", name)
    assert code == 1 and "Admin name" in err and "nothing changed" in err
    assert typed.prompts == [] and _rows(cli_engine) == []


def test_unknown_tenant(cli_engine, capsys):
    code, out, err = _cli(cli_engine, capsys, "llm-status", "--tenant-slug", "nope")
    assert code == 1 and "Unknown tenant slug" in err


def test_refused_under_pilot_rls_without_maintenance(cli_engine, capsys, typed, monkeypatch):
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    monkeypatch.delenv("CARGOAI_DB_MAINTENANCE", raising=False)
    for argv in (["llm-status", "--tenant-slug", "fwd-a"],
                 ["llm-enable", "--tenant-slug", "fwd-a", "--admin-name", ADMIN],
                 ["llm-disable", "--tenant-slug", "fwd-a", "--admin-name", ADMIN]):
        code, out, err = _cli(cli_engine, capsys, *argv)
        assert code == 1 and "CARGOAI_DB_MAINTENANCE=1" in err
    monkeypatch.delenv("CARGOAI_PILOT_RLS")  # read back on SQLite
    assert typed.prompts == [] and _rows(cli_engine) == []


def test_status_shows_state_version_time_and_admin(cli_engine, capsys, typed):
    out = _cli(cli_engine, capsys, "llm-status", "--tenant-slug", "fwd-a")[1]
    assert "LLM use OFF" in out and "consent version: -" in out
    _enable(cli_engine, capsys, typed, "ENABLE fwd-a", "--admin-title", "CEO", "--evidence-ref", "form-7")
    out = _cli(cli_engine, capsys, "llm-status", "--tenant-slug", "fwd-a")[1]
    assert "Forwarder A (fwd-a): LLM use ON" in out and CURRENT_VERSION in out and NOW.isoformat() in out
    assert ADMIN in out and "CEO" in out and "form-7" in out


def test_cli_versions_are_accepted():
    assert set(CONSENT_TEXTS) <= repo.ACCEPTED_VERSIONS
