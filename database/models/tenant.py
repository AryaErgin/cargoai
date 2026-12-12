from sqlalchemy import Boolean, CheckConstraint, String, false, true
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, UUIDPrimaryKey, Timestamps
from database.models.enums import CUSTOMER_ROLE, INLAND_FEES_VAT_DISPLAY, TENANT_TYPE


class Tenant(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "tenants"
    quote_presentation: Mapped[str] = mapped_column(String(12), CheckConstraint(
        "quote_presentation IN ('GROUPED', 'TOTAL_ONLY', 'ITEMIZED')", name="quote_presentation"),
        default="GROUPED", server_default="GROUPED")
    name: Mapped[str] = mapped_column(String(255))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    default_currency: Mapped[str] = mapped_column(String(3), default="EUR", server_default="EUR")
    timezone: Mapped[str | None] = mapped_column(String(100))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # RFQ e-mail signature profile; unset lines are omitted (only the company name remains).
    rfq_sender_name: Mapped[str | None] = mapped_column(String(255))
    rfq_sender_email: Mapped[str | None] = mapped_column(String(320))
    rfq_sender_phone: Mapped[str | None] = mapped_column(String(40))
    # Model A preparation (docs/vision.md): only FORWARDER is used today.
    tenant_type: Mapped[str] = mapped_column(TENANT_TYPE, default="FORWARDER", server_default="FORWARDER")
    # Default customer role for new sourcing requests when the operator does not choose one.
    default_customer_role: Mapped[str] = mapped_column(CUSTOMER_ROLE, default="UNKNOWN", server_default="UNKNOWN")
    # Inland haulage and customs service fees: excluded from the customer total with a "KDV hariç" note (4.1 #6).
    inland_fees_vat_display: Mapped[str] = mapped_column(INLAND_FEES_VAT_DISPLAY, default="EXCLUDED_WITH_NOTE",
                                                         server_default="EXCLUDED_WITH_NOTE")
    # Plan Q1: LLM use on tenant content is OFF until the tenant admin consents (host CLI only). The effective
    # state also needs an accepted latest `tenant_llm_consents` row: llm_consent_repository.llm_enabled.
    llm_usage_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
