"""Tenant RFQ sender profile (name, e-mail, phone) for carrier RFQ signatures.

Revision ID: 0006_rfq_sender
Revises: 0005_sourcing
"""
from alembic import op
import sqlalchemy as sa

revision = "0006_rfq_sender"
down_revision = "0005_sourcing"
branch_labels = None
depends_on = None

COLUMNS = (("rfq_sender_name", 255), ("rfq_sender_email", 320), ("rfq_sender_phone", 40))


def upgrade():
    # Plain nullable columns: no table rebuild (a SQLite rebuild of `tenants` would break its many FK children).
    for name, length in COLUMNS:
        op.add_column("tenants", sa.Column(name, sa.String(length), nullable=True))


def downgrade():
    # ALTER TABLE ... DROP COLUMN works natively on PostgreSQL and SQLite >= 3.35; never rebuild `tenants`.
    for name, _ in reversed(COLUMNS):
        op.execute(f"ALTER TABLE tenants DROP COLUMN {name}")
