from datetime import date
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, inspect, select

from conftest import FIXED_NOW
from database.models import CustomerQuotationDraft, ExtractionCorrection, Quote, QuoteLineSource, Tenant
from database.repositories.exchange_rate_repository import create_exchange_rate
from database.repositories.pricing_rule_repository import create_pricing_rule
from pricing.models import PricingRequest
from pricing.pricing_engine import price_quote
from sourcing.customer_drafts import create_customer_draft, export_customer_eml
from sourcing.customer_quote_template import assert_customer_safe, render_customer_draft
from sourcing.exceptions import InvalidSourcingRequest, InvalidTransition, SourcingConflict, SourcingNotFound
from sourcing.extraction_metrics import extraction_accuracy
from sourcing.offer_comparison import compare_offers, select_offer
from sourcing.quote_review import approve_quote, mark_declined, update_quote_line

from test_carrier_quote_review import accept, ack, add, offer


def approve(w, quote, priority=0):
    return approve_quote(w.session, w.tenant_id, quote.id,
                         {"acknowledged_warnings": ack(w, quote), "priority": priority}, now=FIXED_NOW)


def test_comparison_fx_selection_order_and_tenant_isolation(sourcing_world):
    w = sourcing_world
    first, line, rfq = offer(w, amount="100")
    second, line2, _ = offer(w, amount="240", offer_index=1)
    request_id = rfq.quote_request_id
    accept(w, first, line)
    # EUR 100 per container plus USD 15 once = USD 235 at 1.1.
    create_exchange_rate(w.session, w.tenant_id, base_currency="EUR", quote_currency="USD",
                         effective_from=date(2026, 11, 1), rate=Decimal("1.1"))
    update_quote_line(w.session, w.tenant_id, first.id, line.id, {"currency": "EUR", "status": "ACCEPTED"}, now=FIXED_NOW)
    local = add(w, first, charge_code="DESTINATION_THC", basis="FLAT", amount_text="15", component="DESTINATION")
    accept(w, first, local)
    update_quote_line(w.session, w.tenant_id, second.id, line2.id, {"basis": "PER_SHIPMENT"}, now=FIXED_NOW)
    third, invalid, _ = offer(w, amount="555")
    update_quote_line(w.session, w.tenant_id, third.id, invalid.id, {"currency": "CAD"}, now=FIXED_NOW)
    compared = compare_offers(w.session, w.tenant_id, request_id, now=FIXED_NOW)
    assert compared["selected_carrier_quote_id"] is None
    rows = compared["rows"]
    assert [(r["quote_id"], r["total"]) for r in rows] == [(str(first.id), "235.00"), (str(second.id), "240.00"), (str(third.id), None)]
    assert rows[0]["missing_components"] == [] and rows[1]["missing_components"] == ["DESTINATION"]
    assert "FX_MISSING" in rows[2]["issue_codes"] and rows[0]["days_left"] == 21
    with pytest.raises(InvalidTransition):
        select_offer(w.session, w.tenant_id, request_id, first.id)
    mark_declined(w.session, w.tenant_id, third.id)
    approve(w, first)
    select_offer(w.session, w.tenant_id, request_id, first.id, now=FIXED_NOW)
    newer = compare_offers(w.session, w.tenant_id, request_id, now=FIXED_NOW)
    assert newer["selected_carrier_quote_id"] == str(first.id)
    assert len(newer["rows"]) == 2 and newer["rows"][0]["total_basis"] == "APPROVED_LINES"
    foreign = w.new_tenant("private-foreign-offers")
    for call in (lambda: compare_offers(w.session, foreign, request_id), lambda: select_offer(w.session, foreign, request_id, first.id)):
        with pytest.raises(SourcingNotFound):
            call()


def test_pinned_rate_still_checks_scope_date_and_equipment(sourcing_world):
    w = sourcing_world
    q, line, _ = offer(w)
    accept(w, q, line)
    approve(w, q)
    req = PricingRequest(tenant_id=w.tenant_id, **w.request(), pinned_rate_id=line.created_rate_id)
    assert price_quote(w.session, req).selected_rate_id == line.created_rate_id
    for changed in ({"origin_location_id": w.locations["CNSHA"]}, {"equipment_type_id": w.equipment["20GP"]},
                    {"effective_date": date(2027, 1, 1)}, {"tenant_id": w.new_tenant("pin-tenant")}):
        assert price_quote(w.session, req.model_copy(update=changed)).status == "NO_RATE_FOUND"


