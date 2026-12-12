"""Generate and save a private, operator-reviewed draft using the explicitly selected rate."""
from email.message import EmailMessage
from email.policy import SMTP
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from database.models import (CarrierQuoteLine, CustomerQuotationDraft, InlandTariffFamily, InlandTariffVersion, Location, Quote, Rate, Supplier,
                             SupplierContact, Tenant)
from database.repositories._scoped import create_owned, get_owned
from database.repositories.carrier_reply_repository import get_carrier_quote
from database.repositories.sourcing_repository import get_quote_request
from pricing.pricing_engine import persist_result, price_quote
from pricing.charge_scope import single_line
from pricing.money import money
from sourcing.customer_quote_template import (assert_customer_safe, assert_no_contact_details, render_customer_draft,
                                               render_d2d_draft)
from sourcing.events import record_event
from sourcing.exceptions import InvalidSourcingRequest, InvalidTransition, SourcingConflict, SourcingNotFound
from sourcing.extraction_validation import quote_context
from sourcing.service import _pricing_request, command


class CustomerDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: Literal["tr", "en"]
    show_carrier_name: Literal[False] = False
    confirm_free_time: bool = Field(default=False, strict=True)
    acknowledged_warnings: list[Literal["RATE_SCOPE_INCOMPLETE"]] = Field(default_factory=list, max_length=1)


@command
def create_customer_draft(session, tenant_id, quote_request_id, payload, *, channel="CLI", now=None):
    form = CustomerDraftInput.model_validate(payload)
    request = get_quote_request(session, tenant_id, quote_request_id, for_update=True)
    if not request:
        raise SourcingNotFound()
    if not request.selected_carrier_quote_id:
        raise InvalidTransition("Select an approved offer before creating a customer draft")
    offer = get_carrier_quote(session, tenant_id, request.selected_carrier_quote_id)
    if not offer or offer.status != "APPROVED" or quote_context(session, tenant_id, offer)[1].id != request.id:
        raise InvalidTransition("The selected offer is unavailable")
    rates = list(session.scalars(select(Rate).where(Rate.tenant_id == tenant_id, Rate.rate_sheet_id == offer.created_rate_sheet_id)))
    if len(rates) != 1:
        raise InvalidTransition("The selected offer must identify one approved lane rate")
    rate = rates[0]
    pricing = _pricing_request(tenant_id, request).model_copy(update={"pinned_rate_id": rate.id})
    # Price without saving first: a repeated click with identical content returns the existing draft (no new Quote).
    result = price_quote(session, pricing, persist=False)
    if result.status != "PRICED":
        error = SourcingConflict("The selected offer cannot price this shipment")
        error.code = result.status
        raise error
    required = {warning["code"] for warning in result.warnings}
    if required - set(form.acknowledged_warnings):
        error = SourcingConflict("Acknowledge the excluded components", metadata={"missing": sorted(required)})
        error.code = "WARNINGS_NOT_ACKNOWLEDGED"
        raise error
    if set(form.acknowledged_warnings) - required:
        raise InvalidSourcingRequest("Acknowledgement references an absent warning")
    excluded = sorted({component for w in result.warnings for component in w["missing_components"]})
    approved = list(session.scalars(select(CarrierQuoteLine).where(CarrierQuoteLine.tenant_id == tenant_id,
        CarrierQuoteLine.carrier_quote_id == offer.id, CarrierQuoteLine.status == "ACCEPTED").order_by(CarrierQuoteLine.line_no)))
    computed = {line.rate_charge_id: line for line in result.line_items}
    items = [(line.charge_type_code, line.component, computed[line.created_rate_charge_id].converted_total)
             for line in approved if line.created_rate_charge_id in computed]
    tenant = session.get(Tenant, tenant_id)
    signature = [tenant.rfq_sender_name, tenant.name, tenant.rfq_sender_email, tenant.rfq_sender_phone]
    suppliers = session.scalars(select(Supplier.name).where(Supplier.tenant_id == tenant_id))
    contacts = session.execute(select(SupplierContact.name, SupplierContact.email).where(SupplierContact.tenant_id == tenant_id))
    names = [*suppliers, *(value for contact in contacts for value in contact if value)]
    amounts = {result.buy_total, *(line.amount for line in approved if line.amount is not None),
               *(line.source_total_amount for line in result.line_items),
               *(line.converted_total for line in result.line_items)}
    free_time = offer.free_time_text if form.confirm_free_time else None
    assert_no_contact_details(free_time)
    forbidden = {"names": names, "amounts": amounts}
    # Untrusted strings must pass even where they repeat an otherwise valid sell figure.
    for text in [*signature, result.origin, result.destination, free_time]:
        if text:
            assert_customer_safe(text, forbidden)
    subject, body = render_customer_draft(form.language, tenant.quote_presentation, result, rate.charge_components or [],
        excluded, items, rate.valid_to, (rate.transit_days_min, rate.transit_days_max), free_time, signature)
    assert_customer_safe(subject + "\n" + body, forbidden)
    response = {"subject": subject, "body": body, "sell_total": str(result.sell_total), "currency": result.currency,
                "excluded_components": excluded, "warnings": result.warnings}
    existing = _same_draft(session, tenant_id, request.id, "CARRIER_OFFER", f"customer_quote_{form.language}_v1",
                           subject, body, form.acknowledged_warnings, carrier_quote_id=offer.id)
    if existing:
        return {"draft_id": str(existing.id), **response, "existing": True}
    persist_result(session, pricing, result)
    priced_quote = get_owned(session, Quote, tenant_id, result.quote_id)
    priced_quote.quote_request_id, priced_quote.quote_valid_until = request.id, rate.valid_to
    draft = create_owned(session, CustomerQuotationDraft, tenant_id, {
        "quote_request_id": request.id, "carrier_quote_id": offer.id, "quote_id": result.quote_id, "language": form.language,
        "template_version": f"customer_quote_{form.language}_v1", "subject": subject, "body": body,
        "acknowledged_warnings": form.acknowledged_warnings})
    record_event(session, tenant_id, "QUOTE_REQUEST", request.id, "CUSTOMER_DRAFT_CREATED", channel,
                 details={"draft_id": str(draft.id), "quote_id": str(result.quote_id)})
    return {"draft_id": str(draft.id), **response, "existing": False}


