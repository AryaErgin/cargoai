"""P2-B6 carrier reply commands, with a real tenant-scoped SQLite database and no network."""
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from conftest import FIXED_NOW
from database.models import CarrierQuote, CarrierReplyMessage, SourceDocument, SourcingEvent
from database.repositories import carrier_reply_repository as repo
from database.repositories.sourcing_repository import list_carrier_rfqs
from sourcing import replies
from sourcing.exceptions import InvalidTransition, SourcingConflict, SourcingError, SourcingNotFound
from sourcing.service import start_sourcing

pytestmark = pytest.mark.usefixtures("no_network")

EML = Path(__file__).parent / "fixtures" / "carrier_replies" / "ocean_offer.eml"


def draft_rfqs(world, tenant=None):
    tenant = tenant or world.tenant_id
    result = start_sourcing(world.session, tenant, world.request(), now=FIXED_NOW)
    return list_carrier_rfqs(world.session, tenant, quote_request_id=UUID(result["quote_request_id"]))


def raw_offer(rfq):
    return (EML.read_bytes().replace(b"CAI-RFQ-12345678", rfq.reference_code.encode())
            .replace(b"rates@example.test", rfq.recipient_email.encode()))


def rows(world):
    session, tenant = world.session, world.tenant_id
    return tuple(session.scalar(select(func.count()).select_from(model).where(model.tenant_id == tenant))
                 for model in (SourceDocument, CarrierReplyMessage, CarrierQuote))


def test_eml_commit_and_idempotency(sourcing_world):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    rfq = draft_rfqs(world)[0]
    rfq.status, rfq.sent_at = "SENT", FIXED_NOW
    raw = raw_offer(rfq)
    before = rows(world)
    first = replies.ingest_eml(session, tenant, raw, filename="offer.eml", channel="API",
                               now=FIXED_NOW + timedelta(hours=2))
    session.commit()
    session.expire_all()
    message = session.get(CarrierReplyMessage, UUID(first["message_id"]))
    quote = session.get(CarrierQuote, UUID(first["carrier_quote_id"]))
    source = session.get(SourceDocument, message.source_document_id)
    assert first["match_method"] == "REFERENCE_CODE" and first["match_status"] == "MATCHED"
    assert first["carrier_rfq_id"] == str(rfq.id) and first["duplicate"] is False
    assert "PRICES_MAY_BE_IN_ATTACHMENT" in first["warnings"]
    assert any(issue["code"] == "PRICES_MAY_BE_IN_ATTACHMENT" and issue["severity"] == "ACK"
               for issue in quote.validation_issues)
    assert rfq.status == "REPLIED" and message.channel == "EML_UPLOAD"
    assert message.supplier_id == quote.supplier_id == source.supplier_id == rfq.supplier_id
    assert message.carrier_rfq_id == quote.carrier_rfq_id == rfq.id
    assert quote.reply_message_id == message.id and quote.source_document_id == source.id
    assert quote.status == "PENDING_EXTRACTION" and quote.submission_channel == "EMAIL"
    assert source.source_type == "EMAIL" and source.original_filename == "offer.eml"
    assert message.checksum == source.checksum == sha256(raw).hexdigest()
    assert message.received_at == source.received_at == FIXED_NOW + timedelta(minutes=30)
    assert message.attachments_ignored == 1 and message.raw_size_bytes == len(raw)
    assert rfq.reference_code in message.body_text
    assert message.reply_text == "Our ocean freight offer is USD 1,250 per container."
    assert rows(world) == tuple(count + 1 for count in before)

    # Reimport both an exact copy and a re-export with the same Message-ID but different content.
    for incoming in (raw, raw.replace(b"1,250", b"9,999")):
        result = replies.ingest_eml(session, tenant, incoming, channel="API", now=FIXED_NOW)
        assert result["duplicate"] is True
        assert (result["message_id"], result["carrier_quote_id"]) == (first["message_id"], first["carrier_quote_id"])
        assert rows(world) == tuple(count + 1 for count in before)
    events = repo.list_sourcing_events(session, tenant)
    assert sorted(e.action for e in events) == ["DUPLICATE_INGEST", "DUPLICATE_INGEST", "INGESTED", "MATCHED"]
    assert all(e.channel == "API" for e in events)
    assert sum("DIFFERENT_CONTENT" in str(e.details) for e in events) == 1
    assert all(rfq.recipient_email not in str(e.details) and "1,250" not in str(e.details) for e in events)
    assert "1,250" in message.body_text and "9,999" not in message.body_text


