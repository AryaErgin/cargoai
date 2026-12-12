"""Operator review commands. Each edit and approval revalidates the staged offer under the tenant lock."""
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from database.repositories import carrier_reply_repository as replies
from pricing.pricing_engine import price_quote
from rate_management.exceptions import RateManagementError
from rate_management.service import create_sourced_rate_sheet
from sourcing.amount_text import AMBIGUOUS, parse_amount_text
from sourcing.charge_components import CHARGE_COMPONENTS, INLAND_SIDES
from sourcing.corrections import ReasonCode, line_values, quote_values, record_changes
from sourcing.events import record_event
from sourcing.exceptions import InvalidSourcingRequest, InvalidTransition, SourcingConflict, SourcingNotFound
from sourcing.extraction_validation import quote_context, validate_quote
from sourcing.quote_contract import Basis, ChargeCode, Currency, Equipment
from sourcing.provenance import register_message_line
from sourcing.service import _now, _pricing_request, command

AmountText = Annotated[str, Field(strict=True, min_length=1, max_length=50)]
ShortText = Annotated[str, Field(max_length=255)]
TransitDays = Annotated[int, Field(strict=True, ge=0, le=2147483647)]
# The extraction contract (quote_contract.Component) cannot state DELIVERY; the operator can (0013, on-carriage).
Component = Literal["PICKUP", "ORIGIN", "FREIGHT", "DESTINATION", "DELIVERY", "UNKNOWN"]
EDITABLE = ("NEEDS_REVIEW", "EXTRACTION_FAILED")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EditInput(Input):
    reason_code: ReasonCode | None = None
    reason_text: Annotated[str, Field(max_length=500)] | None = None


class QuoteUpdate(EditInput):
    valid_from: date | None = None
    valid_to: date | None = None
    transit_days_min: TransitDays | None = None
    transit_days_max: TransitDays | None = None
    free_time_text: ShortText | None = None
    notes: Annotated[str, Field(max_length=20_000)] | None = None


class LinePatch(EditInput):
    raw_label: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    charge_code: ChargeCode | None = None
    component: Component | None = None
    amount_text: AmountText | None = None
    # The original ambiguous text remains available as evidence; this is the operator's exact interpretation.
    confirmed_amount: Annotated[str, Field(strict=True, pattern=r"^[0-9]{1,12}(\.[0-9]{1,6})?$")] | None = None
    currency: Currency | None = None
    basis: Basis | None = None
    equipment_code: Equipment | None = None
    mandatory: Annotated[bool, Field(strict=True)] | None = None
    all_in: Annotated[bool, Field(strict=True)] | None = None
    quoted_pol_text: ShortText | None = None
    quoted_pod_text: ShortText | None = None
    status: Literal["ACCEPTED", "DISCARDED", "EDITED"] | None = None


class LineInput(EditInput):
    raw_label: Annotated[str, Field(min_length=1, max_length=255)]
    amount_text: AmountText
    charge_code: ChargeCode | None = None
    component: Component | None = None
    currency: Currency | None = None
    basis: Basis | None = None
    equipment_code: Equipment | None = None
    mandatory: bool = Field(default=True, strict=True)
    all_in: bool = Field(default=False, strict=True)
    quoted_pol_text: ShortText | None = None
    quoted_pod_text: ShortText | None = None


class ApproveQuote(Input):
    acknowledged_warnings: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=100)
    priority: int = Field(default=0, ge=0, le=100, strict=True)

    @field_validator("acknowledged_warnings")
    @classmethod
    def unique(cls, codes):
        if len(codes) != len(set(codes)):
            raise ValueError("Warning codes must be unique")
        return codes


def _parse(model, payload):
    return model.model_validate(payload.model_dump(exclude_unset=True) if isinstance(payload, BaseModel) else payload)


def _reviewable(session, tenant_id, quote_id, allowed=EDITABLE):
    quote = replies.get_carrier_quote(session, tenant_id, quote_id, for_update=True)
    if not quote:
        raise SourcingNotFound()
    if quote.status not in allowed or quote.created_rate_sheet_id is not None:
        raise InvalidTransition("Quote is not open for this action")
    return quote


def _result(quote, line=None):
    result = {"quote_id": str(quote.id), "status": quote.status}
    if line:
        result["line_id"] = str(line.id)
    return result


def _line_values(values):
    fields = dict(values)
    for public, stored in (("charge_code", "charge_type_code"), ("equipment_code", "equipment_code_text")):
        if public in fields:
            fields[stored] = fields.pop(public)
    if fields.get("component") == "UNKNOWN":
        fields["component"] = None
    return fields


def _edit_complete(session, tenant_id, quote, now):
    quote.acknowledged_warnings = []
    validate_quote(session, tenant_id, quote, now=now)
    session.flush()


