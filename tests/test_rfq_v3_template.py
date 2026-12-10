"""RFQ template v3: per-container weight, incoterm-dependent charge lines, tenant sender signature."""
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
import json
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select

from conftest import FIXED_NOW
from database.models import CarrierRFQ, Tenant
from database.repositories.tenant_repository import set_rfq_sender
from database.seed import DEMO_RFQ_SENDER, seed_demo
from sourcing import cli, service
from sourcing.rfq_template import (RFQContext, format_gross_weight, incoterm_code, render_rfq,
                                   requested_charge_lines)

pytestmark = pytest.mark.usefixtures("no_network")

ALWAYS = ["Ocean freight per container", "Surcharges (e.g. BAF, GRI) and their basis", "Currency",
          "Rate validity (from / to)", "Transit time", "Free time"]
DESTINATION = "Destination local charges"
BOTH = "Origin and destination local charges"
PICKUP = "Pickup / pre-carriage from shipper's premises to POL"
ORIGIN_EXW = "Origin local charges (incl. export customs clearance)"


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
    end = lines.index("", start)
    return [line.removeprefix("- ") for line in lines[start:end]]


def signature(body):
    lines = body.splitlines()
    start = lines.index("Kind regards,") + 1
    return lines[start:lines.index("", start)]


# --- Gross weight ------------------------------------------------------------------------------------

@pytest.mark.parametrize("total,count,expected", [
    ("18500", 2, "18,500 kg total (approx. 9,250 kg per container)"),
    ("18500", 3, "18,500 kg total (approx. 6,167 kg per container)"),
    ("18500.5", 2, "18,500.5 kg total (approx. 9,250 kg per container)"),
    ("10001", 2, "10,001 kg total (approx. 5,001 kg per container)"),  # 5000.5 rounds half up
    ("18500", 1, "18,500 kg total"),  # a single container needs no per-container share
    ("1", 4, "1 kg total (approx. 0.25 kg per container)"),  # never "0 kg"
    ("0.002", 2, "0.002 kg total (approx. 0.001 kg per container)"),
    ("0.001", 4, "0.001 kg total"),  # share rounds to 0: total only, never a crash
])
def test_gross_weight_total_and_per_container(total, count, expected):
    assert format_gross_weight(Decimal(total), count) == expected
    _, body = render_rfq(context(gross_weight_kg=Decimal(total), container_count=count))
    assert f"Gross weight: {expected}" in body.splitlines()


def test_missing_weight_is_still_to_be_advised():
    assert format_gross_weight(None, 2) == "To be advised"


# --- Incoterm-dependent charge lines ------------------------------------------------------------------

# v4: these are the BUYER rules (the v3 rules assumed a buyer for E/F-terms). Role-less behaviour (UNKNOWN ->
# both sides), the C-/D-term rules and the SELLER rules are covered in test_rfq_customer_role.py.
@pytest.mark.parametrize("incoterm,specific", [
    ("EXW", [PICKUP, ORIGIN_EXW, DESTINATION]),
    ("FCA", [DESTINATION]),
    ("FOB", [DESTINATION]),
    ("fob Shanghai", [DESTINATION]),
    (" FOB	CNSHA ", [DESTINATION]),
    ("FOB, Shanghai", [DESTINATION]), ("FOB/CNSHA", [DESTINATION]), ("FOB-Shanghai", [DESTINATION]),
    ("FOB.", [DESTINATION]), ("(FCA)", [DESTINATION]), ("Incoterm: FOB", [DESTINATION]),
    ("Incoterms 2020 FCA Shanghai", [DESTINATION]), ("exw, Ningbo factory", [PICKUP, ORIGIN_EXW, DESTINATION]),
    ("FOB or CIF", [BOTH]),  # ambiguous: conservative default
    # Conservative default for terms without an explicit rule, and when unknown.
    ("FAS", [BOTH]), ("DAT", [BOTH]),
    (None, [BOTH]), ("", [BOTH]), ("   ", [BOTH]), ("free on board", [BOTH]), ("FOBX", [BOTH]),
])
def test_buyer_requested_charges_follow_incoterm(incoterm, specific):
    expected = ALWAYS[:2] + specific + ALWAYS[2:]
    assert list(requested_charge_lines(incoterm, "BUYER")) == expected
    _, body = render_rfq(context(incoterm=incoterm, customer_role="BUYER"))
    assert requested_lines(body) == expected


