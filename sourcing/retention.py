"""Operator-only retention and single-contact erasure. Business amounts and deduplication keys survive."""
from calendar import monthrange
from dataclasses import dataclass

from sqlalchemy import func

from database.models import CarrierReplyMessage, CarrierRFQ, ExtractionCorrection, QuoteRequest, SupplierContact
from database.repositories import carrier_reply_repository as repo
from database.repositories._scoped import get_owned, scoped_statement
from database.repositories.sourcing_repository import OPEN_SOURCING_STATUSES
from sourcing.config import _bounded_int
from sourcing.documents import documents_for
from sourcing.events import record_event
from sourcing.exceptions import InvalidSourcingRequest, SourcingNotFound
from sourcing.service import _now, command

OPEN_QUOTES = ("PENDING_EXTRACTION", "EXTRACTION_FAILED", "NEEDS_REVIEW")


def months_before(now, months):
    if type(months) is not int or not 1 <= months <= 120:
        raise InvalidSourcingRequest("Retention months must be an integer from 1 to 120")
    year, month_index = divmod(now.year * 12 + now.month - 1 - months, 12)
    return now.replace(year=year, month=month_index + 1, day=min(now.day, monthrange(year, month_index + 1)[1]))


@dataclass
class PurgePlan:
    counts: dict
    skipped: dict
    months: int
    cutoff: str


def _clear(row, fields):
    for key in fields:
        setattr(row, key, None)


def _anonymize(contact):
    contact.name = None
    contact.email = f"purged-{contact.id}@purged.invalid"
    contact.is_rfq_recipient = contact.is_active = False


def _erase_derived(session, tenant_id, message, quote, now, execute):
    counts = dict(attachments=0, corrections=0)
    for attachment in documents_for(session, tenant_id, message.id):
        if attachment.purged_at is None:
            counts["attachments"] += 1
            if execute:
                _clear(attachment, ("content", "parsed_text", "transcript_boxes", "column_mapping", "original_filename"))
                attachment.purged_at = now
    if quote:
        rows = scoped_statement(ExtractionCorrection, tenant_id).where(ExtractionCorrection.carrier_quote_id == quote.id)
        for row in session.scalars(rows):
            keys = ("before_value", "after_value", "extracted_value", "reason_text")
            if any(getattr(row, key) is not None for key in keys):
                counts["corrections"] += 1
                if execute:
                    _clear(row, keys)
    return counts


def _purge(session, tenant_id, months, now, execute):
    now = _now(now)
    if months is None:
        months = _bounded_int("CARGOAI_SOURCING_RETENTION_MONTHS", 24, 1, 120)
    cutoff = months_before(now, months)
    counts = dict(messages=0, documents=0, quotes=0, lines=0, rfqs=0, contacts=0, attachments=0, corrections=0)
    skipped = {"skipped_open_review": 0}
    messages = scoped_statement(CarrierReplyMessage, tenant_id).where(
        CarrierReplyMessage.received_at < cutoff, CarrierReplyMessage.purged_at.is_(None))
    for message in session.scalars(messages):
        quote = repo.get_carrier_quote_by_reply_message(session, tenant_id, message.id)
        if quote is not None and quote.status in OPEN_QUOTES:
            skipped["skipped_open_review"] += 1
            continue
        if message.match_status == "MATCHED" and quote is None:
            continue
        counts["messages"] += 1
        for key, count in _erase_derived(session, tenant_id, message, quote, now, execute).items():
            counts[key] += count
        document = repo.get_reply_document(session, tenant_id, message.source_document_id)
        if document and document.original_filename:
            counts["documents"] += 1
            if execute:
                document.original_filename = None
        if execute:
            _clear(message, ("subject", "body_text", "reply_text", "from_address", "from_display_name",
                             "message_id", "in_reply_to", "references_header", "ignored_reason"))
            message.purged_at = now
        if quote is not None:
            counts["quotes"] += 1
            if execute:
                _clear(quote, ("extraction_raw", "notes", "decline_reason", "free_time_text", "rejection_reason"))
            for line in repo.list_quote_lines(session, tenant_id, quote.id):
                if line.evidence is not None:
                    counts["lines"] += 1
                    if execute:
                        line.evidence = None

    open_requests = scoped_statement(QuoteRequest, tenant_id).with_only_columns(QuoteRequest.id).where(
        QuoteRequest.sourcing_status.in_(OPEN_SOURCING_STATUSES))
    rfqs = scoped_statement(CarrierRFQ, tenant_id).where(CarrierRFQ.created_at < cutoff, CarrierRFQ.purged_at.is_(None),
        (CarrierRFQ.status == "CANCELLED") | CarrierRFQ.quote_request_id.not_in(open_requests))
    for rfq in session.scalars(rfqs):
        counts["rfqs"] += 1
        if execute:
            rfq.body, rfq.recipient_email, rfq.purged_at = "[purged after retention period]", "purged@purged.invalid", now
    contacts = scoped_statement(SupplierContact, tenant_id).where(SupplierContact.is_active.is_(False),
                                                                SupplierContact.updated_at < cutoff)
    for contact in session.scalars(contacts):
        if contact.email != f"purged-{contact.id}@purged.invalid":
            counts["contacts"] += 1
            if execute:
                _anonymize(contact)
    return PurgePlan(counts, skipped, months, cutoff.isoformat())


