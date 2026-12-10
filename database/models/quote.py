from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (Boolean, CheckConstraint, Date, ForeignKey, ForeignKeyConstraint, Index, Integer, JSON,
                        Numeric, String, Text, Uuid)
from sqlalchemy.orm import Mapped, mapped_column, synonym

from database.base import Base, UUIDPrimaryKey, TenantOwned, Timestamps, CreatedAt, UTCDateTime, owned, tenant_fk
from database.models.enums import RATE_MODE, QUOTE_KIND, QUOTE_STATUS, COMMERCIAL_TYPE, CUSTOMER_ROLE, SOURCING_STATUS


class QuoteRequest(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    __tablename__ = "quote_requests"
    __table_args__ = (*owned(), tenant_fk("customer_id", "customers"),
                      ForeignKeyConstraint(["tenant_id", "selected_carrier_quote_id"],
                                           ["carrier_quotes.tenant_id", "carrier_quotes.id"],
                                           name="fk_selected_carrier_quote_id_carrier_quotes_tenant", use_alter=True),
                      CheckConstraint("container_count IS NULL OR container_count > 0", name="positive_container_count"),
                      CheckConstraint("gross_weight_kg IS NULL OR gross_weight_kg > 0", name="positive_gross_weight"),
                      Index("ix_quote_requests_fingerprint", "tenant_id", "request_fingerprint"))
    customer_id: Mapped[UUID | None] = mapped_column(Uuid)
    selected_carrier_quote_id: Mapped[UUID | None] = mapped_column(Uuid)
    selected_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    source_text: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str | None] = mapped_column(RATE_MODE)
    # Reviewed, structured shipment facts (carrier sourcing). Nullable so legacy rows stay valid.
    origin_location_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("locations.id"))
    destination_location_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("locations.id"))
    equipment_type_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("equipment_types.id"))
    container_count: Mapped[int | None] = mapped_column(Integer)
    effective_date: Mapped[date | None] = mapped_column(Date)
    requested_currency: Mapped[str | None] = mapped_column(String(3))
    dangerous_goods: Mapped[bool | None] = mapped_column(Boolean)
    incoterm: Mapped[str | None] = mapped_column(String(50))
    # BUYER/SELLER/UNKNOWN; NULL only on legacy rows created before migration 0007.
    customer_role: Mapped[str | None] = mapped_column(CUSTOMER_ROLE)
    commodity: Mapped[str | None] = mapped_column(String(255))
    # Shipper's pickup address (single line); shared with carriers only when pre-carriage is requested.
    pickup_address: Mapped[str | None] = mapped_column(String(500))
    # Consignee's delivery address (single line, 0013); shared with carriers only when on-carriage is requested.
    delivery_address: Mapped[str | None] = mapped_column(String(500))
    gross_weight_kg: Mapped[Decimal | None] = mapped_column(Numeric(18, 3))
    sourcing_status: Mapped[str] = mapped_column(SOURCING_STATUS, default="NONE", server_default="NONE")
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))


class Quote(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    __tablename__ = "quotes"
    __table_args__ = (*owned(), tenant_fk("quote_request_id", "quote_requests"), tenant_fk("customer_id", "customers"),
        CheckConstraint("quote_valid_from IS NULL OR quote_valid_until IS NULL OR quote_valid_from <= quote_valid_until", name="quote_validity_order"),
        CheckConstraint("commercial_type <> 'CUSTOMER_FIXED' OR customer_id IS NOT NULL", name="customer_fixed_requires_customer"))
    quote_request_id: Mapped[UUID | None] = mapped_column(Uuid)
    customer_id: Mapped[UUID | None] = mapped_column(Uuid)
    currency: Mapped[str] = mapped_column(String(3))
    commercial_type: Mapped[str] = mapped_column(COMMERCIAL_TYPE, default="SPOT", server_default="SPOT")
    # DOOR_TO_DOOR quotes (0013) keep their component/source snapshot in calculation_json.
    quote_kind: Mapped[str] = mapped_column(QUOTE_KIND, default="PORT_TO_PORT", server_default="PORT_TO_PORT")
    buy_total: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    sell_total: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    margin_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    margin_percent: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    status: Mapped[str] = mapped_column(QUOTE_STATUS, default="DRAFT", server_default="DRAFT")
    quote_valid_from: Mapped[date | None] = mapped_column(Date)
    quote_valid_until: Mapped[date | None] = mapped_column(Date)
    # Preserve old ORM callers without maintaining two competing date columns.
    valid_until = synonym("quote_valid_until")
    calculation_json: Mapped[dict | None] = mapped_column(JSON)


class QuoteLine(UUIDPrimaryKey, TenantOwned, CreatedAt, Base):
    __tablename__ = "quote_lines"
    __table_args__ = (*owned(), tenant_fk("quote_id", "quotes"), tenant_fk("rate_id", "rates"),
                      tenant_fk("rate_charge_id", "rate_charges"),
                      CheckConstraint("rate_charge_id IS NULL OR rate_id IS NOT NULL", name="charge_requires_rate"),
                      ForeignKeyConstraint(["tenant_id", "rate_id", "rate_charge_id"],
                                           ["rate_charges.tenant_id", "rate_charges.rate_id", "rate_charges.id"],
                                           name="fk_quote_line_rate_charge_provenance"))
    quote_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    rate_id: Mapped[UUID | None] = mapped_column(Uuid)
    rate_charge_id: Mapped[UUID | None] = mapped_column(Uuid)
    description: Mapped[str] = mapped_column(String(500))
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    unit_amount: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    total_amount: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    currency: Mapped[str] = mapped_column(String(3))
    basis: Mapped[str] = mapped_column(String(100))
    calculation_json: Mapped[dict | None] = mapped_column(JSON)
