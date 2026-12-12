"""Deterministic carrier quote checks shared by review, approval and the offline benchmark."""
from decimal import Decimal
import re

from sqlalchemy import select

from database.base import utcnow
from database.models import CarrierReplyDocument, ChargeType, EquipmentType, ExtractionCorrection, QuoteLineSource
from database.repositories import carrier_reply_repository as replies
from database.repositories.reference_repository import location_names
from database.repositories.sourcing_repository import get_carrier_rfq, get_quote_request
from pricing.exceptions import PricingError
from pricing.fx_service import FXService
from pricing.resolvers import resolve_equipment
from sourcing.amount_text import AMBIGUOUS, parse_amount_text
from sourcing.charge_components import CHARGE_COMPONENTS, legacy_requested_components, resolve_component
from sourcing.config import _bounded_int
from sourcing.exceptions import SourcingNotFound
from sourcing.quote_checks import issue, validate_lines_pure
from sourcing.reply_revalidation import match_issues


def quote_context(session, tenant_id, quote):
    if quote.tenant_id != tenant_id:
        raise SourcingNotFound()
    rfq = get_carrier_rfq(session, tenant_id, quote.carrier_rfq_id)
    request = get_quote_request(session, tenant_id, rfq.quote_request_id) if rfq else None
    if not request:
        raise SourcingNotFound()
    scope = rfq.requested_components
    if scope is None:
        scope = legacy_requested_components(rfq.template_version, request.incoterm, request.customer_role,
                                            has_pickup_address=bool(request.pickup_address),
                                            has_delivery_address=bool(request.delivery_address))
    return rfq, request, scope


def _confirmed_components(session, tenant_id, quote):
    """(line id, component) pairs the operator explicitly set (an edited or manually added line's component).

    The stored component of an extracted line is otherwise the extractor's guess or a validation default.
    """
    return set(session.execute(select(ExtractionCorrection.quote_line_id, ExtractionCorrection.after_value).where(
        ExtractionCorrection.tenant_id == tenant_id, ExtractionCorrection.carrier_quote_id == quote.id,
        ExtractionCorrection.field == "component", ExtractionCorrection.quote_line_id.is_not(None))).all())


def _is_confirmed(confirmed, line):
    """The operator chose the line's stored component and it is a valid choice for its charge.

    An invalid choice (e.g. ORIGIN for inland haulage) is corrected by validation; counting it as confirmed would
    let the corrected default flip between validation runs.
    """
    return ((line.id, line.component) in confirmed
            and line.component in CHARGE_COMPONENTS.get(line.charge_type_code, ()))


def validate_quote(session, tenant_id, quote, *, now=None):
    from sourcing.outliers import outlier_issues

    rfq, request, scope = quote_context(session, tenant_id, quote)
    message = replies.get_reply_message(session, tenant_id, quote.reply_message_id) if quote.reply_message_id else None
    lines = replies.list_quote_lines(session, tenant_id, quote.id)
    equipment = session.get(EquipmentType, request.equipment_type_id).canonical_code
    snapshot = {"origin_names": location_names(session, tenant_id, request.origin_location_id),
                "destination_names": location_names(session, tenant_id, request.destination_location_id),
                "equipment_code": equipment, "requested_components": scope, "declined": quote.declined,
                "requested_currency": request.requested_currency, "effective_date": request.effective_date,
                "valid_from": quote.valid_from, "valid_to": quote.valid_to, "today": (now or utcnow()).date(),
                "max_validity_days": _bounded_int("CARGOAI_SPOT_MAX_VALIDITY_DAYS", 92, 1, 36500),
                "charge_codes": set(session.scalars(select(ChargeType.canonical_code)))}
    data = []
    docs = {}
    sources = {}
    if message:
        docs = {doc.id: doc for doc in session.scalars(select(CarrierReplyDocument).where(
            CarrierReplyDocument.tenant_id == tenant_id, CarrierReplyDocument.reply_message_id == message.id))}
        if docs:
            sources = {source.quote_line_id: source for source in session.scalars(select(QuoteLineSource).where(
                QuoteLineSource.tenant_id == tenant_id, QuoteLineSource.document_id.in_(docs)))}
    confirmed = _confirmed_components(session, tenant_id, quote)
    grids = {}
    for line in lines:
        fields = {name: getattr(line, name) for name in (
            "id", "status", "line_source", "amount_text", "currency", "basis", "component", "mandatory",
            "all_in", "evidence", "quoted_pol_text", "quoted_pod_text")}
        fields["charge_code"] = line.charge_type_code
        fields["component_confirmed"] = _is_confirmed(confirmed, line)
        fields["equipment_code"] = (session.get(EquipmentType, line.equipment_type_id).canonical_code
                                    if line.equipment_type_id else line.equipment_code_text)
        source = sources.get(line.id)
        if source:
            doc = docs[source.document_id]
            text = doc.parsed_text or ""
            if source.source_kind == "PDF_TEXT":
                pages = text.split("\f")
                text = pages[source.page_no - 1] if source.page_no and 0 < source.page_no <= len(pages) else ""
            elif source.source_kind == "SHEET_CELL":
                from sourcing.tariff_xlsx import workbook_grid
                from openpyxl.utils.cell import coordinate_from_string
                if doc.id not in grids:
                    grids[doc.id] = workbook_grid(doc.content) if doc.content else {}
                col, row = coordinate_from_string(source.cell_ref)
                text = grids[doc.id].get(source.sheet_name, {}).get(row, {}).get(col, {}).get("text", "")
            fields["source_text"] = text
        if fields["equipment_code"] not in (None, "20GP", "40GP", "40HC", "OTHER"):
            try:
                fields["equipment_code"] = resolve_equipment(session, tenant_id, fields["equipment_code"]).canonical_code
            except PricingError:
                pass
        data.append(fields)
    issues = validate_lines_pure(data, message.reply_text if message else "", snapshot)
    issues.extend(item for doc in docs.values() for item in (doc.parse_issues or []))
    # Re-extraction disagreed with a stored term: kept the operator's value or replaced an earlier one.
    issues.extend(issue("EXTRACTED_TERMS_DIFFER", "ACK", **item)
                  for item in (quote.extraction_raw or {}).get("terms_differ", []))
    if rfq.requested_components is None:
        issues.append(issue("REQUESTED_SCOPE_DERIVED", "INFO"))
    if message:
        issues.extend(match_issues(message.match_warnings or []))
    fx = FXService(session, tenant_id, request.effective_date, request.requested_currency)
    for line in lines:
        if line.status == "DISCARDED":
            line.validation_issues = []
            continue
        parsed = parse_amount_text(line.amount_text)
        if isinstance(parsed, Decimal):
            line.amount = parsed
        elif parsed != AMBIGUOUS:
            line.amount = None
        component, _ = resolve_component(line.charge_type_code, line.component, requested=scope,
                                         confirmed=_is_confirmed(confirmed, line))
        line.component = component
        if line.currency and re.fullmatch(r"[A-Z]{3}", line.currency) and line.currency != request.requested_currency:
            try:
                fx.lookup(line.currency)
            except PricingError:
                issues.append(issue("FX_MISSING_FOR_PRICING", "ACK", str(line.id)))
        line.validation_issues = [item for item in issues if item["line_id"] == str(line.id)]
    if quote.status != "DECLINED":
        issues.extend(outlier_issues(session, tenant_id, quote, request, lines, fx))
    quote.validation_issues = [item for item in issues if item["line_id"] is None]
    return issues
