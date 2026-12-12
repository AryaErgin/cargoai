"""T6: pilot login user CLI. getpass is monkeypatched; argon2 CHEAPEST is injected."""
from datetime import datetime, timedelta, timezone
import getpass
import logging

import pytest
from argon2 import profiles
from sqlalchemy import func, select

from auth import cli, service
from auth.ip_limit import FailureWindow
from auth.passwords import PasswordHasher
from database.base import Base
from database.models import AuthLoginAttempt, AuthSession, AuthUser
from database.repositories.tenant_repository import create_tenant
from database.session import build_engine, session_scope

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
PASSWORD = "harbour crane 2026"
HASHER = PasswordHasher(profile=profiles.CHEAPEST)


@pytest.fixture
def engine(tmp_path):
    engine = build_engine(f"sqlite:///{(tmp_path / 'cli.db').as_posix()}")
    Base.metadata.create_all(engine)
    with session_scope(engine) as session:
        create_tenant(session, name="Forwarder A", slug="fwd-a")
        create_tenant(session, name="Forwarder B", slug="fwd-b")
    yield engine
    engine.dispose()


@pytest.fixture
def answers(monkeypatch):
    queue = []
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": queue.pop(0))
    return queue


def run(engine, capsys, *argv, now=NOW):
    code = cli.main(list(argv), engine=engine, hasher=HASHER, now=now)
    out, err = capsys.readouterr()
    return code, out, err


def users(engine):
    with session_scope(engine) as session:
        return session.scalars(select(AuthUser)).all()


def create(engine, capsys, answers, email="ops@a.example", password=PASSWORD, tenant="fwd-a"):
    answers[:] = [password, password]
    return run(engine, capsys, "create-user", "--tenant-slug", tenant, "--email", email)


def login(engine, email="ops@a.example", password=PASSWORD):
    return service.login(engine, email, password, client_ip="203.0.113.5", now=NOW, hasher=HASHER,
                         ip_window=FailureWindow()).token


def test_create_user_and_list(engine, capsys, answers):
    code, out, err = create(engine, capsys, answers, email=" Ops@A.Example ")
    assert (code, err) == (0, "") and "User created" in out
    [user] = users(engine)
    assert user.email == "ops@a.example" and user.role == "OPERATOR" and user.is_active
    assert HASHER.verify(user.password_hash, PASSWORD)
    code, out, _ = run(engine, capsys, "list-users", "--tenant-slug", "fwd-a")
    assert code == 0 and "ops@a.example\tOPERATOR\tactive" in out
    assert run(engine, capsys, "list-users", "--tenant-slug", "fwd-b")[1] == ""  # tenant-scoped
    assert login(engine)


def test_mismatch_aborts(engine, capsys, answers):
    answers[:] = [PASSWORD, PASSWORD + "x"]
    code, _, err = run(engine, capsys, "create-user", "--tenant-slug", "fwd-a", "--email", "ops@a.example")
    assert code == 1 and "do not match" in err and users(engine) == []


@pytest.mark.parametrize("password", ["short pass", "Password123456", "my-ops-key-777777"])
def test_policy_failure_writes_nothing(engine, capsys, answers, password):
    code, out, err = create(engine, capsys, answers, email="ops@a.example", password=password)
    assert code == 1 and users(engine) == []
    assert password not in out + err


def test_duplicate_email_aborts_even_in_another_tenant(engine, capsys, answers):
    create(engine, capsys, answers)
    answers[:] = [PASSWORD, PASSWORD]
    code, _, err = run(engine, capsys, "create-user", "--tenant-slug", "fwd-b", "--email", "OPS@a.example")
    assert code == 1 and "already exists" in err and len(users(engine)) == 1
    assert answers == [PASSWORD, PASSWORD]  # aborted before prompting


def test_unknown_tenant_and_user(engine, capsys, answers):
    answers[:] = [PASSWORD, PASSWORD]
    assert run(engine, capsys, "create-user", "--tenant-slug", "nope", "--email", "x@a.example")[0] == 1
    assert run(engine, capsys, "disable-user", "--email", "nobody@a.example")[0] == 1


def _active_sessions(engine):
    with session_scope(engine) as session:
        return session.scalar(select(func.count()).select_from(AuthSession).where(AuthSession.revoked_at.is_(None)))


def test_disable_revokes_sessions_and_enable_restores_login(engine, capsys, answers):
    create(engine, capsys, answers)
    token = login(engine)
    code, out, _ = run(engine, capsys, "disable-user", "--email", "ops@a.example")
    assert code == 0 and "1 session(s) revoked" in out and _active_sessions(engine) == 0
    with pytest.raises(service.SessionRejected):
        service.resolve_session(engine, token, now=NOW)
    with pytest.raises(service.InvalidCredentials):
        login(engine)
    assert run(engine, capsys, "enable-user", "--email", "ops@a.example")[0] == 0
    assert login(engine)