def test_pasted_headers_and_sender_cannot_assign_but_code_can(sourcing_world):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    first, second = draft_rfqs(world)
    body = f"In-Reply-To: {first.outbound_message_id}\nOur offer is USD 1100."
    result = replies.ingest_pasted(session, tenant, body, from_address=first.recipient_email, now=FIXED_NOW)
    message = session.get(CarrierReplyMessage, UUID(result["message_id"]))
    assert result["match_status"] == "UNMATCHED" and result["carrier_quote_id"] is None
    assert message.channel == "PASTED_TEXT" and message.received_at == FIXED_NOW
    assert replies.ingest_pasted(session, tenant, body.replace("\n", " \r\n"), from_address=first.recipient_email,
                                 now=FIXED_NOW)["message_id"] == result["message_id"]
    conflict = replies.ingest_pasted(session, tenant, first.reference_code + " " + second.reference_code, now=FIXED_NOW)
    assert conflict["match_status"] == "AMBIGUOUS"
    assert {row.id for row in replies.list_reply_queue(session, tenant)} == {message.id, UUID(conflict["message_id"])}
    explicit = replies.ingest_pasted(session, tenant, "Our offer is USD 1100.", subject=first.reference_code, now=FIXED_NOW)
    assert explicit["match_method"] == "REFERENCE_CODE" and explicit["carrier_rfq_id"] == str(first.id)
    assert "SENDER_MISSING" in explicit["warnings"] and first.status == "DRAFT"


@pytest.mark.parametrize("old_status,second_reply", [("SENT", False), ("APPROVED", False), ("SENT", True)])
def test_manual_assign_then_reassign_preserves_quote_and_provenance(sourcing_world, old_status, second_reply):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    old, new = draft_rfqs(world)
    old.status, old.sent_at = old_status, FIXED_NOW if old_status == "SENT" else None
    new.status, new.sent_at = "SENT", FIXED_NOW
    queued = replies.ingest_pasted(session, tenant, "An offer without a reference", from_address=old.recipient_email,
                                   now=FIXED_NOW)
    message_id = UUID(queued["message_id"])
    assigned = replies.assign_reply(session, tenant, message_id, old.id, now=FIXED_NOW)
    quote_id = UUID(assigned["carrier_quote_id"])
    assert old.status == "REPLIED" and assigned["match_method"] == "MANUAL"
    assert replies.list_reply_queue(session, tenant) == []
    if second_reply:
        replies.ingest_pasted(session, tenant, "Our second offer", subject=old.reference_code, now=FIXED_NOW)
    quote = session.get(CarrierQuote, quote_id)
    quote.status = "NEEDS_REVIEW"
    line = repo.create_quote_line(session, tenant, carrier_quote_id=quote.id, line_no=1, line_source="MANUAL",
                                  raw_label="Ocean freight", amount_text="1100", status="EDITED")
    moved = replies.reassign_reply(session, tenant, message_id, new.id, channel="API", now=FIXED_NOW)
    session.flush()
    session.expire_all()
    message = session.get(CarrierReplyMessage, message_id)
    source = session.get(SourceDocument, message.source_document_id)
    assert moved["carrier_quote_id"] == str(quote_id) and moved["match_method"] == "MANUAL"
    assert quote.carrier_rfq_id == message.carrier_rfq_id == new.id and new.status == "REPLIED"
    assert quote.supplier_id == message.supplier_id == source.supplier_id == new.supplier_id
    assert repo.list_quote_lines(session, tenant, quote_id) == [line] and line.amount_text == "1100"
    assert "SENDER_IS_OTHER_CARRIER_CONTACT" in message.match_warnings
    assert old.status == ("REPLIED" if second_reply else old_status)
    assert {"ASSIGNED", "REASSIGNED"} <= {e.action for e in repo.list_sourcing_events(session, tenant)}


def test_ignore_rejects_pending_quote_and_preserves_approved_quote(sourcing_world):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    rfq = draft_rfqs(world)[0]
    a = replies.ingest_pasted(session, tenant, "Automated response", subject=rfq.reference_code, now=FIXED_NOW)
    b = replies.ingest_pasted(session, tenant, "A reviewed offer", subject=rfq.reference_code, now=FIXED_NOW)
    quote_a = session.get(CarrierQuote, UUID(a["carrier_quote_id"]))
    quote_b = session.get(CarrierQuote, UUID(b["carrier_quote_id"]))
    quote_b.status = "APPROVED"
    reason = "Synthetic absence notice"
    ignored = replies.ignore_reply(session, tenant, UUID(a["message_id"]), reason, now=FIXED_NOW)
    assert ignored["match_status"] == "IGNORED" and quote_a.status == "REJECTED"
    assert session.get(CarrierReplyMessage, UUID(a["message_id"])).ignored_reason == quote_a.rejection_reason == reason
    with pytest.raises(SourcingError) as error:
        replies.ignore_reply(session, tenant, UUID(b["message_id"]), reason, now=FIXED_NOW)
    assert error.value.http_status == 409 and quote_b.status == "APPROVED"
    assert session.get(CarrierReplyMessage, UUID(b["message_id"])).match_status == "MATCHED"
    events = [e for e in repo.list_sourcing_events(session, tenant) if e.action == "IGNORED"]
    assert len(events) == 1 and reason not in str(events[0].details)


