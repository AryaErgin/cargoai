"""Tenant organization type, tenant default customer role and quote_requests.customer_role.

Revision ID: 0007_customer_role
Revises: 0006_rfq_sender
"""
from alembic import op
import sqlalchemy as sa

revision = "0007_customer_role"
down_revision = "0006_rfq_sender"
branch_labels = None
depends_on = None

TENANT_TYPES = ("FORWARDER", "SHIPPER", "CARRIER")
CUSTOMER_ROLES = ("BUYER", "SELLER", "UNKNOWN")


def _in(column, values):
    return f"{column} IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def _column(name, values, constraint, *, nullable, default=None):
    # Inline CHECK keeps this a plain ADD COLUMN (no table rebuild): rebuilding `tenants` on SQLite would
    # break its many FK children. Constraint names follow the metadata naming convention (ck_<table>_<name>).
    return sa.Column(name, sa.String(len(max(values, key=len))),
                     sa.CheckConstraint(_in(name, values), name=op.f(constraint)),
                     nullable=nullable, server_default=default)


def upgrade():
    op.add_column("tenants", _column("tenant_type", TENANT_TYPES, "ck_tenants_tenant_type",
                                     nullable=False, default="FORWARDER"))
    op.add_column("tenants", _column("default_customer_role", CUSTOMER_ROLES, "ck_tenants_customer_role",
                                     nullable=False, default="UNKNOWN"))
    # Legacy quote requests keep NULL (role unknown at the time); new ones always get a value.
    op.add_column("quote_requests", _column("customer_role", CUSTOMER_ROLES, "ck_quote_requests_customer_role",
                                            nullable=True))


def downgrade():
    # ALTER TABLE ... DROP COLUMN works natively on PostgreSQL and SQLite >= 3.35; never rebuild `tenants`.
    # The CHECKs are column-level, so both dialects drop them together with the column.
    op.execute("ALTER TABLE quote_requests DROP COLUMN customer_role")
    op.execute("ALTER TABLE tenants DROP COLUMN default_customer_role")
    op.execute("ALTER TABLE tenants DROP COLUMN tenant_type")
