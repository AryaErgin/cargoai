"""Tenant-scoped commands for recording and assigning carrier replies."""
from email.errors import MessageError
from hashlib import sha256
from uuid import UUID

from app.email_intake import decode_email_envelope
from database.repositories import carrier_reply_repository as repo
from sourcing.events import record_event
from sourcing.exceptions import InvalidSourcingRequest, InvalidTransition, SourcingNotFound
from sourcing.documents import store_files
from sourcing.inbound import normalize_chat, normalize_pasted
from sourcing.reply_matcher import MatchResult, match_reply, match_warnings
from sourcing.reply_revalidation import match_issues, revalidate_reassigned_quote
from sourcing.reply_text import strip_quoted
from sourcing.service import _locked_rfq, _now, command


_QUEUE = ("UNMATCHED", "AMBIGUOUS")
_OPEN_QUOTES = ("PENDING_EXTRACTION", "EXTRACTION_FAILED", "NEEDS_REVIEW")
_CONTENT_WARNINGS = {"PRICES_MAY_BE_IN_ATTACHMENT", "QUOTED_TEXT_NOT_STRIPPED", "UNKNOWN_REFERENCE_CODE"}


def _result(message, quote, *, duplicate=False):
    return {"message_id": str(message.id), "match_status": message.match_status, "match_method": message.match_method,
            "carrier_rfq_id": str(message.carrier_rfq_id) if message.carrier_rfq_id else None,
            "carrier_quote_id": str(quote.id) if quote else None,
            "warnings": list(message.match_warnings), "duplicate": duplicate}


def _locked_message(session, tenant_id, message_id):
    message = (repo.get_reply_message(session, tenant_id, message_id, for_update=True)
               if isinstance(message_id, UUID) else None)
    if message is None:
        raise SourcingNotFound()
    return message


def _link(session, tenant_id, message, rfq, document, *, method, quote=None):
    message.carrier_rfq_id = rfq.id
    message.supplier_id = document.supplier_id = rfq.supplier_id
    message.match_status, message.match_method = "MATCHED", method
    if rfq.status in ("APPROVED", "SENT"):
        rfq.status = "REPLIED"
    if quote is None:
        return repo.create_carrier_quote(session, tenant_id, carrier_rfq_id=rfq.id, supplier_id=rfq.supplier_id,
            source_document_id=document.id, reply_message_id=message.id,
            submission_channel="MESSAGING" if message.channel in ("CHAT_TEXT", "IMAGE_UPLOAD") else "EMAIL",
            status="PENDING_EXTRACTION", validation_issues=match_issues(message.match_warnings))
    quote.carrier_rfq_id, quote.supplier_id = rfq.id, rfq.supplier_id
    return quote


def _restore_if_last(session, tenant_id, rfq):
    if rfq.status == "REPLIED" and not repo.count_reply_messages(
            session, tenant_id, match_statuses=("MATCHED",), carrier_rfq_ids=[rfq.id]):
        rfq.status = "SENT" if rfq.sent_at else "APPROVED"


