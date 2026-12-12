"""Door-to-door group B3 (T-B8): migration 0013, DELIVERY scope rule, RFQ template v7 and delivery_address."""
from datetime import date, datetime
from decimal import Decimal
import hashlib
from io import StringIO
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError

from conftest import FIXED_NOW
from database.models import CarrierRFQ, CustomerQuotationDraft, Quote, QuoteRequest
from pricing.charge_scope import (C_TERMS, DELIVERY, DELIVERY_LINE, DESTINATION, TRAILING_LINES, charge_scope,
                                  requested_charge_lines)
from pricing.models import PricingRequest
from pricing.pricing_engine import price_quote
from sourcing import service
from sourcing.charge_components import legacy_requested_components, requested_components, resolve_component
from sourcing.customer_quote_template import render_customer_draft
from sourcing.exceptions import SourcingNotFound
from sourcing.models import StartSourcing
from sourcing.quote_checks import validate_lines_pure
from sourcing.rfq_template import TEMPLATE_VERSION, RFQContext, render_rfq

pytestmark = pytest.mark.usefixtures("no_network")

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "rfq_v6_golden.json").read_text(encoding="utf-8"))
ROLES = ("BUYER", "SELLER", "UNKNOWN", None)
INCOTERMS = ("EXW", "FCA", "FOB", "fob Shanghai", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP", "FAS", "DAT",
             None, "", "FOB or CIF", "free on board")
DELIVERY_ADDRESS = "Hafenstrasse 12, 20457 Hamburg"
ADDRESS_LINE = f"Delivery address: {DELIVERY_ADDRESS}"
ON_CARRIAGE_LINE = "- On-carriage / delivery from POD to consignee's premises"


def config(connection):
    cfg = Config("alembic.ini")
    cfg.attributes["connection"] = connection
    return cfg


# --- Scope rule (plan B.3, decision 4.1 #4) ---------------------------------------------------------------

def _customer_pays_destination(incoterm, role):
    code = charge_scope(incoterm, role).incoterm_code
    role = role or "UNKNOWN"
    if role == "BUYER" and code in ("EXW", "FCA", "FOB", *C_TERMS):
        return True
    if role == "SELLER" and code in ("DAP", "DPU", "DDP"):
        return True
    explicit = ("EXW", "FCA", "FOB", *C_TERMS, "DAP", "DPU", "DDP")
    return role == "UNKNOWN" or code not in explicit  # conservative default: both sides


@pytest.mark.parametrize("pickup", [False, True])
@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("incoterm", INCOTERMS)
def test_delivery_rule_matrix(incoterm, role, pickup):
    base = charge_scope(incoterm, role, has_pickup_address=pickup)
    # Additive keyword: the default is exactly the old behaviour.
    assert charge_scope(incoterm, role, has_pickup_address=pickup, has_delivery_address=False) == base
    scope = charge_scope(incoterm, role, has_pickup_address=pickup, has_delivery_address=True)
    assert (scope.rfq_required, scope.note_code, scope.note, scope.incoterm_code) == \
        (base.rfq_required, base.note_code, base.note, base.incoterm_code)
    expected = base.rfq_required and _customer_pays_destination(incoterm, role)
    if expected:
        assert scope.components == (*base.components, DELIVERY)
        assert DESTINATION in base.components  # delivery only ever accompanies destination charges
        assert scope.lines == (*base.lines[:-len(TRAILING_LINES)], DELIVERY_LINE, *TRAILING_LINES)
    else:
        assert scope == base
    assert requested_charge_lines(incoterm, role, has_pickup_address=pickup, has_delivery_address=True) == scope.lines


