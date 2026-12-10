"""Refresh checks affected by moving an existing carrier quote to a different RFQ."""
from database.repositories.carrier_reply_repository import list_quote_lines
from database.repositories.reference_repository import location_names
from database.repositories.sourcing_repository import get_quote_request
from pricing.exceptions import PricingError
from pricing.fx_service import FXService
from pricing.resolvers import resolve_equipment
from sourcing.charge_components import legacy_requested_components, normalize_components
from sourcing.exceptions import SourcingNotFound
from sourcing.lane_check import text_matches_location


LINE_CHECKS = {"EQUIPMENT_UNRESOLVED", "EQUIPMENT_ASSUMED_FROM_REQUEST", "EQUIPMENT_NOT_REQUESTED",
               "LANE_DIFFERS_FROM_REQUEST", "COMPONENT_NOT_REQUESTED", "COMPONENT_NOT_REQUESTED_OPTIONAL",
               "CURRENCY_DIFFERS", "FX_MISSING_FOR_PRICING"}
MATCH_CHECKS = {"PRICES_MAY_BE_IN_ATTACHMENT", "QUOTED_TEXT_NOT_STRIPPED", "UNKNOWN_REFERENCE_CODE", "LATE_REPLY",
                "RFQ_NOT_SENT", "RFQ_CLOSED", "RFQ_CANCELLED", "SENDER_MISSING", "SENDER_NOT_A_KNOWN_CONTACT",
                "SENDER_DOMAIN_MISMATCH", "SENDER_IS_OTHER_CARRIER_CONTACT"}
QUOTE_CHECKS = MATCH_CHECKS | {"REQUESTED_SCOPE_DERIVED", "REQUESTED_COMPONENT_MISSING", "SCOPE_WITHOUT_FREIGHT",
                              "FREIGHT_LINE_MISSING", "VALIDITY_EXCLUDES_REQUEST_DATE"}


def _issue(code, severity, line=None, **params):
    return {"code": code, "severity": severity, "line_id": str(line.id) if line is not None else None, "params": params}


def match_issues(warnings):
    return [_issue(code, "INFO" if code in ("UNKNOWN_REFERENCE_CODE", "LATE_REPLY") else "ACK") for code in warnings]


def _equipment_check(session, tenant_id, request, line):
    equipment_id = line.equipment_type_id
    if equipment_id is None:
        if not line.equipment_code_text:
            return _issue("EQUIPMENT_ASSUMED_FROM_REQUEST", "INFO", line)
        try:
            equipment_id = resolve_equipment(session, tenant_id, line.equipment_code_text).id
        except PricingError:
            return _issue("EQUIPMENT_UNRESOLVED", "BLOCKING", line)
    if equipment_id != request.equipment_type_id:
        return _issue("EQUIPMENT_NOT_REQUESTED", "BLOCKING", line)
    return None


def revalidate_reassigned_quote(session, tenant_id, quote, message, rfq):
    """Run after updating the match and its warnings, in the reassignment transaction."""
    if any(row.tenant_id != tenant_id for row in (quote, message, rfq)):
        raise SourcingNotFound()
    request = get_quote_request(session, tenant_id, rfq.quote_request_id)
    if request is None:
        raise SourcingNotFound()
    quote.acknowledged_warnings = []
    issues = [issue for issue in quote.validation_issues or [] if issue["code"] not in QUOTE_CHECKS | LINE_CHECKS]
    issues.extend(match_issues(message.match_warnings))
    lines = list_quote_lines(session, tenant_id, quote.id)
    if not lines and quote.status != "NEEDS_REVIEW":
        quote.validation_issues = issues
        return

    if rfq.requested_components is None:
        scope = legacy_requested_components(rfq.template_version, request.incoterm, request.customer_role,
                                            has_pickup_address=bool(request.pickup_address))
        issues.append(_issue("REQUESTED_SCOPE_DERIVED", "INFO"))
    else:
        scope = normalize_components(rfq.requested_components)
    origin = location_names(session, tenant_id, request.origin_location_id)
    destination = location_names(session, tenant_id, request.destination_location_id)
    fx = FXService(session, tenant_id, request.effective_date, request.requested_currency)
    covered = set()
    has_freight = False
    for line in lines:
        previous = [issue for issue in line.validation_issues or [] if issue["code"] not in LINE_CHECKS]
        if line.status == "DISCARDED":
            line.validation_issues = previous
            continue
        equipment = _equipment_check(session, tenant_id, request, line)
        fresh = [equipment] if equipment else []
        if ((line.quoted_pol_text and not text_matches_location(line.quoted_pol_text, origin))
                or (line.quoted_pod_text and not text_matches_location(line.quoted_pod_text, destination))):
            fresh.append(_issue("LANE_DIFFERS_FROM_REQUEST", "BLOCKING", line))
        if line.currency and line.currency != request.requested_currency:
            fresh.append(_issue("CURRENCY_DIFFERS", "INFO", line))
            try:
                fx.lookup(line.currency)
            except PricingError:
                fresh.append(_issue("FX_MISSING_FOR_PRICING", "ACK", line))
        if line.status == "ACCEPTED":
            covered.add(line.component)
            if line.component and line.component not in scope:
                if line.mandatory:
                    fresh.append(_issue("COMPONENT_NOT_REQUESTED", "BLOCKING", line))
                else:
                    fresh.append(_issue("COMPONENT_NOT_REQUESTED_OPTIONAL", "INFO", line))
            if (equipment is None or equipment["severity"] == "INFO") and (line.charge_type_code == "OCEAN_FREIGHT" or line.all_in):
                has_freight = True
        line.validation_issues = previous + fresh
    if "FREIGHT" not in scope:
        issues.append(_issue("SCOPE_WITHOUT_FREIGHT", "BLOCKING"))
    elif not has_freight:
        issues.append(_issue("FREIGHT_LINE_MISSING", "BLOCKING"))
    for component in sorted(set(scope) - covered - {"FREIGHT"}):
        issues.append(_issue("REQUESTED_COMPONENT_MISSING", "ACK", component=component))
    if quote.valid_from and quote.valid_to and not quote.valid_from <= request.effective_date <= quote.valid_to:
        issues.append(_issue("VALIDITY_EXCLUDES_REQUEST_DATE", "ACK"))
    quote.validation_issues = issues
