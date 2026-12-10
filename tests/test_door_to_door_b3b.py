"""Door-to-door group B3b: scope-aware inland haulage side, INLAND_SIDE_UNCONFIRMED and the 0013 address guard."""
from datetime import date
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text

from conftest import FIXED_NOW
from database.models import QuoteRequest, Rate
from database.repositories import carrier_reply_repository as repo
from database.repositories import sourcing_repository as sourcing_repo
from sourcing import quote_review as review
from sourcing.charge_components import inland_side_unconfirmed, resolve_component
from sourcing.exceptions import SourcingConflict
from sourcing.extraction_validation import validate_quote
from sourcing.quote_checks import validate_lines_pure
from sourcing.replies import ingest_pasted
from sourcing.service import start_sourcing

pytestmark = pytest.mark.usefixtures("no_network")

DELIVERY_ADDRESS = "Hafenstrasse 12, 20457 Hamburg"
PICKUP_ADDRESS = "Organize Sanayi, Mersin"
EVIDENCE = "On-carriage to door USD 300"
BOTH = ["DELIVERY", "DESTINATION", "FREIGHT", "ORIGIN", "PICKUP"]


# --- Pure resolution --------------------------------------------------------------------------------------

@pytest.mark.parametrize("component", ["PICKUP", None, "UNKNOWN", "ORIGIN", "DELIVERY"])
def test_delivery_only_scope_puts_unconfirmed_haulage_on_carriage(component):
    scope = ["DELIVERY", "DESTINATION", "FREIGHT"]
    expected = None if component == "DELIVERY" else "COMPONENT_CORRECTED"
    assert resolve_component("INLAND_HAULAGE", component, requested=scope) == ("DELIVERY", expected)
    # The operator's explicit choice is kept, even outside the requested scope.
    assert resolve_component("INLAND_HAULAGE", "PICKUP", requested=scope, confirmed=True) == ("PICKUP", None)
    assert not inland_side_unconfirmed("INLAND_HAULAGE", requested=scope, confirmed=False)


@pytest.mark.parametrize("scope", [None, [], ["FREIGHT"], ["DESTINATION", "FREIGHT"], ["FREIGHT", "ORIGIN", "PICKUP"],
                                   BOTH])
@pytest.mark.parametrize("component", ["PICKUP", None, "DELIVERY", "ORIGIN"])
def test_other_scopes_keep_the_scope_free_rule(scope, component):
    assert resolve_component("INLAND_HAULAGE", component, requested=scope) == resolve_component("INLAND_HAULAGE", component)


def test_both_sides_requested_needs_confirmation_and_other_charges_never_do():
    assert inland_side_unconfirmed("INLAND_HAULAGE", requested=BOTH, confirmed=False)
    assert not inland_side_unconfirmed("INLAND_HAULAGE", requested=BOTH, confirmed=True)
    assert not inland_side_unconfirmed("INLAND_HAULAGE", requested=None, confirmed=False)
    assert not inland_side_unconfirmed("INLAND_HAULAGE", requested=["FREIGHT", "PICKUP"], confirmed=False)
    for code in ("ORIGIN_THC", "DOCUMENTATION", "OCEAN_FREIGHT", "UNKNOWN_CODE"):
        assert not inland_side_unconfirmed(code, requested=BOTH, confirmed=False)
        assert resolve_component(code, "DELIVERY", requested=["DELIVERY"]) == resolve_component(code, "DELIVERY")


def _snapshot(scope):
    return {"requested_components": scope, "equipment_code": "40HC", "requested_currency": "USD",
            "valid_from": date(2026, 11, 1), "valid_to": date(2026, 11, 30), "effective_date": date(2026, 11, 20),
            "today": date(2026, 11, 10)}


def _pure_line(**values):
    line = {"id": "1", "status": "ACCEPTED", "line_source": "MANUAL", "amount_text": "100", "currency": "USD",
            "basis": "PER_CONTAINER", "charge_code": "OCEAN_FREIGHT", "component": "FREIGHT", "equipment_code": "40HC",
            "mandatory": True, "all_in": False, "evidence": ""}
    line.update(values)
    return line


def test_pure_validation_ack_params_are_line_id_and_charge_code_only():
    lines = [_pure_line(), _pure_line(id="2", charge_code="INLAND_HAULAGE", component="PICKUP")]
    issues = [i for i in validate_lines_pure(lines, "", _snapshot(BOTH)) if i["code"] == "INLAND_SIDE_UNCONFIRMED"]
    assert issues == [{"code": "INLAND_SIDE_UNCONFIRMED", "severity": "ACK", "line_id": "2",
                       "params": {"charge_code": "INLAND_HAULAGE"}}]
    lines[1]["component_confirmed"] = True
    assert not [i for i in validate_lines_pure(lines, "", _snapshot(BOTH)) if i["code"] == "INLAND_SIDE_UNCONFIRMED"]


# --- Through the database ---------------------------------------------------------------------------------