@pytest.mark.parametrize("incoterm,role,delivery", [
    ("EXW", "BUYER", True), ("FCA", "BUYER", True), ("FOB", "BUYER", True), ("CIF", "BUYER", True),
    ("CPT", "BUYER", True), ("DAP", "BUYER", False), ("DDP", "BUYER", False),
    ("EXW", "SELLER", False), ("FOB", "SELLER", False), ("CFR", "SELLER", False), ("CIP", "SELLER", False),
    ("DAP", "SELLER", True), ("DPU", "SELLER", True), ("DDP", "SELLER", True),
    ("FOB", "UNKNOWN", True), ("DDP", None, True), (None, "SELLER", True), ("FOB or CIF", "BUYER", True),
])
def test_delivery_rule_examples(incoterm, role, delivery):
    """Hand-written table independent of the matrix helper above."""
    assert (DELIVERY in charge_scope(incoterm, role, has_delivery_address=True).components) is delivery
    assert DELIVERY not in charge_scope(incoterm, role).components


def test_seller_ddp_delivery_line_follows_ddp_destination_line():
    lines = charge_scope("DDP", "SELLER", has_delivery_address=True).lines
    assert lines.index(DELIVERY_LINE) == lines.index(
        "Destination local charges and import customs clearance service fee "
        "(import duties, taxes and government fees excluded)") + 1


# --- Components and legacy mapping -----------------------------------------------------------------------

@pytest.mark.parametrize("delivery", [False, True])
@pytest.mark.parametrize("pickup", [False, True])
def test_v1_to_v6_never_derive_delivery(pickup, delivery):
    for version in range(1, 7):
        for incoterm in INCOTERMS:
            for role in ROLES:
                derived = legacy_requested_components(f"rfq_ocean_fcl_en_v{version}", incoterm, role,
                                                      has_pickup_address=pickup, has_delivery_address=delivery)
                assert derived == legacy_requested_components(f"rfq_ocean_fcl_en_v{version}", incoterm, role,
                                                              has_pickup_address=pickup)
                assert DELIVERY not in derived


@pytest.mark.parametrize("incoterm,role,expected", [
    ("FOB", "BUYER", ["DELIVERY", "DESTINATION", "FREIGHT"]),
    ("DDP", "SELLER", ["DELIVERY", "DESTINATION", "FREIGHT", "ORIGIN"]),
    ("FOB", "SELLER", ["ORIGIN"]),
    ("DAP", "BUYER", []),
])
def test_v7_legacy_mapping(incoterm, role, expected):
    assert legacy_requested_components("rfq_ocean_fcl_en_v7", incoterm, role, has_pickup_address=False,
                                       has_delivery_address=True) == expected
    assert requested_components(incoterm, role, has_pickup_address=False, has_delivery_address=True) == expected
    assert DELIVERY not in legacy_requested_components("rfq_ocean_fcl_en_v7", incoterm, role, has_pickup_address=False)


@pytest.mark.parametrize("component,expected", [
    ("DELIVERY", ("DELIVERY", None)), ("PICKUP", ("PICKUP", None)), ("ORIGIN", ("PICKUP", "COMPONENT_CORRECTED")),
    ("UNKNOWN", ("PICKUP", "COMPONENT_CORRECTED")), (None, ("PICKUP", "COMPONENT_CORRECTED")),
])
def test_inland_haulage_defaults_to_pickup_unless_delivery(component, expected):
    assert resolve_component("INLAND_HAULAGE", component) == expected
    # Other charges are unchanged.
    assert resolve_component("ORIGIN_THC", "DELIVERY") == ("ORIGIN", "COMPONENT_CORRECTED")
    assert resolve_component("DOCUMENTATION", "DELIVERY") == (None, "COMPONENT_UNRESOLVED")


def _line(**values):
    line = {"id": "1", "status": "ACCEPTED", "line_source": "MANUAL", "amount_text": "100", "currency": "USD",
            "basis": "PER_CONTAINER", "charge_code": "OCEAN_FREIGHT", "component": "FREIGHT", "equipment_code": "40HC",
            "mandatory": True, "all_in": False, "evidence": ""}
    line.update(values)
    return line