def _same_draft(session, tenant_id, request_id, kind, template_version, subject, body, acknowledged, **keys):
    """The newest saved draft with exactly this content, so a repeated click does not create another record."""
    statement = select(CustomerQuotationDraft).where(
        CustomerQuotationDraft.tenant_id == tenant_id, CustomerQuotationDraft.quote_request_id == request_id,
        CustomerQuotationDraft.draft_kind == kind, CustomerQuotationDraft.template_version == template_version,
        CustomerQuotationDraft.subject == subject, CustomerQuotationDraft.body == body,
        *(getattr(CustomerQuotationDraft, key) == value for key, value in keys.items()))
    for draft in session.scalars(statement.order_by(CustomerQuotationDraft.created_at.desc())):
        if list(draft.acknowledged_warnings or []) == list(acknowledged):
            return draft
    return None


class D2DDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quote_id: UUID
    language: Literal["tr", "en"]


def _d2d_forbidden(session, tenant_id, snapshot):
    """Operator-only values that must never reach a door-to-door customer draft (plan B.7)."""
    suppliers = session.scalars(select(Supplier.name).where(Supplier.tenant_id == tenant_id))
    contacts = session.execute(select(SupplierContact.name, SupplierContact.email).where(SupplierContact.tenant_id == tenant_id))
    families = session.scalars(select(InlandTariffFamily.name).where(InlandTariffFamily.tenant_id == tenant_id))
    names = [*suppliers, *families, *(value for contact in contacts for value in contact if value)]
    amounts = {Decimal(value) for value in (snapshot.get("buy_total"), snapshot.get("margin_amount")) if value}
    amounts.update(Decimal(c["buy_amount"]) for c in snapshot["components"] if c.get("buy_amount"))
    for line in snapshot["lines"]:
        amounts.update(Decimal(line[key]) for key in ("source_amount", "source_total", "converted_total"))
    for component in snapshot["components"]:
        amounts.update(Decimal(c["amount"]) for c in component.get("candidates", ()))
    return {"names": names, "amounts": {amount for amount in amounts if amount}}


