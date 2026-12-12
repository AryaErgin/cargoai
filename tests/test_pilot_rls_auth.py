"""Q8 T3.5: auth-table RLS on disposable PostgreSQL (plan 2026-12-12-tenant-llm-consent-and-auth-rls, section 6).

Set CARGOAI_TEST_PG_BIN to opt in on a Unix host (WSL); skipped on Windows. The users, sessions and attempts of
tenants A and B are written before provisioning, because FORCE ROW LEVEL SECURITY binds the owner afterwards;
later setup and inspection go through the BYPASSRLS maintenance login.
"""
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import re
import secrets
from types import SimpleNamespace
from uuid import UUID, uuid4

from argon2 import profiles
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from auth import cli, config, service
from auth.ip_limit import FailureWindow
from auth.passwords import PasswordHasher
from database.models import AuthLoginAttempt, AuthSession, AuthUser, EquipmentType, Location
from database.pilot_rls import AUTH_FENCES, PilotIsolationError, provision, provision_maintenance
from database.repositories import auth_repository as repo
from database.repositories.tenant_repository import create_tenant
from database.seed import seed_demo
from database.session import auth_session_scope, session_scope
from pilot_pg import create_login, migrate_and_create_role, pg_cluster
from sourcing.service import start_sourcing

PORT = 55473
PASSWORD = "harbour crane 2026"
HASHER = PasswordHasher(profile=profiles.CHEAPEST)
EMAILS = {"a1": "ops@a.example", "a2": "second@a.example", "b1": "ops@b.example"}
AUTH = ("auth_users", "auth_sessions", "auth_login_attempts")


def key(name):
    return service.email_key(EMAILS[name])


@pytest.fixture(scope="module")
def pg():
    with pg_cluster(PORT) as cluster:
        admin, app_password = cluster.admin, secrets.token_urlsafe(32)
        app = cluster.engine("demo_app", app_password)
        maint = None
        try:
            migrate_and_create_role(admin, "demo_app", app_password)
            maint = create_login(admin, cluster.engine, "demo_maint",
                                 "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION BYPASSRLS")
            now = datetime.now(timezone.utc)
            with session_scope(admin) as session:
                a = UUID(seed_demo(session)["tenant_id"])
                b = create_tenant(session, name="Second synthetic company", slug="other-demo").id
                values = {"origin_location_id": session.scalar(select(Location.id).where(Location.un_locode == "TRMER")),
                          "destination_location_id": session.scalar(select(Location.id)
                                                                    .where(Location.un_locode == "CNSHA")),
                          "equipment_type_id": session.scalar(select(EquipmentType.id)
                                                              .where(EquipmentType.canonical_code == "40HC")),
                          "container_count": 1, "effective_date": date(2027, 3, 1), "requested_currency": "USD",
                          "dangerous_goods": False}
            requests, users, tokens = {}, {}, {}
            for tenant, name in ((a, "a"), (b, "b")):
                with session_scope(admin, tenant) as session:
                    requests[name] = start_sourcing(session, tenant, values)["quote_request_id"]
            for name, tenant in (("a1", a), ("a2", a), ("b1", b)):
                with session_scope(admin, tenant) as session:
                    users[name] = repo.create_user(session, tenant, email=EMAILS[name],
                                                   password_hash=HASHER.hash(PASSWORD), now=now).id
                    for label in (name, name + "_spare"):
                        tokens[label] = secrets.token_urlsafe(32)
                        repo.create_session(session, tenant, user_id=users[name],
                                            token_hash=service.token_hash(tokens[label]), now=now,
                                            expires_at=now + config.ABSOLUTE_LIFETIME)
            with session_scope(admin) as session:
                for name, count in (("a1", 2), ("b1", 1)):
                    for _ in range(count):
                        repo.record_failure(session, "EMAIL", key(name), now=now - timedelta(minutes=30))
            with admin.begin() as conn:
                provision(conn, "demo_app")
                provision(conn, "demo_app")
                provision_maintenance(conn, "demo_maint", "demo_app")
            yield SimpleNamespace(admin=admin, app=app, maint=maint, a=a, b=b, users=users, tokens=tokens,
                                  requests=requests)
        finally:
            app.dispose()
            if maint is not None:
                maint.dispose()


