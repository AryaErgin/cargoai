"""T9: pilot login audit events (allow-listed fields, no secrets or personal data in logs)."""
from datetime import datetime, timedelta, timezone
import getpass
import json
import logging

import pytest
from argon2 import profiles
from fastapi.testclient import TestClient
from sqlalchemy import select

from api import internal_sourcing, main
from auth import audit, cli, config, service
from auth.ip_limit import FailureWindow
from auth.passwords import PasswordHasher
from database.base import Base
from database.models import AuthSession, Tenant
from database.repositories import auth_repository as repo
from database.repositories.tenant_repository import create_tenant
from database.session import build_engine, session_scope

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
PASSWORD = "harbour crane 2026"
NEW_PASSWORD = "new harbour crane 99"
EMAIL = "Pilot.Ops@A.example"
HASHER = PasswordHasher(profile=profiles.CHEAPEST)
FIELDS = {"event", "user_id", "tenant_id", "reason", "session_id"}
LOGGER = "uvicorn.error.cargoai.auth"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    engine = build_engine(f"sqlite:///{(tmp_path / 'audit.db').as_posix()}")
    Base.metadata.create_all(engine)
    with session_scope(engine) as session:
        create_tenant(session, name="Forwarder A", slug="fwd-a")
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: engine)
    monkeypatch.setattr(service, "default_hasher", lambda: HASHER)
    monkeypatch.setattr(service, "ip_failures", FailureWindow())
    yield engine
    engine.dispose()


@pytest.fixture
def events(caplog):
    caplog.set_level(logging.DEBUG)

    def read():
        return [json.loads(r.getMessage()) for r in caplog.records if r.name == LOGGER]
    return read


def _cli(engine, *argv, answers=(), monkeypatch):
    queue = list(answers)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": queue.pop(0))
    assert cli.main(list(argv), engine=engine, hasher=HASHER, now=NOW) == 0


def _login(engine, password=PASSWORD, *, now=NOW, **kw):
    return service.login(engine, EMAIL, password, client_ip="203.0.113.5", now=now, hasher=HASHER,
                         ip_window=kw.pop("ips", FailureWindow()), **kw)


def _ids(engine):
    with session_scope(engine) as session:
        user = repo.find_user_by_email(session, EMAIL.lower())
        return str(user.id), str(user.tenant_id)


def test_each_event_once_with_allow_listed_fields(engine, events, monkeypatch, capsys):
    _cli(engine, "create-user", "--tenant-slug", "fwd-a", "--email", EMAIL, answers=[PASSWORD] * 2,
         monkeypatch=monkeypatch)
    user_id, tenant_id = _ids(engine)
    ok = _login(engine)
    with pytest.raises(service.InvalidCredentials):
        _login(engine, "wrong password!!")
    with pytest.raises(service.InvalidCredentials):
        service.login(engine, "ghost@a.example", "wrong password!!", client_ip="x", now=NOW, hasher=HASHER,
                      ip_window=FailureWindow())
    ips = FailureWindow(limit=1)
    ips.record_failure("203.0.113.5", NOW)
    with pytest.raises(service.LoginThrottled):
        _login(engine, ips=ips)
    with pytest.raises(service.SessionRejected):
        service.resolve_session(engine, ok.token, now=NOW + timedelta(hours=3))
    service.logout(engine, ok.token, now=NOW)
    _cli(engine, "revoke-sessions", "--email", EMAIL, monkeypatch=monkeypatch)
    _cli(engine, "disable-user", "--email", EMAIL, monkeypatch=monkeypatch)
    _cli(engine, "enable-user", "--email", EMAIL, monkeypatch=monkeypatch)
    _cli(engine, "reset-password", "--email", EMAIL, answers=[NEW_PASSWORD] * 2, monkeypatch=monkeypatch)
    _cli(engine, "unlock", "--email", EMAIL, monkeypatch=monkeypatch)
    # Plan Q1: LLM consent changes are audited with the tenant id only, never the admin name.
    monkeypatch.setattr("builtins.input", lambda prompt="": "ENABLE fwd-a")
    _cli(engine, "llm-enable", "--tenant-slug", "fwd-a", "--admin-name", "Admin Secretname", monkeypatch=monkeypatch)
    _cli(engine, "llm-disable", "--tenant-slug", "fwd-a", "--admin-name", "Admin Secretname", monkeypatch=monkeypatch)
    log = events()
    assert all(set(entry) == FIELDS for entry in log)
    names = [entry["event"] for entry in log]
    assert sorted(names) == sorted(["user_created", "login_succeeded", "login_failed", "login_failed",
                                    "login_throttled", "session_rejected", "logout", "sessions_revoked",
                                    "user_disabled", "user_enabled", "password_reset", "user_unlocked",
                                    "llm_enabled", "llm_disabled"])
    for name in ("llm_enabled", "llm_disabled"):
        assert [e for e in log if e["event"] == name] == [{"event": name, "user_id": None, "tenant_id": tenant_id,
                                                           "reason": None, "session_id": None}]
    assert "Secretname" not in json.dumps(log)
    assert set(names) == audit.EVENTS
    by = {}
    for entry in log:
        by.setdefault(entry["event"], []).append(entry)
    assert by["login_succeeded"][0] == {"event": "login_succeeded", "user_id": user_id, "tenant_id": tenant_id,
                                        "reason": None, "session_id": str(ok.session_id)}
    wrong, unknown = by["login_failed"]
    assert (wrong["user_id"], wrong["reason"]) == (user_id, "BAD_CREDENTIALS")
    assert unknown == {"event": "login_failed", "user_id": None, "tenant_id": None, "reason": "BAD_CREDENTIALS",
                       "session_id": None}
    assert by["login_throttled"][0]["reason"] == "IP"
    assert by["session_rejected"][0]["reason"] == "EXPIRED_IDLE"
    assert by["session_rejected"][0]["session_id"] == str(ok.session_id)
    assert by["logout"][0]["session_id"] == str(ok.session_id)