def _ingest(session, tenant_id, envelope, source, size, filename, channel, now, *, manual_rfq=None):
    checksum = envelope["checksum"]
    existing = repo.get_reply_message_by_checksum(session, tenant_id, checksum)
    if existing is None and envelope["message_id"]:
        existing = repo.get_reply_message_by_message_id(session, tenant_id, envelope["message_id"])
    if existing is not None:
        existing = _locked_message(session, tenant_id, existing.id)
        quote = repo.get_carrier_quote_by_reply_message(session, tenant_id, existing.id)
        details = {"code": "DIFFERENT_CONTENT"} if existing.checksum != checksum else {}
        record_event(session, tenant_id, "REPLY_MESSAGE", existing.id, "DUPLICATE_INGEST", channel, details=details)
        return _result(existing, quote, duplicate=True)

    received_at = envelope.get("date_header") or _now(now)
    lookups = repo.ReplyLookups(session, tenant_id)
    if manual_rfq:
        rfq = _locked_rfq(session, tenant_id, manual_rfq)
        match = MatchResult("MATCHED", "MANUAL", rfq.id, {}, match_warnings(rfq, envelope["from_address"], received_at, lookups))
    else:
        match = match_reply({**envelope, "received_at": received_at}, lookups)
        rfq = _locked_rfq(session, tenant_id, match.carrier_rfq_id) if match.carrier_rfq_id else None
    reply_text, warnings = strip_quoted(envelope.get("reply_text", envelope["body"]))
    if envelope["attachments_ignored"]:
        warnings.append("PRICES_MAY_BE_IN_ATTACHMENT")
    document = repo.create_reply_document(session, tenant_id, checksum=checksum, received_at=received_at,
                                          original_filename=filename)
    if source in ("CHAT_TEXT", "IMAGE_UPLOAD"):
        document.source_type = "OTHER"
    message = repo.create_reply_message(session, tenant_id, source_document_id=document.id, channel=source,
        checksum=checksum, raw_size_bytes=size, attachments_ignored=envelope["attachments_ignored"],
        message_id=envelope["message_id"], in_reply_to=envelope["in_reply_to"],
        references_header=" ".join(envelope["references"]) or None, from_address=envelope["from_address"],
        from_display_name=envelope.get("from_display_name"), subject=envelope["subject"], body_text=envelope["body"],
        reply_text=reply_text, received_at=received_at, match_status=match.match_status, match_method=match.match_method,
        carrier_rfq_id=match.carrier_rfq_id, supplier_id=rfq.supplier_id if rfq else None,
        match_evidence=match.match_evidence, match_warnings=[*match.match_warnings, *warnings])
    store_files(session, tenant_id, message.id, envelope.get("files", []))
    record_event(session, tenant_id, "REPLY_MESSAGE", message.id, "INGESTED", channel)
    quote = None
    if rfq is not None:
        quote = _link(session, tenant_id, message, rfq, document, method=match.match_method)
        record_event(session, tenant_id, "REPLY_MESSAGE", message.id, "MATCHED", channel,
                     details={"rfq_id": str(rfq.id), "method": match.match_method})
    return _result(message, quote)


@command
def ingest_eml(session, tenant_id, raw, *, filename=None, channel="CLI", now=None):
    if not isinstance(raw, bytes):
        raise InvalidSourcingRequest("An EML upload must contain bytes")
    if filename is not None and (not isinstance(filename, str) or len(filename) > 255 or not filename.isprintable()):
        raise InvalidSourcingRequest("Invalid original filename")
    try:
        from sourcing.inbound_files import inspect_file, max_eml_bytes
        envelope = decode_email_envelope(raw, max_bytes=max_eml_bytes(), include_attachments=True)
        envelope["files"] = [(name, data, inspect_file(data)) for name, data in envelope.pop("attachments")]
        envelope["attachments_ignored"] = sum(file.parse_status == "REJECTED" for _, _, file in envelope["files"])
        fields = [envelope[key] for key in ("subject", "body", "from_address", "from_display_name",
                                             "message_id", "in_reply_to")] + envelope["references"]
        if any("\0" in field for field in fields if field):
            raise ValueError("Invalid mail text")
    except (ValueError, LookupError, MessageError, OverflowError, RecursionError):
        raise InvalidSourcingRequest("Invalid or oversized carrier email") from None
    return _ingest(session, tenant_id, envelope, "EML_UPLOAD", len(raw), filename, channel, now)


@command
def ingest_chat(session, tenant_id, text, *, carrier_rfq_id=None, channel="CLI", now=None):
    try:
        envelope = normalize_chat(text)
    except ValueError:
        raise InvalidSourcingRequest("Invalid chat transcript") from None
    return _ingest(session, tenant_id, envelope, "CHAT_TEXT", len(text.encode()), None, channel, now, manual_rfq=carrier_rfq_id)


@command
def ingest_image(session, tenant_id, raw, *, carrier_rfq_id=None, channel="CLI", now=None):
    from sourcing.inbound_files import inspect_file, FileRejected
    image = inspect_file(raw)
    if image.kind != "IMAGE" or image.parse_status == "REJECTED":
        raise FileRejected(image.parse_error_code or "INVALID_IMAGE")
    envelope = {"checksum": sha256(b"image-v1\0" + raw).hexdigest(), "body": "", "subject": None,
                "from_address": None, "message_id": None, "in_reply_to": None, "references": [],
                "attachments_ignored": 0, "files": [(None, raw, image)]}
    return _ingest(session, tenant_id, envelope, "IMAGE_UPLOAD", len(raw), None, channel, now, manual_rfq=carrier_rfq_id)


