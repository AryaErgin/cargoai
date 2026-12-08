"""Deterministic English RFQ template (no LLM). Bump TEMPLATE_VERSION on any wording change.

Only the shipment facts the user approved for carriers are accepted (Q5): POL/POD, equipment type and
count, general commodity, gross weight, cargo-ready date, incoterm and DG status. The context type has
no field for customer identity, sell/target price, other carriers or rate history, so they cannot leak.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
import re

TEMPLATE_VERSION = "rfq_ocean_fcl_en_v3"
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


def single_line(value):
    """Collapse whitespace/control characters so free text cannot inject headers or fake sections."""
    if value is None:
        return None
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in str(value)).split())
    return text or None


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


# Charge lines requested from the carrier depend on who pays which leg under the incoterm. The customer is
# assumed to be the party arranging main carriage under that term:
#   EXW          - buyer pays everything from the shipper's door: pickup + origin + destination charges.
#   FCA/FOB      - seller pays origin side (user decision): destination charges only.
#   CFR/CIF/CPT/CIP - customer is the seller paying freight to POD: origin charges only.
#   anything else (FAS, D-terms, unknown/unspecified) - conservative default: origin and destination charges.
BASE_CHARGE_LINES = ("Ocean freight per container", "Surcharges (e.g. BAF, GRI) and their basis")
CHARGE_LINES_BY_INCOTERM = {
    "EXW": ("Pickup / pre-carriage from shipper's premises to POL",
            "Origin local charges (incl. export customs clearance)", "Destination local charges"),
    "FCA": ("Destination local charges",),
    "FOB": ("Destination local charges",),
    "CFR": ("Origin local charges",),
    "CIF": ("Origin local charges",),
    "CPT": ("Origin local charges",),
    "CIP": ("Origin local charges",),
}
DEFAULT_CHARGE_LINES = ("Origin and destination local charges",)
TRAILING_LINES = ("Currency", "Rate validity (from / to)", "Transit time", "Free time")


# Incoterms 2010/2020 codes as whole words; free text such as "FOB, Shanghai", "(FCA)" or "Incoterm: FOB" matches.
_INCOTERM = re.compile(r"\b(EXW|FCA|FAS|FOB|CFR|CIF|CPT|CIP|DAP|DPU|DAT|DDP)\b")


def incoterm_code(incoterm):
    """The single incoterm code named in the free text, upper-cased; None when there is none or it is ambiguous."""
    text = single_line(incoterm)
    codes = set(_INCOTERM.findall(text.upper())) if text else set()
    return codes.pop() if len(codes) == 1 else None


def requested_charge_lines(incoterm):
    specific = CHARGE_LINES_BY_INCOTERM.get(incoterm_code(incoterm), DEFAULT_CHARGE_LINES)
    return (*BASE_CHARGE_LINES, *specific, *TRAILING_LINES)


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
    origin = _place(context.origin_name, context.origin_locode)
    destination = _place(context.destination_name, context.destination_locode)
    equipment = f"{context.container_count} x {single_line(context.equipment_code)}"
    due = context.response_due_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    subject = f"RFQ {context.reference_code} | Ocean FCL | {origin} -> {destination} | {equipment}"
    body = "\n".join([
        "Dear partner,",
        "",
        "Please quote your best ocean FCL rate for the shipment below.",
        "",
        f"Reference: {context.reference_code}",
        f"Port of loading (POL): {origin}",
        f"Port of discharge (POD): {destination}",
        f"Equipment: {equipment}",
        f"Commodity: {single_line(context.commodity) or TO_BE_ADVISED}",
        f"Gross weight: {format_gross_weight(context.gross_weight_kg, context.container_count)}",
        f"Cargo ready date: {context.cargo_ready_date.isoformat()}",
        f"Incoterm: {single_line(context.incoterm) or NOT_SPECIFIED}",
        "Dangerous goods: No",
        "",
        f"Please reply by {due} and state in your reply:",
        *(f"- {line}" for line in requested_charge_lines(context.incoterm)),
        "",
        "Please keep the reference code in the subject of your reply.",
        "",
        "Kind regards,",
        *signature_lines(context),
        "",
        marker(context.reference_code),
    ]) + "\n"
    return subject, body