@pytest.fixture
def rls(monkeypatch):
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    monkeypatch.delenv("CARGOAI_DB_MAINTENANCE", raising=False)
    monkeypatch.delenv("CARGOAI_PASSWORD_LOGIN", raising=False)


def as_maintenance(pg, monkeypatch, tenant_id=None):
    monkeypatch.setenv("CARGOAI_DB_MAINTENANCE", "1")
    return session_scope(pg.maint, tenant_id)


def counts(session):
    return {name: session.scalar(text(f"SELECT count(*) FROM {name}")) for name in AUTH}


def test_no_setting_and_business_transactions_see_no_auth_rows(pg, rls):
    with pg.app.connect() as conn:
        assert counts(conn) == dict.fromkeys(AUTH, 0)
    with session_scope(pg.app, pg.a) as session:
        assert counts(session) == dict.fromkeys(AUTH, 0)  # not even tenant A's own users


def test_login_email_scope_reads_exactly_one_hash(pg, rls):
    with auth_session_scope(pg.app, login_email=EMAILS["a1"]) as session:
        assert counts(session) == {"auth_users": 1, "auth_sessions": 0, "auth_login_attempts": 0}
        hashes = session.scalars(text("SELECT password_hash FROM auth_users")).all()
        assert len(hashes) == 1 and HASHER.verify(hashes[0], PASSWORD)
        assert session.scalars(select(AuthUser.id)).all() == [pg.users["a1"]]
        assert session.scalar(text("SELECT count(*) FROM auth_users WHERE email = :e"), {"e": EMAILS["b1"]}) == 0


def test_tenant_user_scope_sees_only_that_user(pg, rls):
    with auth_session_scope(pg.app, tenant_id=pg.a, user_id=pg.users["a1"]) as session:
        assert session.scalars(select(AuthUser.id)).all() == [pg.users["a1"]]  # not A2
        tokens = set(session.scalars(select(AuthSession.token_hash)))
        assert tokens >= {service.token_hash(pg.tokens["a1"]), service.token_hash(pg.tokens["a1_spare"])}
        assert set(session.scalars(select(AuthSession.user_id))) == {pg.users["a1"]}
        assert session.scalar(text("SELECT count(*) FROM auth_users WHERE tenant_id = :b"), {"b": pg.b}) == 0
        assert session.scalar(text("SELECT count(*) FROM auth_sessions WHERE tenant_id = :b"), {"b": pg.b}) == 0
        assert session.scalar(text("SELECT count(*) FROM auth_login_attempts")) == 0


def test_token_scope_sees_and_revokes_exactly_one_session(pg, rls, monkeypatch):
    spare = service.token_hash(pg.tokens["b1_spare"])
    with auth_session_scope(pg.app, token_hash=spare) as session:
        assert session.scalars(select(AuthSession.token_hash)).all() == [spare]
        assert counts(session)["auth_users"] == 0
        assert session.execute(text("UPDATE auth_sessions SET revoked_at = now(), revoke_reason = 'ADMIN_REVOKE'")
                               ).rowcount == 1
    # No session insert without a resolved tenant and user, even when the token matches the scope.
    fresh = secrets.token_urlsafe(32)
    with pytest.raises(DBAPIError) as error, \
            auth_session_scope(pg.app, token_hash=service.token_hash(fresh)) as session:
        now = datetime.now(timezone.utc)
        session.add(AuthSession(tenant_id=pg.b, user_id=pg.users["b1"], token_hash=service.token_hash(fresh),
                                created_at=now, last_seen_at=now, expires_at=now + timedelta(hours=1)))
        session.flush()
    assert "row-level security" in str(error.value)
    with as_maintenance(pg, monkeypatch) as session:
        revoked = {row.token_hash: row.revoked_at for row in session.scalars(select(AuthSession))}
        assert revoked[spare] is not None and revoked[service.token_hash(pg.tokens["b1"])] is None
        assert service.token_hash(fresh) not in revoked


