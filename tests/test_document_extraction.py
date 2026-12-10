import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.orm import Session

from conftest import FIXED_NOW
from database.models import CarrierQuote
from database.repositories import carrier_reply_repository as repo
from database.repositories.sourcing_repository import list_carrier_rfqs
from evaluation.evaluate_carrier_documents import DATA
from sourcing import documents
from sourcing.document_extraction import ConfirmationRequired, parse_document
from sourcing.exceptions import CarrierExtractionError, SourcingNotFound
from sourcing.extraction_validation import validate_quote
from sourcing.inbound_files import inspect_file
from sourcing.provenance import source_view
from sourcing.replies import ingest_pasted
from sourcing.service import start_sourcing


@pytest.fixture
def attached(sourcing_world):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    result = start_sourcing(session, tenant, world.request(), now=FIXED_NOW)
    rfq = list_carrier_rfqs(session, tenant, quote_request_id=UUID(result["quote_request_id"]))[0]
    reply = ingest_pasted(session, tenant, "Please see attached tariff.", subject=rfq.reference_code)
    msg_id, quote_id = UUID(reply["message_id"]), UUID(reply["carrier_quote_id"])
    names = ["chat-image.png", "paper-offer.pdf", "ocean-tariff.xlsx", "empty-page.pdf"]
    raw = [(name, (DATA / "cases" / name).read_bytes()) for name in names]
    documents.store_files(session, tenant, msg_id, [(name, content, inspect_file(content)) for name, content in raw])
    docs = {doc.original_filename: doc.id for doc in documents.documents_for(session, tenant, msg_id)}
    session.commit()
    sessions = []
    def factory():
        new_session = Session(session.get_bind())
        sessions.append(new_session)
        return new_session
    return SimpleNamespace(docs=docs, session=session, tenant=tenant, quote=quote_id, factory=factory, sessions=sessions)


@pytest.mark.parametrize("filename", ["chat-image.png", "paper-offer.pdf", "ocean-tariff.xlsx", "empty-page.pdf"])
def test_explicit_parse_outside_transactions_and_scoped_evidence(attached, filename):
    a = attached
    id_ = a.docs[filename]
    datafile = DATA / "recorded" / (filename.split(".")[0] + ".json")
    reference = json.loads(datafile.read_text()) if datafile.exists() else {}
    calls = []
    def check_call(kind):
        assert all(not s.in_transaction() for s in a.sessions)
        calls.append(kind)
    def transcribe(content):
        check_call("transcribe")
        return reference["transcript"]
    def extract(item):
        check_call("extract")
        assert reference["extraction"]["lines"][0]["evidence"] in item.reply_text
        return reference["extraction"]
    args = dict(extractor=SimpleNamespace(model="fixture", extract=extract),
                transcriber=SimpleNamespace(transcribe=transcribe), now=FIXED_NOW)
    if filename.endswith(".png"):
        with pytest.raises(ConfirmationRequired):
            parse_document(a.factory, a.tenant, id_, **args)
        assert calls == []
    with pytest.raises(SourcingNotFound):
        parse_document(a.factory, uuid4(), id_, **args)
    ret = parse_document(a.factory, a.tenant, id_, pii_confirmed=True, **args)
    scanned = filename == "empty-page.pdf"
    assert ret["parse_status"] == ("NO_TEXT_LAYER" if scanned else "PARSED")
    assert ret["status"] == "NEEDS_REVIEW"
    parse_document(a.factory, a.tenant, id_, pii_confirmed=True, **args)
    expected = {"chat-image.png": ["transcribe", "extract"], "paper-offer.pdf": ["extract"]}
    assert calls == expected.get(filename, [])
    session = a.session
    document = documents.get_document(session, a.tenant, id_)
    quote = session.get(CarrierQuote, a.quote)
    assert quote.extraction_attempts == int(bool(calls))
    assert all(doc.parse_status == "PENDING" for doc in documents.documents_for(session, a.tenant, quote.reply_message_id)
               if doc.id != id_)
    lines = repo.list_quote_lines(session, a.tenant, a.quote)
    if scanned:
        assert not lines and "PDF_SCANNED_USE_SCREENSHOT" in {i["code"] for i in quote.validation_issues}
        return
    assert len(lines) == 1
    line = lines[0]
    snapshot = quote.extraction_raw["document_lines"][str(line.id)]
    assert snapshot["fields"]["amount_text"] == line.amount_text
    assert snapshot["model"] == ("deterministic" if filename.endswith(".xlsx") else "fixture")
    assert "EVIDENCE_NOT_FOUND" not in {i["code"] for i in line.validation_issues}
    view = source_view(session, a.tenant, line.id)
    assert view["document_id"] == str(id_) and view["locator"] == ("LLM_HINT" if filename.endswith(".png") else "EXACT")
    if filename.endswith(".png"):
        assert len(view["bbox"]) == 4 and document.transcript_boxes
        assert "SOURCE_IS_IMAGE_VERIFY_AGAINST_IMAGE" in {i["code"] for i in quote.validation_issues}
        assert any(e.action == "PII_CONFIRMED" for e in repo.list_sourcing_events(session, a.tenant, entity_id=id_))
    else:
        assert view.get("cells") or view.get("text_window")
    # An amount seen in the outer message cannot support a document-derived line.
    line.amount_text = "99999"
    assert "EVIDENCE_NOT_FOUND" in {i["code"] for i in validate_quote(session, a.tenant, quote, now=FIXED_NOW)}


def test_document_failure_is_committed_without_disclosing_content(attached):
    a = attached
    def extract(item):
        raise TimeoutError("private")
    extractor = SimpleNamespace(model="fixture", extract=extract)
    with pytest.raises(CarrierExtractionError) as error:
        parse_document(a.factory, a.tenant, a.docs["paper-offer.pdf"], extractor=extractor)
    assert error.value.code == "LLM_TIMEOUT"
    doc = documents.get_document(a.session, a.tenant, a.docs["paper-offer.pdf"])
    assert doc.parse_status == "FAILED" and doc.parse_error_code == "LLM_TIMEOUT"
    assert repo.list_quote_lines(a.session, a.tenant, a.quote) == []
