from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import func, select

from api.quote_view import customer_quote
from conftest import FIXED_NOW
from database.models import ChargeType, Rate, RateCharge, RateEvent, RateSheet
from database.repositories import carrier_reply_repository as repo
from database.repositories import sourcing_repository as sourcing_repo
from database.repositories.exchange_rate_repository import create_exchange_rate
from database.repositories.rate_repository import create_rate, create_rate_charge, create_rate_sheet
from pricing.models import PricingRequest
from pricing.pricing_engine import price_quote
from rate_management import service as rate_service
from rate_management.exceptions import RateManagementError
from sourcing import quote_review as review
from sourcing.exceptions import InvalidSourcingRequest, InvalidTransition, SourcingConflict, SourcingNotFound
from sourcing.extraction_validation import validate_quote
from sourcing.replies import ingest_pasted
from sourcing.service import start_sourcing

pytestmark = pytest.mark.usefixtures("no_network")


def offer(w, *, role="BUYER", term="FOB", amount="900", offer_index=0):
    session, tenant = w.session, w.tenant_id
    res = start_sourcing(session, tenant, w.request(customer_role=role, incoterm=term), now=FIXED_NOW)
    rfqs = sourcing_repo.list_carrier_rfqs(session, tenant, quote_request_id=UUID(res["quote_request_id"]))
    rfq = rfqs[offer_index]
    response = ingest_pasted(session, tenant, f"Freight USD {amount} from offer {offer_index}",
                             subject=rfq.reference_code, from_address=rfq.recipient_email, now=FIXED_NOW)
    quote = repo.get_carrier_quote(session, tenant, UUID(response["carrier_quote_id"]))
    quote.status = "EXTRACTION_FAILED"
    review.update_quote(session, tenant, quote.id, {"valid_from": "2026-11-01", "valid_to": "2026-11-30"}, now=FIXED_NOW)
    line = add(w, quote, charge_code="OCEAN_FREIGHT", component="FREIGHT", amount_text=amount)
    return quote, line, rfq


def add(w, quote, **fields):
    payload = {"raw_label": "Charge", "currency": "USD", "basis": "PER_CONTAINER", "amount_text": "100", **fields}
    res = review.add_quote_line(w.session, w.tenant_id, quote.id, payload, now=FIXED_NOW)
    return repo.get_quote_line(w.session, w.tenant_id, UUID(res["line_id"]))


def accept(w, quote, line):
    review.update_quote_line(w.session, w.tenant_id, quote.id, line.id, {"status": "ACCEPTED", "reason_code": "OPERATOR_CHOICE"}, now=FIXED_NOW)


def ack(w, quote):
    issues = validate_quote(w.session, w.tenant_id, quote, now=FIXED_NOW)
    ids = {str(line.id) for line in repo.list_quote_lines(w.session, w.tenant_id, quote.id) if line.status == "ACCEPTED"}
    return sorted({i["code"] for i in issues if i["severity"] == "ACK" and (not i["line_id"] or i["line_id"] in ids)})


def counts(session):
    return tuple(session.scalar(select(func.count()).select_from(cls)) for cls in (RateSheet, Rate, RateCharge, RateEvent))


def test_approval_links_safe_scope_prices_and_atomicity(sourcing_world):
    w = sourcing_world
    q, freight, rfq = offer(w)
    assert q.status == "NEEDS_REVIEW" and freight.status == "EDITED"
    before = counts(w.session)
    accept(w, q, freight)
    extra = add(w, q, charge_code="ORIGIN_THC", mandatory=False, amount_text="300")
    accept(w, q, extra)
    warnings = ack(w, q)
    assert "REQUESTED_COMPONENT_MISSING" in warnings and "RFQ_NOT_SENT" in warnings
    with pytest.raises(SourcingConflict) as error:
        review.approve_quote(w.session, w.tenant_id, q.id, {}, now=FIXED_NOW)
    assert error.value.code == "WARNINGS_NOT_ACKNOWLEDGED" and error.value.metadata["missing"] == warnings
    with pytest.raises(InvalidSourcingRequest):
        review.approve_quote(w.session, w.tenant_id, q.id, {"acknowledged_warnings": ["MADE_UP"]}, now=FIXED_NOW)
    with pytest.raises(SourcingNotFound):
        review.approve_quote(w.session, w.new_tenant("different-tenant"), q.id, {}, now=FIXED_NOW)
    assert counts(w.session) == before
    approved = review.approve_quote(w.session, w.tenant_id, q.id, {"acknowledged_warnings": warnings}, now=FIXED_NOW)
    assert approved["quote_request_priceable"] and q.status == "APPROVED"
    assert sourcing_repo.get_quote_request(w.session, w.tenant_id, rfq.quote_request_id).sourcing_status == "RATE_RECEIVED"
    assert counts(w.session) == tuple(a + b for a, b in zip(before, (1, 1, 2, 2)))
    rate = w.session.get(Rate, freight.created_rate_id)
    assert rate.charge_components == ["FREIGHT"] and rate.source_document_id == q.source_document_id
    assert w.session.get(RateSheet, q.created_rate_sheet_id).source_type == "EMAIL"
    assert w.session.get(RateCharge, extra.created_rate_charge_id).mandatory is False
    assert w.session.get(RateCharge, freight.created_rate_charge_id).amount == Decimal("900")
    request = PricingRequest(tenant_id=w.tenant_id, **w.request(customer_role="BUYER", incoterm="FOB"))
    priced = price_quote(w.session, request)
    assert priced.buy_total == Decimal("1800.00") and len(priced.optional_charges_available) == 1
    assert customer_quote(w.session, priced)["warnings"] == [
        {"code": "RATE_SCOPE_INCOMPLETE", "severity": "ACK", "missing_components": ["DESTINATION"]}]
    after = counts(w.session)
    for action in (lambda: review.approve_quote(w.session, w.tenant_id, q.id, {}, now=FIXED_NOW),
                   lambda: review.update_quote(w.session, w.tenant_id, q.id, {"notes": "changed"}, now=FIXED_NOW)):
        with pytest.raises(InvalidTransition):
            action()
    assert counts(w.session) == after


