"""T7: /auth routes, startup guards, CORS, Origin check, no-store and 422 redaction."""
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys

import pytest
from argon2 import profiles
from fastapi.testclient import TestClient
from sqlalchemy import select

from api import internal_sourcing, main
from auth import config, service
from auth.ip_limit import FailureWindow
from auth.passwords import PasswordHasher
from database.base import Base
from database.models import AuthSession, Tenant
from database.repositories import auth_repository as repo
from database.repositories.tenant_repository import create_tenant
from database.session import build_engine, session_scope

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "harbour crane 2026"
ORIGIN = "http://localhost:3000"
HASHER = PasswordHasher(profile=profiles.CHEAPEST)
COOKIE = "__Host-cargoai_session"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    engine = build_engine(f"sqlite:///{(tmp_path / 'api.db').as_posix()}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: engine)
    monkeypatch.setattr(service, "default_hasher", lambda: HASHER)
    monkeypatch.setattr(service, "ip_failures", FailureWindow())
    yield engine
    engine.dispose()


@pytest.fixture
def tenant(engine):
    with session_scope(engine) as session:
        tenant_id = create_tenant(session, name="Forwarder A", slug="fwd-a").id
    with session_scope(engine, tenant_id) as session:
        repo.create_user(session, tenant_id, email="ops@a.example", password_hash=HASHER.hash(PASSWORD),
                         now=datetime.now(timezone.utc))
    return tenant_id


@pytest.fixture
def pilot(monkeypatch, engine, tenant):
    monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "1")
    for flag in config.DEMO_FLAGS:
        monkeypatch.delenv(flag, raising=False)
    return TestClient(main.app, base_url="https://testserver", client=("203.0.113.5", 40000))


def post_login(client, email="ops@a.example", password=PASSWORD, **kw):
    headers = kw.pop("headers", {"Origin": ORIGIN})
    return client.post("/auth/login", json={"email": email, "password": password}, headers=headers, **kw)


def test_login_sets_host_prefixed_strict_cookie(pilot):
    response = post_login(pilot)
    assert response.status_code == 200
    body = response.json()
    assert body["user"] == {"email": "ops@a.example", "role": "OPERATOR", "tenant_name": "Forwarder A"}
    assert datetime.fromisoformat(body["expires_at"]) > datetime.now(timezone.utc)
    assert set(body) == {"user", "expires_at"}
    cookie = response.headers["set-cookie"]
    name, _, rest = cookie.partition("=")
    token = rest.split(";", 1)[0]
    attributes = {part.strip().split("=", 1)[0].lower(): part.strip() for part in cookie.split(";")[1:]}
    assert name == COOKIE
    assert {"httponly", "secure", "samesite", "path", "max-age"} <= set(attributes)
    assert attributes["samesite"].lower() == "samesite=strict" and attributes["path"] == "Path=/"
    assert "domain" not in attributes
    assert 0 < int(attributes["max-age"].split("=")[1]) <= 12 * 3600
    assert token not in response.text
    with session_scope(internal_sourcing.get_engine()) as session:
        assert session.scalar(select(AuthSession.token_hash)) == service.token_hash(token) not in response.text
    assert response.headers["cache-control"] == "no-store"


def test_generic_401_for_unknown_email_and_wrong_password(pilot):
    wrong = post_login(pilot, password="harbour crane 2025")
    unknown = post_login(pilot, email="nobody@a.example")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"detail": "Invalid email or password"}


def test_generic_429_without_retry_after(pilot):
    for _ in range(5):
        assert post_login(pilot, password="harbour crane 2025").status_code == 401
    response = post_login(pilot)
    assert response.status_code == 429
    assert response.json() == {"detail": "Too many attempts. Try again later."}
    assert "retry-after" not in response.headers


def test_inactive_tenant_login_is_generic_401(pilot, engine, tenant):
    with session_scope(engine) as session:
        session.get(Tenant, tenant).is_active = False
    assert post_login(pilot).json() == {"detail": "Invalid email or password"}


@pytest.mark.parametrize("payload", [
    {"email": "ops@a.example", "password": "p" * 129 + "SECRET-PW-123"},
    {"email": "ops@a.example", "password": "SECRET-PW-123", "extra": True},
    {"email": "", "password": "SECRET-PW-123"},
    {"email": ["ops@a.example"], "password": "SECRET-PW-123"},
])
def test_422_never_echoes_the_password(pilot, payload):
    response = pilot.post("/auth/login", json=payload, headers={"Origin": ORIGIN})
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid login request"}
    assert "SECRET-PW" not in response.text


def test_malformed_json_is_422(pilot):
    response = pilot.post("/auth/login", content=b'{"password": "SECRET-PW-123"', headers={"Origin": ORIGIN,
                          "Content-Type": "application/json"})
    assert response.status_code == 422 and "SECRET-PW" not in response.text


def test_oversized_body_rejected(pilot):
    response = pilot.post("/auth/login", content=b"x" * 5000, headers={"Origin": ORIGIN})
    assert response.status_code == 413