@command
def plan_purge(session, tenant_id, *, now=None, months=None):
    return _purge(session, tenant_id, months, now, False)


@command
def execute_purge(session, tenant_id, *, now=None, months=None, channel="CLI"):
    result = _purge(session, tenant_id, months, now, True)
    record_event(session, tenant_id, "RETENTION", None, "PURGE_EXECUTED", channel, details=vars(result))
    return result


@command
def erase_contact(session, tenant_id, contact_id, *, execute=False, channel="CLI"):
    contact = get_owned(session, SupplierContact, tenant_id, contact_id)
    if not contact:
        raise SourcingNotFound()
    placeholder = f"purged-{contact.id}@purged.invalid"
    counts = dict(contacts=int(contact.email != placeholder), rfqs=0, messages=0, open_rfqs=0, open_quotes=0,
                  attachments=0, corrections=0)
    if not counts["contacts"]:
        return counts
    rfqs = scoped_statement(CarrierRFQ, tenant_id).where(CarrierRFQ.supplier_contact_id == contact.id)
    for rfq in session.scalars(rfqs):
        counts["rfqs"] += 1
        counts["open_rfqs"] += int(rfq.status in ("DRAFT", "APPROVED", "SENT"))
        if execute:
            rfq.recipient_email = placeholder
    linked_rfqs = rfqs.with_only_columns(CarrierRFQ.id)
    messages = scoped_statement(CarrierReplyMessage, tenant_id).where(
        (func.lower(CarrierReplyMessage.from_address) == contact.email.lower())
        | (CarrierReplyMessage.channel.in_(("CHAT_TEXT", "IMAGE_UPLOAD")) & CarrierReplyMessage.carrier_rfq_id.in_(linked_rfqs)))
    for message in session.scalars(messages):
        counts["messages"] += 1
        quote = repo.get_carrier_quote_by_reply_message(session, tenant_id, message.id)
        counts["open_quotes"] += int(quote is not None and quote.status in OPEN_QUOTES)
        now = _now(None)
        for key, count in _erase_derived(session, tenant_id, message, quote, now, execute).items():
            counts[key] += count
        if execute:
            _clear(message, ("from_address", "from_display_name", "subject", "body_text", "reply_text", "message_id",
                             "references_header", "in_reply_to", "ignored_reason"))
            message.purged_at = now
            doc = repo.get_reply_document(session, tenant_id, message.source_document_id)
            doc.original_filename = None
            if quote:
                _clear(quote, ("extraction_raw", "notes", "decline_reason", "free_time_text", "rejection_reason"))
                for line in repo.list_quote_lines(session, tenant_id, quote.id):
                    line.evidence = None
    if execute:
        _anonymize(contact)
        record_event(session, tenant_id, "CONTACT", contact.id, "CONTACT_ERASED", channel, details=counts)
    return counts
