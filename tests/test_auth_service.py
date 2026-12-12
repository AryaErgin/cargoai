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
