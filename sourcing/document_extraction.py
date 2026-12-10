"""Parse one operator-selected attachment. Provider calls take place between committed transactions."""
from dataclasses import dataclass
import re
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select

from database.models import CarrierReplyDocument, EquipmentType, Location, QuoteLineSource
from database.repositories import carrier_reply_repository as repo
from database.repositories.reference_repository import location_names
from sourcing import config
from sourcing.events import record_event
from sourcing.exceptions import CarrierExtractionError, InvalidTransition, SourcingNotFound
from sourcing.extraction import ExtractionInput, ExtractionLimit, MessagePurged, StaleExtraction
from sourcing.extraction_validation import quote_context, validate_quote
from sourcing.image_contract import ImageTranscript
from sourcing.inbound_files import FileRejected
from sourcing import llm_budget
from sourcing.quote_contract import ExtractedReply, from_extraction
from sourcing.service import _now, command
from sourcing.tariff_pdf import read_pdf
from sourcing.tariff_xlsx import read_tariff


class ConfirmationRequired(InvalidTransition):
    code = "PII_CONFIRMATION_REQUIRED"


@dataclass
class Job:
    document_id: UUID
    kind: str
    content: bytes
    quote_id: UUID
    rfq_id: UUID
    attempt: int
    context: dict


def _rows(session, tenant, document_id):
    doc = session.scalar(select(CarrierReplyDocument).where(CarrierReplyDocument.tenant_id == tenant,
        CarrierReplyDocument.id == document_id).with_for_update())
    if not doc:
        raise SourcingNotFound()
    quote = repo.get_carrier_quote_by_reply_message(session, tenant, doc.reply_message_id, for_update=True)
    if not quote:
        raise InvalidTransition("Assign the document's reply to an RFQ first")
    if doc.purged_at:
        raise MessagePurged("Document content was purged")
    if doc.parse_status == "REJECTED" or not doc.content:
        raise InvalidTransition("This document cannot be parsed")
    return doc, quote


def _result(doc, quote):
    return {"document_id": str(doc.id), "quote_id": str(quote.id), "status": quote.status,
            "parse_status": doc.parse_status, "error_code": doc.parse_error_code,
            "issues": doc.parse_issues or []}


def _require_open(quote):
    if quote.status not in {"PENDING_EXTRACTION", "EXTRACTION_FAILED", "NEEDS_REVIEW"}:
        raise InvalidTransition("A document can be parsed only while the carrier quote is open")


@command
def _prepare(session, tenant, doc_id, pii_confirmed, channel, now):
    doc, quote = _rows(session, tenant, doc_id)
    if doc.parse_status in {"PARSED", "NO_TEXT_LAYER"}:
        return _result(doc, quote)
    _require_open(quote)
    if doc.kind == "IMAGE":
        if pii_confirmed is not True:
            raise ConfirmationRequired("Confirm that the screenshot contains no personal data or has been cropped")
        record_event(session, tenant, "CARRIER_REPLY_DOCUMENT", doc.id, "PII_CONFIRMED", channel,
                     details={"confirmed_at": _now(now).isoformat()})
    rfq, req, _ = quote_context(session, tenant, quote)
    origin, dest = session.get(Location, req.origin_location_id), session.get(Location, req.destination_location_id)
    context = {"origin_name": origin.name, "origin_locode": origin.un_locode, "destination_name": dest.name,
               "destination_locode": dest.un_locode, "equipment_code": session.get(EquipmentType, req.equipment_type_id).canonical_code,
               "requested_currency": req.requested_currency, "origin_names": location_names(session, tenant, origin.id),
               "destination_names": location_names(session, tenant, dest.id)}
    return Job(doc.id, doc.kind, doc.content, quote.id, rfq.id, quote.extraction_attempts, context)


def _same_job(doc, quote, job):
    _require_open(quote)
    if (quote.carrier_rfq_id != job.rfq_id or quote.id != job.quote_id or quote.extraction_attempts != job.attempt
            or doc.parse_status in {"PARSED", "NO_TEXT_LAYER"}):
        raise StaleExtraction("The document or quote changed during extraction")


@command
def _reserve(session, tenant, job, channel, purpose, first, reserve_calls=1):
    """Charge one provider call; the first call of a parse also reserves the quote's extraction attempt.

    `command` locks the tenant row first, then `_rows` locks the document and quote: the same order as every
    other sourcing command, so concurrent parses cannot deadlock. A budget refusal rolls both back."""
    doc, quote = _rows(session, tenant, job.document_id)
    _same_job(doc, quote, job)
    if first:
        if quote.extraction_attempts >= config.max_extractions():
            raise ExtractionLimit("Quote extraction attempt limit reached")
        quote.extraction_attempts += 1
        record_event(session, tenant, "CARRIER_REPLY_DOCUMENT", doc.id, "EXTRACTION_STARTED", channel,
                     details={"quote_id": str(quote.id), "attempt_no": quote.extraction_attempts})
    llm_budget.charge_llm_call(session, tenant, purpose, channel, reserve_calls=reserve_calls)
    return quote.extraction_attempts


