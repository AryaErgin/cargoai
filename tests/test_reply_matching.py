"""P2-B5: only explicit signals match. Sender identity ranks manual suggestions within one tenant."""
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.email_intake import decode_email_envelope
from conftest import FIXED_NOW
from database.models import SourceDocument
from database.repositories import carrier_reply_repository as repo
from database.repositories.sourcing_repository import list_carrier_rfqs
from database.repositories.supplier_repository import create_supplier_contact
from sourcing.inbound import normalize_pasted
from sourcing.reply_matcher import match_reply, match_warnings
from sourcing.service import start_sourcing

pytestmark = pytest.mark.usefixtures("no_network")

CODE_A, CODE_B = "CAI-RFQ-12345678", "CAI-RFQ-ABCDEFGH"


class FakeLookups:
    def __init__(self):
        self.rfqs = [SimpleNamespace(id=uuid4(), reference_code=code, outbound_message_id=mid,
                                     supplier_id=uuid4(), status="SENT", sent_at=FIXED_NOW, response_due_at=FIXED_NOW)
                     for code, mid in [(CODE_A, "<a@x.test>"), (CODE_B, "<b@x.test>")]]

    def by_codes(self, values):
        return [r for r in self.rfqs if r.reference_code in values]

    def by_message_ids(self, values):
        return [r for r in self.rfqs if r.outbound_message_id in values]

    def sender_relations(self, supplier_id, address):
        return True, True, False


@pytest.mark.parametrize("subject,body,reply_to,refs,status,method", [
    (CODE_A, "offer", None, [], "MATCHED", "REFERENCE_CODE"),
    ("offer", "> --- CargoAI reference: cai-rfq-12345678 (please keep in reply) ---", None, [], "MATCHED", "REFERENCE_CODE"),
    ("", "offer", "<a@x.test>", [], "MATCHED", "IN_REPLY_TO"),
    ("", "offer", None, ["<unknown@x.test>", "<a@x.test>"], "MATCHED", "IN_REPLY_TO"),
    (CODE_A, CODE_A.lower(), "<a@x.test>", ["<a@x.test>"], "MATCHED", "REFERENCE_CODE"),
    (CODE_A, "offer", "<b@x.test>", [], "AMBIGUOUS", None),
    (CODE_A, CODE_B, None, [], "AMBIGUOUS", None),
    ("", "offer", "<b@x.test>", ["<a@x.test>"], "AMBIGUOUS", None),
    ("", "offer", None, [], "UNMATCHED", None),
    ("", CODE_A + "Z", None, [], "UNMATCHED", None),
])
def test_matching_signals(subject, body, reply_to, refs, status, method):
    lookups = FakeLookups()
    envelope = {**normalize_pasted(body, subject, "rates@x.test"), "in_reply_to": reply_to, "references": refs}
    result = match_reply(envelope, lookups)
    assert (result.match_status, result.match_method) == (status, method)
    if status == "MATCHED":
        assert result.carrier_rfq_id == lookups.rfqs[0].id
    else:
        assert result.carrier_rfq_id is None
    if status == "AMBIGUOUS":
        assert result.match_evidence["candidate_rfq_ids"] == sorted(str(r.id) for r in lookups.rfqs)


@pytest.mark.parametrize("status,sent,expected", [
    ("DRAFT", False, ["RFQ_NOT_SENT"]), ("APPROVED", False, ["RFQ_NOT_SENT"]),
    ("APPROVED", True, []), ("SENT", True, []), ("REPLIED", True, []),
    ("CANCELLED", True, ["RFQ_CANCELLED"]), ("CLOSED", True, ["RFQ_CLOSED"]),
])
def test_match_state_and_deadline(status, sent, expected):
    lookups = FakeLookups()
    rfq = lookups.rfqs[0]
    rfq.status, rfq.sent_at = status, FIXED_NOW if sent else None
    assert match_warnings(rfq, None, FIXED_NOW, lookups) == ["SENDER_MISSING", *expected]
    assert match_warnings(rfq, "rates@x.test", FIXED_NOW + timedelta(seconds=1), lookups) == [*expected, "LATE_REPLY"]


