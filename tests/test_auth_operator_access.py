"""T8: /internal/* operator routes through the pilot session (CARGOAI_PASSWORD_LOGIN=1)."""
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from argon2 import profiles
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from api import access, internal_sourcing, main
from auth import config, service
from auth.ip_limit import FailureWindow
from auth.passwords import PasswordHasher
from database.models import Tenant
from database.repositories import auth_repository as repo
from database.session import session_scope
from sourcing.service import start_sourcing
from tests.conftest import FIXED_NOW

ORIGIN = "http://localhost:3000"
PASSWORD = "harbour crane 2026"
HASHER = PasswordHasher(profile=profiles.CHEAPEST)
SAMPLE_ROUTES = ["/internal/sourcing/requests",  # internal_sourcing
                 "/internal/sourcing/quote-requests/{other}/comparison",  # operator_offers
                 "/internal/sourcing/reminders",  # operator_reminders
                 "/internal/road/options",  # operator_road
                 "/internal/inland-tariffs"]  # operator_inland


@pytest.fixture
def pilot_world(sourcing_world, sourcing_engine, monkeypatch):
    w = sourcing_world
    tenant_b = w.new_tenant("pilot-b")  # not the demo slug: the pilot lifts the demo-only lock
    request_a = start_sourcing(w.session, w.tenant_id, w.request(), now=FIXED_NOW)["quote_request_id"]
    request_b = start_sourcing(w.session, tenant_b, w.request(), now=FIXED_NOW)["quote_request_id"]
    w.session.commit()
    now = datetime.now(timezone.utc)
    with session_scope(sourcing_engine, w.tenant_id) as session:
        repo.create_user(session, w.tenant_id, email="ops@a.example", password_hash=HASHER.hash(PASSWORD), now=now)
    with session_scope(sourcing_engine, tenant_b) as session:
        repo.create_user(session, tenant_b, email="ops@b.example", password_hash=HASHER.hash(PASSWORD), now=now)
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: sourcing_engine)
    monkeypatch.setattr(service, "default_hasher", lambda: HASHER)
    monkeypatch.setattr(service, "ip_failures", FailureWindow())
    monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "1")
    for flag in config.DEMO_FLAGS:
        monkeypatch.delenv(flag, raising=False)
    return {"a": w.tenant_id, "b": tenant_b, "request_a": request_a, "request_b": request_b}


def client(email=None):
    c = TestClient(main.app, base_url="https://pilot.example", client=("203.0.113.9", 41000))
    if email:
        assert c.post("/auth/login", json={"email": email, "password": PASSWORD},
                      headers={"Origin": ORIGIN}).status_code == 200
    return c


def _paths(world):
    return [path.format(other=world["request_a"]) for path in SAMPLE_ROUTES]


def test_no_cookie_is_401_on_each_router(pilot_world):
    anonymous = client()
    for path in _paths(pilot_world):
        response = anonymous.get(path)
        assert response.status_code == 401, path
        assert response.json() == {"status": "LOGIN_REQUIRED"}
        assert response.headers["cache-control"] == "no-store"


def test_garbage_cookie_is_401(pilot_world):
    c = client()
    c.cookies.set(config.COOKIE_NAME, "forged-token")
    assert c.get("/internal/sourcing/requests").json() == {"status": "LOGIN_REQUIRED"}


def test_valid_cookie_reaches_each_router(pilot_world):
    c = client("ops@a.example")
    for path in _paths(pilot_world):
        assert c.get(path).status_code == 200, path


def _ids(response):
    body = response.json()
    items = body["items"] if isinstance(body, dict) else body
    return {item["quote_request_id"] if "quote_request_id" in item else item["id"] for item in items}


def test_tenant_isolation(pilot_world):
    a, b = client("ops@a.example"), client("ops@b.example")
    ids_a, ids_b = _ids(a.get("/internal/sourcing/requests")), _ids(b.get("/internal/sourcing/requests"))
    assert pilot_world["request_a"] in ids_a and pilot_world["request_b"] not in ids_a
    assert ids_b == {pilot_world["request_b"]}
    assert a.get(f"/internal/sourcing/requests/{pilot_world['request_b']}").status_code == 404
    assert b.get(f"/internal/sourcing/requests/{pilot_world['request_a']}").status_code == 404
    assert b.get(f"/internal/sourcing/requests/{pilot_world['request_b']}").status_code == 200


