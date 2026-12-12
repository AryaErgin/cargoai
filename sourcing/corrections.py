"""Record changed review fields while the enclosing review command owns the transaction."""
from datetime import date
from decimal import Decimal
from typing import Literal
from sqlalchemy import select

from database.models import ExtractionCorrection
from database.models.reply_documents import QuoteLineSource
from sourcing.exceptions import InvalidSourcingRequest

ReasonCode = Literal["EXTRACTION_ERROR", "CARRIER_CLARIFIED", "OPERATOR_CHOICE", "MISSED_LINE", "OTHER"]
LINE_FIELDS = {"amount": "amount_text", "currency": "currency", "basis": "basis", "charge_code": "charge_type_code",
               "component": "component", "equipment": "equipment_code_text", "mandatory": "mandatory",
               "status": "status", "quoted_pol": "quoted_pol_text", "quoted_pod": "quoted_pod_text"}
QUOTE_FIELDS = ("valid_from", "valid_to", "transit", "free_time")
RAW_NAMES = {"amount": "amount_text", "equipment": "equipment_code", "quoted_pol": "quoted_pol_text",
             "quoted_pod": "quoted_pod_text", "free_time": "free_time_text"}


def _text(value):
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return str(value).lower()
    return str(value) if value is not None else None


def _transit(low, high):
    if low is None and high is None:
        return None
    return f"{low if low is not None else ''}..{high if high is not None else ''}"


def quote_values(quote):
    return {"valid_from": _text(quote.valid_from), "valid_to": _text(quote.valid_to),
            "transit": _transit(quote.transit_days_min, quote.transit_days_max), "free_time": quote.free_time_text}


def line_values(line):
    values = {field: _text(getattr(line, name)) for field, name in LINE_FIELDS.items()}
    if line.amount is not None and line.amount_text:
        from sourcing.amount_text import AMBIGUOUS, parse_amount_text
        if parse_amount_text(line.amount_text) == AMBIGUOUS:
            values["amount"] = _text(line.amount)
    return values


def source_kind(session, tenant_id, line):
    if not line:
        return "MESSAGE_TEXT"
    kind = session.scalar(select(QuoteLineSource.source_kind).where(QuoteLineSource.tenant_id == tenant_id,
                                                                    QuoteLineSource.quote_line_id == line.id))
    return kind or ("MANUAL" if line.line_source == "MANUAL" else "MESSAGE_TEXT")


def original_values(quote, line):
    raw = quote.extraction_raw or {}
    if not line:
        return {**raw, "transit": _transit(raw.get("transit_days_min"), raw.get("transit_days_max"))}
    if line.line_source != "EXTRACTED":
        return {}
    document = raw.get("document_lines", {}).get(str(line.id), {})
    if document:
        return document.get("fields") or {}
    # A retry may retain reviewed rows from a previous response. Never guess another row's original values.
    hits = [row for row in raw.get("lines", []) if row.get("evidence") == line.evidence and row.get("raw_label") == line.raw_label]
    return hits[0] if len(hits) == 1 else {}


def record_changes(session, tenant_id, quote, line, before, after, *, reason_code, reason_text, channel, added=False,
                   confirm=()):
    """Write one correction per changed field. Fields in `confirm` are written even when unchanged: an explicit
    operator confirmation (before == after), which validation reads but accuracy metrics do not count."""
    changes = [field for field in after if before.get(field) != after[field] or field in confirm]
    if not changes:
        return
    if not reason_code and line and line.line_source == "EXTRACTED":
        raise InvalidSourcingRequest("A reason_code is required to edit an extracted line")
    reason_code = reason_code or ("MISSED_LINE" if added else "OPERATOR_CHOICE")
    kind, raw = source_kind(session, tenant_id, line), original_values(quote, line)
    document = ((quote.extraction_raw or {}).get("document_lines", {}).get(str(line.id), {}) if line else {})
    for field in changes:
        session.add(ExtractionCorrection(tenant_id=tenant_id, carrier_quote_id=quote.id, quote_line_id=line.id if line else None,
            field=field, before_value=before.get(field), after_value=after[field],
            extracted_value=_text(raw.get(RAW_NAMES.get(field, field))), reason_code=reason_code, reason_text=reason_text,
            source_kind=kind, extraction_model=document.get("model") or quote.extraction_model,
            schema_version=document.get("schema_version") or quote.extraction_schema_version, channel=channel))
