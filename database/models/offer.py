"""Tenant-scoped customer quotation drafts and operator correction history."""
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, JSON, String, Text, Uuid, false
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, CreatedAt, TenantOwned, UUIDPrimaryKey, owned, tenant_fk
from database.models.enums import CUSTOMER_DRAFT_KIND


class CustomerQuotationDraft(UUIDPrimaryKey, TenantOwned, CreatedAt, Base):
    __tablename__ = "customer_quotation_drafts"
    __table_args__ = (*owned(), tenant_fk("quote_request_id", "quote_requests"), tenant_fk("carrier_quote_id", "carrier_quotes"),
                      tenant_fk("quote_id", "quotes"),
                      CheckConstraint("draft_kind <> 'CARRIER_OFFER' OR carrier_quote_id IS NOT NULL",
                                      name="offer_requires_carrier_quote"))
    quote_request_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    # CARRIER_OFFER drafts come from one selected carrier offer; DOOR_TO_DOOR drafts (0013) may be assembled
    # from stored tariffs only, so they have no carrier quote.
    draft_kind: Mapped[str] = mapped_column(CUSTOMER_DRAFT_KIND, default="CARRIER_OFFER", server_default="CARRIER_OFFER")
    carrier_quote_id: Mapped[UUID | None] = mapped_column(Uuid)
    quote_id: Mapped[UUID] = mapped_column(Uuid)
    language: Mapped[str] = mapped_column(String(2))
    template_version: Mapped[str] = mapped_column(String(50))
    show_carrier_name: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    acknowledged_warnings: Mapped[list[str]] = mapped_column(JSON)


class ExtractionCorrection(UUIDPrimaryKey, TenantOwned, CreatedAt, Base):
    __tablename__ = "extraction_corrections"
    __table_args__ = (*owned(), tenant_fk("carrier_quote_id", "carrier_quotes"), tenant_fk("quote_line_id", "carrier_quote_lines"))
    carrier_quote_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    quote_line_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    field: Mapped[str] = mapped_column(String(32))
    before_value: Mapped[str | None] = mapped_column(Text)
    after_value: Mapped[str | None] = mapped_column(Text)
    extracted_value: Mapped[str | None] = mapped_column(Text)
    reason_code: Mapped[str] = mapped_column(String(32))
    reason_text: Mapped[str | None] = mapped_column(String(500))
    source_kind: Mapped[str] = mapped_column(String(32))
    extraction_model: Mapped[str | None] = mapped_column(String(100))
    schema_version: Mapped[str | None] = mapped_column(String(50))
    channel: Mapped[str] = mapped_column(String(10))
