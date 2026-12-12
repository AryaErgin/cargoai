"""sourcing/door_to_door.py (plan T-B10): source priority, ambiguity, scope gating, stale preview, snapshot."""
from datetime import date
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from conftest import FIXED_NOW
from database.models import ChargeType, Quote, QuoteLine, SourcingEvent
from database.repositories import inland_tariff_repository as tariffs
from database.repositories import sourcing_repository as sourcing_repo
from database.repositories.exchange_rate_repository import create_exchange_rate
from database.repositories.rate_repository import create_rate, create_rate_charge, create_rate_sheet
from sourcing import door_to_door as d2d
from sourcing import quote_review as review
from sourcing.exceptions import InvalidSourcingRequest, SourcingConflict, SourcingNotFound
from sourcing.extraction_validation import validate_quote
from test_door_to_door_b3b import _accept, _offer

pytestmark = pytest.mark.usefixtures("no_network")

D = Decimal
DAY = date(2026, 11, 20)
GEBZE = "Gebze OSB, Gebze / Kocaeli"


def _fx(w, tenant=None):
    for base, value in (("TRY", "0.03"), ("EUR", "1.08")):
        create_exchange_rate(w.session, tenant or w.tenant_id, base_currency=base, quote_currency="USD",
                             rate=D(value), effective_from=date(2026, 11, 1), effective_to=date(2026, 11, 30))


def _stored_rate(w, tenant=None, valid_to=date(2026, 11, 30), sheet_valid_to=None):
    tenant = tenant or w.tenant_id
    sheet = create_rate_sheet(w.session, tenant, name="Nov", mode="OCEAN_FCL", source_type="MANUAL", status="ACTIVE",
                              valid_from=date(2026, 11, 1), valid_to=sheet_valid_to or valid_to)
    rate = create_rate(w.session, tenant, rate_sheet_id=sheet.id, mode="OCEAN_FCL", status="ACTIVE",
                       origin_location_id=w.locations["TRMER"], destination_location_id=w.locations["CNSHA"],
                       equipment_type_id=w.equipment["40HC"], valid_from=date(2026, 11, 1), valid_to=valid_to)
    for code, amount, currency in (("ORIGIN_THC", "150", "USD"), ("OCEAN_FREIGHT", "1200", "USD"),
                                   ("DESTINATION_THC", "180", "EUR")):
        charge = w.session.scalar(select(ChargeType).where(ChargeType.canonical_code == code))
        create_rate_charge(w.session, tenant, rate_id=rate.id, charge_type_id=charge.id, amount=D(amount),
                           currency=currency, basis="PER_CONTAINER")
    return rate


def _tariff(w, rows, *, tenant=None, name="Trucker A", direction="PRE_CARRIAGE", port="TRMER", status="ACTIVE",
            valid_to=None):
    tenant = tenant or w.tenant_id
    family = tariffs.create_family(w.session, tenant, name=name, direction=direction, default_currency="TRY")
    version = tariffs.create_version(w.session, tenant, family_id=family.id, version_no=1, status=status,
                                     valid_from=date(2026, 11, 1), valid_to=valid_to, created_from="UPLOAD",
                                     checksum=sha256(name.encode()).hexdigest())
    created = tariffs.add_rows(w.session, tenant, version.id, [{
        "row_key": sha256(f"{name}{i}".encode()).hexdigest(), "place_text": place, "province": None, "district": None,
        "place_key": place.lower(), "port_location_id": w.locations[port], "port_text": port,
        "equipment_type_id": w.equipment["40HC"], "weight_max_kg": D(band) if band else None, "amount": D(amount),
        "currency": "TRY", "basis": "PER_CONTAINER"} for i, (place, amount, band) in enumerate(rows)])
    return family, version, created


def _fee(w, tenant=None, amount="2500"):
    return tariffs.create_service_fee(w.session, tenant or w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE",
                                      amount=D(amount), currency="TRY", basis="PER_SHIPMENT",
                                      valid_from=date(2026, 11, 1), is_active=True)


