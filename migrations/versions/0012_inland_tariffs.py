"""Versioned inland haulage tariffs, forwarder service fees and the inland fee VAT display setting."""
from alembic import op
import sqlalchemy as sa

revision = "0012_inland"
down_revision = "0011_selection"
branch_labels = depends_on = None

ONE_ACTIVE = "status = 'ACTIVE'"
VAT_DISPLAY = ("EXCLUDED_WITH_NOTE", "INCLUDED")


def _owned(*, updated=True):
    columns = [sa.Column("id", sa.Uuid(), primary_key=True),
               sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id"), nullable=False),
               sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
               sa.UniqueConstraint("tenant_id", "id")]
    if updated:
        columns.insert(3, sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    return columns


def _tenant_fk(column, table):
    return sa.ForeignKeyConstraint(["tenant_id", column], [table + ".tenant_id", table + ".id"],
                                   name=f"fk_{column}_{table}_tenant")


def _enum(name, *values):
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True)


def _index(table, *columns):
    for column in columns:
        op.create_index(f"ix_{table}_{column}", table, [column])


def upgrade():
    # Inline CHECK keeps this a plain ADD COLUMN: rebuilding `tenants` on SQLite would break its FK children.
    op.add_column("tenants", sa.Column("inland_fees_vat_display", sa.String(max(map(len, VAT_DISPLAY))), sa.CheckConstraint(
        "inland_fees_vat_display IN (" + ", ".join(f"'{v}'" for v in VAT_DISPLAY) + ")",
        name=op.f("ck_tenants_inland_fees_vat_display")), nullable=False, server_default="EXCLUDED_WITH_NOTE"))
    t = "inland_tariff_families"
    op.create_table(t, *_owned(), sa.Column("name", sa.String(255), nullable=False), sa.Column("supplier_id", sa.Uuid()),
        sa.Column("direction", _enum("inland_direction", "PRE_CARRIAGE", "ON_CARRIAGE", "BOTH"), nullable=False),
        sa.Column("country_code", sa.String(2), nullable=False, server_default="TR"),
        sa.Column("default_currency", sa.String(3)), sa.Column("archived_at", sa.DateTime(timezone=True)),
        _tenant_fk("supplier_id", "suppliers"), sa.UniqueConstraint("tenant_id", "name", name="uq_inland_tariff_families_name"))
    _index(t, "tenant_id")
    t = "inland_tariff_versions"
    op.create_table(t, *_owned(), sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("status", _enum("inland_version_status", "DRAFT", "ACTIVE", "SUPERSEDED", "REJECTED"),
                  nullable=False, server_default="DRAFT"),
        sa.Column("valid_from", sa.Date(), nullable=False), sa.Column("valid_to", sa.Date()),
        sa.Column("created_from", _enum("inland_version_origin", "UPLOAD", "PERCENT_ADJUSTMENT"), nullable=False),
        sa.Column("parent_version_id", sa.Uuid()), sa.Column("adjustment_percent", sa.Numeric(9, 4)),
        sa.Column("adjustment_reason", sa.String(500)), sa.Column("content", sa.LargeBinary()),
        sa.Column("checksum", sa.String(64)), sa.Column("original_filename", sa.String(255)),
        sa.Column("column_mapping", sa.JSON()),
        sa.Column("mapping_source", _enum("inland_mapping_source", "HEADER_SYNONYMS", "PREVIOUS_VERSION", "LLM_CONFIRMED", "MANUAL")),
        sa.Column("header_fingerprint", sa.String(64)), sa.Column("vat_included", sa.Boolean()),
        sa.Column("parse_issues", sa.JSON()), sa.Column("diff_summary", sa.JSON()), sa.Column("acknowledged_warnings", sa.JSON()),
        sa.Column("activated_at", sa.DateTime(timezone=True)), sa.Column("review_channel", sa.String(10)),
        sa.Column("rejection_reason", sa.String(500)), sa.Column("purged_at", sa.DateTime(timezone=True)),
        _tenant_fk("family_id", "inland_tariff_families"), _tenant_fk("parent_version_id", "inland_tariff_versions"),
        sa.UniqueConstraint("tenant_id", "family_id", "version_no", name="uq_inland_tariff_versions_version_no"),
        sa.UniqueConstraint("tenant_id", "family_id", "checksum", name="uq_inland_tariff_versions_checksum"),
        sa.CheckConstraint("version_no > 0", name="positive_version_no"),
        sa.CheckConstraint("valid_to IS NULL OR valid_from <= valid_to", name="valid_range"),
        sa.CheckConstraint("created_from <> 'UPLOAD' OR checksum IS NOT NULL", name="upload_checksum"),
        sa.CheckConstraint("created_from <> 'PERCENT_ADJUSTMENT' OR (parent_version_id IS NOT NULL "
                           "AND adjustment_percent IS NOT NULL)", name="adjustment_parent"),
        sa.CheckConstraint("content IS NULL OR length(content) <= 5242880", name="content_size"))
    _index(t, "tenant_id", "family_id")
    # At most one ACTIVE version per family on both dialects (activation must supersede first).
    op.create_index("uq_inland_tariff_versions_one_active", t, ["tenant_id", "family_id"], unique=True,
                    sqlite_where=sa.text(ONE_ACTIVE), postgresql_where=sa.text(ONE_ACTIVE))
    t = "inland_tariff_rows"
    op.create_table(t, *_owned(updated=False), sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("row_key", sa.String(64), nullable=False), sa.Column("place_text", sa.String(255), nullable=False),
        sa.Column("province", sa.String(100)), sa.Column("district", sa.String(100)),
        sa.Column("place_key", sa.String(255), nullable=False),
        sa.Column("port_location_id", sa.Uuid(), sa.ForeignKey("locations.id"), nullable=False),
        sa.Column("port_text", sa.String(255), nullable=False),
        sa.Column("equipment_type_id", sa.Uuid(), sa.ForeignKey("equipment_types.id"), nullable=False),
        sa.Column("weight_max_kg", sa.Numeric(18, 3)), sa.Column("amount", sa.Numeric(18, 6)),
        sa.Column("amount_text", sa.String(50)), sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("basis", _enum("inland_basis", "PER_CONTAINER", "PER_TRIP"), nullable=False),
        sa.Column("sheet_name", sa.String(100)), sa.Column("cell_ref", sa.String(20)), sa.Column("row_issues", sa.JSON()),
        _tenant_fk("version_id", "inland_tariff_versions"),
        sa.UniqueConstraint("tenant_id", "version_id", "row_key", name="uq_inland_tariff_rows_row_key"),
        sa.CheckConstraint("amount IS NULL OR amount > 0", name="positive_amount"),
        sa.CheckConstraint("amount IS NOT NULL OR amount_text IS NOT NULL", name="amount_source"),
        sa.CheckConstraint("weight_max_kg IS NULL OR weight_max_kg > 0", name="positive_weight"))
    _index(t, "tenant_id", "version_id")
    op.create_index("ix_inland_tariff_rows_lookup", t, ["tenant_id", "version_id", "port_location_id", "equipment_type_id"])
    t = "service_fees"
    op.create_table(t, *_owned(), sa.Column("code", _enum("service_fee_code", "EXPORT_CUSTOMS_CLEARANCE"), nullable=False),
        sa.Column("port_location_id", sa.Uuid(), sa.ForeignKey("locations.id")),
        sa.Column("amount", sa.Numeric(18, 6), nullable=False), sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("basis", _enum("service_fee_basis", "PER_SHIPMENT"), nullable=False, server_default="PER_SHIPMENT"),
        sa.Column("valid_from", sa.Date(), nullable=False), sa.Column("valid_to", sa.Date()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.CheckConstraint("amount > 0", name="positive_amount"),
        sa.CheckConstraint("valid_to IS NULL OR valid_from <= valid_to", name="valid_range"))
    _index(t, "tenant_id")
    op.create_index("ix_service_fees_lookup", t, ["tenant_id", "code", "is_active"])


def downgrade():
    if not op.get_context().as_sql:
        for query, what in (("SELECT 1 FROM inland_tariff_versions WHERE status = 'ACTIVE'", "an inland tariff version is ACTIVE"),
                            ("SELECT 1 FROM service_fees WHERE is_active = TRUE", "a service fee is active")):
            if op.get_bind().execute(sa.text(query + " LIMIT 1")).first():
                raise RuntimeError(f"Cannot downgrade while {what}")
    for table in ("service_fees", "inland_tariff_rows", "inland_tariff_versions", "inland_tariff_families"):
        op.drop_table(table)
    # Native DROP COLUMN on PostgreSQL and SQLite >= 3.35; never rebuild `tenants`.
    op.execute("ALTER TABLE tenants DROP COLUMN inland_fees_vat_display")