def test_operator_confirms_ambiguous_amount_and_audits_economics(sourcing_world):
    w = sourcing_world
    q, line, _ = offer(w, amount="1.250")
    accept(w, q, line)
    warnings = ack(w, q)
    assert "AMBIGUOUS_NUMBER_FORMAT" in warnings and line.amount is None
    with pytest.raises(SourcingConflict) as error:
        review.approve_quote(w.session, w.tenant_id, q.id, {"acknowledged_warnings": warnings}, now=FIXED_NOW)
    assert error.value.code == "AMOUNT_CONFIRMATION_REQUIRED"
    with pytest.raises(InvalidSourcingRequest):
        review.update_quote_line(w.session, w.tenant_id, q.id, line.id, {"confirmed_amount": 1250.0}, now=FIXED_NOW)
    review.update_quote_line(w.session, w.tenant_id, q.id, line.id,
                             {"confirmed_amount": "1250", "status": "ACCEPTED"}, now=FIXED_NOW)
    assert line.amount == Decimal("1250")
    event = next(e for e in repo.list_sourcing_events(w.session, w.tenant_id) if e.action == "LINE_EDITED" and e.details["new"]["amount"] is not None)
    assert event.details["old"]["amount"] is None and Decimal(event.details["new"]["amount"]) == Decimal("1250")
    review.approve_quote(w.session, w.tenant_id, q.id, {"acknowledged_warnings": warnings}, now=FIXED_NOW)


def test_extracted_edit_then_reject_or_decline(sourcing_world):
    w = sourcing_world
    q, line, _ = offer(w)
    line.line_source = "EXTRACTED"
    line.evidence = "Freight USD 900"
    accept(w, q, line)
    review.update_quote_line(w.session, w.tenant_id, q.id, line.id, {"currency": "CAD", "reason_code": "CARRIER_CLARIFIED"}, now=FIXED_NOW)
    assert line.status == "EDITED" and {i["code"] for i in line.validation_issues} >= {"CURRENCY_DIFFERS", "FX_MISSING_FOR_PRICING"}
    with pytest.raises(InvalidSourcingRequest):
        review.reject_quote(w.session, w.tenant_id, q.id, " ")
    before = counts(w.session)
    review.reject_quote(w.session, w.tenant_id, q.id, "Wrong currency", now=FIXED_NOW)
    with pytest.raises(InvalidTransition):
        review.add_quote_line(w.session, w.tenant_id, q.id, {}, now=FIXED_NOW)
    other, _, _ = offer(w, amount="950", offer_index=1)
    assert review.mark_declined(w.session, w.tenant_id, other.id, now=FIXED_NOW)["status"] == "DECLINED"
    assert counts(w.session) == before


def test_approval_conflict_rolls_back_and_priority_retry(sourcing_world, monkeypatch):
    w = sourcing_world
    first, line, _ = offer(w, amount="100")
    second, other, _ = offer(w, amount="200", offer_index=1)
    accept(w, first, line)
    accept(w, second, other)
    monkeypatch.setattr(rate_service, "utcnow", lambda: FIXED_NOW)
    review.approve_quote(w.session, w.tenant_id, first.id, {"acknowledged_warnings": ack(w, first)}, now=FIXED_NOW)
    before = counts(w.session)
    payload = {"acknowledged_warnings": ack(w, second)}
    with pytest.raises(SourcingConflict) as exc:
        review.approve_quote(w.session, w.tenant_id, second.id, payload, now=FIXED_NOW)
    assert exc.value.code == "AMBIGUOUS_RATE" and exc.value.metadata["existing_rate_id"] == str(line.created_rate_id)
    assert counts(w.session) == before and second.status == "NEEDS_REVIEW" and other.created_rate_id is None
    assert review.approve_quote(w.session, w.tenant_id, second.id, {**payload, "priority": 1}, now=FIXED_NOW)["quote_request_priceable"]


