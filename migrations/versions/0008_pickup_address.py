"""Optional pickup address on quote requests (pre-carriage line in carrier RFQs, template v5).

Revision ID: 0008_pickup_address
Revises: 0007_customer_role
"""
from alembic import op
import sqlalchemy as sa

revision = "0008_pickup_address"
down_revision = "0007_customer_role"
branch_labels = None
depends_on = None


def upgrade():
    # Plain nullable column: no table rebuild (quote_requests has FK children).
    op.add_column("quote_requests", sa.Column("pickup_address", sa.String(500), nullable=True))


def downgrade():
    # ALTER TABLE ... DROP COLUMN works natively on PostgreSQL and SQLite >= 3.35.
    op.execute("ALTER TABLE quote_requests DROP COLUMN pickup_address")
