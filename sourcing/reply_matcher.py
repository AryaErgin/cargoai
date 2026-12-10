"""Match only explicit RFQ references or outbound message IDs. Sender identity supplies warnings."""
from dataclasses import dataclass
import re
from uuid import UUID

from sourcing.reference import REFERENCE_PATTERN


_REFERENCE = re.compile(r"\b" + REFERENCE_PATTERN.pattern + r"\b", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class MatchResult:
    match_status: str
    match_method: str | None
    carrier_rfq_id: UUID | None
    match_evidence: dict
    match_warnings: list[str]


def match_warnings(rfq, from_address, received_at, lookups):
    """Shared checks for an automatic match or a later operator assignment."""
    warnings = []
    if not from_address:
        warnings.append("SENDER_MISSING")
    else:
        exact, same_domain, other = lookups.sender_relations(rfq.supplier_id, from_address)
        if not exact:
            warnings.append("SENDER_NOT_A_KNOWN_CONTACT" if same_domain else "SENDER_DOMAIN_MISMATCH")
        if other:
            warnings.append("SENDER_IS_OTHER_CARRIER_CONTACT")

    if rfq.status == "DRAFT" or (rfq.status == "APPROVED" and rfq.sent_at is None):
        warnings.append("RFQ_NOT_SENT")
    elif rfq.status in ("CANCELLED", "CLOSED"):
        warnings.append("RFQ_" + rfq.status)
    if received_at is not None and received_at > rfq.response_due_at:
        warnings.append("LATE_REPLY")
    return warnings


def match_reply(envelope, lookups) -> MatchResult:
    """Use the full decoded body, including quoted history. received_at is the local receipt time."""
    text = (envelope.get("subject") or "") + "\n" + envelope["body"]
    codes = sorted({code.upper() for code in _REFERENCE.findall(text)})
    ids = set(envelope["references"])
    if envelope["in_reply_to"]:
        ids.add(envelope["in_reply_to"])
    code_hits = lookups.by_codes(codes)
    header_hits = lookups.by_message_ids(sorted(ids))
    matched_codes = sorted({rfq.reference_code for rfq in code_hits})
    warnings = ["UNKNOWN_REFERENCE_CODE"] if len(matched_codes) < len(codes) else []
    hits = {rfq.id: rfq for rfq in [*code_hits, *header_hits]}
    evidence = {"codes": matched_codes, "header_hits": len(header_hits),
                "candidate_rfq_ids": sorted(str(key) for key in hits)}
    if len(hits) != 1:
        return MatchResult("AMBIGUOUS" if hits else "UNMATCHED", None, None, evidence, warnings)
    rfq = next(iter(hits.values()))
    warnings.extend(match_warnings(rfq, envelope["from_address"], envelope.get("received_at"), lookups))
    return MatchResult("MATCHED", "REFERENCE_CODE" if code_hits else "IN_REPLY_TO", rfq.id, evidence, warnings)