@pytest.mark.parametrize(("language", "presentation", "rule", "value", "sell", "excluded"), [
    ("en", "GROUPED", "PERCENT_MARKUP", "10", "1980.00", "Excluded: destination local charges"),
    ("tr", "TOTAL_ONLY", "FIXED_MARKUP", "45", "1845.00", "Hariç: varış lokal masrafları"),
    ("tr", "ITEMIZED", "PERCENT_MARKUP", "20", "2160.00", "Hariç: varış lokal masrafları"),
])
def test_customer_draft_selected_offer_only_and_no_supplier_data(sourcing_world, language, presentation, rule, value, sell, excluded):
    w = sourcing_world
    q, line, rfq = offer(w)
    competing, alternative, _ = offer(w, amount="1234", offer_index=1)
    accept(w, q, line)
    accept(w, competing, alternative)
    approve(w, q)
    approve(w, competing, priority=1)
    select_offer(w.session, w.tenant_id, rfq.quote_request_id, q.id)
    tenant = w.session.get(Tenant, w.tenant_id)
    tenant.quote_presentation = presentation
    create_pricing_rule(w.session, w.tenant_id, name="Customer margin", priority=200, mode="OCEAN_FCL", rule_type=rule,
                        currency="USD" if rule == "FIXED_MARKUP" else None, value=Decimal(value), **w.lane("TRMER", "CNSHA"))
    payload = {"language": language, "acknowledged_warnings": ["RATE_SCOPE_INCOMPLETE"]}
    with pytest.raises(SourcingConflict) as missing:
        create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, {"language": language})
    assert missing.value.code == "WARNINGS_NOT_ACKNOWLEDGED"
    assert w.session.scalar(select(func.count()).select_from(Quote)) == 0
    with pytest.raises(InvalidSourcingRequest):
        create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, {**payload, "show_carrier_name": True})
    q.free_time_text = "Supplier buy USD 900"
    with pytest.raises(SourcingConflict) as error:
        create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, {**payload, "confirm_free_time": True})
    assert error.value.code == "CUSTOMER_DRAFT_LEAK"
    result = create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, payload)
    assert result["sell_total"] == sell and excluded in result["body"] and "USD 900" not in result["body"]
    assert rfq.reference_code not in result["body"] and rfq.recipient_email not in result["body"]
    if presentation == "GROUPED":
        assert "Ocean freight: 1980.00 USD" in result["body"]
    if presentation == "TOTAL_ONLY":
        assert "Deniz navlunu: " not in result["body"]
    draft = w.session.get(CustomerQuotationDraft, UUID(result["draft_id"]))
    priced = w.session.get(Quote, draft.quote_id)
    assert priced.quote_request_id == rfq.quote_request_id and priced.status == "DRAFT"
    assert priced.calculation_json["result"]["selected_rate_id"] == str(line.created_rate_id)
    eml = BytesParser(policy=policy.default).parsebytes(export_customer_eml(w.session, w.tenant_id, draft.id))
    assert eml.get("To") is None and eml["Subject"] == result["subject"]
    with pytest.raises(SourcingNotFound):
        export_customer_eml(w.session, w.new_tenant("private-drafts"), draft.id)


def test_repeated_customer_draft_with_same_content_returns_the_existing_draft(sourcing_world):
    w = sourcing_world
    q, line, rfq = offer(w)
    accept(w, q, line)
    approve(w, q)
    select_offer(w.session, w.tenant_id, rfq.quote_request_id, q.id)
    payload = {"language": "en", "acknowledged_warnings": ["RATE_SCOPE_INCOMPLETE"]}
    first = create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, payload)
    again = create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, payload)
    assert first["existing"] is False and again["existing"] is True
    assert {key: value for key, value in again.items() if key != "existing"} == {
        key: value for key, value in first.items() if key != "existing"}
    assert w.session.scalar(select(func.count()).select_from(CustomerQuotationDraft)) == 1
    assert w.session.scalar(select(func.count()).select_from(Quote)) == 1  # no orphan priced quote either
    # Different content (another language) is a new draft.
    turkish = create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, {**payload, "language": "tr"})
    assert turkish["existing"] is False and turkish["draft_id"] != first["draft_id"]
    assert w.session.scalar(select(func.count()).select_from(CustomerQuotationDraft)) == 2
    # A changed margin changes the body: a new draft, never the stale one.
    create_pricing_rule(w.session, w.tenant_id, name="Higher margin", priority=200, mode="OCEAN_FCL",
                        rule_type="FIXED_MARKUP", currency="USD", value=Decimal("45"), **w.lane("TRMER", "CNSHA"))
    changed = create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, payload)
    assert changed["existing"] is False and changed["sell_total"] != first["sell_total"]


