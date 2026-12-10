"""RFQ template v4: charge scope from incoterm (Incoterms 2020) + the customer's role (BUYER/SELLER/UNKNOWN).

The role x incoterm matrix lives in tests/fixtures/charge_scope_cases.json and is shared with the frontend
mirror test (frontend/lib/chargeScope.test.ts) so both sides are held to the same rules.
"""
from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path

import pytest

from conftest import FIXED_NOW
from sourcing.rfq_template import (BUYER_ARRANGES_CARRIAGE, FREIGHT_PAID_BY_SELLER, SELLER_ARRANGES_CARRIAGE,
                                   TEMPLATE_VERSION, ChargeScope, RFQContext, charge_scope, incoterm_code,
                                   normalize_customer_role, render_rfq, requested_charge_lines)

pytestmark = pytest.mark.usefixtures("no_network")

CASES = json.loads((Path(__file__).parent / "fixtures" / "charge_scope_cases.json").read_text(encoding="utf-8"))["cases"]

FREIGHT = ["Ocean freight per container", "Surcharges (e.g. BAF, GRI) and their basis"]
TRAILING = ["Currency", "Rate validity (from / to)", "Transit time", "Free time"]
PICKUP = "Pickup / pre-carriage from shipper's premises to POL"
ORIGIN = "Origin local charges (incl. export customs clearance)"
DESTINATION = "Destination local charges"
DESTINATION_EXCL = "Destination local charges (excluding import duties and taxes)"
DESTINATION_DDP = "Destination local charges and import customs clearance service fee (import duties, taxes and government fees excluded)"
BOTH = "Origin and destination local charges"
DEFAULT = [*FREIGHT, BOTH, *TRAILING]
INTRO_FREIGHT = "Please quote your best ocean FCL rate for the shipment below."
INTRO_NO_FREIGHT = "Please quote the charges listed below for this ocean FCL shipment."


def context(**changes):
    values = dict(reference_code="CAI-RFQ-7K3M9QXZ", origin_name="Shanghai", origin_locode="CNSHA",
                  destination_name="Mersin", destination_locode="TRMER", equipment_code="40HC", container_count=2,
                  cargo_ready_date=date(2026, 11, 20), dangerous_goods=False,
                  response_due_at=FIXED_NOW + timedelta(hours=48), forwarder_name="Demo Forwarder",
                  incoterm="FOB", commodity="Household textiles", gross_weight_kg=Decimal("18500"))
    values.update(changes)
    return RFQContext(**values)


def requested_lines(body):
    lines = body.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Please reply by")) + 1
    return [line.removeprefix("- ") for line in lines[start:lines.index("", start)]]


def case_id(case):
    return f"{case['customer_role']}-{case['incoterm']!r}"


# --- Shared matrix (also asserted by the TS mirror) -------------------------------------------------------

@pytest.mark.parametrize("case", CASES, ids=case_id)
def test_shared_matrix(case):
    scope = charge_scope(case["incoterm"], case["customer_role"])
    assert isinstance(scope, ChargeScope)
    assert scope.incoterm_code == case["incoterm_code"] == incoterm_code(case["incoterm"])
    assert scope.customer_role == case["customer_role"]
    assert scope.rfq_required is case["rfq_required"]
    assert sorted(scope.components) == case["components"]
    assert scope.note_code == case["note_code"]
    assert (scope.note is None) == (scope.note_code is None)
    if not scope.rfq_required:
        assert scope.lines == () and scope.components == ()