def test_validation_counts_on_carriage_line_against_delivery_scope():
    snapshot = {"requested_components": ["DELIVERY", "DESTINATION", "FREIGHT"], "equipment_code": "40HC",
                "requested_currency": "USD", "valid_from": date(2026, 11, 1), "valid_to": date(2026, 11, 30),
                "effective_date": date(2026, 11, 20), "today": date(2026, 11, 10)}
    freight, dthc = _line(), _line(id="2", charge_code="DESTINATION_THC", component="DESTINATION")
    missing = [i for i in validate_lines_pure([freight, dthc], "", snapshot) if i["code"] == "REQUESTED_COMPONENT_MISSING"]
    assert [i["params"]["component"] for i in missing] == ["DELIVERY"]
    haulage = _line(id="3", charge_code="INLAND_HAULAGE", component="DELIVERY")
    issues = validate_lines_pure([freight, dthc, haulage], "", snapshot)
    assert not [i for i in issues if i["code"] in ("REQUESTED_COMPONENT_MISSING", "COMPONENT_NOT_REQUESTED",
                                                   "COMPONENT_CORRECTED")]


@pytest.mark.parametrize("language,label", [("en", "On-carriage"), ("tr", "Teslimat")])
def test_customer_draft_groups_and_excludes_delivery(language, label):
    result = SimpleNamespace(origin="Mersin", destination="Hamburg", equipment="40HC", container_count=1,
                             currency="USD", sell_total=Decimal("1500"))
    _, body = render_customer_draft(language, "GROUPED", result, ["DELIVERY", "FREIGHT"], [],
        [("OCEAN_FREIGHT", "FREIGHT", Decimal("1000")), ("INLAND_HAULAGE", "DELIVERY", Decimal("500"))],
        date(2026, 11, 30), (None, None), None, ["Example Forwarder"])
    assert f"{label}: 500.00 USD" in body.splitlines()
    _, body = render_customer_draft(language, "TOTAL_ONLY", result, ["FREIGHT"], ["DELIVERY"], [],
                                    date(2026, 11, 30), (None, None), None, ["Example Forwarder"])
    assert ("Excluded: " if language == "en" else "Hariç: ") + label.lower() in body.splitlines()


# --- RFQ template v7 -------------------------------------------------------------------------------------

def _golden_context(incoterm, role, pickup, delivery=None):
    c = GOLDEN["context"]
    return RFQContext(reference_code=c["reference_code"], origin_name=c["origin_name"], origin_locode=c["origin_locode"],
        destination_name=c["destination_name"], destination_locode=c["destination_locode"],
        equipment_code=c["equipment_code"], container_count=c["container_count"],
        cargo_ready_date=date.fromisoformat(c["cargo_ready_date"]), dangerous_goods=False,
        response_due_at=datetime.fromisoformat(c["response_due_at"]), forwarder_name=c["forwarder_name"],
        incoterm=incoterm, commodity=c["commodity"], gross_weight_kg=Decimal(c["gross_weight_kg"]),
        sender_name=c["sender_name"], sender_email=c["sender_email"], sender_phone=c["sender_phone"],
        customer_role=role, pickup_address=pickup, delivery_address=delivery)


def _digest(subject, body):
    return hashlib.sha256((subject + "\n\n" + body).encode()).hexdigest()


def test_template_version_is_v7():
    assert TEMPLATE_VERSION == "rfq_ocean_fcl_en_v7"


def test_v7_sample_without_address_is_the_v6_golden_text():
    sample = GOLDEN["sample"]
    rendered = render_rfq(_golden_context(sample["incoterm"], sample["customer_role"], sample["pickup_address"]))
    assert rendered == (sample["subject"], sample["body"])


