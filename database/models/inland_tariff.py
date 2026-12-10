"""Versioned inland haulage tariffs (door-to-door pre-/on-carriage) and forwarder service fees.

Haulage rows are keyed by province/district text + port, not by `Location` rows, so they live outside
`rates` and stay invisible to the ocean rate selector. Every business reference is a composite tenant FK.
"""
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (Boolean, CheckConstraint, Date, ForeignKey, Index, Integer, JSON, LargeBinary, Numeric, String,
                        UniqueConstraint, Uuid, text, true)
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, CreatedAt, TenantOwned, Timestamps, UTCDateTime, UUIDPrimaryKey, owned, tenant_fk
from database.models.enums import (INLAND_BASIS, INLAND_DIRECTION, INLAND_MAPPING_SOURCE, INLAND_VERSION_ORIGIN,
                                   INLAND_VERSION_STATUS, SERVICE_FEE_BASIS, SERVICE_FEE_CODE)

MAX_TARIFF_CONTENT_BYTES = 5 * 1024**2
ONE_ACTIVE = "status = 'ACTIVE'"


class InlandTariffFamily(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    __tablename__ = "inland_tariff_families"
    __table_args__ = (*owned(), tenant_fk("supplier_id", "suppliers"),
                      UniqueConstraint("tenant_id", "name", name="uq_inland_tariff_families_name"))
    name: Mapped[str] = mapped_column(String(255))
    # The trucker; NULL means the forwarder's own fleet.
    supplier_id: Mapped[UUID | None] = mapped_column(Uuid)
    direction: Mapped[str] = mapped_column(INLAND_DIRECTION)
    country_code: Mapped[str] = mapped_column(String(2), default="TR", server_default="TR")
    default_currency: Mapped[str | None] = mapped_column(String(3))
    archived_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class InlandTariffVersion(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    __tablename__ = "inland_tariff_versions"
    __table_args__ = (*owned(), tenant_fk("family_id", "inland_tariff_families"),
                      tenant_fk("parent_version_id", "inland_tariff_versions"),
                      UniqueConstraint("tenant_id", "family_id", "version_no", name="uq_inland_tariff_versions_version_no"),
                      UniqueConstraint("tenant_id", "family_id", "checksum", name="uq_inland_tariff_versions_checksum"),
                      Index("uq_inland_tariff_versions_one_active", "tenant_id", "family_id", unique=True,
                            sqlite_where=text(ONE_ACTIVE), postgresql_where=text(ONE_ACTIVE)),
                      CheckConstraint("version_no > 0", name="positive_version_no"),
                      CheckConstraint("valid_to IS NULL OR valid_from <= valid_to", name="valid_range"),
                      CheckConstraint("created_from <> 'UPLOAD' OR checksum IS NOT NULL", name="upload_checksum"),
                      CheckConstraint("created_from <> 'PERCENT_ADJUSTMENT' OR (parent_version_id IS NOT NULL "
                                      "AND adjustment_percent IS NOT NULL)", name="adjustment_parent"),
                      CheckConstraint(f"content IS NULL OR length(content) <= {MAX_TARIFF_CONTENT_BYTES}",
                                      name="content_size"))
    family_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    version_no: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(INLAND_VERSION_STATUS, default="DRAFT", server_default="DRAFT")
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    created_from: Mapped[str] = mapped_column(INLAND_VERSION_ORIGIN)
    parent_version_id: Mapped[UUID | None] = mapped_column(Uuid)
    adjustment_percent: Mapped[Decimal | None] = mapped_column(Numeric(9, 4))
    adjustment_reason: Mapped[str | None] = mapped_column(String(500))
    content: Mapped[bytes | None] = mapped_column(LargeBinary)  # purgeable (decision 6.C #9)
    checksum: Mapped[str | None] = mapped_column(String(64))
    original_filename: Mapped[str | None] = mapped_column(String(255))
    column_mapping: Mapped[dict | None] = mapped_column(JSON)
    mapping_source: Mapped[str | None] = mapped_column(INLAND_MAPPING_SOURCE)
    header_fingerprint: Mapped[str | None] = mapped_column(String(64))
    vat_included: Mapped[bool | None] = mapped_column(Boolean)
    parse_issues: Mapped[list | None] = mapped_column(JSON)
    diff_summary: Mapped[dict | None] = mapped_column(JSON)
    acknowledged_warnings: Mapped[list[str] | None] = mapped_column(JSON)
    activated_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    review_channel: Mapped[str | None] = mapped_column(String(10))
    rejection_reason: Mapped[str | None] = mapped_column(String(500))
    purged_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class InlandTariffRow(UUIDPrimaryKey, TenantOwned, CreatedAt, Base):
    __tablename__ = "inland_tariff_rows"
    __table_args__ = (*owned(), tenant_fk("version_id", "inland_tariff_versions"),
                      UniqueConstraint("tenant_id", "version_id", "row_key", name="uq_inland_tariff_rows_row_key"),
                      Index("ix_inland_tariff_rows_lookup", "tenant_id", "version_id", "port_location_id", "equipment_type_id"),
                      # An ambiguous amount (`1.250`) is stored unconfirmed: NULL amount, cell text kept (6.C #6).
                      CheckConstraint("amount IS NULL OR amount > 0", name="positive_amount"),
                      CheckConstraint("amount IS NOT NULL OR amount_text IS NOT NULL", name="amount_source"),
                      CheckConstraint("weight_max_kg IS NULL OR weight_max_kg > 0", name="positive_weight"))
    version_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    row_key: Mapped[str] = mapped_column(String(64))
    place_text: Mapped[str] = mapped_column(String(255))
    province: Mapped[str | None] = mapped_column(String(100))
    district: Mapped[str | None] = mapped_column(String(100))
    place_key: Mapped[str] = mapped_column(String(255))
    port_location_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("locations.id"))
    port_text: Mapped[str] = mapped_column(String(255))
    equipment_type_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("equipment_types.id"))
    weight_max_kg: Mapped[Decimal | None] = mapped_column(Numeric(18, 3))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    amount_text: Mapped[str | None] = mapped_column(String(50))
    currency: Mapped[str] = mapped_column(String(3))
    basis: Mapped[str] = mapped_column(INLAND_BASIS)
    sheet_name: Mapped[str | None] = mapped_column(String(100))
    cell_ref: Mapped[str | None] = mapped_column(String(20))
    row_issues: Mapped[list | None] = mapped_column(JSON)


class ServiceFee(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    """Forwarder service fee (export customs clearance now). A change closes the row and creates a new one."""
    __tablename__ = "service_fees"
    __table_args__ = (*owned(), Index("ix_service_fees_lookup", "tenant_id", "code", "is_active"),
                      CheckConstraint("amount > 0", name="positive_amount"),
                      CheckConstraint("valid_to IS NULL OR valid_from <= valid_to", name="valid_range"))
    code: Mapped[str] = mapped_column(SERVICE_FEE_CODE)
    # NULL means every port.
    port_location_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("locations.id"))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    currency: Mapped[str] = mapped_column(String(3))
    basis: Mapped[str] = mapped_column(SERVICE_FEE_BASIS, default="PER_SHIPMENT", server_default="PER_SHIPMENT")
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