def _offer(w, *, term, role="BUYER", pickup=None, delivery=DELIVERY_ADDRESS, component="PICKUP"):
    session, tenant = w.session, w.tenant_id
    res = start_sourcing(session, tenant, w.request(customer_role=role, incoterm=term, pickup_address=pickup,
                                                     delivery_address=delivery), now=FIXED_NOW)
    rfq = sourcing_repo.list_carrier_rfqs(session, tenant, quote_request_id=UUID(res["quote_request_id"]))[0]
    response = ingest_pasted(session, tenant, f"Freight USD 900\n{EVIDENCE}", subject=rfq.reference_code,
                             from_address=rfq.recipient_email, now=FIXED_NOW)
    quote = repo.get_carrier_quote(session, tenant, UUID(response["carrier_quote_id"]))
    quote.status = "EXTRACTION_FAILED"
    review.update_quote(session, tenant, quote.id, {"valid_from": "2026-11-01", "valid_to": "2026-11-30"}, now=FIXED_NOW)
    freight = _add(w, quote, charge_code="OCEAN_FREIGHT", component="FREIGHT", amount_text="900")
    # As the extractor stores it: it can only state PICKUP (or UNKNOWN -> NULL) for inland haulage.
    haulage = repo.create_quote_line(session, tenant, carrier_quote_id=quote.id, line_no=repo.next_line_no(
        session, tenant, quote.id), line_source="EXTRACTED", status="PROPOSED", raw_label="On-carriage to door",
        charge_type_code="INLAND_HAULAGE", component=component, amount_text="300", currency="USD",
        basis="PER_CONTAINER", evidence=EVIDENCE)
    session.flush()
    return quote, freight, haulage, rfq


def _add(w, quote, **fields):
    payload = {"raw_label": "Charge", "currency": "USD", "basis": "PER_CONTAINER", "amount_text": "100", **fields}
    res = review.add_quote_line(w.session, w.tenant_id, quote.id, payload, now=FIXED_NOW)
    return repo.get_quote_line(w.session, w.tenant_id, UUID(res["line_id"]))


def _accept(w, quote, *lines):
    for line in lines:
        review.update_quote_line(w.session, w.tenant_id, quote.id, line.id,
                                 {"status": "ACCEPTED", "reason_code": "OPERATOR_CHOICE"}, now=FIXED_NOW)


def _codes(w, quote, line=None):
    issues = validate_quote(w.session, w.tenant_id, quote, now=FIXED_NOW)
    return {i["code"] for i in issues if line is None or i["line_id"] == str(line.id)}


@pytest.mark.parametrize("component", ["PICKUP", None])
def test_buyer_fob_delivery_reply_resolves_on_carriage(sourcing_world, component):
    w = sourcing_world
    quote, freight, haulage, rfq = _offer(w, term="FOB", component=component)
    assert rfq.requested_components == ["DELIVERY", "DESTINATION", "FREIGHT"]
    _accept(w, quote, freight, haulage)
    codes = _codes(w, quote, haulage)
    assert haulage.component == "DELIVERY"
    assert not codes & {"COMPONENT_NOT_REQUESTED", "INLAND_SIDE_UNCONFIRMED", "EVIDENCE_NOT_FOUND"}
    missing = [i for i in validate_quote(w.session, w.tenant_id, quote, now=FIXED_NOW)
               if i["code"] == "REQUESTED_COMPONENT_MISSING"]
    assert [i["params"]["component"] for i in missing] == ["DESTINATION"]


def test_buyer_fob_operator_can_still_choose_pickup(sourcing_world):
    w = sourcing_world
    quote, freight, haulage, _ = _offer(w, term="FOB")
    _accept(w, quote, freight)
    validate_quote(w.session, w.tenant_id, quote, now=FIXED_NOW)
    assert haulage.component == "DELIVERY"
    review.update_quote_line(w.session, w.tenant_id, quote.id, haulage.id, {"component": "PICKUP", "status": "ACCEPTED",
                             "reason_code": "CARRIER_CLARIFIED"}, now=FIXED_NOW)
    _accept(w, quote, haulage)  # editing an extracted line needs a separate acceptance
    assert haulage.component == "PICKUP"
    assert "COMPONENT_NOT_REQUESTED" in _codes(w, quote, haulage)


