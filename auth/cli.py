"""Pilot login user administration (backend host only).

    python -m auth.cli create-user --tenant-slug SLUG --email ADDRESS
    python -m auth.cli list-users --tenant-slug SLUG
    python -m auth.cli disable-user --email ADDRESS
    python -m auth.cli enable-user --email ADDRESS
    python -m auth.cli reset-password --email ADDRESS
    python -m auth.cli revoke-sessions --email ADDRESS
    python -m auth.cli unlock --email ADDRESS

Passwords are read only from an interactive prompt (getpass), twice. There is deliberately no password
flag, environment variable or stdin option. `unlock` clears the stored per-email failures; the per-IP
window lives in each API process's memory and clears on restart or after 15 minutes.
Under pilot RLS (`CARGOAI_PILOT_RLS=1`) run this with `CARGOAI_DB_MAINTENANCE=1` and the maintenance role.
"""
import argparse
from datetime import datetime, timezone
import getpass
import sys

from auth import audit
from auth.passwords import PasswordPolicyError, check_policy, default_hasher, validate_email
from auth.service import EMAIL_KEY, email_key
from database import pilot_rls
from database.repositories import auth_repository as repo
from database.session import get_engine, session_scope


class CLIError(Exception):
    pass


def _parser():
    parser = argparse.ArgumentParser(prog="python -m auth.cli", description="Manage pilot login users.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("create-user", "create an OPERATOR user in a tenant"),
                            ("list-users", "list a tenant's users")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--tenant-slug", required=True)
        if name == "create-user":
            command.add_argument("--email", required=True)
    for name, help_text in (("disable-user", "disable a user and revoke all sessions"),
                            ("enable-user", "enable a disabled user"),
                            ("reset-password", "set a new password and revoke all sessions"),
                            ("revoke-sessions", "revoke all of a user's sessions"),
                            ("unlock", "clear stored failed attempts for an email")):
        commands.add_parser(name, help=help_text).add_argument("--email", required=True)
    return parser


def _read_password(email, prompt):
    first = prompt("New password: ")
    second = prompt("Repeat password: ")
    if first != second:
        raise CLIError("Passwords do not match; nothing changed")
    try:
        return check_policy(first, email)
    except PasswordPolicyError as error:
        raise CLIError(f"{error}; nothing changed") from None


def _tenant(engine, slug):
    with session_scope(engine) as session:
        tenant = repo.find_tenant_by_slug(session, slug)
        if tenant is None:
            raise CLIError("Unknown tenant slug")
        return tenant.id


def _user(engine, email):
    with session_scope(engine) as session:
        user = repo.find_user_by_email(session, email)
        if user is None:
            raise CLIError("Unknown user")
        return user.tenant_id, user.id


def run(args, *, engine, hasher, prompt, now, out):
    if pilot_rls.enabled() and not pilot_rls.maintenance():
        raise CLIError("Under pilot RLS run this tool with CARGOAI_DB_MAINTENANCE=1 and the maintenance role")
    if args.command == "list-users":
        tenant_id = _tenant(engine, args.tenant_slug)
        with session_scope(engine, tenant_id) as session:
            for user in repo.list_users(session, tenant_id):
                last = user.last_login_at.isoformat() if user.last_login_at else "-"
                print(f"{user.email}\t{user.role}\t{'active' if user.is_active else 'disabled'}\tlast login {last}",
                      file=out)
        return
    try:
        email = validate_email(args.email)
    except ValueError as error:
        raise CLIError(str(error)) from None
    if args.command == "create-user":
        tenant_id = _tenant(engine, args.tenant_slug)
        with session_scope(engine) as session:
            if repo.find_user_by_email(session, email) is not None:
                raise CLIError("A user with this email already exists; nothing changed")
        password_hash = hasher.hash(_read_password(email, prompt))
        with session_scope(engine, tenant_id) as session:
            user = repo.create_user(session, tenant_id, email=email, password_hash=password_hash, now=now)
        audit.emit("user_created", user_id=user.id, tenant_id=tenant_id)
        print("User created.", file=out)
        return
    if args.command == "unlock":
        with session_scope(engine) as session:
            removed = repo.clear_failures(session, EMAIL_KEY, email_key(email))
            user = repo.find_user_by_email(session, email)
            ids = (user.id, user.tenant_id) if user is not None else (None, None)
        audit.emit("user_unlocked", user_id=ids[0], tenant_id=ids[1])
        print(f"Cleared {removed} failed attempt(s).", file=out)
        return
    tenant_id, user_id = _user(engine, email)
    if args.command == "reset-password":
        password_hash = hasher.hash(_read_password(email, prompt))
    reason = {"disable-user": "USER_DISABLED", "reset-password": "PASSWORD_RESET",
              "revoke-sessions": "ADMIN_REVOKE"}.get(args.command)
    with session_scope(engine, tenant_id) as session:
        user = repo.get_user(session, tenant_id, user_id)
        if args.command == "enable-user":
            user.is_active = True
        elif args.command == "disable-user":
            user.is_active = False
        elif args.command == "reset-password":
            user.password_hash, user.password_changed_at = password_hash, now
        revoked = repo.revoke_user_sessions(session, tenant_id, user_id, reason=reason, now=now) if reason else 0
    # Logged after the commit, so a failed transaction never produces an audit line.
    event = {"enable-user": "user_enabled", "disable-user": "user_disabled", "reset-password": "password_reset",
             "revoke-sessions": "sessions_revoked"}[args.command]
    audit.emit(event, user_id=user_id, tenant_id=tenant_id)  # disable/reset imply revoking all sessions
    if args.command == "enable-user":
        print("User enabled.", file=out)
        return
    print({"disable-user": "User disabled", "reset-password": "Password reset",
           "revoke-sessions": "Sessions revoked"}[args.command] + f"; {revoked} session(s) revoked.", file=out)


def main(argv=None, *, engine=None, hasher=None, prompt=None, now=None, stdout=None, stderr=None):
    args = _parser().parse_args(argv)
    try:
        run(args, engine=engine if engine is not None else get_engine(), hasher=hasher or default_hasher(),
            prompt=prompt or getpass.getpass, now=now or datetime.now(timezone.utc), out=stdout or sys.stdout)
    except CLIError as error:
        print(f"error: {error}", file=stderr or sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