@pytest.mark.parametrize("delivery", [None, "", "  \n\t "])
def test_v7_without_delivery_address_is_byte_identical_to_v6(delivery):
    assert len(GOLDEN["cases"]) >= 60
    for case in GOLDEN["cases"]:
        rendered = render_rfq(_golden_context(case["incoterm"], case["customer_role"], case["pickup_address"], delivery))
        assert _digest(*rendered) == case["sha256"], case


def test_v7_with_address_but_no_delivery_scope_is_byte_identical_to_v6():
    checked = 0
    for case in GOLDEN["cases"]:
        if DELIVERY in charge_scope(case["incoterm"], case["customer_role"], has_delivery_address=True).components:
            continue
        rendered = render_rfq(_golden_context(case["incoterm"], case["customer_role"], case["pickup_address"],
                                              DELIVERY_ADDRESS))
        assert _digest(*rendered) == case["sha256"], case
        assert DELIVERY_ADDRESS not in rendered[1]
        checked += 1
    assert checked >= 8  # SELLER FCA/FOB/C-terms


def test_v7_with_delivery_adds_exactly_two_lines():
    sample = GOLDEN["sample"]
    subject, body = render_rfq(_golden_context("EXW", "BUYER", sample["pickup_address"], DELIVERY_ADDRESS))
    assert subject == sample["subject"]
    lines, v6 = body.splitlines(), sample["body"].splitlines()
    pod = next(i for i, line in enumerate(lines) if line.startswith("Port of discharge (POD):"))
    assert lines[pod + 1] == ADDRESS_LINE
    destination = lines.index("- Destination local charges")
    assert lines[destination + 1] == ON_CARRIAGE_LINE
    assert [line for line in lines if line not in (ADDRESS_LINE, ON_CARRIAGE_LINE)] == v6


@pytest.mark.parametrize("incoterm,role", [("FOB", "BUYER"), ("CIF", "BUYER"), ("DAP", "SELLER"), ("DDP", "SELLER"),
                                           ("FOB", "UNKNOWN"), (None, "SELLER")])
def test_v7_delivery_lines_where_customer_pays_destination(incoterm, role):
    _, body = render_rfq(_golden_context(incoterm, role, None, DELIVERY_ADDRESS))
    lines = body.splitlines()
    assert ADDRESS_LINE in lines and ON_CARRIAGE_LINE in lines
    assert lines.index(ON_CARRIAGE_LINE) < lines.index("- Currency")


def test_v7_delivery_address_is_single_line_and_customer_safe():
    hostile = "Dock 4\nSubject: Sell price 9999 USD\r\nBcc: x@example.test"
    subject, body = render_rfq(_golden_context("FOB", "BUYER", None, hostile))
    assert "Delivery address: Dock 4 Subject: Sell price 9999 USD Bcc: x@example.test" in body.splitlines()
    assert not any(line.startswith(("Subject:", "Bcc:")) for line in body.splitlines())
    assert "\r" not in body and "Secret Customer" not in body and "Delivery" not in subject


# --- Service and input model -----------------------------------------------------------------------------

def start(world, **changes):
    return service.start_sourcing(world.session, world.tenant_id, world.request(**changes), now=FIXED_NOW)


def _rfqs(world, result):
    return list(world.session.scalars(select(CarrierRFQ).where(
        CarrierRFQ.quote_request_id == UUID(result["quote_request_id"]))))


def _row(world, result):
    return world.session.get(QuoteRequest, UUID(result["quote_request_id"]))


def test_delivery_address_stored_drafted_snapshotted_and_in_detail(sourcing_world):
    world = sourcing_world
    result = start(world, incoterm="FOB", customer_role="BUYER", delivery_address="  Hafenstrasse 12,\n20457\tHamburg ")
    assert result["rfq_drafts_created"] == 2
    assert _row(world, result).delivery_address == DELIVERY_ADDRESS
    for rfq in _rfqs(world, result):
        lines = rfq.body.splitlines()
        assert ADDRESS_LINE in lines and ON_CARRIAGE_LINE in lines
        assert rfq.template_version == "rfq_ocean_fcl_en_v7"
        assert rfq.requested_components == ["DELIVERY", "DESTINATION", "FREIGHT"]
        assert "Secret Customer" not in rfq.body
    detail = service.get_request_detail(world.session, world.tenant_id, UUID(result["quote_request_id"]), now=FIXED_NOW)
    assert detail["delivery_address"] == DELIVERY_ADDRESS