def test_buyer_exw_both_addresses_needs_ack_until_operator_confirms(sourcing_world):
    w = sourcing_world
    quote, freight, haulage, rfq = _offer(w, term="EXW", pickup=PICKUP_ADDRESS)
    assert rfq.requested_components == BOTH
    _accept(w, quote, freight, haulage)
    issues = validate_quote(w.session, w.tenant_id, quote, now=FIXED_NOW)
    side = [i for i in issues if i["code"] == "INLAND_SIDE_UNCONFIRMED"]
    assert side == [{"code": "INLAND_SIDE_UNCONFIRMED", "severity": "ACK", "line_id": str(haulage.id),
                     "params": {"charge_code": "INLAND_HAULAGE"}}]
    assert haulage.component == "PICKUP"
    assert any(i["code"] == "INLAND_SIDE_UNCONFIRMED" for i in haulage.validation_issues)
    # Approval requires acknowledging it like any other ACK.
    with pytest.raises(SourcingConflict) as error:
        review.approve_quote(w.session, w.tenant_id, quote.id, {}, now=FIXED_NOW)
    assert "INLAND_SIDE_UNCONFIRMED" in error.value.metadata["missing"]
    # The operator's explicit side choice clears it (the edit is recorded as a component correction).
    review.update_quote_line(w.session, w.tenant_id, quote.id, haulage.id, {"component": "DELIVERY", "status": "ACCEPTED",
                             "reason_code": "CARRIER_CLARIFIED"}, now=FIXED_NOW)
    assert haulage.component == "DELIVERY" and "INLAND_SIDE_UNCONFIRMED" not in _codes(w, quote)
    review.update_quote_line(w.session, w.tenant_id, quote.id, haulage.id, {"component": "PICKUP", "status": "ACCEPTED",
                             "reason_code": "CARRIER_CLARIFIED"}, now=FIXED_NOW)
    assert haulage.component == "PICKUP" and "INLAND_SIDE_UNCONFIRMED" not in _codes(w, quote)


def test_buyer_exw_ack_approval_keeps_pickup(sourcing_world):
    w = sourcing_world
    quote, freight, haulage, _ = _offer(w, term="EXW", pickup=PICKUP_ADDRESS)
    _accept(w, quote, freight, haulage)
    issues = validate_quote(w.session, w.tenant_id, quote, now=FIXED_NOW)
    ids = {str(freight.id), str(haulage.id)}
    acks = sorted({i["code"] for i in issues if i["severity"] == "ACK" and (not i["line_id"] or i["line_id"] in ids)})
    assert "INLAND_SIDE_UNCONFIRMED" in acks
    review.approve_quote(w.session, w.tenant_id, quote.id, {"acknowledged_warnings": acks}, now=FIXED_NOW)
    assert w.session.get(Rate, haulage.created_rate_id).charge_components == ["FREIGHT", "PICKUP"]


def test_manual_line_with_explicit_side_needs_no_ack(sourcing_world):
    w = sourcing_world
    quote, freight, haulage, _ = _offer(w, term="EXW", pickup=PICKUP_ADDRESS)
    review.update_quote_line(w.session, w.tenant_id, quote.id, haulage.id, {"status": "DISCARDED",
                             "reason_code": "OPERATOR_CHOICE"}, now=FIXED_NOW)
    manual = _add(w, quote, raw_label="Delivery trucking", charge_code="INLAND_HAULAGE", component="DELIVERY")
    implicit = _add(w, quote, raw_label="Trucking", charge_code="INLAND_HAULAGE")
    assert "INLAND_SIDE_UNCONFIRMED" not in _codes(w, quote, manual)
    assert "INLAND_SIDE_UNCONFIRMED" in _codes(w, quote, implicit) and implicit.component == "PICKUP"


def test_v6_rfq_is_unchanged(sourcing_world):
    w = sourcing_world
    quote, freight, haulage, rfq = _offer(w, term="FOB")
    rfq.template_version, rfq.requested_components = "rfq_ocean_fcl_en_v6", ["DESTINATION", "FREIGHT"]
    haulage.component = "PICKUP"
    _accept(w, quote, freight, haulage)
    codes = _codes(w, quote, haulage)
    assert haulage.component == "PICKUP" and "COMPONENT_NOT_REQUESTED" in codes
    assert "INLAND_SIDE_UNCONFIRMED" not in codes
    # Legacy snapshot (NULL) derived from v6 never contains DELIVERY even with a stored delivery address.
    rfq.requested_components = None
    codes = _codes(w, quote, haulage)
    assert haulage.component == "PICKUP" and "COMPONENT_NOT_REQUESTED" in codes


# --- Migration 0013 address guard -------------------------------------------------------------------------

def _config(connection):
    cfg = Config("alembic.ini")
    cfg.attributes["connection"] = connection
    return cfg


def test_0013_downgrade_refuses_when_a_delivery_address_exists(sourcing_world, sourcing_engine):
    w = sourcing_world
    # SELLER FOB: the address is stored but no RFQ requests DELIVERY, so only the address guard applies.
    res = start_sourcing(w.session, w.tenant_id, w.request(incoterm="FOB", customer_role="SELLER",
                                                           delivery_address=DELIVERY_ADDRESS), now=FIXED_NOW)
    assert w.session.get(QuoteRequest, UUID(res["quote_request_id"])).delivery_address == DELIVERY_ADDRESS
    w.session.commit()
    w.session.close()
    with pytest.raises(RuntimeError, match="delivery address"):
        with sourcing_engine.begin() as connection:
            command.downgrade(_config(connection), "0012_inland")
    with sourcing_engine.begin() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0013_d2d"
        assert connection.execute(text("SELECT count(*) FROM quote_requests WHERE delivery_address IS NOT NULL")).scalar() == 1
        connection.execute(text("UPDATE quote_requests SET delivery_address = NULL"))
        command.downgrade(_config(connection), "0012_inland")
        command.upgrade(_config(connection), "head")