def test_login_key_scope_sees_inserts_and_deletes_only_that_key(pg, rls, monkeypatch):
    with auth_session_scope(pg.app, login_key=key("a1")) as session:
        assert set(session.scalars(select(AuthLoginAttempt.key_hash))) == {key("a1")}
        assert counts(session)["auth_users"] == 0 and counts(session)["auth_sessions"] == 0
    with pytest.raises(DBAPIError) as error, auth_session_scope(pg.app, login_key=key("a1")) as session:
        repo.record_failure(session, "EMAIL", key("b1"), now=datetime.now(timezone.utc))
    assert "row-level security" in str(error.value)
    with auth_session_scope(pg.app, login_key=key("a2")) as session:
        repo.record_failure(session, "EMAIL", key("a2"), now=datetime.now(timezone.utc))
        assert session.execute(text("DELETE FROM auth_login_attempts")).rowcount == 1
    with as_maintenance(pg, monkeypatch) as session:
        remaining = session.scalars(select(AuthLoginAttempt.key_hash)).all()
        assert key("b1") in remaining and key("a2") not in remaining


@pytest.mark.parametrize("statement, scope", [
    ("UPDATE auth_users SET password_hash = 'x'", "user"),
    ("INSERT INTO auth_users (id, tenant_id, email, password_hash, role, is_active, password_changed_at, created_at, "
     "updated_at) VALUES (:id, :tenant, 'new@a.example', 'x', 'OPERATOR', true, now(), now(), now())", "user"),
    ("UPDATE tenants SET llm_usage_enabled = true", "tenant"),
    ("INSERT INTO tenant_llm_consents (id, tenant_id, sequence_no, enabled, channel, admin_name, consent_version, "
     "consent_text_sha256, created_at) VALUES (:id, :tenant, 99, true, 'CLI', 'x', 'llm-consent-v1', "
     "repeat('0', 64), now())", "tenant"),
])
def test_runtime_role_cannot_change_credentials_or_llm_consent(pg, rls, statement, scope):
    opened = (auth_session_scope(pg.app, tenant_id=pg.a, user_id=pg.users["a1"]) if scope == "user"
              else session_scope(pg.app, pg.a))
    params = {name: value for name, value in (("id", uuid4()), ("tenant", pg.a)) if f":{name}" in statement}
    with pytest.raises(DBAPIError) as error, opened as session:
        session.execute(text(statement), params)
    assert "permission denied" in str(error.value)  # the grant, not a policy or a constraint, stops it


def test_pooled_connection_keeps_no_auth_setting(pg, rls):
    with auth_session_scope(pg.app, token_hash=service.token_hash(pg.tokens["a2"])) as session:
        assert counts(session)["auth_sessions"] == 1
    with auth_session_scope(pg.app, login_email=EMAILS["a2"], login_key=key("a2")) as session:
        assert session.scalars(select(AuthUser.id)).all() == [pg.users["a2"]]
        assert counts(session)["auth_sessions"] == 0
    with pg.app.connect() as conn:
        assert counts(conn) == dict.fromkeys(AUTH, 0)
        for name in ("tenant_id", "auth_user_id", "login_email", "session_token_hash", "login_key"):
            assert conn.scalar(text(f"SELECT nullif(current_setting('cargoai.{name}', true), '')")) is None
    with session_scope(pg.app, pg.b) as session:
        assert counts(session) == dict.fromkeys(AUTH, 0)


