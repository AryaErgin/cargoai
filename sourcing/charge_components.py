"""Requested charge components of an RFQ (deterministic, no LLM).

New RFQ drafts snapshot `charge_scope(...).components` into `carrier_rfqs.requested_components`. RFQs drafted
before that snapshot existed (NULL) get their scope derived here from the template version that produced the
e-mail the carrier actually saw (plan 18.4.1); validation then reports INFO `REQUESTED_SCOPE_DERIVED`.
"""
import re

from pricing.charge_scope import C_TERMS, DELIVERY, DESTINATION, FREIGHT, ORIGIN, PICKUP, charge_scope, incoterm_code

COMPONENTS = (PICKUP, ORIGIN, FREIGHT, DESTINATION, DELIVERY)
CHARGE_COMPONENTS = {
    "OCEAN_FREIGHT": (FREIGHT,), "BAF": (FREIGHT,), "GRI": (FREIGHT,),
    "ORIGIN_THC": (ORIGIN,), "EXPORT_CUSTOMS_CLEARANCE": (ORIGIN,),
    "DESTINATION_THC": (DESTINATION,), "DELIVERY_ORDER": (DESTINATION,),
    "INLAND_HAULAGE": (PICKUP, DELIVERY), "DOCUMENTATION": (ORIGIN, DESTINATION),
    "ISPS": (ORIGIN, DESTINATION), "ENS": (FREIGHT, ORIGIN),
}
# Charges whose component is corrected to a default when the stated one is not a valid choice. Inland haulage
# was pre-carriage only before DELIVERY existed; the extraction contract cannot state DELIVERY, so without RFQ
# scope only an explicit DELIVERY (set by the operator) keeps a haulage line on the on-carriage side.
DEFAULT_COMPONENT = {"INLAND_HAULAGE": PICKUP}
INLAND_SIDES = frozenset((PICKUP, DELIVERY))
INLAND_SIDE_UNCONFIRMED = "INLAND_SIDE_UNCONFIRMED"


def _two_sided(charge_code):
    return set(CHARGE_COMPONENTS.get(charge_code, ())) == INLAND_SIDES


def resolve_component(charge_code, component, *, requested=None, confirmed=False):
    """(component, correction code or None) for a quote line.

    `requested` is the RFQ's requested scope; `confirmed` means the operator explicitly set the stored component.
    Without scope (or for scopes that never contain DELIVERY, i.e. v1-v6 RFQs) this is the scope-free rule. When
    the RFQ requests DELIVERY but not PICKUP, an unconfirmed inland haulage line is on-carriage: the extractor
    cannot state DELIVERY, so its PICKUP is a guess.
    """
    choices = CHARGE_COMPONENTS.get(charge_code, ())
    if (requested is not None and not confirmed and _two_sided(charge_code)
            and DELIVERY in requested and PICKUP not in requested):
        return DELIVERY, None if component == DELIVERY else "COMPONENT_CORRECTED"
    if component in choices:
        return component, None
    default = choices[0] if len(choices) == 1 else DEFAULT_COMPONENT.get(charge_code)
    if default is not None:
        return default, "COMPONENT_CORRECTED"
    return None, "COMPONENT_UNRESOLVED"


def inland_side_unconfirmed(charge_code, *, requested, confirmed) -> bool:
    """Both inland sides requested and the operator has not chosen one: the PICKUP default needs an ACK."""
    return (requested is not None and not confirmed and _two_sided(charge_code)
            and INLAND_SIDES <= set(requested))

# Exact match only: trailing newlines, leading zeros or other prefixes fail closed.
_TEMPLATE_VERSION = re.compile(r"rfq_ocean_fcl_en_v([1-9][0-9]*)")


def normalize_components(components) -> list[str]:
    """Sorted, de-duplicated list of known components (the stored JSON form). Unknown names are rejected."""
    values = set(components)
    unknown = values - set(COMPONENTS)
    if unknown:
        raise ValueError(f"Unknown charge components: {', '.join(sorted(unknown))}")
    return sorted(values)


def requested_components(incoterm, customer_role, *, has_pickup_address, has_delivery_address=False) -> list[str]:
    """Snapshot stored on new RFQ drafts: the charge scope the RFQ e-mail requests."""
    return normalize_components(charge_scope(incoterm, customer_role, has_pickup_address=has_pickup_address,
                                             has_delivery_address=has_delivery_address).components)


def _v3_components(incoterm):
    code = incoterm_code(incoterm)
    if code == "EXW":
        return (FREIGHT, PICKUP, ORIGIN, DESTINATION)
    if code in ("FCA", "FOB"):
        return (FREIGHT, DESTINATION)
    if code in C_TERMS:
        return (FREIGHT, ORIGIN)
    return (FREIGHT, ORIGIN, DESTINATION)


def legacy_requested_components(template_version, incoterm, customer_role, *, has_pickup_address,
                                 has_delivery_address=False) -> list[str]:
    """Requested scope of an RFQ without a stored snapshot, by template version.

    v1/v2: freight + origin + destination. v3: freight + incoterm-specific charges (customer assumed to arrange
    main carriage). v4: `charge_scope(incoterm, customer_role)` (no pickup-address rule yet). v5: `charge_scope`
    with address-dependent pickup on FCA/FOB only. v6 extends seller pickup to C- and D-terms. v7 adds
    address-dependent on-carriage (DELIVERY) where the customer pays destination; v1-v6 never requested it.
    """
    match = _TEMPLATE_VERSION.fullmatch(template_version) if isinstance(template_version, str) else None
    if match is None:
        raise ValueError("Unknown RFQ template version")
    version = int(match.group(1))
    if version in (1, 2):
        return normalize_components((FREIGHT, ORIGIN, DESTINATION))
    if version == 3:
        return normalize_components(_v3_components(incoterm))
    if version == 4:
        return requested_components(incoterm, customer_role, has_pickup_address=False)
    if version == 5:
        has_pickup_address = has_pickup_address and incoterm_code(incoterm) in ("FCA", "FOB")
    if version in (5, 6):
        return requested_components(incoterm, customer_role, has_pickup_address=has_pickup_address)
    if version == 7:
        return requested_components(incoterm, customer_role, has_pickup_address=has_pickup_address,
                                    has_delivery_address=has_delivery_address)
    # Later templates always store the snapshot; never guess their rules.
    raise ValueError("Unknown RFQ template version")