def _parse(job, extract, mapper, transcribe):
    if job.kind == "PDF":
        return read_pdf(job.content, extract)
    if job.kind == "XLSX":
        result = read_tariff(job.content, job.context, mapper=mapper)
        raw = {key: None for key in ("decline_reason", "transit_days_min", "transit_days_max", "free_time_text", "notes")}
        raw.update(declined=False, valid_from=result.pop("valid_from"), valid_to=result.pop("valid_to"), lines=result.pop("lines"))
        return {**result, "blocks": [from_extraction(ExtractedReply.model_validate(raw))], "parse_status": "PARSED"}
    if job.kind != "IMAGE":
        raise FileRejected("UNSUPPORTED_FILE_TYPE")
    transcript = ImageTranscript.model_validate(transcribe(job.content))
    text = "\n".join(line.text for line in transcript.lines)
    if not text.strip() or len(text) > 20_000:
        raise FileRejected("INVALID_TRANSCRIPT")
    block = extract(text)
    sources = []
    for line in block.lines:
        pattern = r"\s+".join(re.escape(word) for word in line.evidence.split())
        match = re.search(pattern, text) if pattern else None
        hits = []
        if match:
            pos = 0
            for region in transcript.lines:
                end = pos + len(region.text)
                if pos < match.end() and end > match.start():
                    hits.append(region.bbox)
                pos = end + 1
        source = {"source_kind": "IMAGE_REGION", "locator": "NOT_FOUND"}
        if hits:
            source.update(locator="LLM_HINT", char_start=match.start(), char_end=match.end(),
                          bbox=[min(b[0] for b in hits), min(b[1] for b in hits),
                                max(b[2] for b in hits), max(b[3] for b in hits)])
        sources.append(source)
    return {"blocks": [block], "sources": sources, "parsed_text": text, "transcript_boxes": transcript.model_dump()["lines"],
            "parse_status": "PARSED", "issues": [{"code": "SOURCE_IS_IMAGE_VERIFY_AGAINST_IMAGE", "severity": "ACK",
                                                 "line_id": None, "params": {}}]}


def _terms(quote, block, issues):
    bounds = {"valid_from": ("valid_to", True), "valid_to": ("valid_from", False),
              "transit_days_min": ("transit_days_max", True), "transit_days_max": ("transit_days_min", False)}
    for key in ("valid_from", "valid_to", "transit_days_min", "transit_days_max", "free_time_text", "notes"):
        new, old = getattr(block, key), getattr(quote, key)
        if new is None:
            continue
        conflict = old is not None and old != new
        if key in bounds:
            other_key, lower = bounds[key]
            other = getattr(quote, other_key)
            if other is not None:
                conflict |= new > other if lower else new < other
        if conflict:
            issues.append({"code": "DOCUMENT_TERMS_DIFFER", "severity": "ACK", "line_id": None, "params": {"field": key}})
        elif old is None:
            setattr(quote, key, new)