def _request(w, *, tenant=None, term="EXW", role="BUYER", pickup=GEBZE, delivery="Pudong, Shanghai", weight=None):
    values = w.request(effective_date=DAY)
    row = sourcing_repo.create_quote_request(w.session, tenant or w.tenant_id, mode="OCEAN_FCL", incoterm=term,
                                             customer_role=role, pickup_address=pickup, delivery_address=delivery,
                                             gross_weight_kg=D(weight) if weight else None, **values)
    w.session.flush()
    return row


def _world(w):
    _fx(w)
    rate = _stored_rate(w)
    family, version, rows = _tariff(w, [("gebze kocaeli", "15000", None)])
    fee = _fee(w)
    return rate, family, version, rows, fee


def _by(preview):
    return {c["component"]: c for c in preview["components"]}


def test_preview_resolves_tariff_rate_and_fee_and_blocks_on_missing_delivery(sourcing_world):
    w = sourcing_world
    rate, family, version, rows, fee = _world(w)
    request = _request(w)
    preview = d2d.preview(w.session, w.tenant_id, request.id, {})
    parts = _by(preview)
    assert preview["scope"] == ["DELIVERY", "DESTINATION", "FREIGHT", "ORIGIN", "PICKUP"]
    assert parts["PICKUP"]["source_kind"] == "TARIFF" and parts["PICKUP"]["row_id"] == str(rows[0].id)
    assert parts["PICKUP"]["buy_amount"] == "900.00"
    assert parts["ORIGIN"]["source_kind"] == "STORED_RATE" and parts["ORIGIN"]["buy_amount"] == "375.00"
    assert parts["FREIGHT"]["buy_amount"] == "2400.00" and parts["DESTINATION"]["buy_amount"] == "388.80"
    assert parts["DELIVERY"]["status"] == "MISSING"
    assert preview["status"] == "BLOCKED" and preview["sell_total"] is None
    assert {"COMPONENT_MISSING", "HAULAGE_NO_TARIFF"} <= {i["code"] for i in preview["issues"]}
    fee_lines = [l for l in preview["lines"] if l["source"].get("kind") == "SERVICE_FEE"]
    assert [(l["source"]["fee_id"], l["converted_total"]) for l in fee_lines] == [(str(fee.id), "75.00")]


def test_excluded_component_assembles_with_ack_and_snapshot(sourcing_world):
    w = sourcing_world
    rate, family, version, rows, fee = _world(w)
    request = _request(w)
    body = {"excluded": ["DELIVERY"]}
    preview = d2d.preview(w.session, w.tenant_id, request.id, body)
    assert preview["status"] == "PRICED"
    assert preview["buy_total"] == "4063.80" and preview["sell_total"] == "4551.46"  # demo rule: 12% markup
    assert sum(D(v) for v in preview["sell_by_group"].values()) == D("4551.46")
    assert preview["excluded"] == ["DELIVERY", "DUTIES_AND_TAXES"]
    assert preview["valid_until"] == "2026-11-30"
    with pytest.raises(SourcingConflict) as error:
        d2d.assemble(w.session, w.tenant_id, request.id, {**body, "preview_token": preview["preview_token"]})
    assert error.value.code == "WARNINGS_NOT_ACKNOWLEDGED" and error.value.metadata["missing"] == ["COMPONENT_EXCLUDED"]
    with pytest.raises(InvalidSourcingRequest):
        d2d.assemble(w.session, w.tenant_id, request.id, {**body, "preview_token": preview["preview_token"],
                                                         "acknowledged_warnings": ["COMPONENT_EXCLUDED", "OTHER"]})
    result = d2d.assemble(w.session, w.tenant_id, request.id, {**body, "preview_token": preview["preview_token"],
                                                              "acknowledged_warnings": ["COMPONENT_EXCLUDED"]})
    quote = w.session.get(Quote, UUID(result["quote_id"]))
    assert quote.quote_kind == "DOOR_TO_DOOR" and quote.status == "DRAFT" and quote.quote_request_id == request.id
    assert (quote.buy_total, quote.sell_total, quote.margin_amount) == (D("4063.80"), D("4551.46"), D("487.66"))
    assert quote.quote_valid_until == date(2026, 11, 30)
    snapshot = quote.calculation_json
    assert snapshot["engine_version"] == "door_to_door_v1"
    haulage = [l for l in snapshot["lines"] if l["charge_code"] == "INLAND_HAULAGE"][0]
    assert haulage["source"] == {"kind": "TARIFF_ROW", "row_id": str(rows[0].id), "version_id": str(version.id),
                                 "family_id": str(family.id), "version_no": 1}
    lines = w.session.scalars(select(QuoteLine).where(QuoteLine.quote_id == quote.id)).all()
    assert len(lines) == 5 and sum(l.total_amount for l in lines) == D("4063.80")
    assert {l.rate_id for l in lines if l.rate_id} == {rate.id}
    assert all(l.rate_id is None for l in lines if "INLAND_HAULAGE" in l.description or "CLEARANCE" in l.description)
    event = w.session.scalar(select(SourcingEvent).where(SourcingEvent.action == "D2D_QUOTE_ASSEMBLED"))
    assert event.details["quote_id"] == result["quote_id"]