def test_reset_password_revokes_sessions(engine, capsys, answers):
    create(engine, capsys, answers)
    login(engine)
    new = "new harbour crane 99"
    answers[:] = [new, new]
    code, out, err = run(engine, capsys, "reset-password", "--email", "ops@a.example", now=NOW + timedelta(hours=1))
    assert code == 0 and "1 session(s) revoked" in out and new not in out + err
    with session_scope(engine) as session:
        assert session.scalar(select(AuthSession.revoke_reason)) == "PASSWORD_RESET"
        assert session.scalar(select(AuthUser.password_changed_at)) == NOW + timedelta(hours=1)
    with pytest.raises(service.InvalidCredentials):
        login(engine)
    assert login(engine, password=new)


def test_reset_password_policy_failure_keeps_old_password(engine, capsys, answers):
    create(engine, capsys, answers)
    answers[:] = ["tiny", "tiny"]
    assert run(engine, capsys, "reset-password", "--email", "ops@a.example")[0] == 1
    assert login(engine)


def test_revoke_sessions(engine, capsys, answers):
    create(engine, capsys, answers)
    login(engine)
    login(engine)
    code, out, _ = run(engine, capsys, "revoke-sessions", "--email", "ops@a.example")
    assert code == 0 and "2 session(s) revoked" in out and _active_sessions(engine) == 0


def test_unlock_clears_email_failures(engine, capsys, answers):
    create(engine, capsys, answers)
    for _ in range(5):
        with pytest.raises(service.InvalidCredentials):
            login(engine, password="wrong password!!")
    with pytest.raises(service.LoginThrottled):
        login(engine)
    code, out, _ = run(engine, capsys, "unlock", "--email", "OPS@a.example")
    assert code == 0 and "Cleared 5" in out
    with session_scope(engine) as session:
        assert session.scalar(select(func.count()).select_from(AuthLoginAttempt)) == 0
    assert login(engine)


def test_requires_maintenance_under_pilot_rls(engine, capsys, monkeypatch):
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    monkeypatch.delenv("CARGOAI_DB_MAINTENANCE", raising=False)
    code, _, err = run(engine, capsys, "list-users", "--tenant-slug", "fwd-a")
    assert code == 1 and "CARGOAI_DB_MAINTENANCE=1" in err


def test_no_password_flags_or_stdin_option():
    help_text = cli._parser().format_help() + "".join(
        action.format_help() for action in cli._parser()._subparsers._group_actions[0].choices.values())
    assert "--password" not in help_text and "--stdin" not in help_text


def test_password_never_in_output_or_logs(engine, capsys, answers, caplog):
    caplog.set_level(logging.DEBUG)
    create(engine, capsys, answers)
    new = "new harbour crane 99"
    answers[:] = [new, new]
    run(engine, capsys, "reset-password", "--email", "ops@a.example")
    answers[:] = [new, new + "!"]
    _, out, err = run(engine, capsys, "reset-password", "--email", "ops@a.example")
    for secret in (PASSWORD, new):
        assert secret not in out + err
        assert secret not in caplog.text


def test_purge_deletes_old_rows_of_all_tenants_and_prints_counts_only(engine, capsys, answers):
    from database.repositories import auth_repository as repo
    create(engine, capsys, answers)
    create(engine, capsys, answers, email="ops@b.example", tenant="fwd-b")
    fresh = login(engine)
    old = NOW - timedelta(days=8)
    for user in users(engine):
        with session_scope(engine, user.tenant_id) as session:
            repo.create_session(session, user.tenant_id, user_id=user.id, token_hash=service.token_hash(user.email),
                                now=old, expires_at=old + timedelta(hours=12))
    with session_scope(engine) as session:
        for email in ("ops@a.example", "ops@b.example"):
            repo.record_failure(session, "EMAIL", service.email_key(email), now=NOW - timedelta(hours=30))
        repo.record_failure(session, "EMAIL", service.email_key("ops@b.example"), now=NOW - timedelta(hours=1))
    code, out, err = run(engine, capsys, "purge")
    assert code == 0 and err == ""
    assert out == "Purged 2 failed attempt(s) and 2 session(s).\n"
    assert "@" not in out
    with session_scope(engine) as session:
        assert session.scalar(select(func.count()).select_from(AuthLoginAttempt)) == 1
        assert session.scalars(select(AuthSession.token_hash)).all() == [service.token_hash(fresh)]
    assert run(engine, capsys, "purge")[1] == "Purged 0 failed attempt(s) and 0 session(s).\n"


def test_purge_requires_maintenance_under_pilot_rls(engine, capsys, monkeypatch):
    monkeypatch.setenv("CARGOAI_PILOT_RLS", "1")
    monkeypatch.delenv("CARGOAI_DB_MAINTENANCE", raising=False)
    code, out, err = run(engine, capsys, "purge")
    assert code == 1 and out == "" and "CARGOAI_DB_MAINTENANCE=1" in err
