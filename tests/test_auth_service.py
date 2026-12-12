"""T4/T5: pilot login service (attempt limiting, sessions). argon2 CHEAPEST is injected; no network."""
from datetime import datetime, timedelta, timezone
import threading

import pytest
from argon2 import profiles
from sqlalchemy import func, select

from auth import config, service
from auth.ip_limit import FailureWindow
from auth.passwords import PasswordHasher
from database.base import Base
from database.models import AuthLoginAttempt, AuthSession, AuthUser, Tenant
from database.repositories import auth_repository as repo
from database.repositories.tenant_repository import create_tenant
from database.session import build_engine, session_scope

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
PASSWORD = "harbour crane 2026"


class SpyHasher(PasswordHasher):
    def __init__(self):
        super().__init__(profile=profiles.CHEAPEST)
        self.verify_calls = 0

    def verify(self, password_hash, password):
        self.verify_calls += 1
        return super().verify(password_hash, password)


@pytest.fixture(scope="module")
def module_hasher():
    return SpyHasher()


@pytest.fixture
def hasher(module_hasher):
    module_hasher.verify_calls = 0
    return module_hasher


@pytest.fixture
def engine(tmp_path):
    engine = build_engine(f"sqlite:///{(tmp_path / 'auth.db').as_posix()}")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def ips():
    return FailureWindow()


@pytest.fixture
def world(engine, hasher):
    with session_scope(engine) as session:
        a = create_tenant(session, name="Forwarder A", slug="fwd-a").id
        b = create_tenant(session, name="Forwarder B", slug="fwd-b").id
    users = {}
    with session_scope(engine, a) as session:
        users["a"] = repo.create_user(session, a, email="ops@a.example", password_hash=hasher.hash(PASSWORD), now=NOW).id
    with session_scope(engine, b) as session:
        users["b"] = repo.create_user(session, b, email="ops@b.example", password_hash=hasher.hash(PASSWORD), now=NOW).id
    return {"a": a, "b": b, "users": users}


def login(engine, hasher, ips, email="ops@a.example", password=PASSWORD, *, ip="203.0.113.5", now=NOW, **kw):
    return service.login(engine, email, password, client_ip=ip, now=now, hasher=hasher, ip_window=ips, **kw)


def count(engine, model, *where):
    with session_scope(engine) as session:
        return session.scalar(select(func.count()).select_from(model).where(*where))


# --- T4: login and attempts ------------------------------------------------------------------------------

def test_correct_login_creates_session_with_hashed_token(engine, hasher, ips, world):
    result = login(engine, hasher, ips, email="  OPS@A.example ")
    assert result.tenant_id == world["a"] and result.user_id == world["users"]["a"]
    assert (result.email, result.role, result.tenant_name) == ("ops@a.example", "OPERATOR", "Forwarder A")
    assert result.expires_at == NOW + timedelta(hours=12)
    assert result.idle_expires_at == NOW + timedelta(hours=2)
    assert len(result.token) >= 40
    with session_scope(engine) as session:
        row = session.scalar(select(AuthSession))
        assert row.token_hash == service.token_hash(result.token) != result.token
        assert result.token not in row.token_hash
        assert row.tenant_id == world["a"] and row.last_seen_at == NOW
        assert session.get(AuthUser, world["users"]["a"]).last_login_at == NOW
    assert hasher.verify_calls == 1


def _set(engine, model, row_id, **values):
    with session_scope(engine) as session:
        row = session.get(model, row_id)
        for key, value in values.items():
            setattr(row, key, value)


@pytest.mark.parametrize("case", ["wrong_password", "unknown_email", "disabled_user", "inactive_tenant"])
def test_every_failure_is_the_same_error_with_one_verify(engine, hasher, ips, world, case):
    email, password = "ops@a.example", PASSWORD
    if case == "wrong_password":
        password = "harbour crane 2025"
    elif case == "unknown_email":
        email = "nobody@a.example"
    elif case == "disabled_user":
        _set(engine, AuthUser, world["users"]["a"], is_active=False)
    else:
        _set(engine, Tenant, world["a"], is_active=False)
    with pytest.raises(service.InvalidCredentials) as error:
        login(engine, hasher, ips, email, password)
    assert str(error.value) == "Invalid email or password"
    assert hasher.verify_calls == 1
    assert error.value.reason == {"wrong_password": "BAD_CREDENTIALS", "unknown_email": "BAD_CREDENTIALS",
                                  "disabled_user": "USER_INACTIVE", "inactive_tenant": "TENANT_INACTIVE"}[case]
    assert count(engine, AuthSession) == 0
    assert count(engine, AuthLoginAttempt) == 1


