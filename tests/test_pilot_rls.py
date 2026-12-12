"""Pilot RLS on disposable PostgreSQL. Set CARGOAI_TEST_PG_BIN to opt in on a Unix host."""
from datetime import date
from io import StringIO
import secrets
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from database.models import Customer, Location, LocationAlias, Tenant
from database.pilot_rls import PilotIsolationError, provision, provision_maintenance
from database.repositories.customer_repository import create_customer
from database.repositories.tenant_repository import create_tenant
from database.seed import seed_demo
from database.session import build_engine, session_scope, tenant_session_factory
from pilot_pg import create_login, migrate_and_create_role, pg_cluster
from sourcing.cli import main as cli_main
from sourcing.extraction import run_extraction
from sourcing.replies import ingest_pasted
from sourcing.service import start_sourcing


def test_pilot_mode_requires_postgresql(monkeypatch):
    engine = build_engine("sqlite://")
    try:
        monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
        with pytest.raises(PilotIsolationError, match="requires PostgreSQL"), session_scope(engine, uuid4()) as session:
            session.execute(text("SELECT 1"))
        monkeypatch.setenv("CARGOAI_PILOT_RLS", "0")
        with session_scope(engine) as session:
            assert session.scalar(text("SELECT 1")) == 1
    finally:
        engine.dispose()


# --- auth_session_scope (plan Q8, T3.2): validation and the transaction auth branch, no PostgreSQL needed ---

HEX = "ab" * 32


@pytest.mark.parametrize("kwargs, message", [
    ({"token_hash": "zz" * 32}, "64 lowercase hex"),
    ({"token_hash": "AB" * 32}, "64 lowercase hex"),
    ({"login_key": HEX[:-1]}, "64 lowercase hex"),
    ({"login_key": HEX + "\n"}, "64 lowercase hex"),
    ({"login_email": "a" * 321}, "login email"),
    ({"login_email": ""}, "login email"),
    ({"login_email": "ops@a.example\x00"}, "login email"),
    ({"tenant_id": uuid4()}, "together"),
    ({"user_id": uuid4()}, "together"),
    ({"tenant_id": str(uuid4()), "user_id": uuid4()}, "UUIDs"),
    ({}, "at least one key"),
])
def test_auth_scope_rejects_invalid_keys_before_connecting(monkeypatch, kwargs, message):
    from sqlalchemy import event
    from database.session import auth_session_scope
    engine = build_engine("sqlite://")
    connects = []
    event.listen(engine, "checkout", lambda *a: connects.append(1))
    try:
        for flag in ("0", "1"):
            monkeypatch.setenv("CARGOAI_PILOT_RLS", flag)
            with pytest.raises(PilotIsolationError, match=message):
                with auth_session_scope(engine, **kwargs):
                    pytest.fail("the scope must not open")
        assert connects == []
    finally:
        engine.dispose()


def test_auth_scope_is_a_plain_session_on_sqlite(monkeypatch):
    from database.session import auth_session_scope
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "0")
    engine = build_engine("sqlite://")
    tenant, user = uuid4(), uuid4()
    try:
        with auth_session_scope(engine, login_email="a" * 320, login_key=HEX) as session:
            assert session.scalar(text("SELECT 1")) == 1
            assert session.info["cargoai_tenant"] is None
            assert session.info["cargoai_auth"] == {"user_id": None, "login_email": "a" * 320, "login_key": HEX,
                                                    "token_hash": None}
        with auth_session_scope(engine, tenant_id=tenant, user_id=user) as session:
            assert session.info["cargoai_tenant"] == tenant and session.info["cargoai_auth"]["user_id"] == user
        # Pilot RLS still refuses SQLite.
        monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
        with pytest.raises(PilotIsolationError, match="requires PostgreSQL"), \
                auth_session_scope(engine, token_hash=HEX) as session:
            session.execute(text("SELECT 1"))
    finally:
        engine.dispose()


class _PilotConnection:
    """A verified pilot connection: records the settings statement instead of running it."""

    def __init__(self):
        self.dialect = SimpleNamespace(name="postgresql")
        self.executed = []

    def exec_driver_sql(self, sql):
        return SimpleNamespace(one=lambda: ("demo_app", "demo_app"))

    def execute(self, statement, params=None):
        self.executed.append((" ".join(str(statement).split()), params))


