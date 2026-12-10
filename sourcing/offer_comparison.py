"""Compare the tenant's staged offers on the same shipment, with explicit operator selection."""
from collections import Counter
from decimal import Decimal, localcontext

from sqlalchemy import select

from database.models import CarrierQuote, CarrierRFQ, Supplier
from database.repositories import carrier_reply_repository as replies
from database.repositories.sourcing_repository import get_quote_request
from pricing.exceptions import PricingError
from pricing.fx_service import FXService
from pricing.money import PRECISION, money
from sourcing.events import record_event
from sourcing.exceptions import InvalidTransition, SourcingNotFound
from sourcing.extraction_validation import quote_context
from sourcing.service import _now, command


def _offers(session, tenant_id, request_id):
    return session.execute(select(CarrierQuote, Supplier.name).join(CarrierRFQ,
        (CarrierQuote.carrier_rfq_id == CarrierRFQ.id) & (CarrierRFQ.tenant_id == tenant_id)).join(Supplier,
        (Supplier.id == CarrierRFQ.supplier_id) & (Supplier.tenant_id == tenant_id)).where(
        CarrierQuote.tenant_id == tenant_id, CarrierRFQ.quote_request_id == request_id,
        CarrierQuote.status.in_(("NEEDS_REVIEW", "APPROVED"))))


def _economics(lines, container_count, convert):
    included = [line for line in lines if line.mandatory]
    if not included or any(line.amount is None or not line.currency or
                           line.basis not in ("PER_CONTAINER", "PER_SHIPMENT", "FLAT") for line in included):
        return None, "INCOMPLETE_LINES"
    with localcontext() as ctx:
        ctx.prec = PRECISION
        total = Decimal(0)
        for line in included:
            quantity = container_count if line.basis == "PER_CONTAINER" else 1
            try:
                total += convert(line.amount * quantity, line.currency)
            except PricingError:
                return None, "FX_MISSING"
        return money(total), None


def compare_offers(session, tenant_id, quote_request_id, *, now=None):
    request = get_quote_request(session, tenant_id, quote_request_id)
    if not request:
        raise SourcingNotFound()
    today = _now(now).date()
    fx = FXService(session, tenant_id, request.effective_date, request.requested_currency)
    rows = []
    for quote, supplier in _offers(session, tenant_id, request.id):
        _, _, scope = quote_context(session, tenant_id, quote)
        lines = replies.list_quote_lines(session, tenant_id, quote.id)
        eligible = [line for line in lines if line.status == "ACCEPTED" or
                    (quote.status == "NEEDS_REVIEW" and line.status in ("PROPOSED", "EDITED") and
                     all(i["severity"] != "BLOCKING" for i in line.validation_issues or []))]
        amount, code = _economics(eligible, request.container_count, fx.convert)
        issues = list(quote.validation_issues or [])
        for line in lines:
            if line.status != "DISCARDED":
                issues.extend(line.validation_issues or [])
        counts = Counter(i["severity"] for i in issues)
        codes = {i["code"] for i in issues}
        if code:
            codes.add(code)
        covered = sorted({line.component for line in eligible if line.mandatory and line.component})
        rows.append({"quote_id": str(quote.id), "carrier": supplier, "status": quote.status,
            "total": str(amount) if amount is not None else None,
            "total_basis": "APPROVED_LINES" if quote.status == "APPROVED" else "DRAFT_LINES",
            "valid_from": quote.valid_from.isoformat() if quote.valid_from else None,
            "valid_to": quote.valid_to.isoformat() if quote.valid_to else None,
            "days_left": (quote.valid_to - today).days if quote.valid_to else None,
            "transit_days_min": quote.transit_days_min, "transit_days_max": quote.transit_days_max,
            "free_time_text": quote.free_time_text, "requested_components": sorted(scope), "covered_components": covered,
            "missing_components": sorted(set(scope) - set(covered)), "issue_codes": sorted(codes),
            "issue_counts": {s: counts[s] for s in ("BLOCKING", "ACK", "INFO")}})
    rows.sort(key=lambda row: (row["total"] is None, Decimal(row["total"] or 0), row["carrier"].casefold(), row["quote_id"]))
    return {"quote_request_id": str(request.id), "requested_currency": request.requested_currency, "rows": rows,
            "selected_carrier_quote_id": str(request.selected_carrier_quote_id) if request.selected_carrier_quote_id else None}


@command
def select_offer(session, tenant_id, quote_request_id, carrier_quote_id, *, channel="CLI", now=None):
    request = get_quote_request(session, tenant_id, quote_request_id, for_update=True)
    if not request:
        raise SourcingNotFound()
    offer = replies.get_carrier_quote(session, tenant_id, carrier_quote_id, for_update=True)
    if not offer or quote_context(session, tenant_id, offer)[1].id != request.id:
        raise SourcingNotFound()
    if offer.status != "APPROVED" or not offer.created_rate_sheet_id:
        raise InvalidTransition("Only an approved carrier quote can be selected")
    if request.selected_carrier_quote_id != offer.id:
        request.selected_carrier_quote_id, request.selected_at = offer.id, _now(now)
        record_event(session, tenant_id, "QUOTE_REQUEST", request.id, "OFFER_SELECTED", channel,
                     details={"carrier_quote_id": str(offer.id)})
    return {"selected_carrier_quote_id": str(offer.id), "selected_at": request.selected_at.isoformat()}
