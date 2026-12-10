"""Tenant-scoped storage and read models for inspected carrier files."""
from hashlib import sha256

from database.models import CarrierReplyDocument
from database.repositories._scoped import create_owned, get_owned, scoped_statement
from sourcing.exceptions import SourcingNotFound


def documents_for(session, tenant, message_id):
    return list(session.scalars(scoped_statement(CarrierReplyDocument, tenant).where(
        CarrierReplyDocument.reply_message_id == message_id).order_by(CarrierReplyDocument.created_at, CarrierReplyDocument.id)))


def get_document(session, tenant, document_id):
    document = get_owned(session, CarrierReplyDocument, tenant, document_id)
    if document is None:
        raise SourcingNotFound()
    return document


def summary(document):
    return {"document_id": str(document.id), "kind": document.kind, "original_filename": document.original_filename,
            "parse_status": document.parse_status, "parse_error_code": document.parse_error_code,
            "column_mapping": document.column_mapping, "issues": document.parse_issues or []}


def store_files(session, tenant, message_id, files):
    checksums = set()
    for filename, raw, inspected in files:
        checksum = sha256(raw).hexdigest()
        if checksum in checksums:
            continue
        checksums.add(checksum)
        name = "".join(c for c in (filename or "") if c.isprintable()).replace("\\", "/").split("/")[-1][:255]
        create_owned(session, CarrierReplyDocument, tenant,
            dict(reply_message_id=message_id, kind=inspected.kind, original_filename=name or None,
                 size_bytes=len(raw), checksum=checksum, content=inspected.content, sniffed_type=inspected.sniffed_type,
                 parse_status=inspected.parse_status, parse_error_code=inspected.parse_error_code))


def file_content(session, tenant, document_id):
    doc = get_document(session, tenant, document_id)
    if doc.purged_at or doc.content is None:
        raise SourcingNotFound("Document content is unavailable")
    return doc.content, doc.sniffed_type, doc.kind