@pytest.fixture
def verified_pilot(monkeypatch):
    import database.pilot_rls as rls
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    monkeypatch.delenv("CARGOAI_DB_MAINTENANCE", raising=False)
    monkeypatch.setattr(rls, "_state", lambda conn: [{"relname": n, "relrowsecurity": True, "relforcerowsecurity": True,
                                                      "active": True, "fences": sorted(rls.AUTH_FENCES.get(n, {
                                                          rls.FENCE, rls.FENCE + "_update", rls.FENCE + "_delete"}))}
                                                     for n in rls.PROTECTED_TABLES])
    monkeypatch.setattr(rls, "_role_is_unsafe", lambda conn, role: False)
    return rls


def test_pilot_transaction_without_auth_or_tenant_is_refused(verified_pilot):
    connection = _PilotConnection()
    with pytest.raises(PilotIsolationError, match="verified tenant"):
        verified_pilot.begin_tenant_transaction(connection, None)
    with pytest.raises(PilotIsolationError, match="verified tenant"):
        verified_pilot.begin_tenant_transaction(connection, "not-a-uuid")
    assert connection.executed == []
    tenant = uuid4()
    verified_pilot.begin_tenant_transaction(connection, tenant)
    (sql, params), = connection.executed
    assert "cargoai.tenant_id" in sql and "cargoai.login_email" not in sql and params == {"tenant": str(tenant)}


def test_pilot_auth_transaction_sets_all_five_settings(verified_pilot):
    connection = _PilotConnection()
    verified_pilot.begin_tenant_transaction(connection, None, auth={"token_hash": HEX})
    tenant, user = uuid4(), uuid4()
    verified_pilot.begin_tenant_transaction(connection, tenant, auth={"user_id": user})
    verified_pilot.begin_tenant_transaction(connection, None, auth={"login_email": "ops@a.example", "login_key": HEX})
    for sql, _ in connection.executed:
        for name in ("search_path", "cargoai.tenant_id", "cargoai.auth_user_id", "cargoai.login_email",
                     "cargoai.session_token_hash", "cargoai.login_key"):
            assert f"set_config('{name}'" in sql
        assert sql.count(",true)") == 6  # transaction-local only
    assert [params for _, params in connection.executed] == [
        {"tenant": "", "user": "", "email": "", "token": HEX, "key": ""},
        {"tenant": str(tenant), "user": str(user), "email": "", "token": "", "key": ""},
        {"tenant": "", "user": "", "email": "ops@a.example", "token": "", "key": HEX}]


def test_pilot_auth_transaction_revalidates_and_checks_the_role(verified_pilot, monkeypatch):
    connection = _PilotConnection()
    with pytest.raises(PilotIsolationError, match="together"):
        verified_pilot.begin_tenant_transaction(connection, uuid4(), auth={"token_hash": HEX})
    with pytest.raises(PilotIsolationError, match="64 lowercase hex"):
        verified_pilot.begin_tenant_transaction(connection, None, auth={"token_hash": "AB" * 32})
    monkeypatch.setattr(verified_pilot, "_role_is_unsafe", lambda conn, role: True)
    with pytest.raises(PilotIsolationError, match="non-owner"):
        verified_pilot.begin_tenant_transaction(connection, None, auth={"token_hash": HEX})
    monkeypatch.setattr(verified_pilot, "_role_is_unsafe", lambda conn, role: False)
    monkeypatch.setattr(verified_pilot, "_state", lambda conn: [])
    with pytest.raises(PilotIsolationError, match="incomplete"):
        verified_pilot.begin_tenant_transaction(connection, None, auth={"token_hash": HEX})
    assert connection.executed == []


def test_stale_pilot_database_names_the_reprovision_step(verified_pilot, monkeypatch, caplog):
    """Review fix 3: every transaction fails closed; the error and the server log name the re-provision step."""
    import logging
    caplog.set_level(logging.ERROR, logger="database.pilot_rls")
    connection, tenant = _PilotConnection(), uuid4()
    monkeypatch.setattr(verified_pilot, "_state", lambda conn: [])
    with pytest.raises(PilotIsolationError, match="incomplete.*python -m database.pilot_rls"):
        verified_pilot.begin_tenant_transaction(connection, tenant)
    monkeypatch.setattr(verified_pilot, "_role_is_unsafe", lambda conn, role: True)
    with pytest.raises(PilotIsolationError, match="non-owner.*alembic upgrade head"):
        verified_pilot.begin_tenant_transaction(connection, tenant)
    assert connection.executed == []
    assert caplog.text.count("python -m database.pilot_rls") == 2 and str(tenant) not in caplog.text


