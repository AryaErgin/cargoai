"""Deterministic English RFQ template (no LLM). Bump TEMPLATE_VERSION on any wording change.

Only the shipment facts the user approved for carriers are accepted (Q5): POL/POD, equipment type and
count, general commodity, gross weight, cargo-ready date, incoterm and DG status. The context type has
no field for customer identity, sell/target price, other carriers or rate history, so they cannot leak.

v7 (door-to-door) adds the consignee delivery address and the on-carriage line, both only when the scope
requests DELIVERY. Whenever DELIVERY is not requested the output is byte-identical to v6. Stored RFQs keep
their rendered subject/body and `template_version`; they are never re-rendered.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pricing.charge_scope import (
    ChargeScope, normalize_customer_role, charge_scope, incoterm_code,
    requested_charge_lines, BUYER_ARRANGES_CARRIAGE, CUSTOMER_ROLES, C_TERMS,
    DEFAULT_CHARGE_LINES, DELIVERY, DELIVERY_LINE, DESTINATION, DESTINATION_DDP_LINE, DESTINATION_EXCL_DUTIES_LINE,
    DESTINATION_LINE, FREIGHT, FREIGHT_LINES, FREIGHT_PAID_BY_SELLER,
    ORIGIN, ORIGIN_LINE, PICKUP, PICKUP_LINE,
    SELLER_ARRANGES_CARRIAGE, TRAILING_LINES, single_line,
)

TEMPLATE_VERSION = "rfq_ocean_fcl_en_v7"
NOT_SPECIFIED = "Not specified"
# Optional cargo facts the customer may not know yet; the draft is still created (v2).
TO_BE_ADVISED = "To be advised"


@dataclass(frozen=True)
class RFQContext:
    reference_code: str
    origin_name: str
    origin_locode: str | None
    destination_name: str
    destination_locode: str | None
    equipment_code: str
    container_count: int
    cargo_ready_date: date
    dangerous_goods: bool
    response_due_at: datetime
    forwarder_name: str
    incoterm: str | None = None
    commodity: str | None = None
    gross_weight_kg: Decimal | None = None
    # Tenant RFQ sender profile (v3); each line is omitted when unset, leaving only the company name.
    sender_name: str | None = None
    sender_email: str | None = None
    sender_phone: str | None = None
    # BUYER/SELLER/UNKNOWN (v4). Never printed in the e-mail; it only selects the requested charge lines.
    customer_role: str | None = None
    # Shipper pickup address (v5). Printed only when the scope requests pre-carriage (PICKUP).
    pickup_address: str | None = None
    # Consignee delivery address (v7). Printed only when the scope requests on-carriage (DELIVERY).
    delivery_address: str | None = None


def _place(name, locode):
    name = single_line(name)
    return f"{name} ({locode})" if locode else name


def format_weight(value):
    """Fixed format: comma thousands separator, no trailing zeros, e.g. 18,500 kg / 18,500.25 kg."""
    if value is None:
        return TO_BE_ADVISED
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError("Gross weight must be a positive finite Decimal")
    return f"{format(value.normalize(), ',f')} kg"


def format_gross_weight(total, container_count):
    """v3: "18,500 kg total (approx. 9,250 kg per container)"; per-container share rounded to whole kg."""
    if total is None:
        return TO_BE_ADVISED
    text = f"{format_weight(total)} total"
    if container_count > 1:
        share = (total / container_count).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if share < 1:  # tiny weights: show the exact share instead of "0 kg"
            share = (total / container_count).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if share > 0:  # a share below 0.001 kg is not meaningful; show the total only
            text += f" (approx. {format_weight(share)} per container)"
    return text


def signature_lines(context):
    company = single_line(context.forwarder_name) or "CargoAI"
    name, email, phone = (single_line(value) for value in
                          (context.sender_name, context.sender_email, context.sender_phone))
    lines = [name] if name else []
    lines.append(company)
    if email:
        lines.append(f"Email: {email}")
    if phone:
        lines.append(f"Phone: {phone}")
    return lines


def marker(reference_code):
    return f"--- CargoAI reference: {reference_code} (please keep in reply) ---"


def render_rfq(context: RFQContext) -> tuple[str, str]:
    if context.dangerous_goods is not False:
        raise ValueError("Dangerous-goods shipments are not sourced in V1")
    if context.response_due_at.tzinfo is None:
        raise ValueError("response_due_at must be timezone-aware")
    pickup_address = single_line(context.pickup_address)
    delivery_address = single_line(context.delivery_address)
    scope = charge_scope(context.incoterm, context.customer_role, has_pickup_address=pickup_address is not None,
                         has_delivery_address=delivery_address is not None)
    if not scope.rfq_required:
        raise ValueError(scope.note)
    intro = ("Please quote your best ocean FCL rate for the shipment below." if FREIGHT in scope.components
             else "Please quote the charges listed below for this ocean FCL shipment.")
    origin = _place(context.origin_name, context.origin_locode)
    destination = _place(context.destination_name, context.destination_locode)
    equipment = f"{context.container_count} x {single_line(context.equipment_code)}"
    due = context.response_due_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    subject = f"RFQ {context.reference_code} | Ocean FCL | {origin} -> {destination} | {equipment}"
    body = "\n".join([
        "Dear partner,",
        "",
        intro,
        "",
        f"Reference: {context.reference_code}",
        *([f"Pickup address: {pickup_address}"] if pickup_address and PICKUP in scope.components else []),
        f"Port of loading (POL): {origin}",
        f"Port of discharge (POD): {destination}",
        *([f"Delivery address: {delivery_address}"] if delivery_address and DELIVERY in scope.components else []),
        f"Equipment: {equipment}",
        f"Commodity: {single_line(context.commodity) or TO_BE_ADVISED}",
        f"Gross weight: {format_gross_weight(context.gross_weight_kg, context.container_count)}",
        f"Cargo ready date: {context.cargo_ready_date.isoformat()}",
        f"Incoterm: {single_line(context.incoterm) or NOT_SPECIFIED}",
        "Dangerous goods: No",
        "",
        f"Please reply by {due} and state in your reply:",
        *(f"- {line}" for line in scope.lines),
        "",
        "Please keep the reference code in the subject of your reply.",
        "",
        "Kind regards,",
        *signature_lines(context),
        "",
        marker(context.reference_code),
    ]) + "\n"
    return subject, body