@pytest.mark.parametrize("text", ["Private Ocean", "rates@private.example", "CAI-RFQ-9X1", "cost 1.250,50",
                                  "cost 1'250.50", "cost 1 250,5000", "cost 1250.50"])
def test_draft_blocks_sensitive_text_formats(text):
    with pytest.raises(SourcingConflict, match="reserved"):
        assert_customer_safe(text, {"names": ["private ocean", "rates@private.example"], "amounts": [Decimal("1250.5")]})


def test_correction_reason_original_value_and_distinct_field_metrics(sourcing_world):
    w = sourcing_world
    quote, line, _ = offer(w)
    line.line_source, line.raw_label, line.evidence, line.status = "EXTRACTED", "Freight", "Freight USD 900", "PROPOSED"
    quote.extraction_model, quote.extraction_schema_version = "fake", "carrier_reply_v1"
    quote.extraction_raw = {"lines": [{"raw_label": "Freight", "evidence": line.evidence, "amount_text": "900", "currency": "USD"}]}
    untouched = add(w, quote, charge_code="BAF", component="FREIGHT", amount_text="50")
    untouched.line_source = "EXTRACTED"
    for source in w.session.scalars(select(QuoteLineSource).where(QuoteLineSource.tenant_id == w.tenant_id,
                                                                 QuoteLineSource.quote_line_id.in_([line.id, untouched.id]))):
        source.source_kind = "MESSAGE_TEXT"
    w.session.flush()
    def edits():
        return list(w.session.scalars(select(ExtractionCorrection).where(ExtractionCorrection.quote_line_id == line.id,
            ExtractionCorrection.field == "currency", ExtractionCorrection.extraction_model == "fake")))
    with pytest.raises(InvalidSourcingRequest):
        update_quote_line(w.session, w.tenant_id, quote.id, line.id, {"currency": "EUR"}, now=FIXED_NOW)
    assert line.currency == "USD" and not edits()
    update_quote_line(w.session, w.tenant_id, quote.id, line.id,
                      {"currency": "EUR", "reason_code": "CARRIER_CLARIFIED", "reason_text": "Corrected by carrier"}, now=FIXED_NOW)
    update_quote_line(w.session, w.tenant_id, quote.id, line.id,
                      {"currency": "GBP", "reason_code": "EXTRACTION_ERROR"}, now=FIXED_NOW)
    history = edits()
    assert len(history) == 2 and all(row.extracted_value == "USD" for row in history)
    assert {(row.before_value, row.after_value) for row in history} == {("USD", "EUR"), ("EUR", "GBP")}
    stats = next(r for r in extraction_accuracy(w.session, w.tenant_id)["groups"]
                 if (r["field"], r["source_kind"], r["extraction_model"]) == ("currency", "MESSAGE_TEXT", "fake"))
    assert stats["total_fields"] == 2 and stats["corrected_fields"] == 1 and Decimal(stats["corrected_field_rate"]) == Decimal("0.5")
    assert extraction_accuracy(w.session, w.new_tenant("foreign-corrections")) == {"groups": []}

@pytest.mark.parametrize("language", ["tr", "en"])
def test_grouped_golden(language):
    result = SimpleNamespace(origin="Mersin", destination="Shanghai", equipment="40HC", container_count=2,
                             currency="USD", sell_total=Decimal("2090"))
    subject, body = render_customer_draft(language, "GROUPED", result, ["FREIGHT", "ORIGIN"], ["DESTINATION"],
        [("OCEAN_FREIGHT", "FREIGHT", Decimal("1800")), ("ORIGIN_THC", "ORIGIN", Decimal("100"))],
        date(2026, 11, 30), (18, 21), "7 days" if language == "en" else "7 gün", ["Example Forwarder"])
    golden = Path(__file__).with_name("fixtures") / f"customer_quote_{language}_v1.txt"
    assert subject + "\n\n" + body == golden.read_text(encoding="utf-8").rstrip("\n")


def test_0011_guard_keeps_corrections_and_composite_fk(sourcing_world, sourcing_engine):
    w = sourcing_world
    offer(w)
    w.session.commit()
    with sourcing_engine.begin() as conn:
        keys = inspect(conn).get_foreign_keys("quote_requests")
        assert any(key["referred_table"] == "carrier_quotes" and key["constrained_columns"] ==
                   ["tenant_id", "selected_carrier_quote_id"] for key in keys)
        config = Config("alembic.ini")
        config.attributes["connection"] = conn
        with pytest.raises(RuntimeError, match="corrections"):
            command.downgrade(config, "0010_documents")
        assert conn.scalar(select(func.count()).select_from(ExtractionCorrection)) > 0