@command
def update_quote(session, tenant_id, quote_id, payload, *, channel="CLI", now=None):
    quote = _reviewable(session, tenant_id, quote_id)
    form = _parse(QuoteUpdate, payload)
    before = quote_values(quote)
    changes = form.model_dump(exclude_unset=True, exclude={"reason_code", "reason_text"})
    if not changes:
        raise InvalidSourcingRequest("Supply at least one quote field")
    for start, end in (("valid_from", "valid_to"), ("transit_days_min", "transit_days_max")):
        lower = changes.get(start, getattr(quote, start))
        upper = changes.get(end, getattr(quote, end))
        if lower is not None and upper is not None and lower > upper:
            raise InvalidSourcingRequest("The start of a range must precede its end")
    for name, value in changes.items():
        setattr(quote, name, value)
    _edit_complete(session, tenant_id, quote, now)
    record_changes(session, tenant_id, quote, None, before, quote_values(quote), reason_code=form.reason_code,
                   reason_text=form.reason_text, channel=channel)
    record_event(session, tenant_id, "CARRIER_QUOTE", quote.id, "QUOTE_EDITED", channel)
    return _result(quote)


@command
def add_quote_line(session, tenant_id, quote_id, payload, *, channel="CLI", now=None):
    quote = _reviewable(session, tenant_id, quote_id)
    form = _parse(LineInput, payload)
    values = _line_values(form.model_dump(exclude={"reason_code", "reason_text"}))
    line = replies.create_quote_line(session, tenant_id, carrier_quote_id=quote.id,
        line_no=replies.next_line_no(session, tenant_id, quote.id), line_source="MANUAL", status="EDITED", **values)
    register_message_line(session, tenant_id, line, None)
    quote.status = "NEEDS_REVIEW"
    # Record before validating: the corrections hold what the operator entered, not validation defaults, and
    # validation reads them back (an explicitly chosen inland haulage side, see extraction_validation).
    record_changes(session, tenant_id, quote, line, {}, line_values(line), reason_code=form.reason_code,
                   reason_text=form.reason_text, channel=channel, added=True)
    _edit_complete(session, tenant_id, quote, now)
    record_event(session, tenant_id, "CARRIER_QUOTE", quote.id, "LINE_ADDED", channel, details={"line_id": str(line.id)})
    return _result(quote, line)


def _economics(line):
    return {"amount": str(line.amount) if line.amount is not None else None, "currency": line.currency, "basis": line.basis}


@command
def update_quote_line(session, tenant_id, quote_id, line_id, payload, *, channel="CLI", now=None):
    quote = _reviewable(session, tenant_id, quote_id)
    line = replies.get_quote_line(session, tenant_id, line_id, for_update=True)
    if not line or line.carrier_quote_id != quote.id:
        raise SourcingNotFound()
    form = _parse(LinePatch, payload)
    if line.line_source == "EXTRACTED" and not form.reason_code:
        raise InvalidSourcingRequest("A reason_code is required to edit an extracted line")
    changes = _line_values(form.model_dump(exclude_unset=True, exclude={"reason_code", "reason_text"}))
    before = line_values(line)
    if not changes or any(changes.get(name) is None for name in {"amount_text", "status", "raw_label", "mandatory", "all_in"} & changes.keys()):
        raise InvalidSourcingRequest("Supply valid line changes")
    old = _economics(line)
    confirmed = changes.pop("confirmed_amount", None)
    status = changes.pop("status", None)
    if "amount_text" in changes:
        line.amount = None
    if confirmed is not None:
        if parse_amount_text(changes.get("amount_text", line.amount_text)) != AMBIGUOUS or Decimal(confirmed) <= 0:
            raise InvalidSourcingRequest("A positive confirmed amount applies only to an ambiguous amount")
        line.amount = Decimal(confirmed)
    if "equipment_code_text" in changes:
        line.equipment_type_id = None
    for key, value in changes.items():
        setattr(line, key, value)
    # Changing extracted economics needs a separate acceptance action.
    if line.line_source == "EXTRACTED" and (changes or confirmed):
        line.status = "EDITED" if status != "DISCARDED" else status
    else:
        line.status = status or "EDITED"
    # Re-sending the stored inland side (e.g. PICKUP when both sides were requested) is an explicit choice:
    # record it so validation stops asking for INLAND_SIDE_UNCONFIRMED.
    confirm = (("component",) if changes.get("component") in INLAND_SIDES
               and set(CHARGE_COMPONENTS.get(line.charge_type_code, ())) == INLAND_SIDES else ())
    record_changes(session, tenant_id, quote, line, before, line_values(line), reason_code=form.reason_code,
                   reason_text=form.reason_text, channel=channel, confirm=confirm)  # before validating, as in add_quote_line
    _edit_complete(session, tenant_id, quote, now)
    record_event(session, tenant_id, "CARRIER_QUOTE", quote.id, "LINE_EDITED", channel,
                 details={"line_id": str(line.id), "old": old, "new": _economics(line)})
    return _result(quote, line)


def _conflict(code, message, **metadata):
    error = SourcingConflict(message, metadata=metadata)
    error.code = code
    return error