def test_shared_matrix_covers_every_role_and_code():
    codes = {"EXW", "FCA", "FAS", "FOB", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DAT", "DDP", None}
    for role in ("BUYER", "SELLER", "UNKNOWN"):
        assert {case["incoterm_code"] for case in CASES if case["customer_role"] == role} == codes


# --- Exact line texts and order ---------------------------------------------------------------------------

@pytest.mark.parametrize("role,incoterm,specific", [
    ("BUYER", "EXW", [*FREIGHT, PICKUP, ORIGIN, DESTINATION]),
    ("BUYER", "FCA", [*FREIGHT, DESTINATION]),
    ("BUYER", "FOB", [*FREIGHT, DESTINATION]),
    ("BUYER", "CFR", [DESTINATION]), ("BUYER", "CIF", [DESTINATION]),
    ("BUYER", "CPT", [DESTINATION]), ("BUYER", "CIP", [DESTINATION]),
    ("SELLER", "FCA", [ORIGIN]), ("SELLER", "FOB", [ORIGIN]),
    ("SELLER", "CFR", [*FREIGHT, ORIGIN]), ("SELLER", "CIF", [*FREIGHT, ORIGIN]),
    ("SELLER", "CPT", [*FREIGHT, ORIGIN]), ("SELLER", "CIP", [*FREIGHT, ORIGIN]),
    ("SELLER", "DAP", [*FREIGHT, ORIGIN, DESTINATION_EXCL]),
    ("SELLER", "DPU", [*FREIGHT, ORIGIN, DESTINATION_EXCL]),
    ("SELLER", "DDP", [*FREIGHT, ORIGIN, DESTINATION_DDP]),
])
def test_requested_lines_text_and_order(role, incoterm, specific):
    expected = [*specific, *TRAILING]
    assert list(requested_charge_lines(incoterm, role)) == expected
    assert list(charge_scope(incoterm, role).lines) == expected
    _, body = render_rfq(context(incoterm=incoterm, customer_role=role))
    assert requested_lines(body) == expected


@pytest.mark.parametrize("role", ["BUYER", "SELLER"])
@pytest.mark.parametrize("incoterm", ["FAS", "DAT", None, "", "   ", "free on board", "FOB or CIF", "FOBX",
                                      "CIF/DDP"])
def test_other_or_ambiguous_incoterm_asks_both_sides(role, incoterm):
    assert list(requested_charge_lines(incoterm, role)) == DEFAULT
    _, body = render_rfq(context(incoterm=incoterm, customer_role=role))
    assert requested_lines(body) == DEFAULT and INTRO_FREIGHT in body.splitlines()


@pytest.mark.parametrize("code", ["EXW", "FCA", "FAS", "FOB", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DAT",
                                  "DDP", None])
@pytest.mark.parametrize("role", ["UNKNOWN", None, "", "  ", "unknown"])
def test_unknown_role_always_asks_both_sides(code, role):
    scope = charge_scope(code, role)
    assert scope.customer_role == "UNKNOWN" and scope.rfq_required is True and scope.note_code is None
    assert list(scope.lines) == DEFAULT
    assert list(requested_charge_lines(code)) == DEFAULT  # role omitted -> UNKNOWN


def test_requested_lines_are_never_duplicated_and_always_end_with_trailing_lines():
    for case in CASES:
        lines = list(requested_charge_lines(case["incoterm"], case["customer_role"]))
        if not case["rfq_required"]:
            continue
        assert len(lines) == len(set(lines))
        assert lines[-4:] == TRAILING


# --- Intro wording ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("role,incoterm,intro", [
    ("BUYER", "EXW", INTRO_FREIGHT), ("BUYER", "FOB", INTRO_FREIGHT),
    ("BUYER", "CFR", INTRO_NO_FREIGHT), ("BUYER", "CIF Mersin", INTRO_NO_FREIGHT),
    ("BUYER", "CPT", INTRO_NO_FREIGHT), ("BUYER", "CIP", INTRO_NO_FREIGHT),
    ("SELLER", "FCA", INTRO_NO_FREIGHT), ("SELLER", "fob Shanghai", INTRO_NO_FREIGHT),
    ("SELLER", "CIF", INTRO_FREIGHT), ("SELLER", "DAP", INTRO_FREIGHT), ("SELLER", "DDP", INTRO_FREIGHT),
    ("UNKNOWN", "CIF", INTRO_FREIGHT), ("UNKNOWN", None, INTRO_FREIGHT),
])
def test_intro_wording_depends_on_freight(role, incoterm, intro):
    lines = render_rfq(context(incoterm=incoterm, customer_role=role))[1].splitlines()
    assert lines[2] == intro
    assert (INTRO_FREIGHT in lines) != (INTRO_NO_FREIGHT in lines)
    freight_requested = FREIGHT[0] in requested_lines("\n".join(lines))
    assert freight_requested == (intro == INTRO_FREIGHT)


def test_customer_role_is_never_printed():
    for role in ("BUYER", "SELLER"):
        subject, body = render_rfq(context(incoterm="CIF", customer_role=role))
        text = (subject + body).lower()
        assert "buyer" not in text and "seller" not in text and "role" not in text


def test_template_version_is_v6():
    assert TEMPLATE_VERSION == "rfq_ocean_fcl_en_v6"


# --- No RFQ required --------------------------------------------------------------------------------------

@pytest.mark.parametrize("role,incoterm,note_code", [
    ("BUYER", "DAP", SELLER_ARRANGES_CARRIAGE), ("BUYER", "DPU", SELLER_ARRANGES_CARRIAGE),
    ("BUYER", "DDP", SELLER_ARRANGES_CARRIAGE), ("buyer", "ddp Istanbul", SELLER_ARRANGES_CARRIAGE),
    ("SELLER", "EXW", BUYER_ARRANGES_CARRIAGE), (" Seller ", "exw, Ningbo factory", BUYER_ARRANGES_CARRIAGE),
])
def test_render_raises_when_no_rfq_is_required(role, incoterm, note_code):
    scope = charge_scope(incoterm, role)
    assert scope.rfq_required is False and scope.note_code == note_code and scope.lines == ()
    assert requested_charge_lines(incoterm, role) == ()
    with pytest.raises(ValueError) as raised:
        render_rfq(context(incoterm=incoterm, customer_role=role))
    assert str(raised.value) == scope.note
    assert incoterm_code(incoterm) in scope.note