def test_sixth_failure_is_throttled_without_verify(engine, hasher, ips, world):
    for _ in range(5):
        with pytest.raises(service.InvalidCredentials):
            login(engine, hasher, ips, password="wrong password!!")
    hasher.verify_calls = 0
    with pytest.raises(service.LoginThrottled) as error:
        login(engine, hasher, ips)  # even the right password
    assert error.value.key_kind == "EMAIL"
    assert hasher.verify_calls == 0
    assert count(engine, AuthLoginAttempt) == 5  # throttled attempts are not recorded


def test_email_key_is_normalized_and_window_slides(engine, hasher, ips, world):
    for minute in range(5):
        with pytest.raises(service.InvalidCredentials):
            login(engine, hasher, ips, "Ops@A.Example", "wrong password!!", now=NOW + timedelta(minutes=minute))
    with pytest.raises(service.LoginThrottled):
        login(engine, hasher, ips, now=NOW + timedelta(minutes=14))
    # The first failure leaves the 15-minute window.
    assert login(engine, hasher, ips, now=NOW + timedelta(minutes=15, seconds=1)).user_id == world["users"]["a"]


def test_unknown_email_also_throttles_after_five(engine, hasher, ips, world):
    for _ in range(5):
        with pytest.raises(service.InvalidCredentials):
            login(engine, hasher, ips, "ghost@a.example", "anything at all")
    with pytest.raises(service.LoginThrottled):
        login(engine, hasher, ips, "ghost@a.example", "anything at all")


def test_thirty_first_failure_from_one_ip_throttles_across_emails(engine, hasher, ips, world):
    for number in range(30):
        with pytest.raises(service.InvalidCredentials):
            login(engine, hasher, ips, f"user{number}@a.example", "anything at all")
    hasher.verify_calls = 0
    with pytest.raises(service.LoginThrottled) as error:
        login(engine, hasher, ips)
    assert error.value.key_kind == "IP" and hasher.verify_calls == 0
    assert login(engine, hasher, ips, ip="198.51.100.7").user_id == world["users"]["a"]  # other IP unaffected


def test_no_ip_data_is_stored(engine, hasher, ips, world):
    with pytest.raises(service.InvalidCredentials):
        login(engine, hasher, ips, password="wrong password!!", ip="203.0.113.77")
    with session_scope(engine) as session:
        rows = session.scalars(select(AuthLoginAttempt)).all()
    assert [(r.key_kind, r.key_hash) for r in rows] == [("EMAIL", service.email_key("ops@a.example"))]
    assert all("203.0.113" not in r.key_hash and "ops@" not in r.key_hash for r in rows)


def test_success_clears_that_emails_failures_only(engine, hasher, ips, world):
    for email in ("ops@a.example", "ops@a.example", "ops@b.example"):
        with pytest.raises(service.InvalidCredentials):
            login(engine, hasher, ips, email, "wrong password!!")
    login(engine, hasher, ips)
    assert count(engine, AuthLoginAttempt, AuthLoginAttempt.key_hash == service.email_key("ops@a.example")) == 0
    assert count(engine, AuthLoginAttempt, AuthLoginAttempt.key_hash == service.email_key("ops@b.example")) == 1


def test_attempt_rows_older_than_24h_are_purged(engine, hasher, ips, world):
    with pytest.raises(service.InvalidCredentials):
        login(engine, hasher, ips, "ops@b.example", "wrong password!!", now=NOW - timedelta(hours=25))
    with pytest.raises(service.InvalidCredentials):
        login(engine, hasher, ips, "ops@b.example", "wrong password!!", now=NOW - timedelta(hours=23))
    login(engine, hasher, ips)
    with session_scope(engine) as session:
        assert [r.attempted_at for r in session.scalars(select(AuthLoginAttempt))] == [NOW - timedelta(hours=23)]


def test_input_bounds(engine, hasher, ips, world):
    with pytest.raises(ValueError):
        login(engine, hasher, ips, "a" * 321 + "@a.example")
    with pytest.raises(ValueError):
        login(engine, hasher, ips, password="p" * 129)
    assert hasher.verify_calls == 0