def test_foreign_tenant_commands_and_duplicate_detection_are_isolated(sourcing_world):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    rfq = draft_rfqs(world)[0]
    other = world.new_tenant("elsewhere")
    world.carrier(other, "Foreign Carrier", capabilities=[world.lane("TRMER", "CNSHA")])
    foreign_rfq = draft_rfqs(world, other)[0]
    raw = raw_offer(rfq)
    own = replies.ingest_eml(session, tenant, raw, now=FIXED_NOW)
    foreign = replies.ingest_eml(session, other, raw, now=FIXED_NOW)
    assert foreign["message_id"] != own["message_id"] and foreign["duplicate"] is False
    assert foreign["match_status"] == "UNMATCHED" and foreign["carrier_quote_id"] is None
    assert set(foreign["warnings"]) == {"UNKNOWN_REFERENCE_CODE", "PRICES_MAY_BE_IN_ATTACHMENT"}
    own_id, foreign_id = UUID(own["message_id"]), UUID(foreign["message_id"])
    with pytest.raises(SourcingNotFound):
        replies.assign_reply(session, tenant, foreign_id, rfq.id, now=FIXED_NOW)
    with pytest.raises(SourcingNotFound):
        replies.assign_reply(session, other, foreign_id, rfq.id, now=FIXED_NOW)
    with pytest.raises(SourcingNotFound):
        replies.reassign_reply(session, other, own_id, foreign_rfq.id, now=FIXED_NOW)
    with pytest.raises(SourcingNotFound):
        replies.reassign_reply(session, tenant, own_id, foreign_rfq.id, now=FIXED_NOW)
    with pytest.raises(SourcingNotFound):
        replies.ignore_reply(session, other, own_id, "Foreign", now=FIXED_NOW)
    with pytest.raises(SourcingNotFound):
        replies.ingest_eml(session, uuid4(), raw, now=FIXED_NOW)
    with pytest.raises(SourcingNotFound):
        replies.ingest_pasted(session, uuid4(), "Missing tenant", now=FIXED_NOW)
    assert [row.id for row in replies.list_reply_queue(session, other)] == [foreign_id]
    assert replies.list_reply_queue(session, tenant) == []


def test_late_write_failure_rolls_back_all_ingest_effects_and_allows_retry(sourcing_world):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    rfq = draft_rfqs(world)[0]
    rfq.status, rfq.sent_at = "SENT", FIXED_NOW
    before = rows(world)

    def fail_match_event(mapper, connection, target):
        if target.action == "MATCHED":
            raise RuntimeError("simulated audit failure")

    event.listen(SourcingEvent, "before_insert", fail_match_event)
    try:
        with pytest.raises(RuntimeError, match="simulated audit failure"):
            replies.ingest_eml(session, tenant, raw_offer(rfq), now=FIXED_NOW)
    finally:
        event.remove(SourcingEvent, "before_insert", fail_match_event)
    assert rows(world) == before and rfq.status == "SENT"
    assert repo.list_sourcing_events(session, tenant) == []
    retry = replies.ingest_eml(session, tenant, raw_offer(rfq), now=FIXED_NOW)
    assert retry["duplicate"] is False and rfq.status == "REPLIED"


def test_concurrent_sqlite_upload_can_retry_after_first_writer_commits(sourcing_world):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    rfq = draft_rfqs(world)[0]
    session.commit()
    raw = raw_offer(rfq)
    first = replies.ingest_eml(session, tenant, raw, now=FIXED_NOW)
    with Session(session.get_bind()) as second:
        second.connection().exec_driver_sql("PRAGMA busy_timeout=20")
        with pytest.raises(SourcingConflict):
            replies.ingest_eml(second, tenant, raw, now=FIXED_NOW)
        second.rollback()
        session.commit()
        retry = replies.ingest_eml(second, tenant, raw, now=FIXED_NOW)
        assert retry == {**first, "duplicate": True}


def test_ignore_refreshes_a_quote_approved_by_another_operator(sourcing_world):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    rfq = draft_rfqs(world)[0]
    result = replies.ingest_eml(session, tenant, raw_offer(rfq), now=FIXED_NOW)
    cached_quote = session.get(CarrierQuote, UUID(result["carrier_quote_id"]))
    session.commit()
    with Session(session.get_bind()) as reviewer, reviewer.begin():
        reviewer.get(CarrierQuote, cached_quote.id).status = "APPROVED"
    with pytest.raises(InvalidTransition):
        replies.ignore_reply(session, tenant, UUID(result["message_id"]), "Ignore old draft", now=FIXED_NOW)
    assert cached_quote.status == "APPROVED"