def test_dangerous_goods_still_checked_before_scope():
    with pytest.raises(ValueError, match="Dangerous-goods"):
        render_rfq(context(incoterm="DAP", customer_role="BUYER", dangerous_goods=True))


# --- Notes ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("incoterm", ["CFR", "CIF", "CPT", "CIP", "cif/Mersin"])
def test_buyer_c_terms_note_freight_paid_by_seller(incoterm):
    scope = charge_scope(incoterm, "BUYER")
    assert scope.note_code == FREIGHT_PAID_BY_SELLER and scope.rfq_required
    assert incoterm_code(incoterm) in scope.note and "seller" in scope.note.lower()
    # The operator note never reaches the carrier e-mail.
    _, body = render_rfq(context(incoterm=incoterm, customer_role="BUYER"))
    assert scope.note not in body


def test_notes_only_where_expected():
    with_notes = {(case["customer_role"], case["incoterm_code"]) for case in CASES if case["note_code"]}
    assert with_notes == {("BUYER", code) for code in ("CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP")} | \
        {("SELLER", "EXW")}


# --- Role normalization -----------------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("BUYER", "BUYER"), ("buyer", "BUYER"), (" Seller\t", "SELLER"), ("unknown", "UNKNOWN"),
    (None, "UNKNOWN"), ("", "UNKNOWN"), ("   ", "UNKNOWN"),
])
def test_normalize_customer_role(value, expected):
    assert normalize_customer_role(value) == expected


@pytest.mark.parametrize("value", ["SHIPPER", "CONSIGNEE", "BUY", "BUYER SELLER", "B\nUYER", "importer"])
def test_normalize_customer_role_rejects_other_values(value):
    with pytest.raises(ValueError, match="customer_role"):
        normalize_customer_role(value)
    with pytest.raises(ValueError):
        charge_scope("FOB", value)


# --- Pickup address and pre-carriage --------------------------------------------------------------------

ADDRESS = "Organize Sanayi Bolgesi 5. Cadde No 12, 34000 Istanbul"


def address_lines(body):
    return [line for line in body.splitlines() if line.startswith("Pickup address:")]


@pytest.mark.parametrize("incoterm", ["FCA", "FOB", "fob Shanghai", "(FCA)"])
def test_seller_fca_fob_adds_pickup_only_with_address(incoterm):
    without = charge_scope(incoterm, "SELLER")
    assert without.components == ("ORIGIN",) and list(without.lines) == [ORIGIN, *TRAILING]
    explicit_false = charge_scope(incoterm, "SELLER", has_pickup_address=False)
    assert explicit_false == without
    with_address = charge_scope(incoterm, "SELLER", has_pickup_address=True)
    assert with_address.components == ("PICKUP", "ORIGIN")
    assert list(with_address.lines) == [PICKUP, ORIGIN, *TRAILING]
    assert list(requested_charge_lines(incoterm, "SELLER", has_pickup_address=True)) == [PICKUP, ORIGIN, *TRAILING]
    assert with_address.rfq_required is True and with_address.note_code is None
    assert with_address.incoterm_code == without.incoterm_code


@pytest.mark.parametrize("case", CASES, ids=case_id)
def test_pickup_address_changes_no_other_rule(case):
    """Adding an address changes only the pickup component of eligible seller scopes."""
    scope = charge_scope(case["incoterm"], case["customer_role"], has_pickup_address=True)
    assert scope.rfq_required is case["rfq_required"] and scope.note_code == case["note_code"]
    if case["customer_role"] == "SELLER" and case["incoterm_code"] in (
        "FCA", "FOB", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP"
    ):
        assert sorted(scope.components) == sorted([*case["components"], "PICKUP"])
    else:
        assert sorted(scope.components) == case["components"]
        assert scope == charge_scope(case["incoterm"], case["customer_role"])


def test_has_pickup_address_is_keyword_only():
    with pytest.raises(TypeError):
        charge_scope("FOB", "SELLER", True)  # noqa - positional flag must be rejected