@command
def _finish(session, tenant, job, parsed, error, model, channel, now):
    doc, quote = _rows(session, tenant, job.document_id)
    _same_job(doc, quote, job)
    if error:
        doc.parse_status, doc.parse_error_code = "FAILED", error
        if not repo.list_quote_lines(session, tenant, quote.id):
            quote.status = "EXTRACTION_FAILED"
        record_event(session, tenant, "CARRIER_REPLY_DOCUMENT", doc.id, "EXTRACTION_FAILED", channel,
                     details={"code": error, "attempt_no": job.attempt})
        return _result(doc, quote)
    for key in ("page_count", "sheet_count", "parsed_text", "column_mapping", "transcript_boxes", "parse_status"):
        if key in parsed:
            setattr(doc, key, parsed[key])
    doc.parse_error_code = None
    issues = list(parsed["issues"])
    next_no = repo.next_line_no(session, tenant, quote.id)
    sources = iter(parsed["sources"])
    equipment = dict(session.execute(select(EquipmentType.canonical_code, EquipmentType.id)).all())
    prior_raw = quote.extraction_raw or {}
    document_lines = dict(prior_raw.get("document_lines", {}))
    for block in parsed["blocks"]:
        _terms(quote, block, issues)
        if block.declined:
            quote.declined, quote.decline_reason = True, block.decline_reason
        for line in block.lines:
            row = repo.create_quote_line(session, tenant, carrier_quote_id=quote.id, line_no=next_no, line_source="EXTRACTED",
                raw_label=line.raw_label, charge_type_code=line.charge_code, component=line.component if line.component != "UNKNOWN" else None,
                amount_text=line.amount_text, currency=line.currency, basis=line.basis, equipment_code_text=line.equipment_code,
                equipment_type_id=equipment.get(line.equipment_code), evidence=line.evidence, all_in=line.all_in,
                quoted_pol_text=line.quoted_pol_text, quoted_pod_text=line.quoted_pod_text)
            session.add(QuoteLineSource(tenant_id=tenant, quote_line_id=row.id, reply_message_id=doc.reply_message_id,
                                        document_id=doc.id, **next(sources)))
            document_lines[str(row.id)] = {"fields": line.model_dump(mode="json"), "model": model,
                                           "schema_version": "carrier_reply_v1"}
            next_no += 1
    doc.parse_issues = issues
    quote.acknowledged_warnings = []
    quote.extraction_raw = {**prior_raw, "document_lines": document_lines}
    quote.extracted_at, quote.extraction_model = _now(now), model
    quote.extraction_schema_version, quote.extraction_error_code = "carrier_reply_v1", None
    quote.status = "NEEDS_REVIEW"
    if quote.declined and not repo.list_quote_lines(session, tenant, quote.id):
        quote.status = "DECLINED"
    session.flush()
    validate_quote(session, tenant, quote, now=now)
    record_event(session, tenant, "CARRIER_REPLY_DOCUMENT", doc.id, "EXTRACTED", channel,
                 details={"parsed_lines": len(parsed["sources"]), "attempt_no": job.attempt})
    return _result(doc, quote)


def parse_document(session_factory, tenant_id, document_id, *, extractor, mapper=None, transcriber=None,
                   pii_confirmed=False, channel="API", now=None):
    with session_factory() as session:
        job = _prepare(session, tenant_id, document_id, pii_confirmed, channel, now)
        session.commit()
    if isinstance(job, dict):
        return job

    reserved, calls = False, 0
    def reserve(purpose, reserve_calls=1):
        """Charge one provider call; `reserve_calls` > 1 also requires budget for the calls that follow."""
        nonlocal reserved, calls
        if calls >= llm_budget.max_calls_per_document():
            raise llm_budget.LlmLimitReached("This document reached its LLM call limit",
                                             metadata={"limit": llm_budget.max_calls_per_document()})
        with session_factory() as session:
            attempt = _reserve(session, tenant_id, job, channel, purpose, not reserved, reserve_calls)
            session.commit()
        job.attempt, reserved = attempt, True
        calls += 1

    def extract(text):
        reserve("DOCUMENT_EXTRACTION")
        public = {k: v for k, v in job.context.items() if k not in ("origin_names", "destination_names")}
        raw = extractor.extract(ExtractionInput(job.quote_id, job.attempt, text, public))
        return from_extraction(ExtractedReply.model_validate(raw))

    class MeteredMapper:
        def map_columns(self, rows):
            reserve("TARIFF_COLUMN_MAPPING")
            return mapper.map_columns(rows)

    def transcribe(content):
        if transcriber is None:
            raise FileRejected("TRANSCRIBER_REQUIRED")
        reserve("IMAGE_TRANSCRIPTION", reserve_calls=2)  # never strand a transcript without its extraction
        return transcriber.transcribe(content)

    try:
        result = _parse(job, extract, MeteredMapper() if mapper else None, transcribe)
        error = None
    except (ExtractionLimit, StaleExtraction, InvalidTransition, SourcingNotFound):
        raise
    except (FileRejected, CarrierExtractionError) as failure:
        result, error = None, failure.code
    except ValidationError:
        result, error = None, "SCHEMA_MISMATCH"
    except TimeoutError:
        result, error = None, "LLM_TIMEOUT"
    except Exception:
        result, error = None, "LLM_ERROR" if reserved else "INVALID_DOCUMENT"
    with session_factory() as session:
        model = extractor.model if reserved and job.kind != "XLSX" else "deterministic"
        status = _finish(session, tenant_id, job, result, error, model, channel, now)
        session.commit()
    if error:
        if error in {"LLM_ERROR", "LLM_TIMEOUT", "REFUSAL", "INVALID_JSON", "SCHEMA_MISMATCH"}:
            raise CarrierExtractionError(error)
        raise FileRejected(error)
    return status
