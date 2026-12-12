"""Pilot login: credential check, attempt limiting and server-side sessions. No LLM, no network.

Every database step runs in its own `auth_session_scope` with exactly the keys it needs (plan
2026-12-12-tenant-llm-consent-and-auth-rls, section 6.3). Under pilot RLS PostgreSQL shows the runtime role only
the auth rows those keys name: the normalized email and its SHA-256 attempt key before the password check, a
session token hash for cookie lookups, and the resolved tenant + user afterwards. On SQLite and non-RLS PostgreSQL
the scopes are ordinary sessions. Cross-tenant cleanup runs here only without pilot RLS; under pilot RLS it is the
maintenance command `python -m auth.cli purge` (each login still purges its own key's and user's old rows).
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import secrets
from uuid import UUID

from auth import audit, config
from auth.ip_limit import FailureWindow, ip_failures
from auth.passwords import MAX_EMAIL_LENGTH, MAX_PASSWORD_LENGTH, PasswordHasher, default_hasher, normalize_email
from database.repositories import auth_repository as repo
from database import pilot_rls
from database.repositories.tenant_repository import get_tenant
from database.session import auth_session_scope, session_scope

EMAIL_KEY = "EMAIL"


class InvalidCredentials(Exception):
    """Same outcome for unknown email, wrong password, disabled user and inactive tenant."""

    def __init__(self, reason: str):
        super().__init__("Invalid email or password")
        self.reason = reason  # server-side audit only, never returned to the client


class SessionRejected(Exception):
    def __init__(self, reason: str, session_id: UUID | None = None, user_id: UUID | None = None,
                 tenant_id: UUID | None = None):
        super().__init__("Login required")
        self.reason = reason  # EXPIRED_IDLE | EXPIRED_ABSOLUTE | REVOKED | UNKNOWN
        self.session_id, self.user_id, self.tenant_id = session_id, user_id, tenant_id


def _reject(reason, session_id=None, user_id=None, tenant_id=None):
    audit.emit("session_rejected", user_id=user_id, tenant_id=tenant_id, reason=reason, session_id=session_id)
    return SessionRejected(reason, session_id, user_id, tenant_id)


class LoginThrottled(Exception):
    def __init__(self, key_kind: str):
        super().__init__("Too many attempts. Try again later.")
        self.key_kind = key_kind


@dataclass(frozen=True)
class LoginResult:
    token: str  # raw cookie value; never stored or logged
    session_id: UUID
    user_id: UUID
    tenant_id: UUID
    email: str
    role: str
    tenant_name: str
    expires_at: datetime
    idle_expires_at: datetime


def _now(now):
    return now if now is not None else datetime.now(timezone.utc)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def email_key(normalized_email: str) -> str:
    return hashlib.sha256(normalized_email.encode("utf-8")).hexdigest()


def purge(engine, now):
    """Global housekeeping across tenants. Returns (attempt rows, session rows) deleted."""
    with session_scope(engine) as session:
        attempts = repo.purge_failures(session, before=now - config.ATTEMPT_RETENTION)
        sessions = repo.purge_sessions(session, before=now - config.SESSION_PURGE_AFTER)
    return attempts, sessions


def _purge(engine, now):
    # Under pilot RLS the runtime role cannot see other keys' or tenants' rows: the maintenance CLI purges instead.
    if not pilot_rls.enabled():
        purge(engine, now)


def _lookup_email(normalized):
    """NFKC can lengthen an in-bounds email; such a value (or one with NUL) can match no stored user."""
    return normalized if 0 < len(normalized) <= MAX_EMAIL_LENGTH and "\x00" not in normalized else None


def _fail(engine, key, client_ip, ip_window, now, reason, user_id=None, tenant_id=None):
    with auth_session_scope(engine, login_key=key) as session:
        repo.record_failure(session, EMAIL_KEY, key, now=now)
    ip_window.record_failure(client_ip, now)
    audit.emit("login_failed", user_id=user_id, tenant_id=tenant_id, reason=reason)
    raise InvalidCredentials(reason)


def login(engine, email: str, password: str, *, client_ip: str, old_token: str | None = None, now=None,
          hasher: PasswordHasher | None = None, ip_window: FailureWindow | None = None) -> LoginResult:
    """Check limits first (429 without hashing), then always run exactly one argon2 verify."""
    now = _now(now)
    hasher = hasher or default_hasher()
    ip_window = ip_window if ip_window is not None else ip_failures
    if not isinstance(email, str) or not isinstance(password, str) \
            or len(email) > MAX_EMAIL_LENGTH or len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError("Login input out of bounds")
    normalized = normalize_email(email)
    key = email_key(normalized)
    client_ip = client_ip or "unknown"
    _purge(engine, now)
    if ip_window.is_blocked(client_ip, now):
        audit.emit("login_throttled", reason="IP")
        raise LoginThrottled("IP")
    lookup = _lookup_email(normalized)
    with auth_session_scope(engine, login_email=lookup, login_key=key) as session:
        repo.purge_key_failures(session, EMAIL_KEY, key, before=now - config.ATTEMPT_RETENTION)
        if repo.count_failures(session, EMAIL_KEY, key, since=now - config.ATTEMPT_WINDOW) >= config.EMAIL_FAILURE_LIMIT:
            audit.emit("login_throttled", reason=EMAIL_KEY)
            raise LoginThrottled(EMAIL_KEY)
        user = repo.find_user_by_email(session, lookup) if lookup is not None else None
        found = (user.id, user.tenant_id, user.password_hash, user.is_active) if user is not None else None
    # Unknown emails verify against a dummy hash with the same parameters (no timing oracle).
    verified = hasher.verify(found[2] if found else hasher.dummy_hash(), password)
    if found is None or not verified:
        _fail(engine, key, client_ip, ip_window, now, "BAD_CREDENTIALS", *(found[:2] if found else ()))
    user_id, tenant_id, _hash, user_active = found
    if not user_active:
        _fail(engine, key, client_ip, ip_window, now, "USER_INACTIVE", user_id, tenant_id)
    raw_token = secrets.token_urlsafe(32)
    expires_at = now + config.ABSOLUTE_LIFETIME
    with auth_session_scope(engine, tenant_id=tenant_id, user_id=user_id) as session:
        tenant = get_tenant(session, tenant_id)
        tenant_active = tenant is not None and tenant.is_active
        if tenant_active:
            user = repo.get_user(session, tenant_id, user_id)
            user.last_login_at = now
            repo.purge_user_sessions(session, tenant_id, user_id, before=now - config.SESSION_PURGE_AFTER)
            row = repo.create_session(session, tenant_id, user_id=user_id, token_hash=token_hash(raw_token),
                                      now=now, expires_at=expires_at)
            result = LoginResult(token=raw_token, session_id=row.id, user_id=user_id, tenant_id=tenant_id,
                                 email=user.email, role=user.role, tenant_name=tenant.name, expires_at=expires_at,
                                 idle_expires_at=min(expires_at, now + config.IDLE_LIFETIME))
    if not tenant_active:
        _fail(engine, key, client_ip, ip_window, now, "TENANT_INACTIVE", user_id, tenant_id)
    rotation = {"token_hash": token_hash(old_token)} if _plausible(old_token) else {}
    with auth_session_scope(engine, login_key=key, **rotation) as session:
        repo.clear_failures(session, EMAIL_KEY, key)
        # Pre-tenant step like logout (token scope, never the new tenant's): the presented cookie may belong to
        # another tenant's session.
        _revoke_presented(session, old_token, now)
    audit.emit("login_succeeded", user_id=user_id, tenant_id=tenant_id, session_id=result.session_id)
    return result


# --- sessions --------------------------------------------------------------------------------------------

MAX_TOKEN_LENGTH = 128


@dataclass(frozen=True)
class SessionInfo:
    session_id: UUID
    user_id: UUID
    tenant_id: UUID
    email: str
    role: str
    tenant_name: str
    tenant_active: bool
    expires_at: datetime
    idle_expires_at: datetime


def _plausible(token) -> bool:
    return isinstance(token, str) and 0 < len(token) <= MAX_TOKEN_LENGTH


def _revoke_presented(session, old_token, now):
    """Login rotation: the session cookie sent with a successful login is revoked."""
    if not _plausible(old_token):
        return
    old = repo.find_session_by_token_hash(session, token_hash(old_token))
    if old is not None and old.revoked_at is None:
        old.revoked_at, old.revoke_reason = now, "LOGIN_ROTATION"


def resolve_session(engine, token: str | None, *, now=None, touch: bool = True) -> SessionInfo:
    """Validate a cookie token. `touch` slides the idle window (at most one write per 60 s); the absolute
    lifetime never moves. Inactive tenants are reported (`tenant_active`) for the caller to refuse."""
    now = _now(now)
    if token is None or token == "":
        raise SessionRejected("UNKNOWN")  # no cookie at all: not an audit event
    if not _plausible(token):
        raise _reject("UNKNOWN")
    with auth_session_scope(engine, token_hash=token_hash(token)) as session:
        row = repo.find_session_by_token_hash(session, token_hash(token))
        if row is None:
            raise _reject("UNKNOWN")
        ids = (row.id, row.user_id, row.tenant_id)
        state = (row.revoked_at, row.expires_at, row.last_seen_at)
    session_id, user_id, tenant_id = ids
    revoked_at, expires_at, last_seen_at = state
    if revoked_at is not None:
        raise _reject("REVOKED", *ids)
    if now >= expires_at:
        raise _reject("EXPIRED_ABSOLUTE", *ids)
    if now >= last_seen_at + config.IDLE_LIFETIME:
        raise _reject("EXPIRED_IDLE", *ids)
    with auth_session_scope(engine, tenant_id=tenant_id, user_id=user_id) as session:
        user = repo.get_user(session, tenant_id, user_id)
        if user is None or not user.is_active:
            raise _reject("REVOKED", *ids)
        tenant = get_tenant(session, tenant_id)
        if touch and now - last_seen_at >= config.LAST_SEEN_RESOLUTION:
            repo.get_session(session, tenant_id, session_id).last_seen_at = last_seen_at = now
        return SessionInfo(session_id=session_id, user_id=user_id, tenant_id=tenant_id, email=user.email,
                           role=user.role, tenant_name=tenant.name if tenant else "",
                           tenant_active=bool(tenant and tenant.is_active), expires_at=expires_at,
                           idle_expires_at=min(expires_at, last_seen_at + config.IDLE_LIFETIME))


def logout(engine, token: str | None, *, now=None):
    """Idempotent. Returns (session_id, user_id, tenant_id) of a newly revoked session, else None."""
    now = _now(now)
    if not _plausible(token):
        return None
    with auth_session_scope(engine, token_hash=token_hash(token)) as session:
        row = repo.find_session_by_token_hash(session, token_hash(token))
        if row is None or row.revoked_at is not None:
            return None
        row.revoked_at, row.revoke_reason = now, "LOGOUT"
        revoked = row.id, row.user_id, row.tenant_id
    audit.emit("logout", session_id=revoked[0], user_id=revoked[1], tenant_id=revoked[2])
    return revoked


def revoke_user_sessions(engine, tenant_id: UUID, user_id: UUID, *, reason: str, now=None) -> int:
    with auth_session_scope(engine, tenant_id=tenant_id, user_id=user_id) as session:
        return repo.revoke_user_sessions(session, tenant_id, user_id, reason=reason, now=_now(now))