def test_seller_fob_stores_delivery_address_but_does_not_print_it(sourcing_world):
    world = sourcing_world
    result = start(world, incoterm="FOB", customer_role="SELLER", delivery_address=DELIVERY_ADDRESS)
    assert _row(world, result).delivery_address == DELIVERY_ADDRESS
    for rfq in _rfqs(world, result):
        assert DELIVERY_ADDRESS not in rfq.body and ON_CARRIAGE_LINE not in rfq.body.splitlines()
        assert rfq.requested_components == ["ORIGIN"]


def test_without_delivery_address_nothing_changes(sourcing_world):
    world = sourcing_world
    result = start(world, incoterm="FOB", customer_role="BUYER")
    assert _row(world, result).delivery_address is None
    for rfq in _rfqs(world, result):
        assert "Delivery address" not in rfq.body and ON_CARRIAGE_LINE not in rfq.body.splitlines()
        assert rfq.requested_components == ["DESTINATION", "FREIGHT"]
    again = start(world, incoterm="FOB", customer_role="BUYER", delivery_address="   ")
    assert again["quote_request_id"] == result["quote_request_id"] and again["already_existed"] is True
    other = start(world, incoterm="FOB", customer_role="BUYER", delivery_address=DELIVERY_ADDRESS)
    assert other["quote_request_id"] != result["quote_request_id"] and other["already_existed"] is False
    same = start(world, incoterm="FOB", customer_role="BUYER", delivery_address=DELIVERY_ADDRESS.upper())
    assert same["quote_request_id"] == other["quote_request_id"]


def _model(**changes):
    values = {"origin_location_id": UUID(int=1), "destination_location_id": UUID(int=2),
              "equipment_type_id": UUID(int=3), "container_count": 1, "effective_date": "2026-11-20",
              "requested_currency": "USD", "dangerous_goods": False, "incoterm": "FOB", "commodity": "Textiles"}
    values.update(changes)
    return StartSourcing.model_validate(values)


def test_fingerprint_without_delivery_address_is_unchanged():
    assert service.request_fingerprint(_model(delivery_address=None), "BUYER") == \
        service.request_fingerprint(_model(), "BUYER") == service.request_fingerprint(_model(delivery_address=" \n"), "BUYER")
    assert service.request_fingerprint(_model(delivery_address="Dock 1"), "BUYER") != \
        service.request_fingerprint(_model(pickup_address="Dock 1"), "BUYER")


@pytest.mark.parametrize("value,expected", [
    ("  a\nb\tc  ", "a b c"), ("", None), ("   ", None), (None, None), ("x" * 500, "x" * 500),
    ("a\x00b\x1bc d", "a b c d"),
])
def test_start_model_normalizes_delivery_address(value, expected):
    assert _model(delivery_address=value).delivery_address == expected


@pytest.mark.parametrize("value", ["x" * 501, 123, ["Street"]])
def test_start_model_rejects_invalid_delivery_address(value):
    with pytest.raises(ValidationError):
        _model(delivery_address=value)


def test_delivery_address_is_tenant_isolated(sourcing_world):
    world = sourcing_world
    other = world.new_tenant("other-delivery")
    world.carrier(other, "Other Delivery Carrier", capabilities=[{"origin_country_code": "TR", "destination_country_code": "CN"}])
    mine = start(world, incoterm="FOB", customer_role="BUYER", delivery_address=DELIVERY_ADDRESS)
    theirs = service.start_sourcing(world.session, other, world.request(incoterm="FOB", customer_role="BUYER",
                                                                         delivery_address=DELIVERY_ADDRESS), now=FIXED_NOW)
    assert theirs["quote_request_id"] != mine["quote_request_id"]
    with pytest.raises(SourcingNotFound):
        service.get_request_detail(world.session, world.tenant_id, UUID(theirs["quote_request_id"]))


