"""Carrier sourcing phase 2a: reply messages, structured carrier quotes, staged quote lines, sourcing audit,
RFQ requested-scope snapshot and rates.charge_components.

Revision ID: 0009_replies
Revises: 0008_pickup_address
"""
from alembic import op
import sqlalchemy as sa

revision = "0009_replies"
down_revision = "0008_pickup_address"
branch_labels = None
depends_on = None

INBOUND_CHANNELS = ("EML_UPLOAD", "PASTED_TEXT")
REPLY_MATCH_STATUSES = ("MATCHED", "UNMATCHED", "AMBIGUOUS", "IGNORED")
MATCH_METHODS = ("REFERENCE_CODE", "IN_REPLY_TO", "MANUAL")
QUOTE_CHANNELS = ("EMAIL", "MANUAL_ENTRY", "PORTAL", "API")
CARRIER_QUOTE_STATUSES = ("PENDING_EXTRACTION", "EXTRACTION_FAILED", "NEEDS_REVIEW", "APPROVED", "REJECTED", "DECLINED")
CHARGE_COMPONENTS = ("PICKUP", "ORIGIN", "FREIGHT", "DESTINATION")
QUOTE_LINE_STATUSES = ("PROPOSED", "EDITED", "ACCEPTED", "DISCARDED")
QUOTE_LINE_SOURCES = ("EXTRACTED", "MANUAL", "SUBMITTED")
CHARGE_BASES = ("PER_CONTAINER", "PER_SHIPMENT", "PER_BILL", "PER_KG", "PER_CHARGEABLE_KG", "PER_CBM", "PER_PALLET",
                "PER_TRIP", "PER_KM", "PER_MONTH", "PERCENTAGE", "FLAT")


def _enum(name, values):
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=False)


def _in(column, values):
    return f"{column} IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def _check(table, column, enum_name, values):
    return sa.CheckConstraint(_in(column, values), name=op.f(f"ck_{table}_{enum_name}"))


def _timestamps():
    return (sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))


def _owned(table):
    return (sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("tenant_id", sa.Uuid(), nullable=False),
            sa.PrimaryKeyConstraint("id", name=f"pk_{table}"),
            sa.UniqueConstraint("tenant_id", "id", name=f"uq_{table}_tenant_id"),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name=f"fk_{table}_tenant_id_tenants"))


def _tenant_fk(column, target):
    return sa.ForeignKeyConstraint(["tenant_id", column], [f"{target}.tenant_id", f"{target}.id"],
                                   name=f"fk_{column}_{target}_tenant")


def _recreate():
    # SQLite cannot ALTER-add a UNIQUE constraint; rebuild carrier_rfqs there (it has no FK children yet).
    return "always" if op.get_context().dialect.name == "sqlite" else "auto"