def test_inactive_tenant_is_403(pilot_world, sourcing_engine):
    c = client("ops@b.example")
    with session_scope(sourcing_engine) as session:
        session.get(Tenant, pilot_world["b"]).is_active = False
    assert c.get("/internal/sourcing/requests").status_code == 403


def test_inactive_tenant_rejected_in_execute_too(pilot_world, sourcing_engine, monkeypatch):
    real = service.resolve_session

    def stale(*args, **kwargs):  # e.g. the tenant is disabled between the session check and the query
        info = real(*args, **kwargs)
        with session_scope(sourcing_engine) as session:
            session.get(Tenant, info.tenant_id).is_active = False
        return info

    c = client("ops@b.example")
    monkeypatch.setattr(service, "resolve_session", stale)
    assert c.get("/internal/sourcing/requests").status_code == 403


def test_expired_session_is_401(pilot_world, monkeypatch):
    c = client("ops@a.example")
    later = datetime.now(timezone.utc) + timedelta(hours=2, minutes=1)
    real = service.resolve_session
    monkeypatch.setattr(service, "resolve_session", lambda engine, token, **kw: real(engine, token, now=later))
    assert c.get("/internal/sourcing/requests").json() == {"status": "LOGIN_REQUIRED"}


def test_session_resolved_once_per_request(pilot_world, monkeypatch):
    c = client("ops@a.example")
    calls = []
    real = service.resolve_session
    monkeypatch.setattr(service, "resolve_session", lambda *a, **kw: calls.append(1) or real(*a, **kw))
    # Router-level and parameter-level dependency: FastAPI caches it, so one resolution (one last_seen write).
    assert c.get("/internal/sourcing/requests").status_code == 200
    assert len(calls) == 1


def test_logout_then_internal_is_401(pilot_world):
    c = client("ops@a.example")
    assert c.post("/auth/logout", headers={"Origin": ORIGIN}).status_code == 204
    c.cookies.clear()
    assert c.get("/internal/sourcing/requests").status_code == 401


def test_unsafe_internal_request_needs_origin_even_with_cookie(pilot_world):
    c = client("ops@a.example")
    rfq = "00000000-0000-0000-0000-000000000000"
    assert c.post(f"/internal/sourcing/rfqs/{rfq}/approve").json() == {"status": "ORIGIN_REJECTED"}
    assert c.post(f"/internal/sourcing/rfqs/{rfq}/approve", headers={"Origin": ORIGIN}).status_code == 404


def test_pilot_never_falls_back_to_env_tenant(pilot_world, monkeypatch):
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(pilot_world["a"]))
    local = TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100))
    assert local.get("/internal/sourcing/requests").status_code == 401
    monkeypatch.setenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", "1")  # both at runtime: refused, not the env tenant
    assert local.get("/internal/sourcing/requests").status_code == 403


def test_customer_routes_stay_closed_in_pilot_mode(pilot_world):
    c = client("ops@a.example")
    assert c.get("/sourcing/requests").status_code in (403, 404, 405)
    assert c.post("/quote/spot", json={}).status_code in (403, 422)


def _api_routes(routes):
    """FastAPI 0.143 wraps included routers; walk to the APIRoutes (their paths include the router prefix)."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _api_routes(route.original_router.routes)


def _internal_routes():
    routes = [r for r in _api_routes(main.app.routes) if r.path.startswith("/internal")]
    openapi = [p for p in main.app.openapi()["paths"] if p.startswith("/internal")]
    assert {r.path for r in routes} == set(openapi)
    return routes


def _depends_on(dependant, target):
    return any(dep.call is target or _depends_on(dep, target) for dep in dependant.dependencies)


def test_every_internal_route_depends_on_operator_access():
    routes = _internal_routes()
    assert len(routes) > 40
    missing = [r.path for r in routes if not _depends_on(r.dependant, access.internal_operator_access)]
    assert missing == []


def test_internal_get_routes_are_free_of_writes_by_name():
    # GET must stay side-effect free (SameSite/Origin protect only unsafe methods).
    gets = [r.path for r in _internal_routes() if "GET" in r.methods]
    verbs = ("approve", "cancel", "update", "assemble", "activate", "reject", "ingest", "sent", "delete", "purge")
    assert [p for p in gets if any(p.rstrip("/").rsplit("/", 1)[-1].startswith(v) for v in verbs)] == []
