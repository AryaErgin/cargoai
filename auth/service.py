"""Pilot login: credential check, attempt limiting and server-side sessions. No LLM, no network.

Ordinary database sessions are used (T3 / `auth_session_scope` is not built; password login together with
pilot RLS is refused at API startup until Q8 is decided). The pre-tenant lookups (email, cookie token) run
without a tenant; everything after them is scoped to the tenant of the found user or session.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import secrets
from uuid import UUID

from auth import config
from auth.ip_limit import FailureWindow, ip_failures
from auth.passwords import MAX_EMAIL_LENGTH, MAX_PASSWORD_LENGTH, PasswordHasher, default_hasher, normalize_email
from database.repositories import auth_repository as repo
from database.repositories.tenant_repository import get_tenant
from database.session import session_scope

EMAIL_KEY = "EMAIL"


class InvalidCredentials(Exception):
    """Same outcome for unknown email, wrong password, disabled user and inactive tenant."""

    def __init__(self, reason: str):
        super().__init__("Invalid email or password")
        self.reason = reason  # server-side audit only, never returned to the client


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


def _purge(engine, now):
    with session_scope(engine) as session:
        repo.purge_failures(session, before=now - config.ATTEMPT_RETENTION)
        repo.purge_sessions(session, before=now - config.SESSION_PURGE_AFTER)


def _fail(engine, key, client_ip, ip_window, now, reason):
    with session_scope(engine) as session:
        repo.record_failure(session, EMAIL_KEY, key, now=now)
    ip_window.record_failure(client_ip, now)
    raise InvalidCredentials(reason)


def login(engine, email: str, password: str, *, client_ip: str, now=None,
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
        raise LoginThrottled("IP")
    with session_scope(engine) as session:
        if repo.count_failures(session, EMAIL_KEY, key, since=now - config.ATTEMPT_WINDOW) >= config.EMAIL_FAILURE_LIMIT:
            raise LoginThrottled(EMAIL_KEY)
        user = repo.find_user_by_email(session, normalized)
        found = (user.id, user.tenant_id, user.password_hash, user.is_active) if user is not None else None
    # Unknown emails verify against a dummy hash with the same parameters (no timing oracle).
    verified = hasher.verify(found[2] if found else hasher.dummy_hash(), password)
    if found is None or not verified:
        _fail(engine, key, client_ip, ip_window, now, "BAD_CREDENTIALS")
    user_id, tenant_id, _hash, user_active = found
    if not user_active:
        _fail(engine, key, client_ip, ip_window, now, "USER_INACTIVE")
    raw_token = secrets.token_urlsafe(32)
    expires_at = now + config.ABSOLUTE_LIFETIME
    with session_scope(engine, tenant_id) as session:
        tenant = get_tenant(session, tenant_id)
        tenant_active = tenant is not None and tenant.is_active
        if tenant_active:
            user = repo.get_user(session, tenant_id, user_id)
            user.last_login_at = now
            row = repo.create_session(session, tenant_id, user_id=user_id, token_hash=token_hash(raw_token),
                                      now=now, expires_at=expires_at)
            result = LoginResult(token=raw_token, session_id=row.id, user_id=user_id, tenant_id=tenant_id,
                                 email=user.email, role=user.role, tenant_name=tenant.name, expires_at=expires_at,
                                 idle_expires_at=min(expires_at, now + config.IDLE_LIFETIME))
    if not tenant_active:
        _fail(engine, key, client_ip, ip_window, now, "TENANT_INACTIVE")
    with session_scope(engine) as session:
        repo.clear_failures(session, EMAIL_KEY, key)
    return result