@pytest.mark.parametrize("path", ["/auth/login", "/auth/logout", "/internal/sourcing/replies/text"])
@pytest.mark.parametrize("origin", [None, "https://evil.example", "http://127.0.0.1:3000"])
def test_unsafe_methods_need_exact_origin(pilot, path, origin):
    headers = {} if origin is None else {"Origin": origin}
    response = pilot.post(path, json={"email": "ops@a.example", "password": PASSWORD}, headers=headers)
    assert response.status_code == 403
    assert response.json() == {"status": "ORIGIN_REJECTED"}


def test_demo_flags_disable_password_login(monkeypatch, engine, tenant):
    monkeypatch.delenv("CARGOAI_PASSWORD_LOGIN", raising=False)
    monkeypatch.setenv("CARGOAI_LOCAL_DEMO", "1")
    monkeypatch.setenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", "1")
    client = TestClient(main.app, base_url="https://testserver")
    response = post_login(client, headers={})  # no Origin check outside pilot mode
    assert response.status_code == 403 and response.json() == {"status": "PASSWORD_LOGIN_DISABLED"}
    monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "1")  # both at runtime: still refused (startup forbids it)
    response = post_login(client)
    assert response.status_code == 403 and response.json() == {"status": "PASSWORD_LOGIN_DISABLED"}


def test_no_flags_login_disabled_and_session_local(monkeypatch, engine):
    for flag in ("CARGOAI_PASSWORD_LOGIN", *config.DEMO_FLAGS):
        monkeypatch.delenv(flag, raising=False)
    client = TestClient(main.app, base_url="https://testserver")
    assert post_login(client).json() == {"status": "PASSWORD_LOGIN_DISABLED"}
    response = client.get("/auth/session")
    assert response.status_code == 200 and response.json() == {"mode": "local", "user": None}
    assert response.headers["cache-control"] == "no-store"
    assert client.post("/auth/logout").status_code == 204


def test_session_in_pilot_mode(pilot, engine):
    response = pilot.get("/auth/session")
    assert response.status_code == 401 and response.json() == {"status": "LOGIN_REQUIRED"}
    assert post_login(pilot).status_code == 200
    with session_scope(engine) as session:
        seen = session.scalar(select(AuthSession.last_seen_at))
    response = pilot.get("/auth/session")
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "password"
    assert body["user"] == {"email": "ops@a.example", "role": "OPERATOR", "tenant_name": "Forwarder A"}
    assert set(body) == {"mode", "user", "idle_expires_at", "expires_at"}
    assert datetime.fromisoformat(body["idle_expires_at"]) <= datetime.fromisoformat(body["expires_at"])
    with session_scope(engine) as session:
        assert session.scalar(select(AuthSession.last_seen_at)) == seen  # read-only


def test_session_rejected_for_inactive_tenant(pilot, engine, tenant):
    post_login(pilot)
    with session_scope(engine) as session:
        session.get(Tenant, tenant).is_active = False
    assert pilot.get("/auth/session").json() == {"status": "LOGIN_REQUIRED"}


def test_logout_revokes_and_clears_cookie(pilot, engine):
    post_login(pilot)
    response = pilot.post("/auth/logout", headers={"Origin": ORIGIN})
    assert response.status_code == 204 and response.content == b""
    assert response.headers["set-cookie"].startswith(COOKIE + '=""') or "Max-Age=0" in response.headers["set-cookie"]
    with session_scope(engine) as session:
        assert session.scalar(select(AuthSession.revoke_reason)) == "LOGOUT"
    assert pilot.get("/auth/session").status_code == 401
    assert pilot.post("/auth/logout", headers={"Origin": ORIGIN}).status_code == 204  # idempotent


def test_relogin_rotates_the_presented_cookie(pilot, engine):
    post_login(pilot)
    post_login(pilot)
    with session_scope(engine) as session:
        assert sorted(str(r) for r in session.scalars(select(AuthSession.revoke_reason))) == ["LOGIN_ROTATION", "None"]


def test_demo_preflight_from_localhost_allows_credentials(monkeypatch):
    monkeypatch.setenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", "1")
    monkeypatch.delenv("CARGOAI_PASSWORD_LOGIN", raising=False)
    client = TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100))
    response = client.options("/internal/sourcing/requests", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "GET"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"


# --- startup guards --------------------------------------------------------------------------------------

def _clean(monkeypatch):
    for flag in ("CARGOAI_PASSWORD_LOGIN", "CARGOAI_PILOT_RLS", "CARGOAI_FRONTEND_ORIGIN", *config.DEMO_FLAGS):
        monkeypatch.delenv(flag, raising=False)


@pytest.mark.parametrize("flag", config.DEMO_FLAGS)
def test_startup_refuses_password_login_with_demo_flag(monkeypatch, flag):
    _clean(monkeypatch)
    monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "1")
    monkeypatch.setenv(flag, "1")
    with pytest.raises(config.AuthConfigError, match="mutually exclusive"):
        config.check_startup()