def test_stale_token_is_rejected_when_a_source_changes(sourcing_world):
    w = sourcing_world
    _, _, version, rows, _ = _world(w)
    request = _request(w)
    body = {"excluded": ["DELIVERY"]}
    token = d2d.preview(w.session, w.tenant_id, request.id, body)["preview_token"]
    rows[0].amount = D("16000")
    w.session.flush()
    with pytest.raises(SourcingConflict) as error:
        d2d.assemble(w.session, w.tenant_id, request.id, {**body, "preview_token": token,
                                                         "acknowledged_warnings": ["COMPONENT_EXCLUDED"]})
    assert error.value.code == "STALE_PREVIEW"
    assert not w.session.scalars(select(Quote).where(Quote.quote_kind == "DOOR_TO_DOOR")).all()
    fresh = d2d.preview(w.session, w.tenant_id, request.id, body)["preview_token"]
    assert fresh != token
    assert d2d.preview(w.session, w.tenant_id, request.id, body)["preview_token"] == fresh  # deterministic


def test_out_of_scope_components_are_never_priced(sourcing_world):
    w = sourcing_world
    _world(w)
    request = _request(w, term="FOB")  # BUYER FOB: freight + destination (+ delivery); never pickup/origin
    preview = d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"]})
    parts = _by(preview)
    assert parts["PICKUP"]["status"] == parts["ORIGIN"]["status"] == "OUT_OF_SCOPE"
    assert parts["PICKUP"]["buy_amount"] is None
    assert not any(l["component"] in ("PICKUP", "ORIGIN") for l in preview["lines"])
    assert preview["buy_total"] == "2788.80"
    with pytest.raises(InvalidSourcingRequest):
        d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["PICKUP"]})


def test_seller_ddp_shows_duties_excluded(sourcing_world):
    w = sourcing_world
    _world(w)
    request = _request(w, term="DDP", role="SELLER", delivery=None)
    preview = d2d.preview(w.session, w.tenant_id, request.id, {})
    assert preview["scope"] == ["DESTINATION", "FREIGHT", "ORIGIN", "PICKUP"]
    assert "DUTIES_AND_TAXES" in preview["excluded"] and preview["status"] == "PRICED"


def test_buyer_ddp_needs_no_carriage(sourcing_world):
    w = sourcing_world
    request = _request(w, term="DDP")
    with pytest.raises(InvalidSourcingRequest):
        d2d.preview(w.session, w.tenant_id, request.id, {})