@pytest.mark.parametrize("role,incoterm,printed,specific", [
    ("SELLER", "FOB", True, [PICKUP, ORIGIN]),
    ("SELLER", "FCA", True, [PICKUP, ORIGIN]),
    ("BUYER", "EXW", True, [*FREIGHT, PICKUP, ORIGIN, DESTINATION]),
    ("BUYER", "FOB", False, [*FREIGHT, DESTINATION]),
    ("BUYER", "CIF", False, [DESTINATION]),
    *(("SELLER", term, True, [*FREIGHT, PICKUP, ORIGIN]) for term in ("CFR", "CIF", "CPT", "CIP")),
    *(("SELLER", term, True, [*FREIGHT, PICKUP, ORIGIN, DESTINATION_EXCL]) for term in ("DAP", "DPU")),
    ("SELLER", "DDP", True, [*FREIGHT, PICKUP, ORIGIN, DESTINATION_DDP]),
    ("UNKNOWN", "EXW", False, [*FREIGHT, BOTH]),
    ("UNKNOWN", "FOB", False, [*FREIGHT, BOTH]),
    ("SELLER", None, False, [*FREIGHT, BOTH]),
])
def test_render_prints_address_only_when_pickup_is_requested(role, incoterm, printed, specific):
    _, body = render_rfq(context(incoterm=incoterm, customer_role=role, pickup_address=ADDRESS))
    assert requested_lines(body) == [*specific, *TRAILING]
    lines = body.splitlines()
    if printed:
        assert address_lines(body) == [f"Pickup address: {ADDRESS}"]
        pol = next(i for i, line in enumerate(lines) if line.startswith("Port of loading (POL):"))
        assert lines[pol - 1] == f"Pickup address: {ADDRESS}"
        assert lines[pol - 2].startswith("Reference: ")
    else:
        assert address_lines(body) == [] and ADDRESS not in body
        # Address that is not printed leaves the e-mail byte-identical to the no-address draft.
        assert render_rfq(context(incoterm=incoterm, customer_role=role))[1] == body


def test_buyer_exw_without_address_keeps_pickup_line_but_prints_no_address():
    _, body = render_rfq(context(incoterm="EXW", customer_role="BUYER"))
    assert PICKUP in requested_lines(body) and address_lines(body) == []
    assert "Pickup address" not in body


@pytest.mark.parametrize("blank", [None, "", "   ", "\n\t\r", "\x00\x0b"])
def test_blank_address_is_treated_as_absent(blank):
    subject, body = render_rfq(context(incoterm="FOB", customer_role="SELLER", pickup_address=blank))
    assert requested_lines(body) == [ORIGIN, *TRAILING] and address_lines(body) == []
    assert (subject, body) == render_rfq(context(incoterm="FOB", customer_role="SELLER"))


def test_seller_fob_with_address_keeps_no_freight_intro():
    lines = render_rfq(context(incoterm="FOB", customer_role="SELLER", pickup_address=ADDRESS))[1].splitlines()
    assert lines[2] == INTRO_NO_FREIGHT and FREIGHT[0] not in lines


@pytest.mark.parametrize("hostile", [
    "Street 1\nPort of loading (POL): Fake port",
    "Street 1\r\n- Ocean freight per container\r\nBcc: evil@example.com",
    "Street 1 Subject: spoofed Reply-To: evil@example.com",
    "Street 1\x00\x1b[31m\x85Free time: 99 days",
    "  Street\t\t1  \v\f  Istanbul  ",
])
def test_address_cannot_inject_lines(hostile):
    _, plain = render_rfq(context(incoterm="FOB", customer_role="SELLER", pickup_address="Street 1"))
    subject, body = render_rfq(context(incoterm="FOB", customer_role="SELLER", pickup_address=hostile))
    assert len(body.splitlines()) == len(plain.splitlines())
    printed = address_lines(body)
    assert len(printed) == 1 and printed[0].startswith("Pickup address: Street")
    assert all(ch.isprintable() for ch in printed[0])
    assert sum(line.startswith("Port of loading (POL):") for line in body.splitlines()) == 1
    assert requested_lines(body) == [PICKUP, ORIGIN, *TRAILING]
    assert "\n" not in subject and hostile not in subject


def test_address_is_collapsed_to_single_spaced_line():
    _, body = render_rfq(context(incoterm="EXW", customer_role="BUYER", pickup_address="  Line 1\n\n  Line\t2  "))
    assert address_lines(body) == ["Pickup address: Line 1 Line 2"]


def test_ddp_line_excludes_duties_taxes_and_government_fees():
    lines = requested_charge_lines("DDP", "SELLER")
    assert DESTINATION_DDP in lines
    assert "Destination local charges incl. import customs clearance, duties and taxes" not in lines
    assert "excluded" in DESTINATION_DDP and "government fees" in DESTINATION_DDP
