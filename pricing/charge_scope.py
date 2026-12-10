"""Charge coverage shared by RFQ preparation and pricing."""
from dataclasses import dataclass
import re


def single_line(value):
    """Collapse whitespace/control characters so free text cannot inject headers or fake sections."""
    if value is None:
        return None
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in str(value)).split())
    return text or None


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
# On-carriage (DELIVERY, door-to-door plan B.3 / decision 4.1 #4) is added only when a delivery address is known
# AND the customer pays the destination side: BUYER EXW/FCA/FOB/C-terms, SELLER DAP/DPU/DDP, or the conservative
# default above. It is an additive keyword (`has_delivery_address=False`), so callers without it are unchanged.
CUSTOMER_ROLES = ("BUYER", "SELLER", "UNKNOWN")
PICKUP, ORIGIN, FREIGHT, DESTINATION = "PICKUP", "ORIGIN", "FREIGHT", "DESTINATION"
DELIVERY = "DELIVERY"
C_TERMS = ("CFR", "CIF", "CPT", "CIP")

FREIGHT_LINES = ("Ocean freight per container", "Surcharges (e.g. BAF, GRI) and their basis")
PICKUP_LINE = "Pickup / pre-carriage from shipper's premises to POL"
ORIGIN_LINE = "Origin local charges (incl. export customs clearance)"
DESTINATION_LINE = "Destination local charges"
DELIVERY_LINE = "On-carriage / delivery from POD to consignee's premises"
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
    components: tuple[str, ...]  # subset of PICKUP/ORIGIN/FREIGHT/DESTINATION/DELIVERY; empty when no RFQ is needed
    lines: tuple[str, ...]  # requested charge lines, in RFQ order
    rfq_required: bool
    note_code: str | None = None
    note: str | None = None


def _scope(code, role, components, *, destination_line=DESTINATION_LINE, note_code=None, note=None,
           delivery=False):
    if delivery:
        components = (*components, DELIVERY)
    lines = []
    if FREIGHT in components:
        lines += FREIGHT_LINES
    if PICKUP in components:
        lines.append(PICKUP_LINE)
    if ORIGIN in components:
        lines.append(ORIGIN_LINE)
    if DESTINATION in components:
        lines.append(destination_line)
    if DELIVERY in components:
        lines.append(DELIVERY_LINE)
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


def charge_scope(incoterm, customer_role=None, *, has_pickup_address=False, has_delivery_address=False) -> ChargeScope:
    role = normalize_customer_role(customer_role)
    code = incoterm_code(incoterm)
    # DELIVERY (on-carriage) is only ever combined with a scope where the customer pays destination charges:
    # BUYER EXW/FCA/FOB/C-terms, SELLER DAP/DPU/DDP, and also the default branch at the end (UNKNOWN role, or no /
    # ambiguous / other incoterm such as SELLER FAS), which asks both sides and therefore adds DELIVERY too when a
    # delivery address is given (plan 4.1 decision #4).
    delivery = bool(has_delivery_address)
    if role == "BUYER":
        if code == "EXW":
            return _scope(code, role, (FREIGHT, PICKUP, ORIGIN, DESTINATION), delivery=delivery)
        if code in ("FCA", "FOB"):
            return _scope(code, role, (FREIGHT, DESTINATION), delivery=delivery)
        if code in C_TERMS:
            return _scope(code, role, (DESTINATION,), delivery=delivery, note_code=FREIGHT_PAID_BY_SELLER,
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
            return _scope(code, role, (FREIGHT, *origin, DESTINATION), destination_line=DESTINATION_EXCL_DUTIES_LINE,
                          delivery=delivery)
        if code == "DDP":
            return _scope(code, role, (FREIGHT, *origin, DESTINATION), destination_line=DESTINATION_DDP_LINE,
                          delivery=delivery)
    # UNKNOWN role, or a term without an explicit rule / none / ambiguous: ask both sides (v2 wording), including
    # DELIVERY when a delivery address is given (decision #4).
    return ChargeScope(code, role, (FREIGHT, ORIGIN, DESTINATION, *((DELIVERY,) if delivery else ())),
                       (*FREIGHT_LINES, *DEFAULT_CHARGE_LINES, *((DELIVERY_LINE,) if delivery else ()), *TRAILING_LINES),
                       True)


# Incoterms 2010/2020 codes as whole words; free text such as "FOB, Shanghai", "(FCA)" or "Incoterm: FOB" matches.
_INCOTERM = re.compile(r"\b(EXW|FCA|FAS|FOB|CFR|CIF|CPT|CIP|DAP|DPU|DAT|DDP)\b")


def incoterm_code(incoterm):
    """The single incoterm code named in the free text, upper-cased; None when there is none or it is ambiguous."""
    text = single_line(incoterm)
    codes = set(_INCOTERM.findall(text.upper())) if text else set()
    return codes.pop() if len(codes) == 1 else None


def requested_charge_lines(incoterm, customer_role=None, *, has_pickup_address=False, has_delivery_address=False):
    return charge_scope(incoterm, customer_role, has_pickup_address=has_pickup_address,
                        has_delivery_address=has_delivery_address).lines