def test_ip_window_is_thread_safe_and_bounded():
    window = FailureWindow(limit=30, window=timedelta(minutes=15), max_keys=50)

    def hammer():
        for _ in range(100):
            window.record_failure("10.0.0.1", NOW)

    threads = [threading.Thread(target=hammer) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert window.is_blocked("10.0.0.1", NOW)
    assert not window.is_blocked("10.0.0.1", NOW + timedelta(minutes=15))
    for number in range(200):
        window.record_failure(f"10.1.{number}.1", NOW)
    assert len(window) <= 50


def test_limits_are_the_planned_constants():
    assert (config.EMAIL_FAILURE_LIMIT, config.IP_FAILURE_LIMIT) == (5, 30)
    assert config.ATTEMPT_WINDOW == timedelta(minutes=15)
    assert (config.IDLE_LIFETIME, config.ABSOLUTE_LIFETIME) == (timedelta(hours=2), timedelta(hours=12))


# --- T5: sessions ----------------------------------------------------------------------------------------

def _last_seen(engine):
    with session_scope(engine) as session:
        return session.scalar(select(AuthSession.last_seen_at))


def test_session_valid_within_idle_window_and_slides(engine, hasher, ips, world):
    token = login(engine, hasher, ips).token
    info = service.resolve_session(engine, token, now=NOW + timedelta(hours=1, minutes=59))
    assert (info.tenant_id, info.user_id, info.email, info.tenant_name) == (
        world["a"], world["users"]["a"], "ops@a.example", "Forwarder A")
    assert info.tenant_active and info.expires_at == NOW + timedelta(hours=12)
    assert info.idle_expires_at == NOW + timedelta(hours=3, minutes=59)
    assert service.resolve_session(engine, token, now=NOW + timedelta(hours=3, minutes=58))


def test_session_rejected_after_idle(engine, hasher, ips, world):
    token = login(engine, hasher, ips).token
    with pytest.raises(service.SessionRejected) as error:
        service.resolve_session(engine, token, now=NOW + timedelta(hours=2))
    assert error.value.reason == "EXPIRED_IDLE" and error.value.tenant_id == world["a"]


def test_session_rejected_after_absolute_lifetime_despite_activity(engine, hasher, ips, world):
    token = login(engine, hasher, ips).token
    for hour in range(1, 12):
        service.resolve_session(engine, token, now=NOW + timedelta(hours=hour))
    info = service.resolve_session(engine, token, now=NOW + timedelta(hours=11, minutes=30))
    assert info.idle_expires_at == NOW + timedelta(hours=12)  # capped by the absolute lifetime
    with pytest.raises(service.SessionRejected) as error:
        service.resolve_session(engine, token, now=NOW + timedelta(hours=12))
    assert error.value.reason == "EXPIRED_ABSOLUTE"


def test_last_seen_not_rewritten_within_60_seconds(engine, hasher, ips, world):
    token = login(engine, hasher, ips).token
    service.resolve_session(engine, token, now=NOW + timedelta(seconds=59))
    assert _last_seen(engine) == NOW
    service.resolve_session(engine, token, now=NOW + timedelta(seconds=60))
    assert _last_seen(engine) == NOW + timedelta(seconds=60)
    service.resolve_session(engine, token, now=NOW + timedelta(seconds=300), touch=False)
    assert _last_seen(engine) == NOW + timedelta(seconds=60)


def test_logout_revokes_and_is_idempotent(engine, hasher, ips, world):
    result = login(engine, hasher, ips)
    assert service.logout(engine, result.token, now=NOW) == (result.session_id, world["users"]["a"], world["a"])
    assert service.logout(engine, result.token, now=NOW) is None
    assert service.logout(engine, None) is None
    with pytest.raises(service.SessionRejected) as error:
        service.resolve_session(engine, result.token, now=NOW)
    assert error.value.reason == "REVOKED"
    with session_scope(engine) as session:
        assert session.scalar(select(AuthSession.revoke_reason)) == "LOGOUT"


def test_login_with_old_cookie_revokes_it(engine, hasher, ips, world):
    old = login(engine, hasher, ips).token
    new = login(engine, hasher, ips, old_token=old, now=NOW + timedelta(minutes=5)).token
    assert new != old
    with session_scope(engine) as session:
        reasons = {row.token_hash: row.revoke_reason for row in session.scalars(select(AuthSession))}
    assert reasons == {service.token_hash(old): "LOGIN_ROTATION", service.token_hash(new): None}
    with pytest.raises(service.SessionRejected):
        service.resolve_session(engine, old, now=NOW + timedelta(minutes=6))


def test_failed_login_does_not_revoke_presented_cookie(engine, hasher, ips, world):
    token = login(engine, hasher, ips).token
    with pytest.raises(service.InvalidCredentials):
        login(engine, hasher, ips, password="wrong password!!", old_token=token)
    assert service.resolve_session(engine, token, now=NOW)


@pytest.mark.parametrize("token", [None, "", "x" * 129, "unknown-token-value"])
def test_unknown_tokens_rejected(engine, world, token):
    with pytest.raises(service.SessionRejected) as error:
        service.resolve_session(engine, token, now=NOW)
    assert error.value.reason == "UNKNOWN" and error.value.session_id is None


def test_disabled_user_session_rejected(engine, hasher, ips, world):
    token = login(engine, hasher, ips).token
    _set(engine, AuthUser, world["users"]["a"], is_active=False)
    with pytest.raises(service.SessionRejected) as error:
        service.resolve_session(engine, token, now=NOW)
    assert error.value.reason == "REVOKED"


def test_inactive_tenant_is_reported(engine, hasher, ips, world):
    token = login(engine, hasher, ips).token
    _set(engine, Tenant, world["a"], is_active=False)
    assert service.resolve_session(engine, token, now=NOW).tenant_active is False


def test_revoke_user_sessions_is_tenant_scoped(engine, hasher, ips, world):
    a1 = login(engine, hasher, ips).token
    a2 = login(engine, hasher, ips).token
    b = login(engine, hasher, ips, "ops@b.example").token
    assert service.revoke_user_sessions(engine, world["b"], world["users"]["a"], reason="ADMIN_REVOKE", now=NOW) == 0
    assert service.revoke_user_sessions(engine, world["a"], world["users"]["a"], reason="ADMIN_REVOKE", now=NOW) == 2
    for token in (a1, a2):
        with pytest.raises(service.SessionRejected):
            service.resolve_session(engine, token, now=NOW)
    assert service.resolve_session(engine, b, now=NOW).tenant_id == world["b"]


def test_old_sessions_purged_at_login(engine, hasher, ips, world):
    login(engine, hasher, ips, now=NOW - timedelta(days=8))
    login(engine, hasher, ips, now=NOW - timedelta(days=1))
    login(engine, hasher, ips)
    assert count(engine, AuthSession) == 2


def test_login_rotation_revokes_a_cookie_of_another_tenant(engine, hasher, ips, world):
    other = login(engine, hasher, ips, "ops@b.example").token
    login(engine, hasher, ips, old_token=other)
    with pytest.raises(service.SessionRejected) as error:
        service.resolve_session(engine, other, now=NOW)
    assert error.value.reason == "REVOKED" and error.value.tenant_id == world["b"]


# --- Q8 T3.3: one auth scope per step (plan 2026-12-12-tenant-llm-consent-and-auth-rls, section 6.3) -------

@pytest.fixture
def scopes(monkeypatch):
    """Records the keyword arguments of every auth_session_scope the service opens."""
    real = service.auth_session_scope
    calls = []

    def spy(engine, **kwargs):
        calls.append({key: value for key, value in kwargs.items() if value is not None})
        return real(engine, **kwargs)
    monkeypatch.setattr(service, "auth_session_scope", spy)
    return calls


def keys(calls):
    return [set(call) for call in calls]


def test_scopes_of_successful_login(engine, hasher, ips, world, scopes):
    result = login(engine, hasher, ips, email=" OPS@A.example ")
    key = service.email_key("ops@a.example")
    assert scopes == [{"login_email": "ops@a.example", "login_key": key},
                      {"tenant_id": world["a"], "user_id": world["users"]["a"]},
                      {"login_key": key}]
    assert result.tenant_id == world["a"]


def test_scopes_of_failed_login(engine, hasher, ips, world, scopes):
    with pytest.raises(service.InvalidCredentials):
        login(engine, hasher, ips, password="wrong password 1")
    with pytest.raises(service.InvalidCredentials):
        login(engine, hasher, ips, email="nobody@a.example")
    assert keys(scopes) == [{"login_email", "login_key"}, {"login_key"}] * 2
    assert scopes[1] == {"login_key": service.email_key("ops@a.example")}


def test_scopes_of_rotation_with_a_foreign_tenant_cookie(engine, hasher, ips, world, scopes):
    other = login(engine, hasher, ips, "ops@b.example").token
    scopes.clear()
    login(engine, hasher, ips, old_token=other)
    key = service.email_key("ops@a.example")
    # The tenant-B cookie is revoked in the pre-tenant token scope, never in tenant A's scope.
    assert scopes == [{"login_email": "ops@a.example", "login_key": key},
                      {"tenant_id": world["a"], "user_id": world["users"]["a"]},
                      {"login_key": key, "token_hash": service.token_hash(other)}]
    with pytest.raises(service.SessionRejected, match="Login required"):
        service.resolve_session(engine, other, now=NOW)
    # An implausible old cookie adds no token key.
    scopes.clear()
    login(engine, hasher, ips, old_token="x" * 500)
    assert scopes[-1] == {"login_key": key}


def test_scopes_of_resolve_logout_and_revoke(engine, hasher, ips, world, scopes):
    token = login(engine, hasher, ips).token
    scopes.clear()
    service.resolve_session(engine, token, now=NOW + timedelta(minutes=5))
    assert scopes == [{"token_hash": service.token_hash(token)},
                      {"tenant_id": world["a"], "user_id": world["users"]["a"]}]
    scopes.clear()
    assert service.logout(engine, token, now=NOW) is not None
    assert scopes == [{"token_hash": service.token_hash(token)}]
    scopes.clear()
    service.revoke_user_sessions(engine, world["a"], world["users"]["a"], reason="ADMIN_REVOKE", now=NOW)
    assert scopes == [{"tenant_id": world["a"], "user_id": world["users"]["a"]}]


def test_global_purge_only_without_pilot_rls(engine, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "purge", lambda engine, now: calls.append(now))
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "0")
    service._purge(engine, NOW)
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    service._purge(engine, NOW)
    assert calls == [NOW]