def test_ambiguous_places_list_candidates_and_operator_pick_prices(sourcing_world):
    w = sourcing_world
    _fx(w)
    _stored_rate(w)
    _fee(w)
    _, _, rows = _tariff(w, [("gebze kocaeli", "15000", None), ("gebze osb kocaeli", "15500", None)])
    _tariff(w, [("gebze kocaeli", "14000", None)], name="Trucker B")
    request = _request(w)
    preview = d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"]})
    pickup = _by(preview)["PICKUP"]
    assert pickup["status"] == "MISSING" and len(pickup["candidates"]) == 3
    assert ("HAULAGE_PLACE_AMBIGUOUS", "ACK") in {(i["code"], i["severity"]) for i in preview["issues"]}
    # Ranked cheapest first by shipment cost in the quote currency; only the cheapest is flagged, none is chosen.
    assert [(D(c["amount"]), c["shipment_cost"], c["cheapest"]) for c in pickup["candidates"]] == [
        (D("14000"), "840.00", True), (D("15000"), "900.00", False), (D("15500"), "930.00", False)]
    assert pickup["candidates"][0]["family"] == "Trucker B"
    picked = d2d.preview(w.session, w.tenant_id, request.id, {
        "excluded": ["DELIVERY"], "overrides": {"PICKUP": {"kind": "TARIFF_ROW", "id": str(rows[1].id)}}})
    pickup = _by(picked)["PICKUP"]
    assert pickup["status"] == "PRICED" and pickup["override"] is True and pickup["buy_amount"] == "930.00"
    assert "HAULAGE_PLACE_AMBIGUOUS" not in {i["code"] for i in picked["issues"]}


def test_candidates_without_fx_are_listed_last_and_never_flagged(sourcing_world):
    w = sourcing_world
    _stored_rate(w)
    _fee(w)
    _tariff(w, [("gebze kocaeli", "15000", None)])
    _tariff(w, [("gebze kocaeli", "14000", None)], name="Trucker B")
    request = _request(w)
    preview = d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"]})
    candidates = _by(preview)["PICKUP"]["candidates"]
    assert len(candidates) == 2
    assert all(c["shipment_cost"] is None and c["cheapest"] is False for c in candidates)


@pytest.mark.parametrize("weight,expected", [(None, None), ("30000", "750.00"), ("50000", "900.00"),
                                             ("70000", None)])
def test_weight_bands(sourcing_world, weight, expected):
    w = sourcing_world
    _fx(w)
    _stored_rate(w)
    _fee(w)
    _tariff(w, [("gebze kocaeli", "12500", "20000"), ("gebze kocaeli", "15000", "28000")])
    request = _request(w, weight=weight)  # two containers: 15000 / 25000 / 35000 kg each
    preview = d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"]})
    pickup = _by(preview)["PICKUP"]
    codes = {i["code"] for i in preview["issues"]}
    if weight is None:
        assert pickup["status"] == "MISSING" and "HAULAGE_WEIGHT_UNKNOWN" in codes and len(pickup["candidates"]) == 2
        # The lighter band is cheaper but may not fit the cargo: ranked, never flagged as cheapest.
        assert [c["shipment_cost"] for c in pickup["candidates"]] == ["750.00", "900.00"]
        assert not any(c["cheapest"] for c in pickup["candidates"])
    elif expected is None:
        assert pickup["status"] == "MISSING" and "HAULAGE_WEIGHT_ABOVE_BANDS" in codes
    else:
        assert pickup["buy_amount"] == expected


