from datetime import timedelta
from email import policy
from email.parser import BytesParser
from io import StringIO
import json
from uuid import UUID

import pytest

from conftest import FIXED_NOW
from database.models import CarrierQuote
from database.repositories.sourcing_repository import list_carrier_rfqs
from sourcing import reminders, service
from sourcing.exceptions import InvalidSourcingRequest, InvalidTransition, SourcingConfigurationError, SourcingNotFound
from sourcing.outbound import DraftOnlySender
from sourcing.replies import ingest_pasted
from sourcing.retention import erase_contact

pytestmark = pytest.mark.usefixtures("no_network")


def sent_rfq(world):
    result = service.start_sourcing(world.session, world.tenant_id, world.request(), now=FIXED_NOW)
    rfq = list_carrier_rfqs(world.session, world.tenant_id, quote_request_id=UUID(result["quote_request_id"]))[0]
    service.approve_rfq(world.session, world.tenant_id, rfq.id, now=FIXED_NOW)
    service.mark_rfq_sent(world.session, world.tenant_id, rfq.id, now=FIXED_NOW)
    return rfq


def test_followup_is_an_offline_threaded_draft_and_only_recording_advances_count(sourcing_world, monkeypatch):
    world = sourcing_world
    rfq = sent_rfq(world)
    due = rfq.response_due_at
    args = world.session, world.tenant_id
    assert not reminders.list_reminders(*args, now=due)["overdue"]
    when = due + timedelta(seconds=1)
    monkeypatch.setattr(DraftOnlySender, "send", lambda *_: pytest.fail("No sender may be invoked"))
    overdue = reminders.list_reminders(*args, now=when)["overdue"]
    assert [r["rfq_id"] for r in overdue] == [str(rfq.id)]
    assert overdue[0]["can_follow_up"]
    first = reminders.followup_eml(*args, rfq.id, now=when)
    assert reminders.followup_eml(*args, rfq.id, now=when) == first
    msg = BytesParser(policy=policy.default).parsebytes(first)
    assert str(msg["To"]) == rfq.recipient_email
    assert msg["In-Reply-To"] == rfq.outbound_message_id
    assert msg["Message-ID"] != msg["In-Reply-To"]
    assert rfq.reference_code in msg["Subject"] and rfq.reference_code in msg.get_content()
    assert rfq.followup_count == 0 and rfq.last_followup_at is None
    reminders.mark_followup_sent(*args, rfq.id, now=when)
    assert rfq.followup_count == 1 and rfq.last_followup_at == when
    assert rfq.status == "SENT"
    new = BytesParser(policy=policy.default).parsebytes(reminders.followup_eml(*args, rfq.id, now=when))
    assert msg["Message-ID"] != new["Message-ID"]


def test_erasure_and_foreign_tenant_block_followup(sourcing_world):
    world = sourcing_world
    rfq = sent_rfq(world)
    when = rfq.response_due_at + timedelta(days=1)
    other = world.new_tenant("reminder-foreign")
    assert not reminders.list_reminders(world.session, other, now=when)["overdue"]
    for fn in (reminders.followup_eml, reminders.mark_followup_sent):
        with pytest.raises(SourcingNotFound):
            fn(world.session, other, rfq.id, now=when)
    erase_contact(world.session, world.tenant_id, rfq.supplier_contact_id, execute=True)
    row, = reminders.list_reminders(world.session, world.tenant_id, now=when)["overdue"]
    assert not row["can_follow_up"] and row["skip_reason"] == "CONTACT_PURGED"
    for fn in (reminders.followup_eml, reminders.mark_followup_sent):
        with pytest.raises(InvalidTransition):
            fn(world.session, world.tenant_id, rfq.id, now=when)
    assert rfq.followup_count == 0


def test_matched_message_suppresses_followup_and_expiry_dates_are_inclusive(sourcing_world):
    world = sourcing_world
    rfq = sent_rfq(world)
    args = world.session, world.tenant_id
    when = rfq.response_due_at + timedelta(days=1)
    receipt = ingest_pasted(*args, f"Reply for {rfq.reference_code}", now=when)
    quote = world.session.get(CarrierQuote, UUID(receipt["carrier_quote_id"]))
    quote.status, quote.valid_to = "NEEDS_REVIEW", when.date()
    # Historical SENT rows can also have a matched reply.
    rfq.status = "SENT"
    supplier = rfq.supplier_id
    dates = [when.date() + timedelta(days=d) for d in (-1, 1, 7, 8)]
    rows = [world.rate(world.tenant_id, supplier, "TRMER", "CNSHA", valid_to=end) for end in dates]
    world.rate(world.tenant_id, supplier, "TRMER", "CNSHA", valid_to=dates[1], status="DRAFT")
    world.session.flush()
    result = reminders.list_reminders(*args, now=when)
    assert not result["overdue"]
    assert [(r["kind"], r["id"]) for r in result["expiring"]] == [
        ("CARRIER_QUOTE", str(quote.id)), ("RATE", str(rows[1].id)), ("RATE", str(rows[2].id))]
    assert reminders.list_reminders(world.session, world.new_tenant("foreign-expiry"), now=when)["expiring"] == []
    with pytest.raises(InvalidTransition):
        reminders.followup_eml(*args, rfq.id, now=when)


def test_reminder_window_limits(sourcing_world, monkeypatch):
    args = sourcing_world.session, sourcing_world.tenant_id
    for days in (0, 61, True):
        with pytest.raises(InvalidSourcingRequest):
            reminders.list_reminders(*args, days=days, now=FIXED_NOW)
    monkeypatch.setenv("CARGOAI_REMINDER_EXPIRY_DAYS", "61")
    with pytest.raises(SourcingConfigurationError):
        reminders.list_reminders(*args, now=FIXED_NOW)
    assert "expiring" in reminders.list_reminders(*args, days=1, now=FIXED_NOW)


def test_reminders_cli_reads_the_same_tenant_queue(sourcing_world, sourcing_engine, monkeypatch):
    from sourcing import cli
    rfq = sent_rfq(sourcing_world)
    sourcing_world.session.commit()
    monkeypatch.setattr(reminders, "_now", lambda _: rfq.response_due_at + timedelta(days=1))
    output = StringIO()
    assert cli.main(["--tenant-id", str(sourcing_world.tenant_id), "reminders", "--days", "14"],
                    engine=sourcing_engine, stdout=output) == 0
    row, = json.loads(output.getvalue())["overdue"]
    assert row["rfq_id"] == str(rfq.id) and row["followup_count"] == 0
