"""Pilot email + password login: auth users, server-side sessions and hashed-email failed attempts.

No IP data is stored (plan section 12, Q5): attempt rows are EMAIL keys only. Downgrade drops the three tables.
"""
from alembic import op
import sqlalchemy as sa

from migrations.sqlite_batch import checked_batch

revision = "0014_auth"
down_revision = "0013_d2d"
branch_labels = depends_on = None

ROLES = ("OPERATOR",)
REVOKE_REASONS = ("LOGOUT", "LOGIN_ROTATION", "USER_DISABLED", "PASSWORD_RESET", "ADMIN_REVOKE")
KEY_KINDS = ("EMAIL",)


def _in(column, values):
    return column + " IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def upgrade():
    # checked_batch opens the SQLite transaction first, so a later failing step in the same run rolls this back.
    with checked_batch():
        _create()


def _create():
    op.create_table(
        "auth_users",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("role", sa.String(16), nullable=False, server_default="OPERATOR"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "id"),
        sa.UniqueConstraint("email", name="uq_auth_users_email"),
        sa.CheckConstraint(_in("role", ROLES), name="role"))
    op.create_index("ix_auth_users_tenant_id", "auth_users", ["tenant_id"])
    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoke_reason", sa.String(16)),
        sa.UniqueConstraint("tenant_id", "id"),
        sa.UniqueConstraint("token_hash", name="uq_auth_sessions_token_hash"),
        sa.ForeignKeyConstraint(["tenant_id", "user_id"], ["auth_users.tenant_id", "auth_users.id"],
                                name="fk_user_id_auth_users_tenant"),
        sa.CheckConstraint(_in("revoke_reason", REVOKE_REASONS), name="revoke_reason"),
        sa.CheckConstraint("(revoked_at IS NULL) = (revoke_reason IS NULL)", name="revocation_pair"))
    op.create_index("ix_auth_sessions_tenant_id", "auth_sessions", ["tenant_id"])
    op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])
    op.create_table(
        "auth_login_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("key_kind", sa.String(8), nullable=False, server_default="EMAIL"),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("key_kind", KEY_KINDS), name="key_kind"))
    op.create_index("ix_auth_login_attempts_key", "auth_login_attempts", ["key_kind", "key_hash", "attempted_at"])


def downgrade():
    with checked_batch():
        op.drop_table("auth_login_attempts")
        op.drop_table("auth_sessions")
        op.drop_table("auth_users")
