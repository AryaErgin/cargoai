"""Export a local, anonymized text candidate for human benchmark review."""
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

from database.models import Supplier, SupplierContact
from database.repositories import carrier_reply_repository as repo
from database.repositories._scoped import scoped_statement
from sourcing import documents
from sourcing.exceptions import InvalidSourcingRequest, SourcingNotFound

CANDIDATES = Path(__file__).resolve().parents[1] / "evaluation" / "carrier_replies" / "candidates"
EMAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}", re.I)
IBAN = re.compile(r"\b[A-Z]{2}\s*\d{2}(?:\s*[A-Z0-9]){11,30}\b", re.I)
PHONE = re.compile(r"(?<!\w)(?:\+\d{1,3}[ -]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{2}[ .-]?\d{2}(?!\w)")
URL = re.compile(r"\b(?:https?://|www\.)\S+", re.I)
REFERENCE = re.compile(r"\bCAI-RFQ-[A-Z0-9]+\b", re.I)
RESIDUAL = re.compile(r"(?:\+\s*\d(?:[\s().-]*\d){7,}|\b[A-Z]{2}\s*\d{2}[A-Z0-9 ]{10,}\b|(?<!\d)\d{9,}(?!\d))")


def anonymize(text, replacements):
    for name, label in sorted(replacements, key=lambda entry: -len(entry[0])):
        text = re.sub(re.escape(name), lambda _: label, text, flags=re.I)
    for regex, placeholder in ((URL, "[url]"), (EMAIL, "contact@example.com"), (IBAN, "[iban]"), (PHONE, "[phone]")):
        text = regex.sub(placeholder, text)
    text = REFERENCE.sub(lambda m: "CAI-RFQ-" + sha256(m[0].upper().encode()).hexdigest()[:8].upper(), text)
    if RESIDUAL.search(text) or any(m[0] != "contact@example.com" for m in EMAIL.finditer(text)):
        raise InvalidSourcingRequest("Candidate contains unrecognized identifying information")
    return text


def export_candidate(session, tenant_id, quote_id):
    quote = repo.get_carrier_quote(session, tenant_id, quote_id)
    if not quote:
        raise SourcingNotFound()
    message = repo.get_reply_message(session, tenant_id, quote.reply_message_id) if quote.reply_message_id else None
    if not message or message.purged_at:
        raise InvalidSourcingRequest("A retained text source is required")
    docs = documents.documents_for(session, tenant_id, message.id)
    if message.channel == "IMAGE_UPLOAD" or any(d.kind == "IMAGE" for d in docs):
        raise InvalidSourcingRequest("Image-derived material is ineligible for candidate export")
    text = [message.reply_text or ""]
    for doc in docs:
        if doc.purged_at or doc.parse_status != "PARSED":
            continue
        if doc.kind == "PDF":
            text.append(doc.parsed_text or "")
        if doc.kind == "XLSX" and doc.content:
            from sourcing.tariff_xlsx import workbook_grid
            for grid in workbook_grid(doc.content).values():
                text.extend(" | ".join(cell["text"] for cell in row.values()) for row in grid.values())
    replacements = []
    for model, label in ((Supplier, "Carrier"), (SupplierContact, "Contact")):
        rows = session.scalars(scoped_statement(model, tenant_id).order_by(model.id))
        for n, row in enumerate(rows):
            if row.name:
                replacements.append((row.name, label + " " + (chr(65 + n) if n < 26 else str(n + 1))))
    content = anonymize("\n".join(text), replacements).strip()
    if not content:
        raise InvalidSourcingRequest("The candidate has no text")
    lines = [{"charge_code": r.charge_type_code, "component": r.component, "equipment": r.equipment_code_text,
              "amount": format(r.amount, "f"), "currency": r.currency, "basis": r.basis, "all_in": r.all_in}
             for r in repo.list_quote_lines(session, tenant_id, quote.id) if r.status == "ACCEPTED" and r.amount is not None]
    if not lines and not quote.declined:
        raise InvalidSourcingRequest("Review and accept the expected lines first")
    expected = {"declined": quote.declined, "lines": lines, "valid_from": str(quote.valid_from) if quote.valid_from else None,
                "valid_to": str(quote.valid_to) if quote.valid_to else None, "transit_days_min": quote.transit_days_min,
                "transit_days_max": quote.transit_days_max, "issues": []}
    path = CANDIDATES / (uuid4().hex + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as f:
        json.dump({"text": content, "expected": expected}, f, indent=2, ensure_ascii=False)
    return {"candidate": path.name, "directory": str(path.parent), "accepted_lines": len(lines)}
