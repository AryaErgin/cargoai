"""Refresh staged validation and acknowledgements when an operator corrects an RFQ match."""
from sourcing.exceptions import SourcingNotFound


def match_issues(warnings):
    return [{"code": code, "severity": "INFO" if code in ("UNKNOWN_REFERENCE_CODE", "LATE_REPLY") else "ACK",
             "line_id": None, "params": {}} for code in warnings]


def revalidate_reassigned_quote(session, tenant_id, quote, message, rfq, *, now=None):
    from sourcing.extraction_validation import validate_quote

    if any(row.tenant_id != tenant_id for row in (quote, message, rfq)):
        raise SourcingNotFound()
    quote.acknowledged_warnings = []
    if quote.status == "NEEDS_REVIEW":
        validate_quote(session, tenant_id, quote, now=now)
    else:
        quote.validation_issues = match_issues(message.match_warnings or [])
