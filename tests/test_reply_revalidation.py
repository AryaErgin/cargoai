from datetime import date
from uuid import UUID

import pytest

from conftest import FIXED_NOW
from database.models import LocationAlias
from database.repositories import carrier_reply_repository as repo
from database.repositories.sourcing_repository import list_carrier_rfqs
from sourcing.lane_check import text_matches_location
from sourcing.replies import ingest_pasted, reassign_reply
from sourcing.service import start_sourcing

pytestmark = pytest.mark.usefixtures("no_network")


def test_reassignment_rechecks_existing_accepted_lines_in_new_scope(sourcing_world):
    world = sourcing_world
    session, tenant_id = world.session, world.tenant_id

    def draft(role, term):
        result = start_sourcing(session, tenant_id, world.request(customer_role=role, incoterm=term), now=FIXED_NOW)
        return list_carrier_rfqs(session, tenant_id, quote_request_id=UUID(result["quote_request_id"]))[0]

    old = draft("BUYER", "EXW")
    target = draft("SELLER", "FOB")
    result = ingest_pasted(session, tenant_id, "Our freight price is USD 900", subject=old.reference_code,
                           from_address=old.recipient_email, now=FIXED_NOW)
    quote = repo.get_carrier_quote(session, tenant_id, UUID(result["carrier_quote_id"]))
    quote.status = "NEEDS_REVIEW"
    quote.valid_from, quote.valid_to = date(2026, 12, 1), date(2026, 12, 31)
    quote.acknowledged_warnings = ["RFQ_NOT_SENT"]
    quote.validation_issues = [{"code": "FREIGHT_LINE_MISSING", "severity": "BLOCKING", "line_id": None, "params": {}}]
    other = world.new_tenant("private-port-alias")
    session.add_all([
        LocationAlias(tenant_id=tenant_id, location_id=world.locations["TRMER"], alias="Çıkış Limanı"),
        LocationAlias(tenant_id=other, location_id=world.locations["CNSHA"], alias="Receiving Bay"),
    ])
    amount_issue = {"code": "AMOUNT_INVALID", "severity": "BLOCKING", "line_id": None, "params": {}}
    freight = repo.create_quote_line(session, tenant_id, carrier_quote_id=quote.id, line_no=1,
        line_source="MANUAL", status="ACCEPTED", raw_label="Ocean freight", charge_type_code="OCEAN_FREIGHT",
        amount_text="bad", component="FREIGHT", equipment_type_id=world.equipment["20GP"], currency="CAD",
        quoted_pod_text="Receiving Bay", validation_issues=[amount_issue])
    origin = repo.create_quote_line(session, tenant_id, carrier_quote_id=quote.id, line_no=2,
        line_source="MANUAL", status="ACCEPTED", raw_label="Origin charges", amount_text="100",
        component="ORIGIN", equipment_code_text="40HQ", quoted_pol_text="POL: Cikis Limani, TR",
        validation_issues=[{"code": "LANE_DIFFERS_FROM_REQUEST", "severity": "BLOCKING", "line_id": None, "params": {}}])
    reassign_reply(session, tenant_id, UUID(result["message_id"]), target.id, now=FIXED_NOW)
    assert quote.acknowledged_warnings == [] and quote.status == "NEEDS_REVIEW"
    assert quote.validation_issues and {i["code"] for i in quote.validation_issues} >= {
        "SCOPE_WITHOUT_FREIGHT", "RFQ_NOT_SENT", "VALIDITY_EXCLUDES_REQUEST_DATE"}
    assert "FREIGHT_LINE_MISSING" not in {i["code"] for i in quote.validation_issues}
    assert freight.status == "ACCEPTED" and freight.line_source == "MANUAL" and freight.amount_text == "bad"
    assert {i["code"] for i in freight.validation_issues} == {
        "AMOUNT_INVALID", "EQUIPMENT_NOT_REQUESTED", "LANE_DIFFERS_FROM_REQUEST", "COMPONENT_NOT_REQUESTED",
        "CURRENCY_DIFFERS", "FX_MISSING_FOR_PRICING", "MANUAL_LINE", "BASIS_MISSING"}
    assert {i["code"] for i in origin.validation_issues} == {
        "MANUAL_LINE", "UNMAPPED_CHARGE", "CURRENCY_MISSING", "BASIS_MISSING"}
    assert origin.amount_text == "100"


def test_port_name_matching_uses_accent_folding_and_whole_words():
    assert text_matches_location("POL: ÇIKIŞ LİMANI, TR", ["Cikis Limani"])
    assert not text_matches_location("NewShanghai East", ["Shanghai"])
