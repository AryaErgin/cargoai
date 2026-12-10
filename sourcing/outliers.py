"""Compare freight per container on the tenant's directional lane, in one currency."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation, localcontext
import os
from statistics import median

from sqlalchemy import or_, select

from database.models import CarrierQuote, CarrierQuoteLine, CarrierRFQ, ChargeType, EquipmentType, Rate, RateCharge, RateSheet
from pricing.exceptions import PricingError
from pricing.matching import location_groups
from pricing.money import PRECISION


def thresholds():
    from sourcing.exceptions import SourcingConfigurationError
    try:
        low = Decimal(os.getenv("CARGOAI_SOURCING_OUTLIER_LOW_RATIO", "0.5"))
        high = Decimal(os.getenv("CARGOAI_SOURCING_OUTLIER_HIGH_RATIO", "2.0"))
        if low.is_finite() and high.is_finite() and 0 < low < 1 < high <= 10:
            return low, high
    except InvalidOperation:
        pass
    raise SourcingConfigurationError("Outlier ratios must satisfy 0 < low < 1 < high <= 10")


def _point(rows, container_count, fx):
    if not rows:
        return None
    value = Decimal(0)
    for row in rows:
        if row.amount is None or not row.currency or row.basis not in ("FLAT", "PER_SHIPMENT", "PER_CONTAINER"):
            return None
        try:
            converted = fx.convert(row.amount, row.currency)
        except PricingError:
            return None
        value += converted if row.basis == "PER_CONTAINER" else converted / container_count
    return value if value > 0 else None


def _quote_freight(lines, request, code):
    return [row for row in lines if row.status == "ACCEPTED" and row.mandatory and row.component == "FREIGHT"
            and (row.equipment_type_id == request.equipment_type_id if row.equipment_type_id
                 else row.equipment_code_text in (None, code))]


def outlier_issues(session, tenant_id, quote, request, lines, fx):
    from sourcing.extraction_validation import issue

    low, high = thresholds()
    origin_groups = location_groups(session, tenant_id, request.origin_location_id)
    dest_groups = location_groups(session, tenant_id, request.destination_location_id)
    cutoff = request.effective_date - timedelta(days=365)
    rates = select(Rate).join(RateSheet, (RateSheet.id == Rate.rate_sheet_id) & (RateSheet.tenant_id == tenant_id)).where(
        Rate.tenant_id == tenant_id, Rate.mode == "OCEAN_FCL", Rate.equipment_type_id == request.equipment_type_id,
        or_(Rate.origin_location_id == request.origin_location_id, Rate.origin_group_id.in_(origin_groups)),
        or_(Rate.destination_location_id == request.destination_location_id, Rate.destination_group_id.in_(dest_groups)),
        or_(Rate.valid_to.is_(None), Rate.valid_to >= cutoff),
        or_(RateSheet.valid_to.is_(None), RateSheet.valid_to >= cutoff))
    if quote.created_rate_sheet_id:
        rates = rates.where(Rate.rate_sheet_id != quote.created_rate_sheet_id)
    peers = list(session.scalars(select(CarrierQuote).join(CarrierRFQ, (CarrierQuote.carrier_rfq_id == CarrierRFQ.id)
        & (CarrierRFQ.tenant_id == tenant_id)).where(CarrierQuote.tenant_id == tenant_id,
        CarrierRFQ.quote_request_id == request.id, CarrierQuote.id != quote.id,
        CarrierQuote.status.in_(("NEEDS_REVIEW", "APPROVED")))))
    issues, points, sheets = [], [], set()
    if any(peer.status == "APPROVED" for peer in peers):
        issues.append(issue("ANOTHER_QUOTE_APPROVED_FOR_REQUEST", "INFO"))
    equipment = session.get(EquipmentType, request.equipment_type_id).canonical_code
    with localcontext() as ctx:
        ctx.prec = PRECISION
        for rate in session.scalars(rates):
            rows = list(session.scalars(select(RateCharge).join(ChargeType, ChargeType.id == RateCharge.charge_type_id)
                .where(RateCharge.tenant_id == tenant_id, RateCharge.rate_id == rate.id, RateCharge.mandatory.is_(True),
                       or_(RateCharge.equipment_type_id.is_(None), RateCharge.equipment_type_id == request.equipment_type_id),
                       ChargeType.category == "FREIGHT")))
            point = _point(rows, request.container_count, fx)
            if point is not None:
                points.append(point)
                sheets.add(rate.rate_sheet_id)
        for peer in peers:
            if peer.created_rate_sheet_id and peer.created_rate_sheet_id in sheets:
                continue
            peer_lines = session.scalars(select(CarrierQuoteLine).where(CarrierQuoteLine.tenant_id == tenant_id,
                                                                       CarrierQuoteLine.carrier_quote_id == peer.id))
            point = _point(_quote_freight(peer_lines, request, equipment), request.container_count, fx)
            if point is not None:
                points.append(point)
        if len(points) < 2:
            return issues + [issue("OUTLIER_BASELINE_INSUFFICIENT", "INFO", count=len(points))]
        candidate = _point(_quote_freight(lines, request, equipment), request.container_count, fx)
        if candidate is not None:
            ratio = candidate / median(points)
            if ratio < low or ratio > high:
                code = "PRICE_OUTLIER_LOW" if ratio < low else "PRICE_OUTLIER_HIGH"
                issues.append(issue(code, "ACK", count=len(points), ratio=str(ratio)))
    return issues
