"""Door-to-door: DELIVERY charge component, delivery address, quote kind and tariff-only customer drafts."""
from alembic import op
import sqlalchemy as sa

from migrations.sqlite_batch import checked_batch

revision = "0013_d2d"
down_revision = "0012_inland"
branch_labels = depends_on = None

COMPONENTS = ("PICKUP", "ORIGIN", "FREIGHT", "DESTINATION")
QUOTE_KINDS = ("PORT_TO_PORT", "DOOR_TO_DOOR")
DRAFT_KINDS = ("CARRIER_OFFER", "DOOR_TO_DOOR")
COMPONENT_CHECK = "ck_carrier_quote_lines_charge_component"
DRAFT_KIND_CHECK = "ck_customer_quotation_drafts_customer_draft_kind"
DRAFT_SOURCE_CHECK = "ck_customer_quotation_drafts_offer_requires_carrier_quote"


def _in(column, values):
    return column + " IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def _components(values):
    # Non-native enum (checked VARCHAR): changing the value set means replacing its CHECK constraint.
    with op.batch_alter_table("carrier_quote_lines") as batch:
        batch.drop_constraint(op.f(COMPONENT_CHECK), type_="check")
        batch.create_check_constraint(op.f(COMPONENT_CHECK), _in("component", values))


def upgrade():
    with checked_batch():
        _components((*COMPONENTS, "DELIVERY"))
        # Single line like pickup_address; plain ADD COLUMN, quote_requests is never rebuilt here.
        op.add_column("quote_requests", sa.Column("delivery_address", sa.String(500), nullable=True))
        # Inline CHECK keeps this a plain ADD COLUMN (quotes has FK children).
        op.add_column("quotes", sa.Column("quote_kind", sa.String(max(map(len, QUOTE_KINDS))), sa.CheckConstraint(
            _in("quote_kind", QUOTE_KINDS), name=op.f("ck_quotes_quote_kind")), nullable=False,
            server_default="PORT_TO_PORT"))
        with op.batch_alter_table("customer_quotation_drafts") as batch:
            batch.add_column(sa.Column("draft_kind", sa.String(max(map(len, DRAFT_KINDS))), nullable=False,
                                       server_default="CARRIER_OFFER"))
            batch.alter_column("carrier_quote_id", existing_type=sa.Uuid(), nullable=True)
            batch.create_check_constraint(op.f(DRAFT_KIND_CHECK), _in("draft_kind", DRAFT_KINDS))
            batch.create_check_constraint(op.f(DRAFT_SOURCE_CHECK),
                                          "draft_kind <> 'CARRIER_OFFER' OR carrier_quote_id IS NOT NULL")


def downgrade():
    if not op.get_context().as_sql:
        # Not checked: rates.charge_components containing DELIVERY. Older code never reads it as an enum
        # (pricing takes a set difference, customer drafts iterate their known legs), so such rows are
        # harmless; the DELIVERY quote lines that produce them already block this downgrade.
        for query, what in (
                ("SELECT 1 FROM quotes WHERE quote_kind = 'DOOR_TO_DOOR'", "a door-to-door quote exists"),
                ("SELECT 1 FROM customer_quotation_drafts WHERE draft_kind = 'DOOR_TO_DOOR' OR carrier_quote_id IS NULL",
                 "a door-to-door customer draft exists"),
                ("SELECT 1 FROM carrier_quote_lines WHERE component = 'DELIVERY'", "a DELIVERY quote line exists"),
                # Older code cannot read a stored DELIVERY scope snapshot.
                ("SELECT 1 FROM carrier_rfqs WHERE CAST(requested_components AS TEXT) LIKE '%DELIVERY%'",
                 "an RFQ requests DELIVERY"),
                # Dropping the column would silently lose operator-entered addresses (also where no RFQ
                # requested DELIVERY, e.g. SELLER FOB). Added in B3b before 0013 was deployed anywhere.
                ("SELECT 1 FROM quote_requests WHERE delivery_address IS NOT NULL",
                 "a quote request has a delivery address")):
            if op.get_bind().execute(sa.text(query + " LIMIT 1")).first():
                raise RuntimeError(f"Cannot downgrade while {what}")
    with checked_batch():
        with op.batch_alter_table("customer_quotation_drafts") as batch:
            batch.drop_constraint(op.f(DRAFT_SOURCE_CHECK), type_="check")
            batch.drop_constraint(op.f(DRAFT_KIND_CHECK), type_="check")
            batch.alter_column("carrier_quote_id", existing_type=sa.Uuid(), nullable=False)
            batch.drop_column("draft_kind")
        # Native DROP COLUMN on PostgreSQL and SQLite >= 3.35; never rebuild `quotes` or `quote_requests`.
        op.execute("ALTER TABLE quotes DROP COLUMN quote_kind")
        op.execute("ALTER TABLE quote_requests DROP COLUMN delivery_address")
        _components(COMPONENTS)