@command
def create_d2d_customer_draft(session, tenant_id, quote_request_id, payload, *, channel="CLI"):
    form = D2DDraftInput.model_validate(payload)
    request = get_quote_request(session, tenant_id, quote_request_id, for_update=True)
    if not request:
        raise SourcingNotFound()
    quote = get_owned(session, Quote, tenant_id, form.quote_id)
    if not quote or quote.quote_request_id != request.id:
        raise SourcingNotFound()
    if quote.quote_kind != "DOOR_TO_DOOR" or quote.status != "DRAFT" or not quote.calculation_json:
        raise InvalidTransition("Only an assembled door-to-door quote can be drafted")
    tenant = session.get(Tenant, tenant_id)
    if tenant.inland_fees_vat_display != "EXCLUDED_WITH_NOTE":
        # VAT-inclusive customer totals need a VAT computation that does not exist yet: fail closed.
        raise InvalidTransition("VAT-inclusive door-to-door drafts are not supported yet")
    snapshot = quote.calculation_json
    sell_by_group = {name: Decimal(value) for name, value in snapshot["sell_by_group"].items()}
    items = [(line["charge_code"], Decimal(line["converted_total"])) for line in snapshot["lines"]]
    origin = session.get(Location, request.origin_location_id)
    destination = session.get(Location, request.destination_location_id)
    lane = f"{single_line(origin.name)} → {single_line(destination.name)}"
    signature = [tenant.rfq_sender_name, tenant.name, tenant.rfq_sender_email, tenant.rfq_sender_phone]
    forbidden = _d2d_forbidden(session, tenant_id, snapshot)
    for text in [*signature, origin.name, destination.name]:
        if text:
            assert_customer_safe(text, forbidden)
    # Decision 4.1 #6: haulage and customs service fees are shown excluding VAT. A tariff uploaded with VAT
    # included would make that note false: fail closed until VAT-inclusive pricing exists.
    version_ids = {UUID(line["source"]["version_id"]) for line in snapshot["lines"]
                   if line["source"].get("kind") == "TARIFF_ROW"}
    if version_ids and session.scalar(select(InlandTariffVersion.id).where(
            InlandTariffVersion.tenant_id == tenant_id, InlandTariffVersion.id.in_(version_ids),
            InlandTariffVersion.vat_included.is_(True)).limit(1)):
        raise InvalidTransition("A haulage tariff used here includes VAT; VAT-inclusive drafts are not supported yet")
    clearance = any(line["charge_code"] == "EXPORT_CUSTOMS_CLEARANCE" for line in snapshot["lines"])
    priced = [c["component"] for c in snapshot["components"] if c["status"] == "PRICED"]
    vat_note = clearance or any(name in priced for name in ("PICKUP", "DELIVERY"))
    subject, body = render_d2d_draft(form.language, tenant.quote_presentation, lane, quote.sell_total, quote.currency,
                                     sell_by_group, items, snapshot["excluded"], quote.quote_valid_until, vat_note,
                                     signature, clearance_included=clearance)
    assert_customer_safe(subject + "\n" + body, forbidden)
    response = {"subject": subject, "body": body, "sell_total": str(money(quote.sell_total)),
                "currency": quote.currency, "excluded_components": snapshot["excluded"]}
    existing = _same_draft(session, tenant_id, request.id, "DOOR_TO_DOOR", f"customer_quote_d2d_{form.language}_v1",
                           subject, body, snapshot.get("acknowledged_warnings", []), quote_id=quote.id)
    if existing:
        return {"draft_id": str(existing.id), **response, "existing": True}
    draft = create_owned(session, CustomerQuotationDraft, tenant_id, {
        "quote_request_id": request.id, "draft_kind": "DOOR_TO_DOOR", "carrier_quote_id": None, "quote_id": quote.id,
        "language": form.language, "template_version": f"customer_quote_d2d_{form.language}_v1", "subject": subject,
        "body": body, "acknowledged_warnings": snapshot.get("acknowledged_warnings", [])})
    record_event(session, tenant_id, "QUOTE_REQUEST", request.id, "CUSTOMER_DRAFT_CREATED", channel,
                 details={"draft_id": str(draft.id), "quote_id": str(quote.id), "kind": "DOOR_TO_DOOR"})
    return {"draft_id": str(draft.id), **response, "existing": False}


def export_customer_eml(session, tenant_id, draft_id):
    draft = get_owned(session, CustomerQuotationDraft, tenant_id, draft_id)
    if not draft:
        raise SourcingNotFound()
    msg = EmailMessage(policy=SMTP)
    msg["Subject"] = draft.subject
    msg.set_content(draft.body, charset="utf-8")
    return msg.as_bytes()