def test_service_login_resolve_rotation_and_logout(pg, rls):
    def login(email, **kw):
        return service.login(pg.app, email, PASSWORD, client_ip="203.0.113.7", hasher=HASHER,
                             ip_window=FailureWindow(), **kw)
    token_b = login(EMAILS["b1"]).token
    # Case and NFKC variants normalize to the stored address and pass the byte-for-byte policy comparison.
    result = login("  OPS@A.Example ", old_token=token_b)
    assert result.tenant_id == pg.a and result.user_id == pg.users["a1"]
    with pytest.raises(service.SessionRejected) as rejected:
        service.resolve_session(pg.app, token_b)
    assert rejected.value.reason == "REVOKED" and rejected.value.tenant_id == pg.b
    info = service.resolve_session(pg.app, result.token)
    assert (info.tenant_id, info.user_id, info.email) == (pg.a, pg.users["a1"], EMAILS["a1"])
    assert login("ｏｐｓ@a.example").user_id == pg.users["a1"]  # fullwidth "ops"
    with pytest.raises(service.InvalidCredentials):
        service.login(pg.app, EMAILS["a2"], "wrong password 1", client_ip="203.0.113.7", hasher=HASHER,
                      ip_window=FailureWindow())
    assert service.logout(pg.app, result.token)[0] == result.session_id
    with pytest.raises(service.SessionRejected):
        service.resolve_session(pg.app, result.token)
    assert service.revoke_user_sessions(pg.app, pg.a, pg.users["a2"], reason="ADMIN_REVOKE") >= 1


def test_http_login_then_operator_route_shows_only_tenant_a(pg, rls, monkeypatch):
    from fastapi.testclient import TestClient
    from api import internal_sourcing, main
    monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "1")
    for flag in config.DEMO_FLAGS:
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: pg.app)
    monkeypatch.setattr(service, "default_hasher", lambda: HASHER)
    monkeypatch.setattr(service, "ip_failures", FailureWindow())
    client = TestClient(main.app, base_url="https://pilot.example", client=("203.0.113.9", 41000))
    response = client.post("/auth/login", json={"email": EMAILS["a1"], "password": PASSWORD},
                           headers={"Origin": main.frontend_origin})
    assert response.status_code == 200, response.text
    assert client.get("/auth/session").status_code == 200
    listed = client.get("/internal/sourcing/requests")
    assert listed.status_code == 200
    assert pg.requests["a"] in listed.text and pg.requests["b"] not in listed.text


def test_maintenance_cli_purges_across_tenants_and_creates_users(pg, rls, monkeypatch):
    old = datetime.now(timezone.utc) - timedelta(days=9)
    stale = {}
    for tenant, user in ((pg.a, pg.users["a2"]), (pg.b, pg.users["b1"])):
        with as_maintenance(pg, monkeypatch, tenant) as session:
            stale[tenant] = service.token_hash(secrets.token_urlsafe(32))
            repo.create_session(session, tenant, user_id=user, token_hash=stale[tenant], now=old,
                                expires_at=old + config.ABSOLUTE_LIFETIME)
    with as_maintenance(pg, monkeypatch) as session:
        repo.record_failure(session, "EMAIL", key("b1"), now=old)
    out = StringIO()
    assert cli.main(["purge"], engine=pg.maint, now=datetime.now(timezone.utc), stdout=out) == 0
    attempts, sessions = map(int, re.fullmatch(r"Purged (\d+) failed attempt\(s\) and (\d+) session\(s\)\.\n",
                                               out.getvalue()).groups())
    assert attempts >= 1 and sessions >= 2
    with as_maintenance(pg, monkeypatch) as session:
        hashes = set(session.scalars(select(AuthSession.token_hash)))
        assert not set(stale.values()) & hashes
        assert session.scalar(select(func.count()).select_from(AuthLoginAttempt)
                              .where(AuthLoginAttempt.attempted_at < old + timedelta(days=1))) == 0
    out = StringIO()
    assert cli.main(["create-user", "--tenant-slug", "other-demo", "--email", "new@b.example"], engine=pg.maint,
                    hasher=HASHER, prompt=lambda _: PASSWORD, now=datetime.now(timezone.utc), stdout=out) == 0
    monkeypatch.setenv("CARGOAI_DB_MAINTENANCE", "0")
    login = service.login(pg.app, "new@b.example", PASSWORD, client_ip="203.0.113.7", hasher=HASHER,
                          ip_window=FailureWindow())
    assert login.tenant_id == pg.b