@command
def ingest_pasted(session, tenant_id, text, *, subject=None, from_address=None, channel="CLI", now=None):
    try:
        envelope = normalize_pasted(text, subject=subject, from_address=from_address)
    except ValueError:
        raise InvalidSourcingRequest("Invalid pasted reply, subject or sender address") from None
    return _ingest(session, tenant_id, envelope, "PASTED_TEXT", len(text.encode("utf-8")), None, channel, now)


def _manual_warnings(session, tenant_id, message, rfq):
    content = [code for code in message.match_warnings if code in _CONTENT_WARNINGS]
    return content + match_warnings(rfq, message.from_address, message.received_at, repo.ReplyLookups(session, tenant_id))


@command
def list_reply_queue(session, tenant_id, *, limit=50, offset=0):
    return repo.list_reply_messages(session, tenant_id, match_statuses=_QUEUE, limit=limit, offset=offset)


@command
def assign_reply(session, tenant_id, message_id, carrier_rfq_id, *, channel="CLI", now=None):
    message = _locked_message(session, tenant_id, message_id)
    rfq = _locked_rfq(session, tenant_id, carrier_rfq_id)
    if message.match_status not in _QUEUE or message.purged_at:
        raise InvalidTransition("Only a queued reply with retained content can be assigned")
    message.match_warnings = _manual_warnings(session, tenant_id, message, rfq)
    document = repo.get_reply_document(session, tenant_id, message.source_document_id)
    quote = _link(session, tenant_id, message, rfq, document, method="MANUAL")
    record_event(session, tenant_id, "REPLY_MESSAGE", message.id, "ASSIGNED", channel,
                 details={"rfq_id": str(rfq.id)})
    return _result(message, quote)


@command
def reassign_reply(session, tenant_id, message_id, carrier_rfq_id, *, channel="CLI", now=None):
    message = _locked_message(session, tenant_id, message_id)
    rfq = _locked_rfq(session, tenant_id, carrier_rfq_id)
    quote = repo.get_carrier_quote_by_reply_message(session, tenant_id, message.id, for_update=True)
    if message.match_status != "MATCHED" or quote is None or quote.status not in _OPEN_QUOTES or message.purged_at:
        raise InvalidTransition("Reassignment requires a matched reply with an open quote")
    if message.carrier_rfq_id == rfq.id:
        return _result(message, quote)
    old_rfq = _locked_rfq(session, tenant_id, message.carrier_rfq_id)
    document = repo.get_reply_document(session, tenant_id, message.source_document_id)
    message.match_warnings = _manual_warnings(session, tenant_id, message, rfq)
    _link(session, tenant_id, message, rfq, document, method="MANUAL", quote=quote)
    session.flush()
    _restore_if_last(session, tenant_id, old_rfq)
    revalidate_reassigned_quote(session, tenant_id, quote, message, rfq, now=_now(now))
    record_event(session, tenant_id, "REPLY_MESSAGE", message.id, "REASSIGNED", channel,
                 details={"previous_rfq_id": str(old_rfq.id), "rfq_id": str(rfq.id)})
    return _result(message, quote)


@command
def ignore_reply(session, tenant_id, message_id, reason, *, channel="CLI", now=None):
    message = _locked_message(session, tenant_id, message_id)
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500 or "\0" in reason:
        raise InvalidSourcingRequest("An ignore reason of 1 to 500 characters is required")
    quote = repo.get_carrier_quote_by_reply_message(session, tenant_id, message.id, for_update=True)
    if quote and quote.status == "APPROVED":
        raise InvalidTransition("A reply with an approved quote cannot be ignored")
    if message.match_status == "IGNORED":
        if message.ignored_reason != reason.strip():
            raise InvalidTransition("The reply was already ignored with another reason")
        return _result(message, quote)
    rfq = _locked_rfq(session, tenant_id, message.carrier_rfq_id) if message.carrier_rfq_id else None
    message.match_status, message.ignored_reason = "IGNORED", reason.strip()
    if quote and quote.status in _OPEN_QUOTES:
        quote.status, quote.rejection_reason = "REJECTED", message.ignored_reason
        quote.reviewed_at, quote.review_channel = _now(now), channel
    record_event(session, tenant_id, "REPLY_MESSAGE", message.id, "IGNORED", channel)
    if rfq:
        _restore_if_last(session, tenant_id, rfq)
    return _result(message, quote)
