"""Pilot RLS on disposable PostgreSQL. Set CARGOAI_TEST_PG_BIN to opt in on a Unix host."""
from datetime import date
from io import StringIO
from pathlib import Path
import os
import secrets
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from database.models import Customer, Location, LocationAlias, Tenant
from database.pilot_rls import PilotIsolationError, provision, provision_maintenance
from database.repositories.customer_repository import create_customer
from database.repositories.tenant_repository import create_tenant
from database.seed import seed_demo
from database.session import build_engine, session_scope, tenant_session_factory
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


@pytest.fixture(scope="module")
def postgres():
    binaries = os.environ.get("CARGOAI_TEST_PG_BIN")
    if not binaries or os.name == "nt":
        pytest.skip("Set CARGOAI_TEST_PG_BIN to test on a fresh temporary Unix-socket cluster")
    tools = Path(binaries)
    admin_password, app_password = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with TemporaryDirectory(prefix="cai-rls-") as directory:
        root = Path(directory)
        cluster = root / "cluster"
        pwfile = root / "pwfile"
        pwfile.write_text(admin_password + "\n", encoding="utf-8")
        pwfile.chmod(0o600)
        init = [tools / "initdb", "-D", cluster, "-U", "demo_admin", "--auth=scram-sha-256",
                "--no-locale", "--encoding=UTF8", "--pwfile", pwfile]
        if share := os.environ.get("CARGOAI_TEST_PG_SHARE"):
            init.extend(["-L", share])
        subprocess.run(init, check=True, stdout=subprocess.DEVNULL)
        pwfile.unlink()
        subprocess.run([tools / "pg_ctl", "-D", cluster, "-l", root / "postgres.log", "-w", "start",
                        "-o", f"-h '' -k {root} -p 55472"], check=True, stdout=subprocess.DEVNULL)
        def engine(user, password):
            return build_engine(URL.create("postgresql+psycopg", username=user, password=password, database="postgres",
                                           query={"host": str(root), "port": "55472"}))
        admin, app = engine("demo_admin", admin_password), engine("demo_app", app_password)
        try:
            with admin.begin() as conn:
                config = Config("alembic.ini")
                config.attributes["connection"] = conn
                command.upgrade(config, "head")
                secret = conn.scalar(text("SELECT pg_catalog.quote_literal(:password)"), {"password": app_password})
                conn.exec_driver_sql("CREATE ROLE demo_app LOGIN PASSWORD " + secret)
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
            yield SimpleNamespace(admin=admin, app=app, a=a, b=b, port=port, engine=engine)
        finally:
            app.dispose()
            admin.dispose()
            subprocess.run([tools / "pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop"], check=True,
                           stdout=subprocess.DEVNULL)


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
    password = secrets.token_urlsafe(32)
    with pg.admin.begin() as conn:
        secret = conn.scalar(text("SELECT pg_catalog.quote_literal(:password)"), {"password": password})
        conn.exec_driver_sql(f"DROP ROLE IF EXISTS {name}")
        conn.exec_driver_sql(f"CREATE ROLE {name} LOGIN {attributes} PASSWORD " + secret)
    return pg.engine(name, password)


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
