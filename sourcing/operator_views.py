"""Tenant-scoped operator read models. Monetary values cross the wire as strings."""
from collections import Counter

from database.models import Location, Supplier
from database.repositories import carrier_reply_repository as repo
from database.repositories.sourcing_repository import get_carrier_rfq
from sourcing import config, documents
from sourcing.charge_components import legacy_requested_components
from sourcing.exceptions import SourcingNotFound
from sourcing.service import _sourcing_request, command


def _message(row):
    return {"message_id": str(row.id), "subject": row.subject, "from_address": row.from_address,
            "received_at": row.received_at.isoformat(), "match_method": row.match_method,
            "match_status": row.match_status, "warnings": row.match_warnings}


@command
def list_replies(session, tenant_id, *, match_status=None, limit=50, offset=0):
    rows = repo.list_reply_messages(session, tenant_id, match_statuses=[match_status] if match_status else None,
                                    limit=limit, offset=offset)
    return [_message(row) for row in rows]


@command
def reply_detail(session, tenant_id, message_id):
    msg = repo.get_reply_message(session, tenant_id, message_id)
    if msg is None:
        raise SourcingNotFound()
    quote = repo.get_carrier_quote_by_reply_message(session, tenant_id, message_id)
    return {**_message(msg), "body_text": msg.body_text, "reply_text": msg.reply_text,
            "match_evidence": msg.match_evidence, "carrier_quote_id": str(quote.id) if quote else None,
            "documents": [documents.summary(doc) for doc in documents.documents_for(session, tenant_id, msg.id)],
            "suggestions": [{"rfq_id": str(r.id), "reference_code": r.reference_code,
                             "carrier": session.get(Supplier, r.supplier_id).name}
                            for r in repo.suggest_rfqs(session, tenant_id, message_id)]}


def _quote(session, quote, rfq, request):
    counts = Counter(i["severity"] for i in (quote.validation_issues or []))
    for line in repo.list_quote_lines(session, quote.tenant_id, quote.id):
        counts.update(i["severity"] for i in (line.validation_issues or []))
    return {"quote_id": str(quote.id), "status": quote.status, "reference_code": rfq.reference_code,
            "carrier": session.get(Supplier, rfq.supplier_id).name,
            "origin": session.get(Location, request.origin_location_id).name,
            "destination": session.get(Location, request.destination_location_id).name,
            "issue_counts": {severity: counts[severity] for severity in ("BLOCKING", "ACK", "INFO")}}


@command
def list_quotes(session, tenant_id, *, status=None, limit=50, offset=0):
    result = []
    for quote in repo.list_carrier_quotes(session, tenant_id, statuses=[status] if status else None,
                                          limit=limit, offset=offset):
        rfq = get_carrier_rfq(session, tenant_id, quote.carrier_rfq_id)
        result.append(_quote(session, quote, rfq, _sourcing_request(session, tenant_id, rfq.quote_request_id)))
    return result


def _line(row):
    keys = ("line_no", "line_source", "raw_label", "charge_type_code", "component", "amount_text", "currency",
            "basis", "mandatory", "all_in", "status", "evidence", "quoted_pol_text", "quoted_pod_text")
    return {**{k: getattr(row, k) for k in keys}, "line_id": str(row.id), "equipment_code": row.equipment_code_text,
            "amount": format(row.amount, "f") if row.amount is not None else None,
            "validation_issues": row.validation_issues or [],
            "created_rate_charge_id": str(row.created_rate_charge_id) if row.created_rate_charge_id else None}


@command
def quote_detail(session, tenant_id, quote_id):
    quote = repo.get_carrier_quote(session, tenant_id, quote_id)
    if quote is None:
        raise SourcingNotFound()
    rfq = get_carrier_rfq(session, tenant_id, quote.carrier_rfq_id)
    request = _sourcing_request(session, tenant_id, rfq.quote_request_id)
    msg = repo.get_reply_message(session, tenant_id, quote.reply_message_id) if quote.reply_message_id else None
    scope = rfq.requested_components
    if scope is None:
        scope = legacy_requested_components(rfq.template_version, request.incoterm, request.customer_role,
                                            has_pickup_address=bool(request.pickup_address),
                                            has_delivery_address=bool(request.delivery_address))
    return {**_quote(session, quote, rfq, request), "rfq_id": str(rfq.id), "quote_request_id": str(request.id),
            "reply_text": msg.reply_text if msg else None, "message_id": str(msg.id) if msg else None,
            "requested_components": scope, "extraction_attempts": quote.extraction_attempts,
            "attempts_left": max(0, config.max_extractions() - quote.extraction_attempts),
            "valid_from": quote.valid_from.isoformat() if quote.valid_from else None,
            "valid_to": quote.valid_to.isoformat() if quote.valid_to else None,
            "transit_days_min": quote.transit_days_min, "transit_days_max": quote.transit_days_max,
            "free_time_text": quote.free_time_text, "notes": quote.notes, "validation_issues": quote.validation_issues or [],
            "lines": [_line(line) for line in repo.list_quote_lines(session, tenant_id, quote_id)]}
