"""Per-tenant consent to send tenant content to an LLM provider (plan Q1: off by default).

Append-only: every enable or disable appends a row; `tenants.llm_usage_enabled` mirrors the latest row. The
admin name, title and evidence reference are accountability evidence: never returned to the browser and never
written to log lines.
"""
from sqlalchemy import Boolean, CheckConstraint, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, CreatedAt, TenantOwned, UUIDPrimaryKey, owned

CONSENT_CHANNELS = ("CLI", "SEED")


def _in(column, values):
    return column + " IN (" + ", ".join(f"'{value}'" for value in values) + ")"


class TenantLlmConsent(UUIDPrimaryKey, TenantOwned, CreatedAt, Base):
    __tablename__ = "tenant_llm_consents"
    __table_args__ = (*owned(), UniqueConstraint("tenant_id", "sequence_no", name="uq_tenant_llm_consents_sequence"),
                      CheckConstraint(_in("channel", CONSENT_CHANNELS), name="channel"))
    # max+1 under the tenant row lock, so "latest" never depends on timestamp order.
    sequence_no: Mapped[int] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean)
    channel: Mapped[str] = mapped_column(String(8))
    admin_name: Mapped[str] = mapped_column(String(200))
    admin_title: Mapped[str | None] = mapped_column(String(100))
    evidence_ref: Mapped[str | None] = mapped_column(String(200))
    consent_version: Mapped[str] = mapped_column(String(32))
    # Hex SHA-256 of the exact consent text shown; OFF rows record the version in force.
    consent_text_sha256: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(String(500))
