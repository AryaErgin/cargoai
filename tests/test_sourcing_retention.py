from datetime import datetime, timezone
from uuid import UUID

import pytest

from conftest import FIXED_NOW
from database.models import CarrierQuote, CarrierReplyMessage, SupplierContact
from database.repositories import carrier_reply_repository as repo
from sourcing import replies, retention
from sourcing.exceptions import SourcingNotFound
from test_reply_commands import draft_rfqs, raw_offer

pytestmark = pytest.mark.usefixtures("no_network")


@pytest.mark.parametrize("year,month,day,expected", [(2024, 3, 31, (2024, 2, 29)), (2025, 3, 31, (2025, 2, 28)),
                                                     (2025, 1, 31, (2024, 12, 31))])
def test_calendar_month(year, month, day, expected):
    result = retention.months_before(datetime(year, month, day, 10, tzinfo=timezone.utc), 1)
    assert (result.year, result.month, result.day, result.hour) == (*expected, 10)


def test_dry_run_execution_isolation_and_repeat(sourcing_world):
    w = sourcing_world
    s, tenant = w.session, w.tenant_id
    other = w.new_tenant("foreign-retention")
    foreign = replies.ingest_pasted(s, other, "Retained", now=FIXED_NOW)
    first, second = draft_rfqs(w)
    raw = raw_offer(first)
    closed = replies.ingest_eml(s, tenant, raw, filename="confidential.eml", now=FIXED_NOW)
    opened = replies.ingest_pasted(s, tenant, "Open reply", subject=second.reference_code, now=FIXED_NOW)
    quote = s.get(CarrierQuote, UUID(closed["carrier_quote_id"]))
    quote.status, quote.notes = "REJECTED", "withdrawn by email"
    closed_msg = s.get(CarrierReplyMessage, UUID(closed["message_id"]))
    first.status = "CANCELLED"
    now = FIXED_NOW.replace(year=2028)
    options = {"now": now, "months": 1}
    prev_events = len(repo.list_sourcing_events(s, tenant))
    dry = retention.plan_purge(s, tenant, **options)
    assert dry.counts["messages"] == dry.counts["documents"] == dry.counts["rfqs"] == 1
    assert dry.skipped["skipped_open_review"] == 1 and closed_msg.subject and quote.notes
    assert len(repo.list_sourcing_events(s, tenant)) == prev_events
    actual = retention.execute_purge(s, tenant, **options)
    assert actual == dry and closed_msg.reply_text is None and closed_msg.purged_at == now and quote.notes is None
    assert first.recipient_email == "purged@purged.invalid" and "purged" in first.body
    assert s.get(SupplierContact, first.supplier_contact_id).is_active
    assert s.get(CarrierReplyMessage, UUID(opened["message_id"])).reply_text == "Open reply"
    assert s.get(CarrierReplyMessage, UUID(foreign["message_id"])).body_text == "Retained"
    assert not any(retention.execute_purge(s, tenant, **options).counts.values())
    assert replies.ingest_eml(s, tenant, raw)["duplicate"]
    assert repo.get_reply_document(s, tenant, closed_msg.source_document_id).original_filename is None


def test_contact_erasure_with_open_offer(sourcing_world):
    w = sourcing_world
    rfq = draft_rfqs(w)[0]
    msg = replies.ingest_pasted(w.session, w.tenant_id, "Contact-specific offer", subject=rfq.reference_code,
                                from_address=rfq.recipient_email, now=FIXED_NOW)
    contact = w.session.get(SupplierContact, rfq.supplier_contact_id)
    with pytest.raises(SourcingNotFound):
        retention.erase_contact(w.session, w.new_tenant("foreign-erase"), contact.id, execute=True)
    counts = retention.erase_contact(w.session, w.tenant_id, contact.id)
    assert counts["open_quotes"] == 1 and counts["messages"] == 1 and contact.is_active
    assert retention.erase_contact(w.session, w.tenant_id, contact.id, execute=True) == counts
    erased = w.session.get(CarrierReplyMessage, UUID(msg["message_id"]))
    assert erased.checksum and not erased.from_address and not erased.body_text
    assert rfq.recipient_email == contact.email and not contact.is_active and not contact.is_rfq_recipient
    assert contact.name is None and not any(retention.erase_contact(w.session, w.tenant_id, contact.id, execute=True).values())
