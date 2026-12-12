"""Pilot login user administration (backend host only).

    python -m auth.cli create-user --tenant-slug SLUG --email ADDRESS
    python -m auth.cli list-users --tenant-slug SLUG
    python -m auth.cli disable-user --email ADDRESS
    python -m auth.cli enable-user --email ADDRESS
    python -m auth.cli reset-password --email ADDRESS
    python -m auth.cli revoke-sessions --email ADDRESS
    python -m auth.cli unlock --email ADDRESS
    python -m auth.cli llm-status --tenant-slug SLUG
    python -m auth.cli llm-enable --tenant-slug SLUG --admin-name NAME [--admin-title T] [--evidence-ref REF]
    python -m auth.cli llm-disable --tenant-slug SLUG --admin-name NAME [--reason TEXT]
    python -m auth.cli purge

Passwords are read only from an interactive prompt (getpass), twice. There is deliberately no password
flag, environment variable or stdin option. `unlock` clears the stored per-email failures; the per-IP
window lives in each API process's memory and clears on restart or after 15 minutes.
LLM use per tenant (plan Q1) is OFF by default. `llm-enable` records the named tenant administrator's written
consent: it prints the full consent text and requires typing `ENABLE <slug>`; there is no flag or environment
bypass. `llm-disable` takes effect at once (no confirmation). The admin name is shown only by `llm-status`.
`purge` deletes failed-attempt rows older than 24 h and sessions expired, idle or revoked more than 7 days ago,
across all tenants, and prints only the counts. Under pilot RLS the API cannot do this cross-tenant cleanup (each
login only purges its own key's and user's rows), so schedule `purge` daily on the admin host.
Under pilot RLS (`CARGOAI_PILOT_RLS=1`) run this with `CARGOAI_DB_MAINTENANCE=1` and the maintenance role.
"""
import argparse
from datetime import datetime, timezone
import getpass
import sys

from auth import audit, llm_consent
from auth.passwords import PasswordPolicyError, check_policy, default_hasher, validate_email
from auth.service import EMAIL_KEY, email_key, purge
from database import pilot_rls
from database.repositories import auth_repository as repo
from database.repositories.llm_consent_repository import consent_fields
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
    status = commands.add_parser("llm-status", help="show a tenant's LLM usage state and consent record")
    status.add_argument("--tenant-slug", required=True)
    enable = commands.add_parser("llm-enable", help="record the tenant admin's consent and turn LLM use on")
    disable = commands.add_parser("llm-disable", help="turn LLM use off for a tenant, effective immediately")
    for command in (enable, disable):
        command.add_argument("--tenant-slug", required=True)
        command.add_argument("--admin-name", required=True)
    enable.add_argument("--admin-title")
    enable.add_argument("--evidence-ref")
    disable.add_argument("--reason")
    commands.add_parser("purge", help="delete old failed attempts and stale sessions of all tenants (daily task)")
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


def _llm(args, *, engine, confirm, now, out):
    with session_scope(engine) as session:
        tenant = repo.find_tenant_by_slug(session, args.tenant_slug)
        if tenant is None:
            raise CLIError("Unknown tenant slug")
        tenant_id, name, slug = tenant.id, tenant.name, tenant.slug
    if args.command == "llm-status":
        with session_scope(engine, tenant_id) as session:
            state = llm_consent.status(session, tenant_id)
        changed = state["created_at"].isoformat() if state["created_at"] else "-"
        print(f"{name} ({slug}): LLM use {'ON' if state['enabled'] else 'OFF'}", file=out)
        print(f"consent version: {state['consent_version'] or '-'}\tchanged at: {changed}"
              f"\tchannel: {state['channel'] or '-'}", file=out)
        print(f"admin: {state['admin_name'] or '-'}\ttitle: {state['admin_title'] or '-'}"
              f"\tevidence: {state['evidence_ref'] or '-'}\treason: {state['reason'] or '-'}", file=out)
        return
    try:
        fields = consent_fields(admin_name=args.admin_name, admin_title=getattr(args, "admin_title", None),
                                evidence_ref=getattr(args, "evidence_ref", None), reason=getattr(args, "reason", None))
    except ValueError as error:
        raise CLIError(f"{error}; nothing changed") from None
    if args.command == "llm-disable":
        with session_scope(engine, tenant_id) as session:
            row = llm_consent.disable(session, tenant_id, admin_name=fields["admin_name"], reason=fields["reason"],
                                      now=now)
        if row is None:
            print(f"LLM use is already off for {slug}; nothing changed.", file=out)
            return
        audit.emit("llm_disabled", tenant_id=tenant_id)
        print(f"LLM use disabled for {slug}. No new AI call starts for this company.", file=out)
        return
    version = llm_consent.CURRENT_VERSION
    with session_scope(engine, tenant_id) as session:
        current = llm_consent.status(session, tenant_id)
    if current["enabled"] and current["consent_version"] == version:
        raise CLIError("LLM use is already enabled for this tenant with the current consent version; nothing changed")
    print(f"Company: {name}\nSlug: {slug}\nConsent version: {version}\n", file=out)
    print(llm_consent.CONSENT_TEXTS[version] + "\n", file=out)
    print(f"Consenting administrator: {fields['admin_name']}", file=out)
    if confirm(f'Type "ENABLE {slug}" to confirm: ') != f"ENABLE {slug}":
        raise CLIError("Confirmation did not match; nothing changed")
    try:
        with session_scope(engine, tenant_id) as session:
            llm_consent.enable(session, tenant_id, admin_name=fields["admin_name"], admin_title=fields["admin_title"],
                               evidence_ref=fields["evidence_ref"], version=version, now=now)
    except llm_consent.ConsentRefused as error:
        raise CLIError(f"{error}; nothing changed") from None
    audit.emit("llm_enabled", tenant_id=tenant_id)
    print(f"LLM use enabled for {slug} (consent {version}).", file=out)


def run(args, *, engine, hasher, prompt, now, out, confirm=input):
    if pilot_rls.enabled() and not pilot_rls.maintenance():
        raise CLIError("Under pilot RLS run this tool with CARGOAI_DB_MAINTENANCE=1 and the maintenance role")
    if args.command.startswith("llm-"):
        _llm(args, engine=engine, confirm=confirm, now=now, out=out)
        return
    if args.command == "purge":
        attempts, sessions = purge(engine, now)
        print(f"Purged {attempts} failed attempt(s) and {sessions} session(s).", file=out)
        return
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


def main(argv=None, *, engine=None, hasher=None, prompt=None, confirm=None, now=None, stdout=None, stderr=None):
    args = _parser().parse_args(argv)
    try:
        run(args, engine=engine if engine is not None else get_engine(), hasher=hasher or default_hasher(),
            prompt=prompt or getpass.getpass, now=now or datetime.now(timezone.utc), out=stdout or sys.stdout,
            confirm=confirm or input)
    except CLIError as error:
        print(f"error: {error}", file=stderr or sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