def test_startup_accepts_password_login_with_pilot_rls(monkeypatch):
    # Q8 decided 2026-12-12 (auth tables under RLS): the former refusal is gone (intended change, plan T3.4).
    _clean(monkeypatch)
    monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "1")
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    monkeypatch.setenv("CARGOAI_FRONTEND_ORIGIN", "https://pilot.example")
    assert config.check_startup() == "https://pilot.example"
    monkeypatch.setenv("CARGOAI_LOCAL_DEMO", "1")
    with pytest.raises(config.AuthConfigError, match="mutually exclusive"):
        config.check_startup()
    monkeypatch.delenv("CARGOAI_LOCAL_DEMO")
    monkeypatch.setenv("CARGOAI_FRONTEND_ORIGIN", "http://pilot.example")
    with pytest.raises(config.AuthConfigError, match="https"):
        config.check_startup()


@pytest.mark.parametrize("origin, pilot, ok", [
    ("*", False, False), ("http://a.example,http://b.example", False, False), ("http://localhost:3000/", False, False),
    ("http://localhost:3000", False, True), ("http://192.168.1.5:3000", False, True),
    ("http://pilot.example", True, False), ("http://192.168.1.5:3000", True, False), ("*", True, False),
    ("https://pilot.example", True, True), ("http://localhost:3000", True, True), ("http://127.0.0.1:3000", True, True),
])
def test_frontend_origin_validation(monkeypatch, origin, pilot, ok):
    _clean(monkeypatch)
    monkeypatch.setenv("CARGOAI_FRONTEND_ORIGIN", origin)
    if pilot:
        monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "1")
    if ok:
        assert config.check_startup() == origin
    else:
        with pytest.raises(config.AuthConfigError):
            config.check_startup()


def _import_main(**env):
    clean = {k: v for k, v in os.environ.items()
             if k not in {"CARGOAI_PASSWORD_LOGIN", "CARGOAI_PILOT_RLS", "CARGOAI_FRONTEND_ORIGIN", *config.DEMO_FLAGS}}
    return subprocess.run([sys.executable, "-c", "import api.main"], cwd=ROOT, capture_output=True, text=True,
                          env={**clean, "OPENAI_API_KEY": "offline-test-placeholder", **env})


def test_api_starts_with_password_login_and_pilot_rls():
    both = {"CARGOAI_PASSWORD_LOGIN": "1", "CARGOAI_PILOT_RLS": "1", "CARGOAI_FRONTEND_ORIGIN": "https://pilot.example"}
    result = _import_main(**both)
    assert result.returncode == 0, result.stderr
    # The maintenance and demo refusals are unchanged.
    result = _import_main(**both, CARGOAI_DB_MAINTENANCE="1")
    assert result.returncode != 0 and "CARGOAI_DB_MAINTENANCE=1 is for host maintenance tools" in result.stderr
    result = _import_main(**both, CARGOAI_LOCAL_INTERNAL_OPERATOR="1")
    assert result.returncode != 0 and "mutually exclusive" in result.stderr


def test_api_refuses_to_start_with_password_login_and_demo():
    result = _import_main(CARGOAI_PASSWORD_LOGIN="1", CARGOAI_LOCAL_DEMO="1")
    assert result.returncode != 0 and "mutually exclusive" in result.stderr
    assert _import_main(CARGOAI_PASSWORD_LOGIN="1").returncode == 0


def test_pilot_bounds_operator_bodies_before_reading_them(pilot):
    headers = {"Origin": ORIGIN, "Content-Type": "application/json"}
    too_big = str(main.pilot_max_body_bytes() + 1)
    response = pilot.post("/internal/sourcing/replies/text", content=b"{}", headers={**headers, "Content-Length": too_big})
    assert response.status_code == 413 and response.json() == {"status": "BODY_TOO_LARGE"}

    def chunks():
        yield b"{}"
    response = pilot.post("/internal/sourcing/replies/text", content=chunks(), headers=headers)
    assert response.status_code == 411 and response.json() == {"status": "LENGTH_REQUIRED"}
    # No session cookie: refused before FastAPI parses the body (a broken body is 401, not 422).
    response = pilot.post("/internal/sourcing/replies/text", content=b"{broken", headers=headers)
    assert response.status_code == 401 and response.json() == {"status": "LOGIN_REQUIRED"}


def test_demo_mode_has_no_pilot_body_guard(monkeypatch, engine, tenant):
    monkeypatch.delenv("CARGOAI_PASSWORD_LOGIN", raising=False)
    client = TestClient(main.app, base_url="https://testserver")
    response = client.post("/internal/sourcing/replies/text", content=b"{}",
                           headers={"Content-Type": "application/json", "Content-Length": str(main.pilot_max_body_bytes() + 1)})
    assert response.status_code != 413


def test_uppercase_frontend_origin_is_refused():
    with pytest.raises(config.AuthConfigError):
        config.validate_frontend_origin("https://Pilot.example", pilot=True)