def _policies(pg, monkeypatch):
    with as_maintenance(pg, monkeypatch) as session:
        rows = session.execute(text("""
            SELECT c.relname, p.polname FROM pg_catalog.pg_policy p JOIN pg_catalog.pg_class c ON c.oid=p.polrelid
            WHERE c.relname = ANY(CAST(:t AS text[]))"""), {"t": list(AUTH)}).all()
    found = {}
    for table, policy in rows:
        found.setdefault(table, set()).add(policy)
    return found


def _privilege(pg, monkeypatch, table, privilege):
    with as_maintenance(pg, monkeypatch) as session:
        return session.scalar(text("SELECT pg_catalog.has_table_privilege('demo_app', CAST(:t AS regclass), :p)"),
                              {"t": "public." + table, "p": privilege})


def _column_privilege(pg, monkeypatch, table, column, privilege="SELECT"):
    with as_maintenance(pg, monkeypatch) as session:
        return session.scalar(text("SELECT pg_catalog.has_column_privilege('demo_app', CAST(:t AS regclass), "
                                   "CAST(:c AS text), :p)"), {"t": "public." + table, "c": column, "p": privilege})


def test_runtime_role_reads_consent_state_but_not_admin_columns(pg, rls):
    from database.repositories import llm_consent_repository as consent
    with session_scope(pg.app, pg.a) as session:  # demo tenant: SEED consent
        assert consent.llm_enabled_or_raise(session, pg.a) is True
        assert consent.current_state(session, pg.a)["enabled"] is True
    for column in ("admin_name", "admin_title", "evidence_ref", "reason"):
        with pytest.raises(DBAPIError) as error, session_scope(pg.app, pg.a) as session:
            session.execute(text(f"SELECT {column} FROM tenant_llm_consents"))
        assert "permission denied" in str(error.value)


