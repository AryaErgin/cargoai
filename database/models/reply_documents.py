from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, Integer, JSON, LargeBinary, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, Timestamps, TenantOwned, UTCDateTime, UUIDPrimaryKey, owned, tenant_fk
from database.models.enums import enumeration


class CarrierReplyDocument(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    __tablename__ = "carrier_reply_documents"
    __table_args__ = (*owned(), tenant_fk("reply_message_id", "carrier_reply_messages"),
                      UniqueConstraint("tenant_id", "reply_message_id", "checksum", name="uq_reply_document_checksum"),
                      CheckConstraint("size_bytes >= 0", name="nonnegative_size"))
    reply_message_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    kind: Mapped[str] = mapped_column(enumeration("document_kind", "XLSX", "PDF", "IMAGE", "UNSUPPORTED"))
    original_filename: Mapped[str | None] = mapped_column(String(255))
    sniffed_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(Integer)
    checksum: Mapped[str] = mapped_column(String(64))
    content: Mapped[bytes | None] = mapped_column(LargeBinary)
    parse_status: Mapped[str] = mapped_column(enumeration("document_parse_status", "PENDING", "PARSED", "NO_TEXT_LAYER", "REJECTED", "FAILED"))
    parse_error_code: Mapped[str | None] = mapped_column(String(100))
    page_count: Mapped[int | None] = mapped_column(Integer)
    sheet_count: Mapped[int | None] = mapped_column(Integer)
    parsed_text: Mapped[str | None] = mapped_column(Text)
    column_mapping: Mapped[dict | None] = mapped_column(JSON)
    transcript_boxes: Mapped[list | None] = mapped_column(JSON)
    parse_issues: Mapped[list | None] = mapped_column(JSON)
    purged_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class QuoteLineSource(UUIDPrimaryKey, TenantOwned, Timestamps, Base):
    __tablename__ = "quote_line_sources"
    __table_args__ = (*owned(), tenant_fk("quote_line_id", "carrier_quote_lines"),
                      tenant_fk("reply_message_id", "carrier_reply_messages"), tenant_fk("document_id", "carrier_reply_documents"),
                      UniqueConstraint("tenant_id", "quote_line_id", name="uq_line_source_quote_line"))
    quote_line_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    source_kind: Mapped[str] = mapped_column(enumeration("line_source_kind", "MESSAGE_TEXT", "SHEET_CELL", "PDF_TEXT", "IMAGE_REGION", "MANUAL"))
    reply_message_id: Mapped[UUID | None] = mapped_column(Uuid)
    document_id: Mapped[UUID | None] = mapped_column(Uuid)
    char_start: Mapped[int | None] = mapped_column(Integer)
    char_end: Mapped[int | None] = mapped_column(Integer)
    sheet_name: Mapped[str | None] = mapped_column(String(100))
    cell_ref: Mapped[str | None] = mapped_column(String(20))
    page_no: Mapped[int | None] = mapped_column(Integer)
    bbox: Mapped[list | None] = mapped_column(JSON)
    locator: Mapped[str] = mapped_column(enumeration("source_locator", "EXACT", "LLM_HINT", "NOT_FOUND"))
