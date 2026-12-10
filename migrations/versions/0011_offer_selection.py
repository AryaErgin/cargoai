"""Offer selection, customer draft presentation, follow-ups and extraction corrections."""
from alembic import op
import sqlalchemy as sa

from migrations.sqlite_batch import checked_batch

revision = "0011_selection"
down_revision = "0010_documents"
branch_labels = None
depends_on = None


def _tenant_fk(column, table):
    return sa.ForeignKeyConstraint(["tenant_id", column], [table + ".tenant_id", table + ".id"],
                                   name=f"fk_{column}_{table}_tenant")


def _owned():
    return (sa.Column("id", sa.Uuid(), primary_key=True), sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("tenant_id", "id"))


def upgrade():
    with checked_batch(), op.batch_alter_table("quote_requests") as batch:
        batch.add_column(sa.Column("selected_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("selected_carrier_quote_id", sa.Uuid()))
        batch.create_foreign_key("fk_selected_carrier_quote_id_carrier_quotes_tenant", "carrier_quotes",
                                 ["tenant_id", "selected_carrier_quote_id"], ["tenant_id", "id"])
    op.add_column("carrier_rfqs", sa.Column("followup_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("carrier_rfqs", sa.Column("last_followup_at", sa.DateTime(timezone=True)))
    op.add_column("tenants", sa.Column("quote_presentation", sa.String(12), sa.CheckConstraint(
        "quote_presentation IN ('GROUPED', 'TOTAL_ONLY', 'ITEMIZED')", name="quote_presentation"),
        server_default="GROUPED", nullable=False))
    op.create_table("customer_quotation_drafts", *_owned(),
        sa.Column("quote_request_id", sa.Uuid(), nullable=False), sa.Column("carrier_quote_id", sa.Uuid(), nullable=False),
        sa.Column("quote_id", sa.Uuid(), nullable=False), sa.Column("language", sa.String(2), nullable=False),
        sa.Column("template_version", sa.String(50), nullable=False),
        sa.Column("show_carrier_name", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("subject", sa.Text(), nullable=False), sa.Column("body", sa.Text(), nullable=False),
        sa.Column("acknowledged_warnings", sa.JSON(), nullable=False),
        _tenant_fk("quote_request_id", "quote_requests"), _tenant_fk("carrier_quote_id", "carrier_quotes"), _tenant_fk("quote_id", "quotes"))
    op.create_table("extraction_corrections", *_owned(),
        sa.Column("carrier_quote_id", sa.Uuid(), nullable=False), sa.Column("quote_line_id", sa.Uuid()),
        sa.Column("field", sa.String(32), nullable=False), sa.Column("before_value", sa.Text()), sa.Column("after_value", sa.Text()),
        sa.Column("extracted_value", sa.Text()), sa.Column("reason_code", sa.String(32), nullable=False),
        sa.Column("reason_text", sa.String(500)), sa.Column("source_kind", sa.String(32), nullable=False),
        sa.Column("extraction_model", sa.String(100)), sa.Column("schema_version", sa.String(50)),
        sa.Column("channel", sa.String(10), nullable=False), _tenant_fk("carrier_quote_id", "carrier_quotes"),
        _tenant_fk("quote_line_id", "carrier_quote_lines"))
    for table, columns in (("customer_quotation_drafts", ("tenant_id", "quote_request_id")),
                           ("extraction_corrections", ("tenant_id", "carrier_quote_id", "quote_line_id"))):
        for name in columns:
            op.create_index(f"ix_{table}_{name}", table, [name])


def downgrade():
    for table in ("customer_quotation_drafts", "extraction_corrections"):
        if not op.get_context().as_sql and op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
            raise RuntimeError("Cannot downgrade while customer drafts or extraction corrections exist")
    op.drop_table("extraction_corrections")
    op.drop_table("customer_quotation_drafts")
    original = None
    if op.get_context().dialect.name == "sqlite":
        # SQLite reflection promotes 0007's inline check to table level. Restore its original
        # placement so that 0007 can later drop that column without losing other checks.
        original = sa.Table("quote_requests", sa.MetaData(), autoload_with=op.get_bind())
        role_check = next(c for c in original.constraints if c.name == "ck_quote_requests_customer_role")
        original.constraints.remove(role_check)
        original.c.customer_role.constraints.add(sa.CheckConstraint(str(role_check.sqltext), name=op.f(role_check.name)))
    with checked_batch(), op.batch_alter_table("quote_requests", copy_from=original) as batch:
        batch.drop_constraint("fk_selected_carrier_quote_id_carrier_quotes_tenant", type_="foreignkey")
        batch.drop_column("selected_at")
        batch.drop_column("selected_carrier_quote_id")
    op.drop_column("carrier_rfqs", "last_followup_at")
    op.drop_column("carrier_rfqs", "followup_count")
    op.drop_column("tenants", "quote_presentation")