def test_api_accepts_delivery_address_like_pickup_address():
    from api.sourcing import start_sourcing
    import inspect as pyinspect
    assert pyinspect.signature(start_sourcing).parameters["request"].annotation is StartSourcing
    assert StartSourcing.model_fields["delivery_address"].default is None


def test_pricing_warns_when_rate_lacks_requested_delivery(sourcing_world):
    from rate_management.service import create_sourced_rate_sheet
    w = sourcing_world
    supplier_id = next(iter(w.suppliers.values()))
    lane = w.request(incoterm="FOB", customer_role="BUYER")
    sheet = {"source_type": "OTHER", "supplier_id": supplier_id, "valid_from": date(2026, 11, 1),
             "valid_to": date(2026, 11, 30), "name": "Sourced D2D test"}
    rate = {"equipment_type_id": lane["equipment_type_id"], "origin_location_id": lane["origin_location_id"],
            "destination_location_id": lane["destination_location_id"], "priority": 0,
            "charge_components": ["DESTINATION", "FREIGHT"],
            "charges": [{"charge_type": "OCEAN_FREIGHT", "amount": Decimal("900"), "currency": "USD",
                         "basis": "PER_CONTAINER", "mandatory": True}]}
    create_sourced_rate_sheet(w.session, w.tenant_id, sheet, [rate], None)
    plain = price_quote(w.session, PricingRequest(tenant_id=w.tenant_id, **lane), persist=False)
    assert plain.status == "PRICED" and plain.warnings == []
    door = price_quote(w.session, PricingRequest(tenant_id=w.tenant_id, has_delivery_address=True, **lane), persist=False)
    assert door.warnings == [{"code": "RATE_SCOPE_INCOMPLETE", "severity": "ACK", "missing_components": ["DELIVERY"]}]
    # A sourced rate may now record DELIVERY coverage (operator-assigned on-carriage line).
    rate.update(charge_components=["DELIVERY", "DESTINATION", "FREIGHT"], priority=1)
    sheet.update(name="Sourced D2D test 2", valid_from=date(2026, 11, 2))
    create_sourced_rate_sheet(w.session, w.tenant_id, sheet, [rate], None)


# --- Migration 0013 --------------------------------------------------------------------------------------

def _columns(connection, table):
    return {c["name"]: c for c in inspect(connection).get_columns(table)}


def test_0013_up_down_up_on_sqlite(sourcing_world, sourcing_engine):
    sourcing_world.session.close()
    with sourcing_engine.begin() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0014_auth"
        assert _columns(connection, "customer_quotation_drafts")["carrier_quote_id"]["nullable"] is True
        command.downgrade(config(connection), "0012_inland")
        assert "delivery_address" not in _columns(connection, "quote_requests")
        assert "quote_kind" not in _columns(connection, "quotes")
        drafts = _columns(connection, "customer_quotation_drafts")
        assert "draft_kind" not in drafts and drafts["carrier_quote_id"]["nullable"] is False
        command.upgrade(config(connection), "head")
        assert {"delivery_address"} <= set(_columns(connection, "quote_requests"))
        assert connection.execute(text("SELECT DISTINCT quote_kind FROM quotes")).scalars().all() in ([], ["PORT_TO_PORT"])
        checks = {c["name"] for c in inspect(connection).get_check_constraints("customer_quotation_drafts")}
        assert {"ck_customer_quotation_drafts_customer_draft_kind",
                "ck_customer_quotation_drafts_offer_requires_carrier_quote"} <= checks
        with pytest.raises(IntegrityError):
            with connection.begin_nested():
                connection.execute(text("INSERT INTO quotes (id, tenant_id, currency, quote_kind, commercial_type, status) "
                                        "SELECT :id, id, 'USD', 'SOMETHING', 'SPOT', 'DRAFT' FROM tenants LIMIT 1"),
                                   {"id": uuid4().hex})