@pytest.mark.parametrize("change", ["draft", "on_carriage", "other_port", "expired"])
def test_inapplicable_tariffs_are_ignored_and_rejected_as_override(sourcing_world, change):
    w = sourcing_world
    _fx(w)
    _stored_rate(w)
    _fee(w)
    options = {"draft": {"status": "DRAFT"}, "on_carriage": {"direction": "ON_CARRIAGE"},
               "other_port": {"port": "TRAMR"}, "expired": {"valid_to": date(2026, 11, 10)}}[change]
    _, _, rows = _tariff(w, [("gebze kocaeli", "15000", None)], **options)
    request = _request(w)
    assert _by(d2d.preview(w.session, w.tenant_id, request.id, {}))["PICKUP"]["status"] == "MISSING"
    with pytest.raises(InvalidSourcingRequest):
        d2d.preview(w.session, w.tenant_id, request.id,
                    {"overrides": {"PICKUP": {"kind": "TARIFF_ROW", "id": str(rows[0].id)}}})


def test_missing_fx_blocks(sourcing_world):
    w = sourcing_world
    _stored_rate(w)
    _tariff(w, [("gebze kocaeli", "15000", None)])
    request = _request(w)
    preview = d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY", "ORIGIN"]})
    assert preview["status"] == "BLOCKED"
    assert ("FX_MISSING", "BLOCKING") in {(i["code"], i["severity"]) for i in preview["issues"]}


def test_missing_clearance_fee_needs_ack(sourcing_world):
    w = sourcing_world
    _fx(w)
    _stored_rate(w)
    _tariff(w, [("gebze kocaeli", "15000", None)])
    request = _request(w)
    preview = d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"]})
    assert ("EXPORT_CLEARANCE_NOT_PRICED", "ACK") in {(i["code"], i["severity"]) for i in preview["issues"]}
    assert _by(preview)["ORIGIN"]["buy_amount"] == "300.00"


def test_invalid_overrides(sourcing_world):
    w = sourcing_world
    _world(w)
    request = _request(w)
    for body in ({"overrides": {"FREIGHT": {"kind": "TARIFF_ROW", "id": str(uuid4())}}},
                 {"overrides": {"PICKUP": {"kind": "RATE", "id": str(uuid4())}}},
                 {"overrides": {"PICKUP": {"kind": "TARIFF_ROW", "id": str(uuid4())}}, "excluded": ["PICKUP"]},
                 {"excluded": ["CUSTOMS"]}, {"unexpected": 1}):
        with pytest.raises(InvalidSourcingRequest):
            d2d.preview(w.session, w.tenant_id, request.id, body)


def test_other_tenants_rows_requests_and_offers_are_invisible(sourcing_world):
    w = sourcing_world
    _world(w)
    other = w.new_tenant("other-d2d")
    _fx(w, other)
    _, _, foreign = _tariff(w, [("gebze kocaeli", "1000", None)], tenant=other, name="Foreign trucker")
    request = _request(w)
    with pytest.raises(SourcingNotFound):
        d2d.preview(w.session, w.tenant_id, request.id,
                    {"overrides": {"PICKUP": {"kind": "TARIFF_ROW", "id": str(foreign[0].id)}}})
    with pytest.raises(SourcingNotFound):
        d2d.preview(w.session, w.tenant_id, request.id,
                    {"overrides": {"FREIGHT": {"kind": "CARRIER_OFFER", "id": str(uuid4())}}})
    foreign_rate = _stored_rate(w, other)
    with pytest.raises(SourcingNotFound):
        d2d.preview(w.session, w.tenant_id, request.id,
                    {"overrides": {"FREIGHT": {"kind": "RATE", "id": str(foreign_rate.id)}}})
    with pytest.raises(SourcingNotFound):
        d2d.preview(w.session, other, request.id, {})
    # The other tenant's cheaper row is never matched for this tenant.
    assert _by(d2d.preview(w.session, w.tenant_id, request.id, {}))["PICKUP"]["buy_amount"] == "900.00"


