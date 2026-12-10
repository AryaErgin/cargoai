"""Deterministic English RFQ template (no LLM). Bump TEMPLATE_VERSION on any wording change.

Only the shipment facts the user approved for carriers are accepted (Q5): POL/POD, equipment type and
count, general commodity, gross weight, cargo-ready date, incoterm and DG status. The context type has
no field for customer identity, sell/target price, other carriers or rate history, so they cannot leak.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
import re

TEMPLATE_VERSION = "rfq_ocean_fcl_en_v6"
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


# --- Charge scope: incoterm (Incoterms 2020) + the customer's role in the trade --------------------------
# The customer (shipper) is the BUYER (importer) or SELLER (exporter) under the sales contract. Together with
# the incoterm this decides which legs the customer pays, hence which charges carriers are asked to quote:
#   BUYER : EXW -> pickup + origin + freight + destination; FCA/FOB -> freight + destination;
#           C-terms -> destination only (freight paid by the seller); D-terms -> no carrier RFQ needed.
#   SELLER: EXW -> no carrier RFQ needed. Add pickup when an address is known for the following scopes:
#           FCA/FOB -> origin; C-terms -> origin + freight; DAP/DPU -> origin + freight + destination
#           (excl. import duties/taxes); DDP -> origin + freight + destination incl. the customs clearance
#           service fee only (duties, taxes and government fees excluded, v5).
#   UNKNOWN role, or no/ambiguous/other incoterm (FAS, DAT, ...) -> conservative default: both sides.
CUSTOMER_ROLES = ("BUYER", "SELLER", "UNKNOWN")
PICKUP, ORIGIN, FREIGHT, DESTINATION = "PICKUP", "ORIGIN", "FREIGHT", "DESTINATION"
C_TERMS = ("CFR", "CIF", "CPT", "CIP")

FREIGHT_LINES = ("Ocean freight per container", "Surcharges (e.g. BAF, GRI) and their basis")
PICKUP_LINE = "Pickup / pre-carriage from shipper's premises to POL"
ORIGIN_LINE = "Origin local charges (incl. export customs clearance)"
DESTINATION_LINE = "Destination local charges"
DESTINATION_EXCL_DUTIES_LINE = "Destination local charges (excluding import duties and taxes)"
DESTINATION_DDP_LINE = ("Destination local charges and import customs clearance service fee "
                        "(import duties, taxes and government fees excluded)")
DEFAULT_CHARGE_LINES = ("Origin and destination local charges",)
TRAILING_LINES = ("Currency", "Rate validity (from / to)", "Transit time", "Free time")

# Notes shown to the operator (never put in the carrier e-mail).
FREIGHT_PAID_BY_SELLER = "FREIGHT_PAID_BY_SELLER"
SELLER_ARRANGES_CARRIAGE = "SELLER_ARRANGES_CARRIAGE"
BUYER_ARRANGES_CARRIAGE = "BUYER_ARRANGES_CARRIAGE"


@dataclass(frozen=True)
class ChargeScope:
    incoterm_code: str | None
    customer_role: str
    components: tuple[str, ...]  # subset of PICKUP/ORIGIN/FREIGHT/DESTINATION; empty when no RFQ is needed
    lines: tuple[str, ...]  # requested charge lines, in RFQ order
    rfq_required: bool
    note_code: str | None = None
    note: str | None = None


def _scope(code, role, components, *, destination_line=DESTINATION_LINE, note_code=None, note=None):
    lines = []
    if FREIGHT in components:
        lines += FREIGHT_LINES
    if PICKUP in components:
        lines.append(PICKUP_LINE)
    if ORIGIN in components:
        lines.append(ORIGIN_LINE)
    if DESTINATION in components:
        lines.append(destination_line)
    return ChargeScope(code, role, tuple(components), (*lines, *TRAILING_LINES), True, note_code, note)


def _not_required(code, role, note_code, note):
    return ChargeScope(code, role, (), (), False, note_code, note)


def normalize_customer_role(role):
    """BUYER/SELLER/UNKNOWN (case-insensitive); None/blank -> UNKNOWN. Anything else is rejected."""
    text = single_line(role)
    if text is None:
        return "UNKNOWN"
    text = text.upper()
    if text not in CUSTOMER_ROLES:
        raise ValueError(f"customer_role must be one of {', '.join(CUSTOMER_ROLES)}")
    return text


def charge_scope(incoterm, customer_role=None, *, has_pickup_address=False) -> ChargeScope:
    role = normalize_customer_role(customer_role)
    code = incoterm_code(incoterm)
    if role == "BUYER":
        if code == "EXW":
            return _scope(code, role, (FREIGHT, PICKUP, ORIGIN, DESTINATION))
        if code in ("FCA", "FOB"):
            return _scope(code, role, (FREIGHT, DESTINATION))
        if code in C_TERMS:
            return _scope(code, role, (DESTINATION,), note_code=FREIGHT_PAID_BY_SELLER,
                          note=f"Under {code} the seller pays the main (ocean) freight; only destination "
                               "charges are requested from carriers.")
        if code in ("DAP", "DPU", "DDP"):
            return _not_required(code, role, SELLER_ARRANGES_CARRIAGE,
                                 f"Under {code} the seller arranges and pays carriage to the destination; "
                                 "no carrier RFQ is needed for the buyer.")
    elif role == "SELLER":
        if code == "EXW":
            return _not_required(code, role, BUYER_ARRANGES_CARRIAGE,
                                 "Under EXW the buyer collects the goods and arranges all carriage; "
                                 "no carrier RFQ is needed for the seller.")
        origin = (PICKUP, ORIGIN) if has_pickup_address else (ORIGIN,)
        if code in ("FCA", "FOB"):
            return _scope(code, role, origin)
        if code in C_TERMS:
            return _scope(code, role, (FREIGHT, *origin))
        if code in ("DAP", "DPU"):
            return _scope(code, role, (FREIGHT, *origin, DESTINATION), destination_line=DESTINATION_EXCL_DUTIES_LINE)
        if code == "DDP":
            return _scope(code, role, (FREIGHT, *origin, DESTINATION), destination_line=DESTINATION_DDP_LINE)
    # UNKNOWN role, or a term without an explicit rule / none / ambiguous: ask both sides (v2 wording).
    return ChargeScope(code, role, (FREIGHT, ORIGIN, DESTINATION),
                       (*FREIGHT_LINES, *DEFAULT_CHARGE_LINES, *TRAILING_LINES), True)


# Incoterms 2010/2020 codes as whole words; free text such as "FOB, Shanghai", "(FCA)" or "Incoterm: FOB" matches.
_INCOTERM = re.compile(r"\b(EXW|FCA|FAS|FOB|CFR|CIF|CPT|CIP|DAP|DPU|DAT|DDP)\b")


def incoterm_code(incoterm):
    """The single incoterm code named in the free text, upper-cased; None when there is none or it is ambiguous."""
    text = single_line(incoterm)
    codes = set(_INCOTERM.findall(text.upper())) if text else set()
    return codes.pop() if len(codes) == 1 else None


def requested_charge_lines(incoterm, customer_role=None, *, has_pickup_address=False):
    return charge_scope(incoterm, customer_role, has_pickup_address=has_pickup_address).lines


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
    scope = charge_scope(context.incoterm, context.customer_role, has_pickup_address=pickup_address is not None)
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
