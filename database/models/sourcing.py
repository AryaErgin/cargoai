"""Carrier sourcing: carrier contacts, lane capabilities and RFQ drafts (phase 1); carrier replies,
structured carrier quotes, staged quote lines and the sourcing audit trail (phase 2a).

Carriers are existing `Supplier` rows. Every business reference is a composite
tenant FK so a cross-tenant link is impossible at the database level.
"""
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (Boolean, CheckConstraint, Date, ForeignKey, ForeignKeyConstraint, Index, Integer, JSON,
                        Numeric, String, Text, UniqueConstraint, Uuid, false, true)
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, CreatedAt, UUIDPrimaryKey, TenantOwned, Timestamps, UTCDateTime, owned, tenant_fk
from database.models.enums import (CARRIER_QUOTE_STATUS, CHARGE_BASIS, CHARGE_COMPONENT, INBOUND_CHANNEL, MATCH_METHOD,
                                   QUOTE_CHANNEL, QUOTE_LINE_SOURCE, QUOTE_LINE_STATUS, RATE_MODE, REPLY_MATCH_STATUS,
                                   RFQ_STATUS)


def _single_target(side):
    present = " + ".join(f"(CASE WHEN {side}_{column} IS NOT NULL THEN 1 ELSE 0 END)"
                         for column in ("location_id", "group_id", "country_code"))
    return CheckConstraint(f"{present} = 1", name=f"single_{side}_target")


class SupplierContact(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    __tablename__ = "supplier_contacts"
    __table_args__ = (*owned(), tenant_fk("supplier_id", "suppliers"),
                      UniqueConstraint("tenant_id", "supplier_id", "email", name="uq_supplier_contacts_supplier_email"),
                      UniqueConstraint("tenant_id", "supplier_id", "id", name="uq_supplier_contacts_provenance"),
                      Index("ix_supplier_contacts_email", "tenant_id", "email"))
    supplier_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    name: Mapped[str | None] = mapped_column(String(255))
    email: Mapped[str] = mapped_column(String(320))
    is_rfq_recipient: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class SupplierLaneCapability(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    """Directional lane a carrier is willing to quote; exactly one target per side."""
    __tablename__ = "supplier_lane_capabilities"
    __table_args__ = (*owned(), tenant_fk("supplier_id", "suppliers"),
                      tenant_fk("origin_group_id", "location_groups"),
                      tenant_fk("destination_group_id", "location_groups"),
                      _single_target("origin"), _single_target("destination"),
                      Index("ix_supplier_lane_capabilities_lookup", "tenant_id", "mode", "is_active"))
    supplier_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    mode: Mapped[str] = mapped_column(RATE_MODE)
    origin_location_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("locations.id"))
    origin_group_id: Mapped[UUID | None] = mapped_column(Uuid)
    origin_country_code: Mapped[str | None] = mapped_column(String(2))
    destination_location_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("locations.id"))
    destination_group_id: Mapped[UUID | None] = mapped_column(Uuid)
    destination_country_code: Mapped[str | None] = mapped_column(String(2))
    # NULL means any supported equipment.
    equipment_type_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("equipment_types.id"))
    priority: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    notes: Mapped[str | None] = mapped_column(Text)