def test_key_and_user_purges_touch_only_their_own_rows(engine, world):
    old, fresh = NOW - timedelta(days=9), NOW - timedelta(hours=1)
    key_a, key_b = service.email_key("ops@a.example"), service.email_key("ops@b.example")
    with session_scope(engine) as session:
        for key in (key_a, key_b):
            repo.record_failure(session, "EMAIL", key, now=old)
            repo.record_failure(session, "EMAIL", key, now=fresh)
    for tenant, user in ((world["a"], world["users"]["a"]), (world["b"], world["users"]["b"])):
        with session_scope(engine, tenant) as session:
            for created in (old, fresh):
                repo.create_session(session, tenant, user_id=user, token_hash=service.token_hash(f"{user}{created}"),
                                    now=created, expires_at=created + config.ABSOLUTE_LIFETIME)
    with session_scope(engine) as session:
        assert repo.purge_key_failures(session, "EMAIL", key_a, before=NOW - timedelta(days=1)) == 1
    with session_scope(engine, world["a"]) as session:
        assert repo.purge_user_sessions(session, world["a"], world["users"]["a"], before=NOW - timedelta(days=7)) == 1
        # A user id of tenant A under tenant B's id deletes nothing.
        assert repo.purge_user_sessions(session, world["b"], world["users"]["a"], before=NOW) == 0
        with pytest.raises(ValueError):
            repo.purge_user_sessions(session, None, world["users"]["a"], before=NOW)
    assert count(engine, AuthLoginAttempt, AuthLoginAttempt.key_hash == key_a) == 1
    assert count(engine, AuthLoginAttempt, AuthLoginAttempt.key_hash == key_b) == 2
    assert count(engine, AuthSession, AuthSession.tenant_id == world["a"]) == 1
    assert count(engine, AuthSession, AuthSession.tenant_id == world["b"]) == 2


def test_nfkc_overlong_email_is_an_ordinary_failure(engine, hasher, ips, world, scopes):
    email = "ﷺ" * 20 + "@a.example"  # 30 characters, but NFKC expands it beyond 320
    assert len(email) <= 320 < len(service.normalize_email(email))
    with pytest.raises(service.InvalidCredentials):
        login(engine, hasher, ips, email=email)
    assert scopes[0] == {"login_key": service.email_key(service.normalize_email(email))}
    assert hasher.verify_calls == 1