def test_inactive_reasons_are_logged_not_returned(engine, events, monkeypatch, capsys):
    _cli(engine, "create-user", "--tenant-slug", "fwd-a", "--email", EMAIL, answers=[PASSWORD] * 2,
         monkeypatch=monkeypatch)
    _cli(engine, "disable-user", "--email", EMAIL, monkeypatch=monkeypatch)
    with pytest.raises(service.InvalidCredentials) as error:
        _login(engine)
    assert "INACTIVE" not in str(error.value)
    _cli(engine, "enable-user", "--email", EMAIL, monkeypatch=monkeypatch)
    with session_scope(engine) as session:
        session.scalar(select(Tenant)).is_active = False
    with pytest.raises(service.InvalidCredentials):
        _login(engine)
    reasons = [e["reason"] for e in events() if e["event"] == "login_failed"]
    assert reasons == ["USER_INACTIVE", "TENANT_INACTIVE"]


def test_email_throttle_logs_key_kind(engine, events, monkeypatch, capsys):
    for _ in range(5):
        with pytest.raises(service.InvalidCredentials):
            _login(engine, "wrong password!!")
    with pytest.raises(service.LoginThrottled):
        _login(engine)
    assert [e["reason"] for e in events() if e["event"] == "login_throttled"] == ["EMAIL"]


def test_missing_cookie_is_not_an_event(engine, events):
    with pytest.raises(service.SessionRejected):
        service.resolve_session(engine, None, now=NOW)
    with pytest.raises(service.SessionRejected):
        service.resolve_session(engine, "forged", now=NOW)
    assert [(e["event"], e["reason"]) for e in events()] == [("session_rejected", "UNKNOWN")]


def test_emit_rejects_unknown_events_reasons_and_non_uuid_ids():
    with pytest.raises(ValueError):
        audit.emit("password_was", reason=None)
    with pytest.raises(ValueError):
        audit.emit("login_failed", reason="hunter2")
    with pytest.raises(TypeError):
        audit.emit("login_failed", user_id="ops@a.example")


def test_logs_never_contain_secrets_over_http_and_cli(engine, caplog, monkeypatch, capsys):
    caplog.set_level(logging.DEBUG)  # every logger, including request logs
    _cli(engine, "create-user", "--tenant-slug", "fwd-a", "--email", EMAIL, answers=[PASSWORD] * 2,
         monkeypatch=monkeypatch)
    monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "1")
    for flag in config.DEMO_FLAGS:
        monkeypatch.delenv(flag, raising=False)
    client = TestClient(main.app, base_url="https://testserver", client=("203.0.113.5", 40000))
    origin = {"Origin": "http://localhost:3000"}
    assert client.post("/auth/login", json={"email": EMAIL, "password": "wrong password!!"}, headers=origin).status_code == 401
    response = client.post("/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=origin)
    assert response.status_code == 200
    token = response.cookies[config.COOKIE_NAME]
    client.get("/auth/session")
    client.get("/internal/sourcing/requests")
    client.post("/auth/logout", headers=origin)
    _cli(engine, "reset-password", "--email", EMAIL, answers=[NEW_PASSWORD] * 2, monkeypatch=monkeypatch)
    _cli(engine, "unlock", "--email", EMAIL, monkeypatch=monkeypatch)
    text = caplog.text + "".join(r.getMessage() for r in caplog.records)
    for secret in (PASSWORD, NEW_PASSWORD, "wrong password!!", token, service.token_hash(token), EMAIL,
                   EMAIL.lower(), "203.0.113.5", service.email_key(EMAIL.lower())):
        assert secret not in text
    with session_scope(engine) as session:
        assert session.scalar(select(AuthSession.revoke_reason)) is not None