class CarrierRFQ(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    """One reviewable RFQ draft per selected carrier contact. Nothing is sent automatically."""
    __tablename__ = "carrier_rfqs"
    __table_args__ = (*owned(), tenant_fk("quote_request_id", "quote_requests"),
                      tenant_fk("supplier_id", "suppliers"), tenant_fk("supplier_contact_id", "supplier_contacts"),
                      # The contact must belong to the RFQ's supplier, not merely to the tenant.
                      ForeignKeyConstraint(["tenant_id", "supplier_id", "supplier_contact_id"],
                                           ["supplier_contacts.tenant_id", "supplier_contacts.supplier_id",
                                            "supplier_contacts.id"], name="fk_carrier_rfq_contact_provenance"),
                      UniqueConstraint("tenant_id", "reference_code", name="uq_carrier_rfqs_reference_code"),
                      UniqueConstraint("tenant_id", "outbound_message_id", name="uq_carrier_rfqs_outbound_message_id"),
                      UniqueConstraint("tenant_id", "quote_request_id", "supplier_contact_id",
                                       name="uq_carrier_rfqs_request_contact"),
                      # Target of the carrier-quote provenance FK (a quote's supplier is its RFQ's supplier).
                      UniqueConstraint("tenant_id", "supplier_id", "id", name="uq_carrier_rfqs_supplier_provenance"),
                      Index("ix_carrier_rfqs_status", "tenant_id", "status"))
    quote_request_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    supplier_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    supplier_contact_id: Mapped[UUID] = mapped_column(Uuid)
    recipient_email: Mapped[str] = mapped_column(String(320))
    reference_code: Mapped[str] = mapped_column(String(16))
    outbound_message_id: Mapped[str] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    template_version: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(RFQ_STATUS, default="DRAFT", server_default="DRAFT")
    followup_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_followup_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    send_channel: Mapped[str | None] = mapped_column(String(50))
    response_due_at: Mapped[datetime] = mapped_column(UTCDateTime())
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    cancelled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Internal audit of why this carrier was chosen; never exposed to customer routes.
    selection_metadata: Mapped[dict] = mapped_column(JSON)
    # Sorted snapshot of the requested charge components (PICKUP/ORIGIN/FREIGHT/DESTINATION) taken at draft
    # time (0009). NULL on legacy rows: see sourcing.charge_components.legacy_requested_components.
    requested_components: Mapped[list[str] | None] = mapped_column(JSON)
    purged_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


def _nonnegative(*columns, name):
    return CheckConstraint(" AND ".join(f"{column} >= 0" for column in columns), name=name)


class CarrierReplyMessage(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    """E-mail / pasted-text envelope of a carrier reply and its matching result. Holds personal data; purgeable."""
    __tablename__ = "carrier_reply_messages"
    __table_args__ = (*owned(), tenant_fk("source_document_id", "source_documents"),
                      tenant_fk("carrier_rfq_id", "carrier_rfqs"), tenant_fk("supplier_id", "suppliers"),
                      # A matched message's supplier must be its RFQ's supplier.
                      ForeignKeyConstraint(["tenant_id", "supplier_id", "carrier_rfq_id"],
                                           ["carrier_rfqs.tenant_id", "carrier_rfqs.supplier_id", "carrier_rfqs.id"],
                                           name="fk_carrier_reply_message_rfq_provenance"),
                      CheckConstraint("match_status <> 'MATCHED' OR carrier_rfq_id IS NOT NULL",
                                      name="matched_requires_rfq"),
                      UniqueConstraint("tenant_id", "checksum", name="uq_carrier_reply_messages_checksum"),
                      _nonnegative("raw_size_bytes", "attachments_ignored", name="nonnegative_sizes"),
                      # Message-ID may be absent, so its uniqueness is enforced by the service under the tenant lock.
                      Index("ix_carrier_reply_messages_message_id", "tenant_id", "message_id"),
                      Index("ix_carrier_reply_messages_match_status", "tenant_id", "match_status"))
    source_document_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    channel: Mapped[str] = mapped_column(INBOUND_CHANNEL)
    message_id: Mapped[str | None] = mapped_column(String(998))
    in_reply_to: Mapped[str | None] = mapped_column(String(998))
    references_header: Mapped[str | None] = mapped_column(Text)
    from_address: Mapped[str | None] = mapped_column(String(320))
    from_display_name: Mapped[str | None] = mapped_column(String(255))
    subject: Mapped[str | None] = mapped_column(Text)
    body_text: Mapped[str | None] = mapped_column(Text)
    reply_text: Mapped[str | None] = mapped_column(Text)
    checksum: Mapped[str] = mapped_column(String(64))
    raw_size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    attachments_ignored: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    received_at: Mapped[datetime] = mapped_column(UTCDateTime())
    match_status: Mapped[str] = mapped_column(REPLY_MATCH_STATUS)
    match_method: Mapped[str | None] = mapped_column(MATCH_METHOD)
    carrier_rfq_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    supplier_id: Mapped[UUID | None] = mapped_column(Uuid)
    # Codes, counts and candidate RFQ ids only; never addresses or body text.
    match_evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    match_warnings: Mapped[list[str]] = mapped_column(JSON, default=list)
    ignored_reason: Mapped[str | None] = mapped_column(Text)
    purged_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class CarrierQuote(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    """Channel-agnostic structured carrier offer (Model A-ready); never read by pricing."""
    __tablename__ = "carrier_quotes"
    __table_args__ = (*owned(), tenant_fk("carrier_rfq_id", "carrier_rfqs"), tenant_fk("supplier_id", "suppliers"),
                      tenant_fk("reply_message_id", "carrier_reply_messages"),
                      tenant_fk("source_document_id", "source_documents"),
                      tenant_fk("created_rate_sheet_id", "rate_sheets"),
                      # The supplier must be the RFQ's supplier, not merely a supplier of the tenant.
                      ForeignKeyConstraint(["tenant_id", "supplier_id", "carrier_rfq_id"],
                                           ["carrier_rfqs.tenant_id", "carrier_rfqs.supplier_id", "carrier_rfqs.id"],
                                           name="fk_carrier_quote_rfq_provenance"),
                      UniqueConstraint("tenant_id", "reply_message_id", name="uq_carrier_quotes_reply_message"),
                      UniqueConstraint("tenant_id", "created_rate_sheet_id", name="uq_carrier_quotes_created_rate_sheet"),
                      CheckConstraint("submission_channel NOT IN ('EMAIL', 'MESSAGING') OR reply_message_id IS NOT NULL",
                                      name="email_requires_message"),
                      CheckConstraint("valid_from IS NULL OR valid_to IS NULL OR valid_from <= valid_to",
                                      name="validity_order"),
                      CheckConstraint("transit_days_min IS NULL OR transit_days_min >= 0", name="nonnegative_transit_min"),
                      CheckConstraint("transit_days_max IS NULL OR transit_days_max >= 0", name="nonnegative_transit_max"),
                      CheckConstraint("transit_days_min IS NULL OR transit_days_max IS NULL "
                                      "OR transit_days_min <= transit_days_max", name="transit_order"),
                      _nonnegative("extraction_attempts", name="nonnegative_extraction_attempts"),
                      Index("ix_carrier_quotes_status", "tenant_id", "status"))
    carrier_rfq_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    supplier_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    submission_channel: Mapped[str] = mapped_column(QUOTE_CHANNEL)
    reply_message_id: Mapped[UUID | None] = mapped_column(Uuid)
    source_document_id: Mapped[UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(CARRIER_QUOTE_STATUS, default="PENDING_EXTRACTION",
                                        server_default="PENDING_EXTRACTION")
    declined: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    decline_reason: Mapped[str | None] = mapped_column(Text)
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    transit_days_min: Mapped[int | None] = mapped_column(Integer)
    transit_days_max: Mapped[int | None] = mapped_column(Integer)
    free_time_text: Mapped[str | None] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text)
    # Optimistic token for the out-of-transaction LLM call and the per-quote cost cap.
    extraction_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    extraction_model: Mapped[str | None] = mapped_column(String(100))
    extraction_schema_version: Mapped[str | None] = mapped_column(String(50))
    extracted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    extraction_raw: Mapped[dict | None] = mapped_column(JSON)  # purgeable
    extraction_error_code: Mapped[str | None] = mapped_column(String(50))
    validation_issues: Mapped[list | None] = mapped_column(JSON)
    acknowledged_warnings: Mapped[list[str] | None] = mapped_column(JSON)
    approved_rate_priority: Mapped[int | None] = mapped_column(Integer)
    created_rate_sheet_id: Mapped[UUID | None] = mapped_column(Uuid)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    review_channel: Mapped[str | None] = mapped_column(String(10))  # CLI / API
    rejection_reason: Mapped[str | None] = mapped_column(Text)


class CarrierQuoteLine(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    """Staged price line of a carrier quote; never read by pricing until approved into rate charges."""
    __tablename__ = "carrier_quote_lines"
    __table_args__ = (*owned(), tenant_fk("carrier_quote_id", "carrier_quotes"), tenant_fk("created_rate_id", "rates"),
                      CheckConstraint("created_rate_charge_id IS NULL OR created_rate_id IS NOT NULL",
                                      name="charge_requires_rate"),
                      ForeignKeyConstraint(["tenant_id", "created_rate_id", "created_rate_charge_id"],
                                           ["rate_charges.tenant_id", "rate_charges.rate_id", "rate_charges.id"],
                                           name="fk_carrier_quote_line_rate_charge_provenance"),
                      UniqueConstraint("tenant_id", "carrier_quote_id", "line_no", name="uq_carrier_quote_lines_line_no"),
                      CheckConstraint("line_no >= 1", name="positive_line_no"))
    carrier_quote_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    line_no: Mapped[int] = mapped_column(Integer)
    line_source: Mapped[str] = mapped_column(QUOTE_LINE_SOURCE)
    raw_label: Mapped[str] = mapped_column(String(255))
    charge_type_code: Mapped[str | None] = mapped_column(String(100))
    component: Mapped[str | None] = mapped_column(CHARGE_COMPONENT)
    amount_text: Mapped[str] = mapped_column(String(50))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    currency: Mapped[str | None] = mapped_column(String(3))
    # The service allows PER_CONTAINER, PER_SHIPMENT and FLAT only.
    basis: Mapped[str | None] = mapped_column(CHARGE_BASIS)
    equipment_type_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("equipment_types.id"))
    equipment_code_text: Mapped[str | None] = mapped_column(String(20))
    all_in: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    mandatory: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    quoted_pol_text: Mapped[str | None] = mapped_column(String(255))
    quoted_pod_text: Mapped[str | None] = mapped_column(String(255))
    evidence: Mapped[str | None] = mapped_column(Text)  # purgeable
    status: Mapped[str] = mapped_column(QUOTE_LINE_STATUS, default="PROPOSED", server_default="PROPOSED")
    validation_issues: Mapped[list | None] = mapped_column(JSON)
    created_rate_id: Mapped[UUID | None] = mapped_column(Uuid)
    created_rate_charge_id: Mapped[UUID | None] = mapped_column(Uuid)


class SourcingEvent(UUIDPrimaryKey, TenantOwned, CreatedAt, Base):
    """Append-only sourcing audit. `details` holds codes, ids, counts (and, for LINE_EDITED, old/new
    amount, currency and basis); never e-mail text, addresses or names."""
    __tablename__ = "sourcing_events"
    __table_args__ = (*owned(), Index("ix_sourcing_events_entity", "tenant_id", "entity_type", "entity_id"))
    entity_type: Mapped[str] = mapped_column(String(30))
    entity_id: Mapped[UUID | None] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(String(50))
    channel: Mapped[str] = mapped_column(String(10))  # CLI / API
    details: Mapped[dict] = mapped_column(JSON, default=dict)
