"""Per-tenant LLM consent (plan Q1): `tenants.llm_usage_enabled` (default false) and append-only consents.

Downgrade refuses while a CLI consent row exists: the consent audit must not be destroyed silently.
"""
from alembic import op
import sqlalchemy as sa

from migrations.sqlite_batch import checked_batch

revision = "0015_llm"
down_revision = "0014_auth"
branch_labels = depends_on = None

CHANNELS = ("CLI", "SEED")


def _in(column, values):
    return column + " IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def upgrade():
    with checked_batch():
        # Plain ADD COLUMN: `tenants` has many FK children and is never rebuilt.
        op.add_column("tenants", sa.Column("llm_usage_enabled", sa.Boolean(), nullable=False,
                                           server_default=sa.false()))
        op.create_table(
            "tenant_llm_consents",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("sequence_no", sa.Integer(), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("channel", sa.String(8), nullable=False),
            sa.Column("admin_name", sa.String(200), nullable=False),
            sa.Column("admin_title", sa.String(100)),
            sa.Column("evidence_ref", sa.String(200)),
            sa.Column("consent_version", sa.String(32), nullable=False),
            sa.Column("consent_text_sha256", sa.String(64), nullable=False),
            sa.Column("reason", sa.String(500)),
            sa.UniqueConstraint("tenant_id", "id"),
            sa.UniqueConstraint("tenant_id", "sequence_no", name="uq_tenant_llm_consents_sequence"),
            sa.CheckConstraint(_in("channel", CHANNELS), name="channel"))
        op.create_index("ix_tenant_llm_consents_tenant_id", "tenant_llm_consents", ["tenant_id"])


def downgrade():
    if not op.get_context().as_sql:
        if op.get_bind().execute(sa.text("SELECT 1 FROM tenant_llm_consents WHERE channel = 'CLI' LIMIT 1")).first():
            raise RuntimeError("Cannot downgrade while a CLI LLM consent record exists")
    with checked_batch():
        op.drop_table("tenant_llm_consents")
        # Native DROP COLUMN on PostgreSQL and SQLite >= 3.35; never rebuild `tenants`.
        op.execute("ALTER TABLE tenants DROP COLUMN llm_usage_enabled")