def test_selected_offer_beats_stored_sources_and_override_beats_offer(sourcing_world):
    w = sourcing_world
    quote, freight, haulage, rfq = _offer(w, term="EXW", pickup=GEBZE, delivery="Pudong, Shanghai")
    review.update_quote_line(w.session, w.tenant_id, quote.id, haulage.id, {"component": "DELIVERY",
                             "reason_code": "CARRIER_CLARIFIED"}, now=FIXED_NOW)
    _accept(w, quote, freight, haulage)
    issues = validate_quote(w.session, w.tenant_id, quote, now=FIXED_NOW)
    ids = {str(freight.id), str(haulage.id)}
    acks = sorted({i["code"] for i in issues if i["severity"] == "ACK" and (not i["line_id"] or i["line_id"] in ids)})
    review.approve_quote(w.session, w.tenant_id, quote.id, {"acknowledged_warnings": acks}, now=FIXED_NOW)
    request = sourcing_repo.get_quote_request(w.session, w.tenant_id, rfq.quote_request_id)
    request.selected_carrier_quote_id = quote.id
    request.effective_date = DAY
    _fx(w)
    _stored_rate(w)
    _, _, rows = _tariff(w, [("gebze kocaeli", "15000", None)])
    _fee(w)
    w.session.flush()
    preview = d2d.preview(w.session, w.tenant_id, request.id, {})
    parts = _by(preview)
    assert parts["FREIGHT"]["source_kind"] == "CARRIER_OFFER" and parts["FREIGHT"]["buy_amount"] == "1800.00"
    assert parts["DELIVERY"]["source_kind"] == "CARRIER_OFFER" and parts["DELIVERY"]["buy_amount"] == "600.00"
    assert parts["PICKUP"]["source_kind"] == "TARIFF"
    overridden = d2d.preview(w.session, w.tenant_id, request.id, {"overrides": {
        "FREIGHT": {"kind": "RATE", "id": str(_stored_rate(w).id)}}})
    assert _by(overridden)["FREIGHT"]["source_kind"] == "STORED_RATE"
    assert _by(overridden)["FREIGHT"]["buy_amount"] == "2400.00"


def test_zero_stored_charge_is_skipped_not_a_crash(sourcing_world):
    w = sourcing_world
    rate, *_ = _world(w)
    charge = w.session.scalar(select(ChargeType).where(ChargeType.canonical_code == "ISPS"))
    create_rate_charge(w.session, w.tenant_id, rate_id=rate.id, charge_type_id=charge.id, amount=D("0"),
                       currency="USD", basis="PER_CONTAINER")
    request = _request(w)
    preview = d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"]})
    assert preview["status"] == "PRICED" and preview["buy_total"] == "4063.80"
    assert not any(line["charge_code"] == "ISPS" for line in preview["lines"])


def test_dangerous_goods_leaves_stored_components_missing_instead_of_failing(sourcing_world):
    w = sourcing_world
    _world(w)
    request = _request(w)
    request.dangerous_goods = True
    w.session.flush()
    preview = d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"]})
    parts = _by(preview)
    assert parts["FREIGHT"]["status"] == "MISSING" and parts["PICKUP"]["status"] == "PRICED"
    assert ("STORED_RATE_NOT_APPLICABLE", "INFO") in {(i["code"], i["severity"]) for i in preview["issues"]}
    with pytest.raises(InvalidSourcingRequest):
        d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"], "overrides": {
            "FREIGHT": {"kind": "RATE", "id": str(_stored_rate(w).id)}}})


def test_valid_until_follows_the_sheet_end_of_an_open_rate(sourcing_world):
    w = sourcing_world
    _fx(w)
    _stored_rate(w, valid_to=None, sheet_valid_to=date(2026, 11, 25))
    _tariff(w, [("gebze kocaeli", "15000", None)])
    _fee(w)
    request = _request(w)
    assert d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"]})["valid_until"] == "2026-11-25"