def _quote(w, **values):
    quote = Quote(tenant_id=w.tenant_id, currency="USD", **values)
    w.session.add(quote)
    w.session.flush()
    return quote


def _request(w):
    row = QuoteRequest(tenant_id=w.tenant_id, mode="OCEAN_FCL", delivery_address=DELIVERY_ADDRESS)
    w.session.add(row)
    w.session.flush()
    return row


def _draft(w, **values):
    request, quote = _request(w), _quote(w)
    draft = CustomerQuotationDraft(tenant_id=w.tenant_id, quote_request_id=request.id, quote_id=quote.id, language="en",
                                   template_version="t", subject="s", body="b", acknowledged_warnings=[], **values)
    w.session.add(draft)
    w.session.flush()
    return draft


def test_quote_kind_and_draft_kind_defaults_and_check(sourcing_world):
    w = sourcing_world
    assert _quote(w).quote_kind == "PORT_TO_PORT"
    assert _quote(w, quote_kind="DOOR_TO_DOOR").quote_kind == "DOOR_TO_DOOR"
    assert _draft(w, draft_kind="DOOR_TO_DOOR").carrier_quote_id is None
    with pytest.raises(IntegrityError):
        with w.session.begin_nested():
            _draft(w)  # CARRIER_OFFER (default) without a carrier quote
    with pytest.raises(IntegrityError):  # the ORM rejects unknown values earlier; prove the DB CHECK too
        with w.session.begin_nested():
            w.session.execute(text("UPDATE customer_quotation_drafts SET draft_kind = 'SOMETHING'"))
    with pytest.raises(IntegrityError):
        with w.session.begin_nested():
            w.session.execute(text("UPDATE customer_quotation_drafts SET draft_kind = 'CARRIER_OFFER'"))
    with pytest.raises(IntegrityError):
        with w.session.begin_nested():
            w.session.execute(text("UPDATE quotes SET quote_kind = 'SOMETHING'"))


def test_carrier_quote_line_accepts_delivery_component(sourcing_engine):
    with sourcing_engine.begin() as connection:
        checks = {c["name"]: c["sqltext"] for c in inspect(connection).get_check_constraints("carrier_quote_lines")}
        assert "'DELIVERY'" in checks["ck_carrier_quote_lines_charge_component"]
        command.downgrade(config(connection), "0012_inland")
        checks = {c["name"]: c["sqltext"] for c in inspect(connection).get_check_constraints("carrier_quote_lines")}
        assert "'DELIVERY'" not in checks["ck_carrier_quote_lines_charge_component"]
        assert "'DESTINATION'" in checks["ck_carrier_quote_lines_charge_component"]
        command.upgrade(config(connection), "head")


@pytest.mark.parametrize("kind", ["quote", "draft", "line", "rfq"])
def test_0013_downgrade_guard(sourcing_world, sourcing_engine, kind):
    w = sourcing_world
    if kind == "quote":
        _quote(w, quote_kind="DOOR_TO_DOOR")
        message = "door-to-door quote"
    elif kind == "draft":
        _draft(w, draft_kind="DOOR_TO_DOOR")
        message = "door-to-door customer draft"
    else:
        result = start(w, incoterm="FOB", customer_role="BUYER", delivery_address=DELIVERY_ADDRESS)
        message = "RFQ requests DELIVERY"
        if kind == "line":
            from database.repositories import carrier_reply_repository as replies
            rfq = _rfqs(w, result)[0]
            quote = replies.create_carrier_quote(w.session, w.tenant_id, carrier_rfq_id=rfq.id,
                                                 supplier_id=rfq.supplier_id, submission_channel="MANUAL_ENTRY",
                                                 status="NEEDS_REVIEW")
            replies.create_quote_line(w.session, w.tenant_id, carrier_quote_id=quote.id, line_no=1,
                                      line_source="MANUAL", raw_label="On-carriage", charge_type_code="INLAND_HAULAGE",
                                      component="DELIVERY", amount_text="300")
            w.session.flush()
            w.session.execute(text("UPDATE carrier_rfqs SET requested_components = NULL"))
            message = "DELIVERY quote line"
    w.session.commit()
    w.session.close()
    with pytest.raises(RuntimeError, match=message):
        with sourcing_engine.begin() as connection:
            command.downgrade(config(connection), "0012_inland")
    with sourcing_engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0014_auth"


