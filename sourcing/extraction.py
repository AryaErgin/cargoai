"""Prepare, extract without a database transaction, then atomically record the result."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping, Protocol
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select

from database.models import EquipmentType, ExtractionCorrection, Location
from database.repositories import carrier_reply_repository as repo
from database.repositories.sourcing_repository import get_carrier_rfq, get_quote_request
from sourcing import config
from sourcing.events import record_event
from sourcing.llm_budget import charge_llm_call
from sourcing.exceptions import CarrierExtractionError, InvalidTransition, SourcingNotFound
from sourcing.extraction_validation import validate_quote
from sourcing.quote_contract import ExtractedReply, from_extraction
from sourcing.provenance import line_source, register_message_line
from sourcing.service import _now, command


@dataclass(frozen=True)
class ExtractionInput:
    quote_id: UUID
    attempt_no: int
    reply_text: str
    context: Mapping[str, str | None]


class CarrierQuoteExtractor(Protocol):
    name: str
    model: str
    def extract(self, item: ExtractionInput) -> dict: ...


class StaleExtraction(InvalidTransition):
    code = "STALE_EXTRACTION"


class MessagePurged(InvalidTransition):
    code = "MESSAGE_PURGED"


class ExtractionLimit(InvalidTransition):
    code = "EXTRACTION_LIMIT"


def _locked_input(session, tenant_id, quote_id):
    quote = repo.get_carrier_quote(session, tenant_id, quote_id, for_update=True)
    if quote is None:
        raise SourcingNotFound()
    if not quote.reply_message_id:
        raise InvalidTransition("Extraction requires a carrier reply")
    message = repo.get_reply_message(session, tenant_id, quote.reply_message_id)
    if message.purged_at or not message.reply_text:
        raise MessagePurged("The reply text is no longer available")
    if message.match_status != "MATCHED" or quote.status not in {"PENDING_EXTRACTION", "EXTRACTION_FAILED", "NEEDS_REVIEW"}:
        raise InvalidTransition("Extraction requires a matched reply with an open quote")
    return quote, message


@command
def prepare_extraction(session, tenant_id, quote_id, *, replace_reviewed=False, channel="CLI"):
    quote, message = _locked_input(session, tenant_id, quote_id)
    if quote.extraction_attempts >= config.max_extractions():
        raise ExtractionLimit("Extraction attempt limit reached")
    rfq = get_carrier_rfq(session, tenant_id, quote.carrier_rfq_id)
    request = get_quote_request(session, tenant_id, rfq.quote_request_id)
    origin = session.get(Location, request.origin_location_id)
    destination = session.get(Location, request.destination_location_id)
    equipment = session.get(EquipmentType, request.equipment_type_id)
    context = {"origin_name": origin.name, "origin_locode": origin.un_locode,
               "destination_name": destination.name, "destination_locode": destination.un_locode,
               "equipment_code": equipment.canonical_code, "requested_currency": request.requested_currency}
    # `command` locked the tenant first and the quote second; the budget lock re-uses the tenant lock.
    charge_llm_call(session, tenant_id, "REPLY_EXTRACTION", channel)
    quote.extraction_attempts += 1
    record_event(session, tenant_id, "CARRIER_QUOTE", quote.id, "EXTRACTION_STARTED", channel,
                 details={"attempt_no": quote.extraction_attempts, "rfq_id": str(rfq.id),
                          "replace_reviewed": replace_reviewed})
    return ExtractionInput(quote.id, quote.extraction_attempts, message.reply_text, MappingProxyType(context))


def _replace_extracted_lines(session, tenant_id, quote, new_lines, rows, replace_reviewed):
    # A reviewed extracted line already represents its source offer. Match occurrences once so identical
    # labels on separately evidenced alternatives can still coexist.
    reviewed = []
    for row in rows:
        if row.line_source != "EXTRACTED":
            continue
        source = line_source(session, tenant_id, row.id)
        if source and source.document_id:
            continue
        if row.status == "PROPOSED" or replace_reviewed:
            if source:
                session.delete(source)
            for correction in session.scalars(select(ExtractionCorrection).where(
                    ExtractionCorrection.tenant_id == tenant_id, ExtractionCorrection.quote_line_id == row.id)):
                correction.quote_line_id = None
            session.flush()
            session.delete(row)
        else:
            reviewed.append(row)
    session.flush()
    next_no = repo.next_line_no(session, tenant_id, quote.id)
    equipment_ids = dict(session.execute(select(EquipmentType.canonical_code, EquipmentType.id)).all())
    message = repo.get_reply_message(session, tenant_id, quote.reply_message_id)
    for item in new_lines:
        existing = next((row for row in reviewed if
                         (row.evidence == item.evidence and row.charge_type_code == item.charge_code)
                         or (row.raw_label == item.raw_label and (not row.evidence or row.evidence == item.evidence))), None)
        if existing:
            reviewed.remove(existing)
            continue
        line = repo.create_quote_line(session, tenant_id, carrier_quote_id=quote.id, line_no=next_no,
            line_source="EXTRACTED", raw_label=item.raw_label, amount_text=item.amount_text,
            charge_type_code=item.charge_code, component=None if item.component == "UNKNOWN" else item.component,
            currency=item.currency, basis=item.basis, equipment_code_text=item.equipment_code,
            equipment_type_id=equipment_ids.get(item.equipment_code) if item.equipment_code != "OTHER" else None,
            quoted_pol_text=item.quoted_pol_text, quoted_pod_text=item.quoted_pod_text,
            evidence=item.evidence, all_in=item.all_in)
        register_message_line(session, tenant_id, line, message)
        next_no += 1


# Correction field name -> quote columns it covers (see sourcing.corrections.QUOTE_FIELDS).
_TERM_FIELDS = {"valid_from": ("valid_from",), "valid_to": ("valid_to",),
                "transit": ("transit_days_min", "transit_days_max"), "free_time": ("free_time_text",)}


def _same(a, b):
    if isinstance(a, str) and isinstance(b, str):
        return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()
    return a == b


def _merge_terms(session, tenant_id, quote, parsed):
    """Apply re-extracted terms column by column without losing earlier values.

    A value the new extraction does not return keeps the current one (from a document, an earlier extraction
    or the operator). A term the operator corrected is never overwritten. Any other non-empty value that the
    new extraction changes is replaced. Both cases are returned so validation raises an ACK."""
    corrected = set(session.scalars(select(ExtractionCorrection.field).where(
        ExtractionCorrection.tenant_id == tenant_id, ExtractionCorrection.carrier_quote_id == quote.id,
        ExtractionCorrection.quote_line_id.is_(None))))
    differ = []
    for field, columns in _TERM_FIELDS.items():
        changed = [column for column in columns if getattr(parsed, column) is not None
                   and not _same(getattr(parsed, column), getattr(quote, column))]
        if not changed:
            continue
        if field in corrected:
            differ.append({"field": field, "resolution": "KEPT_OPERATOR_VALUE"})
            continue
        if any(getattr(quote, column) is not None for column in changed):
            differ.append({"field": field, "resolution": "REPLACED"})
        for column in changed:
            setattr(quote, column, getattr(parsed, column))
    return differ


@command
def record_extraction(session, tenant_id, quote_id, attempt_no, *, model, raw=None, error_code=None,
                      channel="CLI", now=None):
    quote, message = _locked_input(session, tenant_id, quote_id)
    if attempt_no != quote.extraction_attempts:
        raise StaleExtraction("A newer extraction already started")
    started = repo.open_extraction_attempt(session, tenant_id, quote_id, attempt_no)
    if not started or started["rfq_id"] != str(quote.carrier_rfq_id):
        raise StaleExtraction("Extraction has already finished or its RFQ changed")
    now = _now(now)
    rows = repo.list_quote_lines(session, tenant_id, quote.id)
    if error_code is None:
        try:
            parsed = from_extraction(ExtractedReply.model_validate(raw))
        except ValidationError:
            error_code = "SCHEMA_MISMATCH"
    quote.extraction_model = model
    quote.extracted_at = now
    quote.extraction_error_code = CarrierExtractionError(error_code).code if error_code else None
    if error_code:
        quote.status = "NEEDS_REVIEW" if rows else "EXTRACTION_FAILED"
        record_event(session, tenant_id, "CARRIER_QUOTE", quote.id, "EXTRACTION_FAILED", channel,
                     details={"attempt_no": attempt_no, "code": quote.extraction_error_code})
    else:
        for field in ("declined", "decline_reason", "notes"):
            setattr(quote, field, getattr(parsed, field))
        differ = _merge_terms(session, tenant_id, quote, parsed)
        _replace_extracted_lines(session, tenant_id, quote, parsed.lines, rows, started["replace_reviewed"])
        document_lines = (quote.extraction_raw or {}).get("document_lines", {})
        quote.extraction_raw = {**parsed.model_dump(mode="json"), **({"document_lines": document_lines} if document_lines else {}),
                                **({"terms_differ": differ} if differ else {})}
        quote.extraction_schema_version = "carrier_reply_v1"
        quote.acknowledged_warnings = []
        remaining = repo.list_quote_lines(session, tenant_id, quote.id)
        has_reviewed = any(row.line_source == "MANUAL" or row.status == "ACCEPTED" for row in remaining)
        quote.status = "DECLINED" if quote.declined and not has_reviewed else "NEEDS_REVIEW"
        validate_quote(session, tenant_id, quote, now=now)
        record_event(session, tenant_id, "CARRIER_QUOTE", quote.id, "EXTRACTED", channel,
                     details={"attempt_no": attempt_no, "line_count": len(remaining)})
    return {"quote_id": str(quote.id), "status": quote.status, "attempt_no": attempt_no,
            "error_code": quote.extraction_error_code}


def run_extraction(session_factory, tenant_id, quote_id, extractor, *, replace_reviewed=False, channel="CLI", now=None):
    with session_factory() as session:
        item = prepare_extraction(session, tenant_id, quote_id, replace_reviewed=replace_reviewed, channel=channel)
        session.commit()

    error_code = raw = None
    try:
        raw = extractor.extract(item)
    except CarrierExtractionError as error:
        error_code = error.code
    except TimeoutError:
        error_code = "LLM_TIMEOUT"
    except Exception:
        error_code = "LLM_ERROR"

    with session_factory() as session:
        result = record_extraction(session, tenant_id, quote_id, item.attempt_no, model=extractor.model,
                                   raw=raw, error_code=error_code, channel=channel, now=now)
        session.commit()
    if result["error_code"]:
        raise CarrierExtractionError(result["error_code"])
    return result