def draft(world, tenant, **changes):
    result = start_sourcing(world.session, tenant, world.request(**changes), now=FIXED_NOW)
    return list_carrier_rfqs(world.session, tenant, quote_request_id=UUID(result["quote_request_id"]))


def test_real_lookups_ignore_foreign_signals_and_include_inactive_contacts(sourcing_world):
    world = sourcing_world
    own = draft(world, world.tenant_id)[0]
    other = world.new_tenant("foreign")
    world.carrier(other, "Foreign", emails=("external@other.test",), capabilities=[world.lane("TRMER", "CNSHA")])
    foreign = draft(world, other)[0]
    lookups = repo.ReplyLookups(world.session, world.tenant_id)
    raw = (f"Subject: {foreign.reference_code}\nIn-Reply-To: {foreign.outbound_message_id}\n"
           "From: external@other.test\n\nour offer").encode()
    unknown = raw.replace(foreign.reference_code.encode(), b"CAI-RFQ-ZZZZZZZZ").replace(
        foreign.outbound_message_id.encode(), b"<unknown@none.test>")
    result = match_reply(decode_email_envelope(raw), lookups)
    assert result == match_reply(decode_email_envelope(unknown), lookups)
    assert result.match_status == "UNMATCHED" and result.match_warnings == ["UNKNOWN_REFERENCE_CODE"]
    assert match_reply(normalize_pasted("offer", None, own.recipient_email), lookups).match_status == "UNMATCHED"
    create_supplier_contact(world.session, world.tenant_id, supplier_id=own.supplier_id,
                            email="retired@carrier.test", is_active=False)
    world.carrier(world.tenant_id, "Other local carrier", emails=("sales@carrier.test",))
    cases = [("retired@carrier.test", []), ("new@carrier.test", ["SENDER_NOT_A_KNOWN_CONTACT"]),
             ("sales@carrier.test", ["SENDER_NOT_A_KNOWN_CONTACT", "SENDER_IS_OTHER_CARRIER_CONTACT"]),
             ("external@other.test", ["SENDER_DOMAIN_MISMATCH"]), (None, ["SENDER_MISSING"])]
    for address, warnings in cases:
        result = match_reply(normalize_pasted("offer", own.reference_code, address), lookups)
        assert result.match_warnings == [*warnings, "RFQ_NOT_SENT"]


def test_manual_suggestions_rank_candidates_exact_domain_then_time_and_code(sourcing_world):
    world = sourcing_world
    rows = [rfq for i in range(7) for rfq in draft(world, world.tenant_id, commodity=f"Textiles {i}")]
    assert len(rows) >= 12
    first = rows[0]
    for i, rfq in enumerate(rows):
        rfq.status = "SENT"
        rfq.sent_at = FIXED_NOW - timedelta(days=i // 4)
    first.status = "CANCELLED"
    rows[-1].status = "DRAFT"
    rows[1].sent_at = None
    rows[1].status = "APPROVED"
    world.session.flush()
    doc = SourceDocument(tenant_id=world.tenant_id, source_type="EMAIL", checksum="0" * 64)
    world.session.add(doc)
    world.session.flush()
    message = repo.create_reply_message(world.session, world.tenant_id, source_document_id=doc.id,
        channel="PASTED_TEXT", match_status="AMBIGUOUS", received_at=FIXED_NOW, checksum="1" * 64,
        from_address=first.recipient_email, match_evidence={"candidate_rfq_ids": [str(first.id)]})
    expected = [first] + sorted(rows[1:-1], key=lambda r: (r.supplier_id != first.supplier_id, r.sent_at is None,
        -r.sent_at.timestamp() if r.sent_at else 0, r.reference_code))
    assert repo.suggest_rfqs(world.session, world.tenant_id, message.id) == expected[:10]
    assert repo.suggest_rfqs(world.session, world.new_tenant("other-queue"), message.id) == []
    message.from_address = None
    assert repo.suggest_rfqs(world.session, world.tenant_id, message.id) == [first]
    assert message.match_status == "AMBIGUOUS" and message.carrier_rfq_id is None