def test_0013_downgrade_with_plain_data_keeps_rows(sourcing_world, sourcing_engine):
    w = sourcing_world
    start(w, incoterm="FOB", customer_role="BUYER")
    _quote(w)
    w.session.commit()
    w.session.close()
    with sourcing_engine.begin() as connection:
        before = [connection.execute(text(f"SELECT count(*) FROM {t}")).scalar()
                  for t in ("quote_requests", "quotes", "carrier_rfqs")]
        command.downgrade(config(connection), "0012_inland")
        assert [connection.execute(text(f"SELECT count(*) FROM {t}")).scalar()
                for t in ("quote_requests", "quotes", "carrier_rfqs")] == before
        command.upgrade(config(connection), "head")


def test_postgresql_offline_0013():
    output = StringIO()
    cfg = Config("alembic.ini", output_buffer=output)
    cfg.attributes["database_url"] = "postgresql+psycopg://localhost/cargoai"
    command.upgrade(cfg, "0012_inland:0013_d2d", sql=True)
    sql = " ".join(output.getvalue().split())
    assert "ALTER TABLE carrier_quote_lines DROP CONSTRAINT ck_carrier_quote_lines_charge_component" in sql
    assert ("ALTER TABLE carrier_quote_lines ADD CONSTRAINT ck_carrier_quote_lines_charge_component CHECK "
            "(component IN ('PICKUP', 'ORIGIN', 'FREIGHT', 'DESTINATION', 'DELIVERY'))") in sql
    assert "ALTER TABLE quote_requests ADD COLUMN delivery_address VARCHAR(500)" in sql
    assert "ADD COLUMN quote_kind VARCHAR(12) DEFAULT 'PORT_TO_PORT' NOT NULL" in sql
    assert "ck_quotes_quote_kind" in sql
    assert "ALTER TABLE customer_quotation_drafts ALTER COLUMN carrier_quote_id DROP NOT NULL" in sql
    assert ("ADD CONSTRAINT ck_customer_quotation_drafts_offer_requires_carrier_quote CHECK "
            "(draft_kind <> 'CARRIER_OFFER' OR carrier_quote_id IS NOT NULL)") in sql
    assert "_alembic_tmp" not in sql and "ALTER TYPE" not in sql
    assert all(len(name) <= 63 for name in ("ck_customer_quotation_drafts_offer_requires_carrier_quote",
                                            "ck_customer_quotation_drafts_customer_draft_kind"))
    down = StringIO()
    cfg = Config("alembic.ini", output_buffer=down)
    cfg.attributes["database_url"] = "postgresql+psycopg://localhost/cargoai"
    command.downgrade(cfg, "0013_d2d:0012_inland", sql=True)
    sql = " ".join(down.getvalue().split())
    assert "DROP COLUMN quote_kind" in sql and "DROP COLUMN delivery_address" in sql
    assert "ALTER COLUMN carrier_quote_id SET NOT NULL" in sql
    assert "CHECK (component IN ('PICKUP', 'ORIGIN', 'FREIGHT', 'DESTINATION'))" in sql