@pytest.mark.parametrize("incoterm", ["FOB", "FCA"])
def test_buyer_fob_and_fca_never_ask_for_origin_charges(incoterm):
    _, body = render_rfq(context(incoterm=incoterm, customer_role="BUYER"))
    assert not any("origin" in line.lower() or "pickup" in line.lower() for line in requested_lines(body))


def test_buyer_exw_asks_for_pickup_and_origin_charges():
    lines = requested_lines(render_rfq(context(incoterm="EXW", customer_role="BUYER"))[1])
    assert PICKUP in lines and ORIGIN_EXW in lines


@pytest.mark.parametrize("incoterm", ["CFR", "CIF"])
def test_seller_cfr_cif_asks_origin_and_freight_not_destination(incoterm):
    # v3 asked origin only for C-terms (assumed seller); v4 SELLER also asks the freight the seller pays.
    lines = requested_lines(render_rfq(context(incoterm=incoterm, customer_role="SELLER"))[1])
    assert ORIGIN_EXW in lines and ALWAYS[0] in lines and DESTINATION not in lines and BOTH not in lines


def test_incoterm_code():
    assert incoterm_code("cif Mersin port") == "CIF"
    assert incoterm_code("FOB, FOB Shanghai") == "FOB"  # the same code repeated is not ambiguous
    assert incoterm_code(None) is None and incoterm_code(" \n ") is None


# --- Signature -----------------------------------------------------------------------------------------

def test_signature_without_sender_profile_is_company_only():
    assert signature(render_rfq(context())[1]) == ["Demo Forwarder"]


def test_signature_with_full_sender_profile():
    _, body = render_rfq(context(sender_name="Ayse Demir", sender_email="pricing@demo.example.com",
                                 sender_phone="+90 212 555 01 23"))
    assert signature(body) == ["Ayse Demir", "Demo Forwarder", "Email: pricing@demo.example.com",
                               "Phone: +90 212 555 01 23"]


@pytest.mark.parametrize("changes,expected", [
    ({"sender_email": "ops@example.com"}, ["Demo Forwarder", "Email: ops@example.com"]),
    ({"sender_phone": "+1 555 0100"}, ["Demo Forwarder", "Phone: +1 555 0100"]),
    ({"sender_name": "  Ops\nDesk  "}, ["Ops Desk", "Demo Forwarder"]),
    ({"sender_name": " ", "sender_email": "", "sender_phone": None}, ["Demo Forwarder"]),
])
def test_signature_omits_unset_lines(changes, expected):
    assert signature(render_rfq(context(**changes))[1]) == expected


# --- Tenant sender profile -----------------------------------------------------------------------------

def test_set_rfq_sender_normalizes_and_clears(sourcing_world):
    world = sourcing_world
    profile = set_rfq_sender(world.session, world.tenant_id, name="  Ayse\tDemir ", email=" Pricing@Example.COM ",
                             phone="+90 (212) 555-01.23")
    assert profile == {"name": "Ayse Demir", "email": "pricing@example.com", "phone": "+90 (212) 555-01.23"}
    assert set_rfq_sender(world.session, world.tenant_id, name="", email=None, phone="  ") == \
        {"name": None, "email": None, "phone": None}


@pytest.mark.parametrize("values", [
    {"email": "not-an-email"}, {"email": "a@example.com\nBcc: b@example.com"}, {"email": "a@b@example.com"},
    {"phone": "call me"}, {"phone": "+90 212\n555"}, {"phone": "1" * 41}, {"name": "x" * 256}, {"name": 5},
    {"name": "--- CargoAI reference: CAI-RFQ-AAAAAAAA ---"},
])
def test_set_rfq_sender_rejects_invalid_values(sourcing_world, values):
    with pytest.raises(ValueError):
        set_rfq_sender(sourcing_world.session, sourcing_world.tenant_id, **values)


def test_set_rfq_sender_unknown_tenant(sourcing_world):
    with pytest.raises(LookupError):
        set_rfq_sender(sourcing_world.session, UUID(int=1), name="x")


