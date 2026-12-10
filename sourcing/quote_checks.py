"""Database-free validation of structured carrier quote lines and their RFQ snapshot."""
from collections import Counter
from datetime import date, datetime, timezone
import re

from sourcing.amount_text import AMBIGUOUS, parse_amount_text
from sourcing.charge_components import (CHARGE_COMPONENTS, INLAND_SIDE_UNCONFIRMED, inland_side_unconfirmed,
                                        resolve_component)
from sourcing.lane_check import text_matches_location


def issue(code, severity, line_id=None, **params):
    return {"code": code, "severity": severity, "line_id": line_id, "params": params}


def _date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _evidenced(line, reply):
    evidence = " ".join((line.get("evidence") or "").split())
    if not evidence or evidence not in reply:
        return False
    # Preserve separators; an amount in another number or in the quoted RFQ cannot support this line.
    text = " ".join((line.get("amount_text") or "").split())
    return bool(text and re.search(r"(?<![0-9.,])" + re.escape(text) + r"(?![0-9]|[.,][0-9])", evidence))


def _line_issues(line, snapshot, reply, line_id):
    errors = []
    def add(code, severity="BLOCKING"):
        errors.append(issue(code, severity, line_id))

    amount = parse_amount_text(line.get("amount_text"))
    if isinstance(amount, str):
        add(amount, "ACK" if amount == AMBIGUOUS else "BLOCKING")
    if line.get("line_source") == "MANUAL":
        add("MANUAL_LINE", "INFO")
    elif not _evidenced(line, reply):
        add("EVIDENCE_NOT_FOUND")
    currency = line.get("currency")
    if not currency:
        add("CURRENCY_MISSING")
    elif not re.fullmatch(r"[A-Z]{3}", currency):
        add("CURRENCY_INVALID")
    elif currency != snapshot.get("requested_currency"):
        add("CURRENCY_DIFFERS", "INFO")
    basis = line.get("basis")
    if basis not in ("PER_CONTAINER", "PER_SHIPMENT", "FLAT"):
        add("BASIS_UNSUPPORTED" if basis else "BASIS_MISSING")
    code = line.get("charge_code")
    if code not in snapshot.get("charge_codes", CHARGE_COMPONENTS) or code not in CHARGE_COMPONENTS:
        add("UNMAPPED_CHARGE")
    else:
        requested, confirmed = snapshot["requested_components"], line.get("component_confirmed", False)
        component, correction = resolve_component(code, line.get("component"), requested=requested,
                                                  confirmed=confirmed)
        if correction:
            add(correction, "INFO" if component else "BLOCKING")
        if inland_side_unconfirmed(code, requested=requested, confirmed=confirmed):
            errors.append(issue(INLAND_SIDE_UNCONFIRMED, "ACK", line_id, charge_code=code))
        if component and line.get("status") == "ACCEPTED" and component not in snapshot["requested_components"]:
            if line.get("mandatory", True):
                add("COMPONENT_NOT_REQUESTED")
            else:
                add("COMPONENT_NOT_REQUESTED_OPTIONAL", "INFO")
    equipment = line.get("equipment_code")
    if not equipment:
        add("EQUIPMENT_ASSUMED_FROM_REQUEST", "INFO")
    elif equipment not in ("20GP", "40GP", "40HC"):
        add("EQUIPMENT_UNRESOLVED")
    elif equipment != snapshot.get("equipment_code"):
        add("EQUIPMENT_NOT_REQUESTED")
    for field, names in (("quoted_pol_text", "origin_names"), ("quoted_pod_text", "destination_names")):
        if line.get(field) and not text_matches_location(line[field], snapshot.get(names, [])):
            add("LANE_DIFFERS_FROM_REQUEST")
            break
    return errors


def validate_lines_pure(lines, reply_text, rfq_snapshot):
    snapshot = rfq_snapshot
    reply = " ".join((reply_text or "").split())
    issues, accepted = [], []
    keys = Counter()
    operator_rows = False
    for i, line in enumerate(lines, 1):
        if hasattr(line, "model_dump"):
            line = line.model_dump()
        status = line.get("status", "PROPOSED")
        operator_rows |= line.get("line_source") == "MANUAL" or status == "ACCEPTED"
        if status == "DISCARDED":
            continue
        line_id = str(line.get("id") or i)
        evidence_text = " ".join(line["source_text"].split()) if "source_text" in line else reply
        issues.extend(_line_issues(line, snapshot, evidence_text, line_id))
        if status == "ACCEPTED":
            component, _ = resolve_component(line.get("charge_code"), line.get("component"),
                                             requested=snapshot["requested_components"],
                                             confirmed=line.get("component_confirmed", False))
            equipment = line.get("equipment_code") or snapshot.get("equipment_code")
            key = (line.get("charge_code"), component, equipment, line.get("basis"))
            accepted.append((line, line_id, key))
            keys[key] += 1
    if snapshot.get("declined") and not operator_rows:
        return issues
    for _, line_id, key in accepted:
        if keys[key] > 1:
            issues.append(issue("DUPLICATE_LINE", "BLOCKING", line_id))
    scope = set(snapshot["requested_components"])
    eligible = [(line, key) for line, _, key in accepted if line.get("mandatory", True)
                and key[2] == snapshot.get("equipment_code")]
    if "FREIGHT" not in scope:
        issues.append(issue("SCOPE_WITHOUT_FREIGHT", "BLOCKING"))
    elif not any(key[1] == "FREIGHT" and (key[0] == "OCEAN_FREIGHT" or line.get("all_in"))
                 for line, key in eligible):
        issues.append(issue("FREIGHT_LINE_MISSING", "BLOCKING"))
    for component in sorted(scope - {"FREIGHT"} - {key[1] for _, key in eligible}):
        issues.append(issue("REQUESTED_COMPONENT_MISSING", "ACK", component=component))
    if any(line.get("all_in") for line, _ in eligible) and any(
        not line.get("all_in") and key[1] == "FREIGHT" and key[0] != "OCEAN_FREIGHT" for line, key in eligible
    ):
        issues.append(issue("POSSIBLE_DOUBLE_COUNT", "ACK"))
    if snapshot.get("declined") and operator_rows:
        issues.append(issue("CARRIER_DECLINED_BUT_LINES_PRESENT", "ACK"))
    start, end = _date(snapshot.get("valid_from")), _date(snapshot.get("valid_to"))
    effective = _date(snapshot.get("effective_date"))
    if not start or not end or start > end:
        issues.append(issue("VALIDITY_REQUIRED", "BLOCKING"))
    else:
        if end < (_date(snapshot.get("today")) or datetime.now(timezone.utc).date()):
            issues.append(issue("ALREADY_EXPIRED", "BLOCKING"))
        if effective and not start <= effective <= end:
            issues.append(issue("VALIDITY_EXCLUDES_REQUEST_DATE", "ACK"))
        if (end - start).days > snapshot.get("max_validity_days", 92):
            issues.append(issue("LONG_SPOT_VALIDITY", "ACK"))
    return issues
