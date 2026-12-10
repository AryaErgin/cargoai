from datetime import timedelta
from email.message import EmailMessage
from io import BytesIO
from uuid import UUID, uuid4

from PIL import Image
import pytest

from conftest import FIXED_NOW
from database.models import CarrierQuote, CarrierReplyMessage
from database.repositories import carrier_reply_repository as repo
from sourcing import benchmark_candidates, documents, operator_views, provenance, replies, retention
from sourcing.exceptions import InvalidSourcingRequest, SourcingNotFound
from test_reply_commands import draft_rfqs

pytestmark = pytest.mark.usefixtures("no_network")


def png():
    stream = BytesIO()
    Image.new("RGB", (2, 3)).save(stream, format="PNG")
    return stream.getvalue()


def test_document_store_chat_and_purge_coordinates(sourcing_world):
    w = sourcing_world
    session, tenant = w.session, w.tenant_id
    rfq = draft_rfqs(w)[0]
    content = "USD 1284 per container"
    chat = "[10.12.26 14:03] Sender: " + content
    msg = replies.ingest_chat(session, tenant, chat, carrier_rfq_id=rfq.id, now=FIXED_NOW)
    assert msg["match_method"] == "MANUAL" and msg["carrier_rfq_id"] == str(rfq.id)
    assert replies.ingest_chat(session, tenant, chat, carrier_rfq_id=rfq.id)["duplicate"]
    row = session.get(CarrierReplyMessage, UUID(msg["message_id"]))
    assert row.reply_text == content and row.body_text == chat
    quote = session.get(CarrierQuote, UUID(msg["carrier_quote_id"]))
    assert quote.submission_channel == "MESSAGING"
    line = repo.create_quote_line(session, tenant, carrier_quote_id=quote.id, line_no=1, line_source="EXTRACTED",
                                  raw_label="Freight", amount_text="1284", evidence="1284 per")
    provenance.register_message_line(session, tenant, line, row)
    result = provenance.source_view(session, tenant, line.id)
    assert result["text_window"][result["char_start"]:result["char_end"]] == "1284 per"
    foreign = w.new_tenant("cross-document-flow")
    with pytest.raises(SourcingNotFound):
        provenance.source_view(session, foreign, line.id)
    with pytest.raises(SourcingNotFound):
        replies.ingest_image(session, foreign, png(), carrier_rfq_id=rfq.id)
    mail = EmailMessage()
    mail["Subject"] = rfq.reference_code
    mail["From"] = rfq.recipient_email
    mail.set_content("Attached documents.")
    mail.add_attachment(png(), maintype="image", subtype="png", filename="review.png")
    mail.add_attachment(b"sample", maintype="application", subtype="octet-stream", filename="sample.bin")
    receipt = replies.ingest_eml(session, tenant, mail.as_bytes(), now=FIXED_NOW)
    details = operator_views.reply_detail(session, tenant, UUID(receipt["message_id"]))
    assert len(details["documents"]) == 2 and "PRICES_MAY_BE_IN_ATTACHMENT" in details["warnings"]
    doc = next(d for d in details["documents"] if d["kind"] == "IMAGE")
    doc_id = UUID(doc["document_id"])
    assert documents.file_content(session, tenant, doc_id)[0].startswith(b"\x89PNG")
    with pytest.raises(SourcingNotFound):
        documents.file_content(session, foreign, doc_id)
    quote.status = "REJECTED"
    session.get(CarrierQuote, UUID(receipt["carrier_quote_id"])).status = "REJECTED"
    now = FIXED_NOW + timedelta(days=800)
    assert retention.plan_purge(session, tenant, now=now, months=1).counts["attachments"] == 2
    assert documents.get_document(session, tenant, doc_id).content is not None
    retention.execute_purge(session, tenant, now=now, months=1)
    assert documents.get_document(session, tenant, doc_id).content is None
    after = provenance.source_view(session, tenant, line.id)
    assert after["purged"] and after["char_start"] == result["char_start"] and "text_window" not in after
    assert line.amount_text == "1284"
    with pytest.raises(SourcingNotFound):
        documents.file_content(session, tenant, doc_id)


def test_anonymized_candidate_only_writes_to_review_dir(sourcing_world, monkeypatch, tmp_path):
    w = sourcing_world
    rfq = draft_rfqs(w)[0]
    offer = "Write to person@carrier.test or +90 555 123 45 67. " + rfq.reference_code + " freight 1284 USD"
    reply = replies.ingest_pasted(w.session, w.tenant_id, offer, from_address=rfq.recipient_email)
    qid = UUID(reply["carrier_quote_id"])
    repo.create_quote_line(w.session, w.tenant_id, carrier_quote_id=qid, line_no=1, line_source="MANUAL",
        raw_label="Freight", amount_text="1284", amount=1284, currency="USD", status="ACCEPTED")
    monkeypatch.setattr(benchmark_candidates, "CANDIDATES", tmp_path)
    result = benchmark_candidates.export_candidate(w.session, w.tenant_id, qid)
    output = (tmp_path / result["candidate"]).read_text(encoding="utf-8")
    assert "contact@example.com" in output and "1284" in output and "[phone]" in output
    assert rfq.reference_code not in output and "person@carrier.test" not in output
    with pytest.raises(InvalidSourcingRequest):
        benchmark_candidates.anonymize("Call +1 (22) 33-44-55-66", [])
    with pytest.raises(SourcingNotFound):
        benchmark_candidates.export_candidate(w.session, w.new_tenant("cross-candidate"), qid)