def test_session_passes_the_auth_dict_to_the_transaction(monkeypatch):
    import database.pilot_rls as rls
    from database.session import auth_session_scope
    seen = []
    monkeypatch.setattr(rls, "begin_tenant_transaction", lambda conn, tenant, auth=None: seen.append((tenant, auth)))
    engine = build_engine("sqlite://")
    tenant, user = uuid4(), uuid4()
    try:
        with auth_session_scope(engine, tenant_id=tenant, user_id=user) as session:
            session.execute(text("SELECT 1"))
        with session_scope(engine, tenant) as session:
            session.execute(text("SELECT 1"))
    finally:
        engine.dispose()
    assert seen == [(tenant, {"user_id": user, "login_email": None, "login_key": None, "token_hash": None}),
                    (tenant, None)]


@pytest.fixture(scope="module")
def postgres():
    with pg_cluster(55472) as cluster:
        admin, app_password = cluster.admin, secrets.token_urlsafe(32)
        app = cluster.engine("demo_app", app_password)
        try:
            migrate_and_create_role(admin, "demo_app", app_password)
            with session_scope(admin) as session:
                a = UUID(seed_demo(session)["tenant_id"])
                b = create_tenant(session, name="Second synthetic company", slug="other-demo").id
                for tenant, name in ((a, "Customer A"), (b, "Customer B")):
                    create_customer(session, tenant, name=name)
                port = session.scalar(select(Location.id).where(Location.un_locode == "TRMER"))
                session.add_all([LocationAlias(tenant_id=tenant, location_id=port, alias=name)
                                 for tenant, name in ((None, "Shared fixture"), (a, "Alias A"), (b, "Alias B"))])
            with admin.begin() as conn:
                provision(conn, "demo_app")
                provision(conn, "demo_app")
            yield SimpleNamespace(admin=admin, app=app, a=a, b=b, port=port, engine=cluster.engine)
        finally:
            app.dispose()


def test_raw_queries_scoped_and_shared_aliases_read_only(postgres, monkeypatch):
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    pg = postgres
    for tenant, name in ((pg.a, "A"), (pg.b, "B")):
        with session_scope(pg.app, tenant) as session:
            assert session.scalars(select(Customer.name)).all() == ["Customer " + name]
            assert session.scalars(select(Tenant.id)).all() == [tenant]
            assert set(session.scalars(select(LocationAlias.alias))) == {"Shared fixture", "Alias " + name}
            # The ORM query deliberately lacks a tenant predicate; PostgreSQL filters all affected rows.
            assert session.execute(text("UPDATE customers SET name=name")).rowcount == 1
            assert session.execute(text("DELETE FROM location_aliases WHERE tenant_id IS NULL")).rowcount == 0
            assert session.execute(text("UPDATE location_aliases SET alias=alias WHERE tenant_id IS NULL")).rowcount == 0
    with pytest.raises(DBAPIError), session_scope(pg.app, pg.a) as session:
        create_customer(session, pg.b, name="Wrong tenant")
    with pytest.raises(DBAPIError), session_scope(pg.app, pg.a) as session:
        session.add(LocationAlias(tenant_id=None, location_id=pg.port, alias="Global write"))
        session.flush()
    with session_scope(pg.app, pg.a) as session:
        private = LocationAlias(tenant_id=pg.a, location_id=pg.port, alias="Own private alias")
        session.add(private)
        session.flush()
        session.delete(private)
    # Raw pooled connections receive no tenant from the previous committed or rolled-back transaction.
    with pg.app.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM customers")) == 0
        assert conn.scalar(text("SELECT count(*) FROM location_aliases")) == 0
        assert conn.scalar(text("SELECT count(*) FROM locations")) > 0


def test_runtime_refuses_owner_missing_context_and_unenforced_policy(postgres, monkeypatch):
    pg = postgres
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    with pytest.raises(PilotIsolationError, match="non-owner"), session_scope(pg.admin, pg.a) as session:
        session.execute(text("SELECT 1"))
    with pytest.raises(PilotIsolationError, match="verified tenant"), Session(pg.app) as session:
        session.execute(text("SELECT 1"))
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "0")
    with pytest.raises(PilotIsolationError, match="protected database"), session_scope(pg.admin, pg.a) as session:
        session.execute(text("SELECT 1"))
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    with pg.admin.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE public.customers NO FORCE ROW LEVEL SECURITY")
    try:
        with pytest.raises(PilotIsolationError, match="incomplete"), session_scope(pg.app, pg.a) as session:
            session.execute(text("SELECT 1"))
    finally:
        with pg.admin.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE public.customers FORCE ROW LEVEL SECURITY")