def test_expired_selected_offer_falls_through_and_explicit_pick_is_refused(sourcing_world):
    w = sourcing_world
    quote, freight, haulage, rfq = _offer(w, term="EXW", pickup=GEBZE, delivery="Pudong, Shanghai")
    review.update_quote_line(w.session, w.tenant_id, quote.id, haulage.id, {"component": "DELIVERY",
                             "reason_code": "CARRIER_CLARIFIED"}, now=FIXED_NOW)
    _accept(w, quote, freight, haulage)
    issues = validate_quote(w.session, w.tenant_id, quote, now=FIXED_NOW)
    ids = {str(freight.id), str(haulage.id)}
    acks = sorted({i["code"] for i in issues if i["severity"] == "ACK" and (not i["line_id"] or i["line_id"] in ids)})
    review.approve_quote(w.session, w.tenant_id, quote.id, {"acknowledged_warnings": acks}, now=FIXED_NOW)
    request = sourcing_repo.get_quote_request(w.session, w.tenant_id, rfq.quote_request_id)
    request.selected_carrier_quote_id = quote.id
    request.effective_date = date(2026, 12, 5)  # the offer ends 2026-11-30
    w.session.flush()
    preview = d2d.preview(w.session, w.tenant_id, request.id, {})
    assert _by(preview)["FREIGHT"]["source_kind"] != "CARRIER_OFFER"
    assert "SELECTED_OFFER_NOT_VALID" in {i["code"] for i in preview["issues"]}
    with pytest.raises(InvalidSourcingRequest):
        d2d.preview(w.session, w.tenant_id, request.id,
                    {"overrides": {"FREIGHT": {"kind": "CARRIER_OFFER", "id": str(quote.id)}}})


def test_stored_percentage_charge_needs_ack(sourcing_world):
    w = sourcing_world
    rate, *_ = _world(w)
    baf = w.session.scalar(select(ChargeType).where(ChargeType.canonical_code == "BAF"))
    create_rate_charge(w.session, w.tenant_id, rate_id=rate.id, charge_type_id=baf.id, amount=D("10"), currency="USD",
                       basis="PERCENTAGE", percentage_base="FREIGHT_SUBTOTAL")
    request = _request(w)
    preview = d2d.preview(w.session, w.tenant_id, request.id, {"excluded": ["DELIVERY"]})
    acks = [i for i in preview["issues"] if i["code"] == "STORED_PERCENTAGE_CHARGE"]
    assert acks == [{"code": "STORED_PERCENTAGE_CHARGE", "severity": "ACK",
                     "params": {"component": "FREIGHT", "charge_codes": ["BAF"]}}]
    assert _by(preview)["FREIGHT"]["buy_amount"] == "2640.00"  # 2400 + 10% of the freight subtotal


def test_repeated_assemble_returns_the_same_quote_and_stored_lines_keep_quantity(sourcing_world):
    w = sourcing_world
    rate, *_ = _world(w)
    request = _request(w)
    body = {"excluded": ["DELIVERY"]}
    token = d2d.preview(w.session, w.tenant_id, request.id, body)["preview_token"]
    submit = {**body, "preview_token": token, "acknowledged_warnings": ["COMPONENT_EXCLUDED"]}
    first = d2d.assemble(w.session, w.tenant_id, request.id, submit)
    second = d2d.assemble(w.session, w.tenant_id, request.id, submit)
    assert first["quote_id"] == second["quote_id"] and second["existing"] is True and first["existing"] is False
    assert first["sell_total"] == second["sell_total"] == "4551.46"
    assert len(w.session.scalars(select(Quote).where(Quote.quote_kind == "DOOR_TO_DOOR")).all()) == 1
    freight = w.session.scalar(select(QuoteLine).where(QuoteLine.quote_id == UUID(first["quote_id"]),
                                                       QuoteLine.description == "FREIGHT OCEAN_FREIGHT"))
    assert (freight.quantity, freight.unit_amount, freight.total_amount, freight.basis) == (
        D("2"), D("1200.00"), D("2400.00"), "PER_CONTAINER")