def test_seed_sets_demo_sender_once_and_never_overwrites(sourcing_world):
    world = sourcing_world
    tenant = world.session.get(Tenant, world.tenant_id)
    assert (tenant.rfq_sender_name, tenant.rfq_sender_email, tenant.rfq_sender_phone) == \
        (DEMO_RFQ_SENDER["name"], DEMO_RFQ_SENDER["email"], DEMO_RFQ_SENDER["phone"])
    assert DEMO_RFQ_SENDER["email"].endswith(".example.com")
    set_rfq_sender(world.session, world.tenant_id, name="Real Desk")
    seed_demo(world.session)
    assert (tenant.rfq_sender_name, tenant.rfq_sender_email) == ("Real Desk", None)


def drafts(world, **changes):
    result = service.start_sourcing(world.session, world.tenant_id, world.request(**changes), now=FIXED_NOW)
    return list(world.session.scalars(select(CarrierRFQ).where(
        CarrierRFQ.quote_request_id == UUID(result["quote_request_id"]))))


def test_drafts_use_tenant_sender_profile(sourcing_world):
    world = sourcing_world
    set_rfq_sender(world.session, world.tenant_id, name="Ayse Demir", email="ayse@forwarder.example.com",
                   phone="+90 212 555 01 23")
    rfqs = drafts(world, incoterm="EXW", customer_role="BUYER", gross_weight_kg="18500")
    assert len(rfqs) == 2
    for rfq in rfqs:
        assert signature(rfq.body) == ["Ayse Demir", "Demo Forwarder", "Email: ayse@forwarder.example.com",
                                       "Phone: +90 212 555 01 23"]
        assert PICKUP in requested_lines(rfq.body)
        assert "Gross weight: 18,500 kg total (approx. 9,250 kg per container)" in rfq.body.splitlines()


def test_drafts_without_sender_profile_sign_with_company_only(sourcing_world):
    world = sourcing_world
    set_rfq_sender(world.session, world.tenant_id)
    for rfq in drafts(world):
        assert signature(rfq.body) == ["Demo Forwarder"]


def test_other_tenant_sender_never_used(sourcing_world):
    world = sourcing_world
    other = world.session.get(Tenant, world.new_tenant("other-forwarder"))
    set_rfq_sender(world.session, other.id, name="Other Desk", email="desk@other.example.com")
    for rfq in drafts(world):
        assert "Other Desk" not in rfq.body and "other.example.com" not in rfq.body


# --- CLI ------------------------------------------------------------------------------------------------

@pytest.fixture
def run_cli(sourcing_world, sourcing_engine, monkeypatch):
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(sourcing_world.tenant_id))
    sourcing_world.session.commit()

    def run(*argv):
        out, err = StringIO(), StringIO()
        code = cli.main(list(argv), engine=sourcing_engine, stdout=out, stderr=err)
        return code, (json.loads(out.getvalue()) if out.getvalue() else None), err.getvalue()
    return run


def test_cli_sender_show_set_partial_and_clear(run_cli):
    assert run_cli("sender") == (0, DEMO_RFQ_SENDER, "")
    code, profile, _ = run_cli("sender", "--name", "Ayse Demir", "--phone", "+90 212 555 01 23")
    assert code == 0 and profile == {"name": "Ayse Demir", "email": DEMO_RFQ_SENDER["email"],
                                     "phone": "+90 212 555 01 23"}
    assert run_cli("sender", "--email", "")[1] == {"name": "Ayse Demir", "email": None, "phone": "+90 212 555 01 23"}
    assert run_cli("sender", "--clear")[1] == {"name": None, "email": None, "phone": None}
    assert run_cli("sender")[1] == {"name": None, "email": None, "phone": None}


def test_cli_sender_rejects_invalid_values_without_changes(run_cli):
    code, out, err = run_cli("sender", "--email", "bad address")
    assert code == 2 and out is None and "ValueError" in err
    assert run_cli("sender")[1] == DEMO_RFQ_SENDER


# --- Migration ----------------------------------------------------------------------------------------

def test_migration_0006_round_trip(sourcing_engine):
    columns = {"rfq_sender_name", "rfq_sender_email", "rfq_sender_phone"}
    with sourcing_engine.begin() as connection:
        config_ = Config("alembic.ini")
        config_.attributes["connection"] = connection
        assert columns <= {c["name"] for c in inspect(connection).get_columns("tenants")}
        command.downgrade(config_, "0005_sourcing")
        assert not columns & {c["name"] for c in inspect(connection).get_columns("tenants")}
        command.upgrade(config_, "head")
        assert columns <= {c["name"] for c in inspect(connection).get_columns("tenants")}
