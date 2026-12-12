"""Pilot email + password login: users, server-side sessions and failed-attempt keys.

Data minimization: no names, phones, IP addresses or user agents. Sessions store only the SHA-256 of the
opaque token. Attempt rows hold only the SHA-256 of the normalized email (key_kind EMAIL); the per-IP limit
lives in process memory and is never stored (plan section 12, Q5).
"""
from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, Index, String, Uuid, true
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, CreatedAt, TenantOwned, Timestamps, UTCDateTime, UUIDPrimaryKey, owned, tenant_fk, utcnow

AUTH_ROLES = ("OPERATOR",)
REVOKE_REASONS = ("LOGOUT", "LOGIN_ROTATION", "USER_DISABLED", "PASSWORD_RESET", "ADMIN_REVOKE")
ATTEMPT_KEY_KINDS = ("EMAIL",)


def _in(column, values):
    return column + " IN (" + ", ".join(f"'{value}'" for value in values) + ")"


class AuthUser(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    __tablename__ = "auth_users"
    __table_args__ = (*owned(), CheckConstraint(_in("role", AUTH_ROLES), name="role"))
    # Normalized (strip, NFKC, lowercase) and globally unique: one email belongs to exactly one tenant.
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))  # argon2id PHC string
    role: Mapped[str] = mapped_column(String(16), default="OPERATOR", server_default="OPERATOR")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    password_changed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class AuthSession(UUIDPrimaryKey, TenantOwned, CreatedAt, Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (*owned(), tenant_fk("user_id", "auth_users"),
                      CheckConstraint(_in("revoke_reason", REVOKE_REASONS), name="revoke_reason"),
                      CheckConstraint("(revoked_at IS NULL) = (revoke_reason IS NULL)", name="revocation_pair"))
    user_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    # Hex SHA-256 of the opaque cookie token; the raw token is never stored.
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime())
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())  # absolute lifetime
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revoke_reason: Mapped[str | None] = mapped_column(String(16))


class AuthLoginAttempt(UUIDPrimaryKey, Base):
    """Failed login only, retained 24 h. No tenant: the email may be unknown."""
    __tablename__ = "auth_login_attempts"
    __table_args__ = (CheckConstraint(_in("key_kind", ATTEMPT_KEY_KINDS), name="key_kind"),
                      Index("ix_auth_login_attempts_key", "key_kind", "key_hash", "attempted_at"))
    key_kind: Mapped[str] = mapped_column(String(8), default="EMAIL", server_default="EMAIL")
    key_hash: Mapped[str] = mapped_column(String(64))
    attempted_at: Mapped[datetime] = mapped_column(UTCDateTime())