def test_reprovisioning_an_old_style_database_drops_old_policies_and_grants(pg, rls, monkeypatch):
    setting = "nullif(pg_catalog.current_setting('cargoai.tenant_id', true), '')::uuid"
    with pg.admin.begin() as conn:  # what the tenant/global categories installed before Q8
        for table in AUTH:
            for policy in ("cargoai_auth_v1", "cargoai_auth_v1_insert"):
                conn.exec_driver_sql(f"DROP POLICY IF EXISTS {policy} ON public.{table}")
        for table in ("auth_users", "auth_sessions"):
            conn.exec_driver_sql(f"CREATE POLICY cargoai_scope_v1 ON public.{table} AS RESTRICTIVE FOR ALL "
                                 f"USING (tenant_id = {setting}) WITH CHECK (tenant_id = {setting})")
            conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO demo_app")
        conn.exec_driver_sql("DROP POLICY cargoai_access_v1 ON public.auth_login_attempts")
        conn.exec_driver_sql("ALTER TABLE public.auth_login_attempts NO FORCE ROW LEVEL SECURITY")
        conn.exec_driver_sql("ALTER TABLE public.auth_login_attempts DISABLE ROW LEVEL SECURITY")
        conn.exec_driver_sql("REVOKE ALL ON public.auth_login_attempts FROM demo_app")
        conn.exec_driver_sql("GRANT SELECT ON public.auth_login_attempts TO demo_app")
        conn.exec_driver_sql("GRANT SELECT, INSERT, UPDATE, DELETE ON public.tenant_llm_consents TO demo_app")
    monkeypatch.setenv("CARGOAI_DB_MAINTENANCE", "0")
    with pytest.raises(PilotIsolationError), session_scope(pg.app, pg.a) as session:
        session.execute(text("SELECT 1"))
    with pytest.raises(PilotIsolationError), auth_session_scope(pg.app, login_email=EMAILS["a1"]) as session:
        session.execute(text("SELECT 1"))
    with pg.admin.begin() as conn:
        provision(conn, "demo_app")
    policies = _policies(pg, monkeypatch)
    assert policies == {table: AUTH_FENCES[table] | {"cargoai_access_v1"} for table in AUTH}
    for table, privilege in (("auth_users", "INSERT"), ("auth_users", "DELETE"), ("auth_users", "UPDATE"),
                             ("auth_sessions", "UPDATE"), ("tenant_llm_consents", "INSERT"),
                             ("tenant_llm_consents", "UPDATE"), ("tenant_llm_consents", "DELETE")):
        assert not _privilege(pg, monkeypatch, table, privilege), (table, privilege)
    assert _privilege(pg, monkeypatch, "auth_login_attempts", "INSERT")
    # Review fix 5: the stale table-level SELECT on the consent table is replaced by state columns only.
    assert not _privilege(pg, monkeypatch, "tenant_llm_consents", "SELECT")
    for column in ("admin_name", "admin_title", "evidence_ref", "reason"):
        assert not _column_privilege(pg, monkeypatch, "tenant_llm_consents", column), column
    assert _column_privilege(pg, monkeypatch, "tenant_llm_consents", "enabled")
    monkeypatch.setenv("CARGOAI_DB_MAINTENANCE", "0")
    with auth_session_scope(pg.app, login_email=EMAILS["a1"]) as session:
        assert counts(session)["auth_users"] == 1
    with pg.app.connect() as conn:
        assert counts(conn) == dict.fromkeys(AUTH, 0)


def test_missing_force_on_auth_users_fails_closed(pg, rls):
    with pg.admin.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE public.auth_users NO FORCE ROW LEVEL SECURITY")
    try:
        with pytest.raises(PilotIsolationError, match="incomplete"), \
                auth_session_scope(pg.app, token_hash=service.token_hash(pg.tokens["a1"])) as session:
            session.execute(text("SELECT 1"))
        with pytest.raises(PilotIsolationError, match="incomplete"), session_scope(pg.app, pg.a) as session:
            session.execute(text("SELECT 1"))
    finally:
        with pg.admin.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE public.auth_users FORCE ROW LEVEL SECURITY")


def test_password_hash_update_grant_is_refused(pg, rls):
    # Through PUBLIC the grant survives the provisioner's REVOKE on the runtime role, so provisioning refuses.
    with pg.admin.begin() as conn:
        conn.exec_driver_sql("GRANT UPDATE (password_hash) ON public.auth_users TO PUBLIC")
    try:
        with pytest.raises(PilotIsolationError, match="privileged role"), pg.admin.begin() as conn:
            provision(conn, "demo_app")
        with pytest.raises(PilotIsolationError, match="non-owner"), \
                auth_session_scope(pg.app, login_email=EMAILS["a1"]) as session:
            session.execute(text("SELECT 1"))
    finally:
        with pg.admin.begin() as conn:
            conn.exec_driver_sql("REVOKE UPDATE (password_hash) ON public.auth_users FROM PUBLIC")
    # A direct grant makes every runtime transaction refuse; reprovisioning revokes it again.
    with pg.admin.begin() as conn:
        conn.exec_driver_sql("GRANT UPDATE (password_hash) ON public.auth_users TO demo_app")
    with pytest.raises(PilotIsolationError, match="non-owner"), session_scope(pg.app, pg.a) as session:
        session.execute(text("SELECT 1"))
    with pg.admin.begin() as conn:
        provision(conn, "demo_app")
    with session_scope(pg.app, pg.a) as session:
        assert counts(session) == dict.fromkeys(AUTH, 0)
