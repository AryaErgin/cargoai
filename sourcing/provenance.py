"""Locate evidence in retained source material and return bounded operator previews."""
import re

from database.models import CarrierQuoteLine, QuoteLineSource
from database.repositories import carrier_reply_repository as repo
from database.repositories._scoped import create_owned, scoped_statement
from sourcing import documents
from sourcing.exceptions import SourcingNotFound


def locate(text, evidence):
    """Return offsets into the original text after whitespace-normalized literal matching."""
    words = re.findall(r"\S+", evidence or "")
    if not words or not text:
        return None, None
    tokens = list(re.finditer(r"\S+", text))
    normalized = " ".join(token.group() for token in tokens)
    needle = " ".join(words)
    start = normalized.find(needle)
    if start < 0:
        return None, None
    offsets = []
    for token in tokens:
        if offsets:
            offsets.append(token.start() - 1)
        offsets.extend(range(token.start(), token.end()))
    return offsets[start], offsets[start + len(needle) - 1] + 1


def line_source(session, tenant_id, line_id):
    return session.scalar(scoped_statement(QuoteLineSource, tenant_id).where(QuoteLineSource.quote_line_id == line_id))


def register_message_line(session, tenant_id, line, message):
    start, end = locate(message.reply_text, line.evidence) if message else (None, None)
    return create_owned(session, QuoteLineSource, tenant_id, dict(quote_line_id=line.id,
        reply_message_id=message.id if message else None, source_kind="MESSAGE_TEXT" if message else "MANUAL",
        char_start=start, char_end=end, locator="EXACT" if start is not None else "NOT_FOUND"))


def _preview(result, text, start, end):
    if start is None:
        result["text_window"] = text[:2000]
        return
    left = max(0, start - 300)
    result.update(text_window=text[left:left + 2000], char_start=start - left, char_end=min(end - left, 2000))


def source_view(session, tenant_id, line_id):
    line = repo.get_quote_line(session, tenant_id, line_id)
    if line is None:
        raise SourcingNotFound()
    source = line_source(session, tenant_id, line_id)
    if source is None:
        # Backfill the view at read time for lines created before provenance was introduced.
        quote = repo.get_carrier_quote(session, tenant_id, line.carrier_quote_id)
        message = repo.get_reply_message(session, tenant_id, quote.reply_message_id) if quote.reply_message_id else None
        if line.line_source == "MANUAL" or not message:
            return {"kind": "MANUAL", "locator": "NOT_FOUND", "purged": False}
        start, end = locate(message.reply_text, line.evidence)
        result = {"kind": "MESSAGE_TEXT", "locator": "EXACT" if start is not None else "NOT_FOUND",
                  "purged": message.purged_at is not None}
        if not result["purged"]:
            _preview(result, message.reply_text or "", start, end)
        return result
    result = {"kind": source.source_kind, "locator": source.locator, "purged": False}
    for key in ("sheet_name", "cell_ref", "page_no", "bbox", "char_start", "char_end"):
        if (value := getattr(source, key)) is not None:
            result[key] = value
    if source.document_id:
        doc = documents.get_document(session, tenant_id, source.document_id)
        result.update(document_id=str(doc.id), purged=doc.purged_at is not None)
        if result["purged"]:
            return result
        if source.source_kind == "SHEET_CELL" and doc.content and source.cell_ref:
            from sourcing.tariff_xlsx import cell_window
            result["cells"] = [{"cell_ref": cell["ref"], "value": cell["text"]}
                               for cell in cell_window(doc.content, source.sheet_name, source.cell_ref)]
        elif source.source_kind == "PDF_TEXT" and source.page_no:
            pages = (doc.parsed_text or "").split("\f")
            if 1 <= source.page_no <= len(pages):
                _preview(result, pages[source.page_no - 1], source.char_start, source.char_end)
        elif source.source_kind == "IMAGE_REGION":
            _preview(result, doc.parsed_text or "", source.char_start, source.char_end)
    elif source.reply_message_id:
        message = repo.get_reply_message(session, tenant_id, source.reply_message_id)
        result["purged"] = message.purged_at is not None
        if not result["purged"]:
            _preview(result, message.reply_text or "", source.char_start, source.char_end)
    return result


def rate_charge_source(session, tenant_id, charge_id):
    line = session.scalar(scoped_statement(CarrierQuoteLine, tenant_id).where(CarrierQuoteLine.created_rate_charge_id == charge_id))
    if line is None:
        raise SourcingNotFound()
    return source_view(session, tenant_id, line.id)