def test_sourced_rate_boundary_and_coverage(sourcing_world):
    w = sourcing_world
    sheet = {"source_type": "EMAIL", "name": "Sourced offer", "valid_from": date(2026, 11, 1), "valid_to": date(2026, 11, 30)}
    rate = {**w.lane("TRMER", "CNSHA"), "equipment_type_id": w.equipment["40HC"],
            "charge_components": ["FREIGHT", "ORIGIN", "DESTINATION"], "charges": [
                {"charge_type": "OCEAN_FREIGHT", "currency": "USD", "basis": "PER_CONTAINER", "amount": "50"}]}
    with pytest.raises(RateManagementError):
        rate_service.create_rate_sheet(w.session, w.tenant_id, {**sheet, "tenant_id": w.tenant_id})
    with pytest.raises(RateManagementError):
        rate_service.create_sourced_rate_sheet(w.session, w.tenant_id, {**sheet, "valid_to": None}, [rate], None)
    rate_service.create_sourced_rate_sheet(w.session, w.tenant_id, sheet, [rate], None)
    with pytest.raises(RateManagementError) as exc:
        rate_service.create_sourced_rate_sheet(w.session, w.tenant_id, sheet, [rate], None)
    assert exc.value.code == "DUPLICATE_RATE"
    request = PricingRequest(tenant_id=w.tenant_id, **w.request(customer_role="SELLER", incoterm="CIF"))
    assert price_quote(w.session, request).warnings == []
    assert price_quote(w.session, request.model_copy(update={"has_pickup_address": True})).warnings[0]["missing_components"] == ["PICKUP"]
    legacy = w.rate(w.tenant_id, None, "CNSHA", "TRMER", valid_to=date(2026, 11, 30))
    req = PricingRequest(tenant_id=w.tenant_id, **w.request(origin="CNSHA", destination="TRMER", incoterm="EXW", customer_role="BUYER"))
    priced = price_quote(w.session, req)
    assert priced.selected_rate_id == legacy.id and "warnings" not in customer_quote(w.session, priced)


def test_outliers_decimal_median_fx_groups_and_tenant_boundaries(sourcing_world):
    w = sourcing_world
    q, line, _ = offer(w, amount="400")
    accept(w, q, line)
    assert "OUTLIER_BASELINE_INSUFFICIENT" in {i["code"] for i in q.validation_issues}
    charge_type = w.session.scalar(select(ChargeType).where(ChargeType.canonical_code == "OCEAN_FREIGHT"))
    group = w.group(w.tenant_id, "Origin group", "TRMER")
    def historical(amount, currency, *, tenant=None, reverse=False, grouped=False):
        tenant = tenant or w.tenant_id
        sheet = create_rate_sheet(w.session, tenant, name="Historical", mode="OCEAN_FCL", source_type="MANUAL", status="EXPIRED")
        lane = w.lane("CNSHA", "TRMER") if reverse else w.lane("TRMER", "CNSHA")
        if grouped:
            lane = {"origin_group_id": group, "destination_location_id": w.locations["CNSHA"]}
        rate = create_rate(w.session, tenant, rate_sheet_id=sheet.id, mode="OCEAN_FCL", status="EXPIRED", **lane,
                           equipment_type_id=w.equipment["40HC"], valid_to=date(2026, 10, 31))
        create_rate_charge(w.session, tenant, rate_id=rate.id, charge_type_id=charge_type.id, amount=Decimal(amount),
                           currency=currency, basis="PER_CONTAINER")
    create_exchange_rate(w.session, w.tenant_id, base_currency="EUR", quote_currency="USD",
                         rate=Decimal("1.11111111"), effective_from=date(2026, 11, 1))
    historical("90", "USD")
    historical("99", "EUR", grouped=True)
    historical("120", "USD")
    historical("90000", "CAD")
    historical("90000", "USD", reverse=True)
    historical("90000", "USD", tenant=w.new_tenant("other-rates"))
    issues = validate_quote(w.session, w.tenant_id, q, now=FIXED_NOW)
    outlier = next(i for i in issues if i["code"] == "PRICE_OUTLIER_HIGH")
    assert outlier["severity"] == "ACK" and outlier["params"]["count"] == 3
    # Seeded EUR -> USD = 1.11111111. Per-container median is EUR 99 converted to USD.
    assert Decimal(outlier["params"]["ratio"]).quantize(Decimal("0.000001")) == Decimal("3.636364")
    review.update_quote_line(w.session, w.tenant_id, q.id, line.id, {"amount_text": "40", "basis": "FLAT", "status": "ACCEPTED"}, now=FIXED_NOW)
    low = next(i for i in q.validation_issues if i["code"] == "PRICE_OUTLIER_LOW")
    assert Decimal(low["params"]["ratio"]).quantize(Decimal("0.000001")) == Decimal("0.181818")