@command
def approve_quote(session, tenant_id, quote_id, payload, *, channel="CLI", now=None):
    quote = _reviewable(session, tenant_id, quote_id, allowed=("NEEDS_REVIEW",))
    approval = _parse(ApproveQuote, payload)
    when = _now(now)
    if quote.reply_message_id:
        message = replies.get_reply_message(session, tenant_id, quote.reply_message_id)
        if not message or message.match_status == "IGNORED":
            raise InvalidTransition("The message is unavailable for approval")
    issues = validate_quote(session, tenant_id, quote, now=when)
    accepted = [line for line in replies.list_quote_lines(session, tenant_id, quote.id) if line.status == "ACCEPTED"]
    ids = {str(line.id) for line in accepted}
    relevant = [item for item in issues if item["line_id"] is None or item["line_id"] in ids]
    blocking = sorted({item["code"] for item in relevant if item["severity"] == "BLOCKING"})
    if not accepted or blocking:
        raise _conflict("VALIDATION_FAILED", "Accepted lines and quote must pass validation", blocking=blocking)
    required = {item["code"] for item in relevant if item["severity"] == "ACK"}
    supplied = set(approval.acknowledged_warnings)
    if supplied - required:
        raise InvalidSourcingRequest("Acknowledgement references an absent warning",
                                     metadata={"unknown": sorted(supplied - required)})
    if required - supplied:
        raise _conflict("WARNINGS_NOT_ACKNOWLEDGED", "Review and acknowledge outstanding warnings",
                        missing=sorted(required - supplied))
    if any(line.amount is None for line in accepted):
        raise _conflict("AMOUNT_CONFIRMATION_REQUIRED", "Confirm or retype the amount on each ambiguous line")
    rfq, request, scope = quote_context(session, tenant_id, quote)
    source = {"EMAIL": "EMAIL", "MANUAL_ENTRY": "OTHER", "MESSAGING": "OTHER", "PORTAL": "API", "API": "API"}[quote.submission_channel]
    sheet = {"source_type": source, "supplier_id": rfq.supplier_id, "valid_from": quote.valid_from,
             "valid_to": quote.valid_to, "name": f"Carrier quote {rfq.reference_code}"}
    rate = {"equipment_type_id": request.equipment_type_id, "origin_location_id": request.origin_location_id,
            "destination_location_id": request.destination_location_id, "priority": approval.priority,
            "transit_days_min": quote.transit_days_min, "transit_days_max": quote.transit_days_max,
            "source_reference": f"{rfq.reference_code} / quote {quote.id}",
            "notes": "Sourced quote; requested scope=" + "+".join(sorted(scope)),
            "charge_components": sorted({line.component for line in accepted if line.mandatory}),
            "charges": [{"charge_type": line.charge_type_code, "amount": line.amount, "currency": line.currency,
                         "basis": line.basis, "mandatory": line.mandatory} for line in accepted]}
    try:
        written = create_sourced_rate_sheet(session, tenant_id, sheet, [rate], quote.source_document_id)
    except RateManagementError as error:
        translated = SourcingConflict(str(error), metadata=error.metadata) if error.http_status == 409 else InvalidSourcingRequest(str(error))
        translated.code, translated.http_status = error.code, error.http_status
        raise translated from None
    created = written["rates"][0]
    for line, charge_id in zip(accepted, created["charge_ids"], strict=True):
        line.created_rate_id, line.created_rate_charge_id = created["id"], charge_id
    quote.created_rate_sheet_id = written["rate_sheet_id"]
    quote.acknowledged_warnings, quote.approved_rate_priority = sorted(supplied), approval.priority
    quote.reviewed_at, quote.review_channel, quote.status = when, channel, "APPROVED"
    rate_ids = [str(created["id"])]
    record_event(session, tenant_id, "CARRIER_QUOTE", quote.id, "APPROVED", channel, details={
        "rate_ids": rate_ids, "acknowledged_warnings": sorted(supplied)})
    priced = price_quote(session, _pricing_request(tenant_id, request), persist=False).status == "PRICED"
    if priced:
        request.sourcing_status = "RATE_RECEIVED"
    return {**_result(quote), "rate_sheet_id": str(quote.created_rate_sheet_id), "rate_ids": rate_ids,
            "quote_request_priceable": priced, "rate_warnings": written["warnings"]}


def _reason(value, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 500:
        raise InvalidSourcingRequest("Reason must contain 1 to 500 characters")
    return value.strip()


def _finalize(session, tenant_id, quote, status, channel, now):
    quote.status, quote.reviewed_at, quote.review_channel = status, _now(now), channel
    record_event(session, tenant_id, "CARRIER_QUOTE", quote.id, status, channel)
    return _result(quote)


@command
def reject_quote(session, tenant_id, quote_id, reason, *, channel="CLI", now=None):
    quote = _reviewable(session, tenant_id, quote_id, allowed=(*EDITABLE, "PENDING_EXTRACTION"))
    quote.rejection_reason = _reason(reason)
    return _finalize(session, tenant_id, quote, "REJECTED", channel, now)


@command
def mark_declined(session, tenant_id, quote_id, reason=None, *, channel="CLI", now=None):
    quote = _reviewable(session, tenant_id, quote_id, allowed=(*EDITABLE, "PENDING_EXTRACTION"))
    quote.decline_reason = _reason(reason, optional=True)
    quote.declined = True
    return _finalize(session, tenant_id, quote, "DECLINED", channel, now)