def upgrade():
    # 1. carrier_rfqs first, before any FK child exists (batch rebuild on SQLite).
    with op.batch_alter_table("carrier_rfqs", recreate=_recreate()) as batch:
        batch.add_column(sa.Column("requested_components", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_unique_constraint("uq_carrier_rfqs_supplier_provenance", ["tenant_id", "supplier_id", "id"])
    # Legacy RFQs keep NULL; their scope is derived deterministically from the template version.

    # 2. Covered components of rates approved from a carrier quote. Plain nullable column: never rebuild `rates`
    # (it has FK children). NULL = legacy/manual rate, unknown coverage.
    op.add_column("rates", sa.Column("charge_components", sa.JSON(), nullable=True))

    # 3. New tables.
    table = "carrier_reply_messages"
    op.create_table(table,
        sa.Column("source_document_id", sa.Uuid(), nullable=False),
        sa.Column("channel", _enum("inbound_channel", INBOUND_CHANNELS), nullable=False),
        sa.Column("message_id", sa.String(998), nullable=True),
        sa.Column("in_reply_to", sa.String(998), nullable=True),
        sa.Column("references_header", sa.Text(), nullable=True),
        sa.Column("from_address", sa.String(320), nullable=True),
        sa.Column("from_display_name", sa.String(255), nullable=True),
        sa.Column("subject", sa.Text(), nullable=True),
        sa.Column("body_text", sa.Text(), nullable=True),
        sa.Column("reply_text", sa.Text(), nullable=True),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("raw_size_bytes", sa.Integer(), server_default="0", nullable=False),
        sa.Column("attachments_ignored", sa.Integer(), server_default="0", nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("match_status", _enum("reply_match_status", REPLY_MATCH_STATUSES), nullable=False),
        sa.Column("match_method", _enum("match_method", MATCH_METHODS), nullable=True),
        sa.Column("carrier_rfq_id", sa.Uuid(), nullable=True),
        sa.Column("supplier_id", sa.Uuid(), nullable=True),
        sa.Column("match_evidence", sa.JSON(), nullable=False),
        sa.Column("match_warnings", sa.JSON(), nullable=False),
        sa.Column("ignored_reason", sa.Text(), nullable=True),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        *_owned(table), *_timestamps(),
        sa.UniqueConstraint("tenant_id", "checksum", name="uq_carrier_reply_messages_checksum"),
        _check(table, "channel", "inbound_channel", INBOUND_CHANNELS),
        _check(table, "match_status", "reply_match_status", REPLY_MATCH_STATUSES),
        _check(table, "match_method", "match_method", MATCH_METHODS),
        sa.CheckConstraint("raw_size_bytes >= 0 AND attachments_ignored >= 0",
                           name=op.f("ck_carrier_reply_messages_nonnegative_sizes")),
        sa.CheckConstraint("match_status <> 'MATCHED' OR carrier_rfq_id IS NOT NULL",
                           name=op.f("ck_carrier_reply_messages_matched_requires_rfq")),
        _tenant_fk("source_document_id", "source_documents"),
        _tenant_fk("carrier_rfq_id", "carrier_rfqs"),
        _tenant_fk("supplier_id", "suppliers"),
        sa.ForeignKeyConstraint(["tenant_id", "supplier_id", "carrier_rfq_id"],
                                ["carrier_rfqs.tenant_id", "carrier_rfqs.supplier_id", "carrier_rfqs.id"],
                                name="fk_carrier_reply_message_rfq_provenance"))
    op.create_index("ix_carrier_reply_messages_tenant_id", table, ["tenant_id"])
    op.create_index("ix_carrier_reply_messages_source_document_id", table, ["source_document_id"])
    op.create_index("ix_carrier_reply_messages_carrier_rfq_id", table, ["carrier_rfq_id"])
    op.create_index("ix_carrier_reply_messages_message_id", table, ["tenant_id", "message_id"])
    op.create_index("ix_carrier_reply_messages_match_status", table, ["tenant_id", "match_status"])

    table = "carrier_quotes"
    op.create_table(table,
        sa.Column("carrier_rfq_id", sa.Uuid(), nullable=False),
        sa.Column("supplier_id", sa.Uuid(), nullable=False),
        sa.Column("submission_channel", _enum("quote_channel", QUOTE_CHANNELS), nullable=False),
        sa.Column("reply_message_id", sa.Uuid(), nullable=True),
        sa.Column("source_document_id", sa.Uuid(), nullable=True),
        sa.Column("status", _enum("carrier_quote_status", CARRIER_QUOTE_STATUSES),
                  server_default="PENDING_EXTRACTION", nullable=False),
        sa.Column("declined", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("decline_reason", sa.Text(), nullable=True),
        sa.Column("valid_from", sa.Date(), nullable=True),
        sa.Column("valid_to", sa.Date(), nullable=True),
        sa.Column("transit_days_min", sa.Integer(), nullable=True),
        sa.Column("transit_days_max", sa.Integer(), nullable=True),
        sa.Column("free_time_text", sa.String(255), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("extraction_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("extraction_model", sa.String(100), nullable=True),
        sa.Column("extraction_schema_version", sa.String(50), nullable=True),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("extraction_raw", sa.JSON(), nullable=True),
        sa.Column("extraction_error_code", sa.String(50), nullable=True),
        sa.Column("validation_issues", sa.JSON(), nullable=True),
        sa.Column("acknowledged_warnings", sa.JSON(), nullable=True),
        sa.Column("approved_rate_priority", sa.Integer(), nullable=True),
        sa.Column("created_rate_sheet_id", sa.Uuid(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_channel", sa.String(10), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        *_owned(table), *_timestamps(),
        sa.UniqueConstraint("tenant_id", "reply_message_id", name="uq_carrier_quotes_reply_message"),
        sa.UniqueConstraint("tenant_id", "created_rate_sheet_id", name="uq_carrier_quotes_created_rate_sheet"),
        _check(table, "submission_channel", "quote_channel", QUOTE_CHANNELS),
        _check(table, "status", "carrier_quote_status", CARRIER_QUOTE_STATUSES),
        sa.CheckConstraint("submission_channel <> 'EMAIL' OR reply_message_id IS NOT NULL",
                           name=op.f("ck_carrier_quotes_email_requires_message")),
        sa.CheckConstraint("valid_from IS NULL OR valid_to IS NULL OR valid_from <= valid_to",
                           name=op.f("ck_carrier_quotes_validity_order")),
        sa.CheckConstraint("transit_days_min IS NULL OR transit_days_min >= 0",
                           name=op.f("ck_carrier_quotes_nonnegative_transit_min")),
        sa.CheckConstraint("transit_days_max IS NULL OR transit_days_max >= 0",
                           name=op.f("ck_carrier_quotes_nonnegative_transit_max")),
        sa.CheckConstraint("transit_days_min IS NULL OR transit_days_max IS NULL "
                           "OR transit_days_min <= transit_days_max", name=op.f("ck_carrier_quotes_transit_order")),
        sa.CheckConstraint("extraction_attempts >= 0", name=op.f("ck_carrier_quotes_nonnegative_extraction_attempts")),
        _tenant_fk("carrier_rfq_id", "carrier_rfqs"),
        _tenant_fk("supplier_id", "suppliers"),
        _tenant_fk("reply_message_id", "carrier_reply_messages"),
        _tenant_fk("source_document_id", "source_documents"),
        _tenant_fk("created_rate_sheet_id", "rate_sheets"),
        sa.ForeignKeyConstraint(["tenant_id", "supplier_id", "carrier_rfq_id"],
                                ["carrier_rfqs.tenant_id", "carrier_rfqs.supplier_id", "carrier_rfqs.id"],
                                name="fk_carrier_quote_rfq_provenance"))
    op.create_index("ix_carrier_quotes_tenant_id", table, ["tenant_id"])
    op.create_index("ix_carrier_quotes_carrier_rfq_id", table, ["carrier_rfq_id"])
    op.create_index("ix_carrier_quotes_supplier_id", table, ["supplier_id"])
    op.create_index("ix_carrier_quotes_status", table, ["tenant_id", "status"])

    table = "carrier_quote_lines"
    op.create_table(table,
        sa.Column("carrier_quote_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("line_source", _enum("quote_line_source", QUOTE_LINE_SOURCES), nullable=False),
        sa.Column("raw_label", sa.String(255), nullable=False),
        sa.Column("charge_type_code", sa.String(100), nullable=True),
        sa.Column("component", _enum("charge_component", CHARGE_COMPONENTS), nullable=True),
        sa.Column("amount_text", sa.String(50), nullable=False),
        sa.Column("amount", sa.Numeric(18, 6), nullable=True),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("basis", _enum("charge_basis", CHARGE_BASES), nullable=True),
        sa.Column("equipment_type_id", sa.Uuid(), nullable=True),
        sa.Column("equipment_code_text", sa.String(20), nullable=True),
        sa.Column("all_in", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("mandatory", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("quoted_pol_text", sa.String(255), nullable=True),
        sa.Column("quoted_pod_text", sa.String(255), nullable=True),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.Column("status", _enum("quote_line_status", QUOTE_LINE_STATUSES), server_default="PROPOSED",
                  nullable=False),
        sa.Column("validation_issues", sa.JSON(), nullable=True),
        sa.Column("created_rate_id", sa.Uuid(), nullable=True),
        sa.Column("created_rate_charge_id", sa.Uuid(), nullable=True),
        *_owned(table), *_timestamps(),
        sa.UniqueConstraint("tenant_id", "carrier_quote_id", "line_no", name="uq_carrier_quote_lines_line_no"),
        _check(table, "line_source", "quote_line_source", QUOTE_LINE_SOURCES),
        _check(table, "component", "charge_component", CHARGE_COMPONENTS),
        _check(table, "basis", "charge_basis", CHARGE_BASES),
        _check(table, "status", "quote_line_status", QUOTE_LINE_STATUSES),
        sa.CheckConstraint("created_rate_charge_id IS NULL OR created_rate_id IS NOT NULL",
                           name=op.f("ck_carrier_quote_lines_charge_requires_rate")),
        sa.CheckConstraint("line_no >= 1", name=op.f("ck_carrier_quote_lines_positive_line_no")),
        _tenant_fk("carrier_quote_id", "carrier_quotes"),
        _tenant_fk("created_rate_id", "rates"),
        sa.ForeignKeyConstraint(["equipment_type_id"], ["equipment_types.id"],
                                name="fk_carrier_quote_lines_equipment_type_id_equipment_types"),
        sa.ForeignKeyConstraint(["tenant_id", "created_rate_id", "created_rate_charge_id"],
                                ["rate_charges.tenant_id", "rate_charges.rate_id", "rate_charges.id"],
                                name="fk_carrier_quote_line_rate_charge_provenance"))
    op.create_index("ix_carrier_quote_lines_tenant_id", table, ["tenant_id"])
    op.create_index("ix_carrier_quote_lines_carrier_quote_id", table, ["carrier_quote_id"])

    table = "sourcing_events"
    op.create_table(table,
        sa.Column("entity_type", sa.String(30), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(50), nullable=False),
        sa.Column("channel", sa.String(10), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        *_owned(table),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.create_index("ix_sourcing_events_tenant_id", table, ["tenant_id"])
    op.create_index("ix_sourcing_events_entity", table, ["tenant_id", "entity_type", "entity_id"])


def downgrade():
    # Sourcing audit and rates approved from carrier quotes are never silently discarded (mirrors 0004/0005).
    if not op.get_context().as_sql:
        bind = op.get_bind()
        if bind.scalar(sa.text("SELECT COUNT(*) FROM sourcing_events")):
            raise RuntimeError("Cannot discard sourcing audit history; export it explicitly before downgrade")
        if bind.scalar(sa.text("SELECT COUNT(*) FROM carrier_quotes WHERE created_rate_sheet_id IS NOT NULL")):
            raise RuntimeError("Cannot discard carrier quotes approved into rates; export them explicitly before downgrade")
    op.drop_table("sourcing_events")
    op.drop_table("carrier_quote_lines")
    op.drop_table("carrier_quotes")
    op.drop_table("carrier_reply_messages")
    # ALTER TABLE ... DROP COLUMN works natively on PostgreSQL and SQLite >= 3.35; never rebuild `rates`.
    op.execute("ALTER TABLE rates DROP COLUMN charge_components")
    with op.batch_alter_table("carrier_rfqs", recreate=_recreate()) as batch:
        batch.drop_constraint("uq_carrier_rfqs_supplier_provenance", type_="unique")
        batch.drop_column("purged_at")
        batch.drop_column("requested_components")
