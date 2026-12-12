"""Pilot login storage. Tenant-owned rows go through `require_tenant`.

Two lookups are deliberately not tenant-scoped, because they run before any tenant is known: the login email
lookup (`find_user_by_email`, emails are globally unique) and the session cookie lookup
(`find_session_by_token_hash`). The host CLI also resolves `--tenant-slug` (`find_tenant_by_slug`). Both return
the row's own tenant, which the caller then uses for every further query. Attempt rows have no tenant (the email
may be unknown).

Under pilot RLS the service calls these inside `auth_session_scope`, so PostgreSQL additionally limits each query
to the row(s) named by the scope's key (plan Q8, section 6.3). The cross-tenant `purge_*` helpers are for SQLite /
non-RLS PostgreSQL and for the maintenance role (`python -m auth.cli purge`); the `purge_key_failures` and
`purge_user_sessions` variants are key- and user-scoped and work under RLS.
"""
from sqlalchemy import delete, func, or_, select, update

from database.models import AuthLoginAttempt, AuthSession, AuthUser, Tenant
from database.repositories._scoped import create_owned, get_owned, require_tenant


def find_tenant_by_slug(session, slug):
    """Host CLI only (trusted operator input)."""
    return session.scalar(select(Tenant).where(Tenant.slug == slug))


# --- users -----------------------------------------------------------------------------------------------

def find_user_by_email(session, email):
    """Pre-tenant login lookup by the normalized email."""
    return session.scalar(select(AuthUser).where(AuthUser.email == email))


def create_user(session, tenant_id, *, email, password_hash, now):
    return create_owned(session, AuthUser, tenant_id,
                        {"email": email, "password_hash": password_hash, "password_changed_at": now})


def get_user(session, tenant_id, user_id):
    return get_owned(session, AuthUser, tenant_id, user_id)


def list_users(session, tenant_id):
    return list(session.scalars(select(AuthUser).where(AuthUser.tenant_id == require_tenant(tenant_id))
                                .order_by(AuthUser.email)))


# --- sessions --------------------------------------------------------------------------------------------

def find_session_by_token_hash(session, token_hash):
    """Pre-tenant cookie lookup; the row carries its tenant."""
    return session.scalar(select(AuthSession).where(AuthSession.token_hash == token_hash))


def get_session(session, tenant_id, session_id):
    return get_owned(session, AuthSession, tenant_id, session_id)


def create_session(session, tenant_id, *, user_id, token_hash, now, expires_at):
    return create_owned(session, AuthSession, tenant_id, {"user_id": user_id, "token_hash": token_hash,
                                                          "created_at": now, "last_seen_at": now,
                                                          "expires_at": expires_at})


def revoke_user_sessions(session, tenant_id, user_id, *, reason, now):
    result = session.execute(update(AuthSession)
                             .where(AuthSession.tenant_id == require_tenant(tenant_id), AuthSession.user_id == user_id,
                                    AuthSession.revoked_at.is_(None))
                             .values(revoked_at=now, revoke_reason=reason))
    return result.rowcount


def _stale_session(before):
    return or_(AuthSession.expires_at < before, AuthSession.last_seen_at < before, AuthSession.revoked_at < before)


def purge_user_sessions(session, tenant_id, user_id, *, before):
    """One user's sessions expired, idle or revoked before `before` (runs in the login tenant step)."""
    return session.execute(delete(AuthSession).where(AuthSession.tenant_id == require_tenant(tenant_id),
                                                     AuthSession.user_id == user_id, _stale_session(before))).rowcount


def purge_sessions(session, *, before):
    """Housekeeping across tenants (no business data): rows expired, idle or revoked before `before`."""
    return session.execute(delete(AuthSession).where(_stale_session(before))).rowcount


# --- failed attempts -------------------------------------------------------------------------------------

def count_failures(session, key_kind, key_hash, *, since):
    return session.scalar(select(func.count()).select_from(AuthLoginAttempt).where(
        AuthLoginAttempt.key_kind == key_kind, AuthLoginAttempt.key_hash == key_hash,
        AuthLoginAttempt.attempted_at > since))


def record_failure(session, key_kind, key_hash, *, now):
    session.add(AuthLoginAttempt(key_kind=key_kind, key_hash=key_hash, attempted_at=now))
    session.flush()


def clear_failures(session, key_kind, key_hash):
    return session.execute(delete(AuthLoginAttempt).where(AuthLoginAttempt.key_kind == key_kind,
                                                          AuthLoginAttempt.key_hash == key_hash)).rowcount


def purge_key_failures(session, key_kind, key_hash, *, before):
    """One key's failures older than `before` (runs in the login key scope)."""
    return session.execute(delete(AuthLoginAttempt).where(AuthLoginAttempt.key_kind == key_kind,
                                                          AuthLoginAttempt.key_hash == key_hash,
                                                          AuthLoginAttempt.attempted_at < before)).rowcount


def purge_failures(session, *, before):
    """Housekeeping across keys: failures older than `before`."""
    return session.execute(delete(AuthLoginAttempt).where(AuthLoginAttempt.attempted_at < before)).rowcount