def test_service_separate_extraction_transactions_cli_and_http(postgres, monkeypatch):
    from fastapi.testclient import TestClient
    from api import internal_sourcing
    from api.main import app
    from database.models import EquipmentType
    from database.repositories.sourcing_repository import list_carrier_rfqs

    pg = postgres
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    with session_scope(pg.app, pg.a) as session:
        request = start_sourcing(session, pg.a, {
            "origin_location_id": pg.port, "destination_location_id": session.scalar(select(Location.id).where(Location.un_locode == "CNSHA")),
            "equipment_type_id": session.scalar(select(EquipmentType.id).where(EquipmentType.canonical_code == "40HC")),
            "container_count": 1, "effective_date": date(2027, 3, 1), "requested_currency": "USD", "dangerous_goods": False})
        rfq = list_carrier_rfqs(session, pg.a, quote_request_id=UUID(request["quote_request_id"]))[0]
        receipt = ingest_pasted(session, pg.a, "No space on this sailing", subject=rfq.reference_code)
    declined = dict(declined=True, decline_reason="No space", valid_from=None, valid_to=None, lines=[],
                    transit_days_min=None, transit_days_max=None, free_time_text=None, notes=None)
    result = run_extraction(tenant_session_factory(pg.app, pg.a), pg.a, UUID(receipt["carrier_quote_id"]),
                            SimpleNamespace(model="offline", extract=lambda _: declined))
    assert result["status"] == "DECLINED"
    out = StringIO()
    assert cli_main(["--tenant-id", str(pg.a), "quotes"], engine=pg.app, stdout=out) == 0
    assert receipt["carrier_quote_id"] in out.getvalue()
    monkeypatch.setenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", "1")
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(pg.a))
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: pg.app)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100)) as client:
        response = client.get("/internal/sourcing/quotes")
        assert response.status_code == 200 and receipt["carrier_quote_id"] in response.text


def _login(pg, name, attributes):
    return create_login(pg.admin, pg.engine, name, attributes)


def test_maintenance_role_reads_every_tenant_but_cannot_change_schema(postgres, monkeypatch):
    pg = postgres
    maint = _login(pg, "demo_maint", "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION BYPASSRLS")
    plain = _login(pg, "demo_plain", "NOSUPERUSER NOBYPASSRLS")
    try:
        with pg.admin.begin() as conn:
            with pytest.raises(PilotIsolationError, match="BYPASSRLS"):
                provision_maintenance(conn, "demo_plain")
            conn.exec_driver_sql("GRANT demo_app TO demo_maint")
            with pytest.raises(PilotIsolationError, match="member of another role"):
                provision_maintenance(conn, "demo_maint", "demo_app")
            conn.exec_driver_sql("REVOKE demo_app FROM demo_maint")
        with pg.admin.begin() as conn:
            provision_maintenance(conn, "demo_maint", "demo_app")
        monkeypatch.setenv("CARGOAI_PILOT_RLS", "0")
        monkeypatch.setenv("CARGOAI_DB_MAINTENANCE", "1")
        # Onboarding and reference work see every tenant despite FORCE ROW LEVEL SECURITY.
        with session_scope(maint) as session:
            assert set(session.scalars(select(Customer.name))) >= {"Customer A", "Customer B"}
            tenant = create_tenant(session, name="Onboarded synthetic company", slug="onboarded-demo").id
            create_customer(session, tenant, name="Customer C")
        with pytest.raises(DBAPIError), maint.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE public.customers NO FORCE ROW LEVEL SECURITY")
        with pytest.raises(DBAPIError), maint.begin() as conn:
            conn.exec_driver_sql("DELETE FROM sourcing_events")
        # Maintenance mode refuses logins without BYPASSRLS and privileged logins.
        for engine in (plain, pg.admin):
            with pytest.raises(PilotIsolationError), session_scope(engine) as session:
                session.execute(text("SELECT 1"))
        # The application login still sees only its own tenant after onboarding.
        monkeypatch.setenv("CARGOAI_DB_MAINTENANCE", "0")
        monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
        with session_scope(pg.app, pg.a) as session:
            assert session.scalars(select(Customer.name)).all() == ["Customer A"]
    finally:
        maint.dispose()
        plain.dispose()
