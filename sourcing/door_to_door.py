"""Door-to-door source resolution, preview and assembly (plan B.4, T-B10). Deterministic; no LLM.

For each charge component in the customer_role x incoterm scope the source is chosen in this order:
  1. an explicit operator override (`TARIFF_ROW`, `CARRIER_OFFER` or `RATE`);
  2. the selected approved carrier offer, when it has accepted lines for the component;
  3. a stored source: an active inland haulage tariff row for PICKUP/DELIVERY, the stored rate selected by the
     pricing engine for FREIGHT/ORIGIN/DESTINATION (plus the export customs clearance service fee for ORIGIN);
  4. MISSING.
A component outside the scope is never priced, even when a tariff matches. Ambiguous haulage matches are never
guessed: the component stays MISSING and lists the candidate rows for the operator to pick.

`preview` is read-only and returns a `preview_token` (hash of every source id, version, amount and FX rate).
`assemble` recomputes the preview, rejects a different token with 409 `STALE_PREVIEW` and persists a
DOOR_TO_DOOR `Quote` (DRAFT) whose `calculation_json` keeps the full source snapshot.
"""
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from database.models import CarrierQuoteLine, InlandTariffRow, Quote, QuoteLine, Rate, RateCharge, ServiceFee
from database.repositories import inland_tariff_repository as tariffs
from database.repositories._scoped import scoped_statement
from database.repositories.carrier_reply_repository import get_carrier_quote
from database.repositories.sourcing_repository import get_quote_request
from pricing.charge_scope import DELIVERY, PICKUP, charge_scope
from pricing.door_to_door import COMPONENT_ORDER, ChargeInput, ComponentInput, assemble as assemble_components
from pricing.door_to_door import PER_UNIT, margin_percent
from pricing.exceptions import AmbiguousPricingRule, InvalidPricingRequest, PricingError
from pricing.fx_service import FXService
from pricing.money import money
from pricing.pricing_engine import price_quote
from pricing.rule_selector import select_rules
from sourcing.charge_components import CHARGE_COMPONENTS
from sourcing.events import record_event
from sourcing.exceptions import InvalidSourcingRequest, SourcingConflict, SourcingNotFound
from sourcing.extraction_validation import quote_context
from sourcing.inland_tariff_xlsx import fold_place
from sourcing.service import _pricing_request, command

ENGINE_VERSION = "door_to_door_v1"
Component = Literal["PICKUP", "ORIGIN", "FREIGHT", "DESTINATION", "DELIVERY"]
INLAND_DIRECTIONS = {PICKUP: {"PRE_CARRIAGE", "BOTH"}, DELIVERY: {"ON_CARRIAGE", "BOTH"}}
OFFER_BASES = {"PER_CONTAINER", "PER_SHIPMENT", "FLAT"}
OVERRIDE_KINDS = {"TARIFF_ROW": {PICKUP, DELIVERY},
                  "CARRIER_OFFER": set(COMPONENT_ORDER),
                  "RATE": {"FREIGHT", "ORIGIN", "DESTINATION"}}


class Override(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["TARIFF_ROW", "CARRIER_OFFER", "RATE"]
    id: UUID


class PreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    overrides: dict[Component, Override] = Field(default_factory=dict)
    excluded: list[Component] = Field(default_factory=list, max_length=5)


class AssembleInput(PreviewInput):
    preview_token: str = Field(pattern=r"^[0-9a-f]{64}$")
    acknowledged_warnings: list[str] = Field(default_factory=list, max_length=30)


def _issue(code, severity, **params):
    return {"code": code, "severity": severity, "params": params}


def _conflict(code, message, **metadata):
    error = SourcingConflict(message, metadata=metadata)
    error.code = code
    return error


def _valid_on(item, day):
    return (item.valid_from is None or item.valid_from <= day) and (item.valid_to is None or day <= item.valid_to)


class _Resolver:
    """Collects sources, issues and validity end dates for one quote request."""

    def __init__(self, session, tenant_id, request, form):
        self.session, self.tenant_id, self.request, self.form = session, tenant_id, request, form
        self.pricing = _pricing_request(tenant_id, request)
        self.scope = set(charge_scope(request.incoterm, request.customer_role,
                                      has_pickup_address=bool(request.pickup_address),
                                      has_delivery_address=bool(request.delivery_address)).components)
        self.issues, self.valid_to, self.details = [], [], {}
        self._stored = None
        self._fx_service = None

    def _once(self, item):
        if item not in self.issues:
            self.issues.append(item)

    # --- carrier offers -------------------------------------------------------------------------------------
    def offer_charges(self, offer_id, component, *, explicit):
        offer = get_carrier_quote(self.session, self.tenant_id, offer_id)
        if not offer:
            raise SourcingNotFound()
        if offer.status != "APPROVED" or quote_context(self.session, self.tenant_id, offer)[1].id != self.request.id:
            if explicit:
                raise InvalidSourcingRequest("The offer is not an approved offer for this request")
            return None
        if not _valid_on(offer, self.request.effective_date):
            if explicit:
                raise InvalidSourcingRequest("The offer is not valid on the shipment date")
            self.issues.append(_issue("SELECTED_OFFER_NOT_VALID", "INFO", component=component))
            return None
        lines = self.session.scalars(select(CarrierQuoteLine).where(
            CarrierQuoteLine.tenant_id == self.tenant_id, CarrierQuoteLine.carrier_quote_id == offer.id,
            CarrierQuoteLine.status == "ACCEPTED", CarrierQuoteLine.component == component,
            CarrierQuoteLine.mandatory.is_(True)).order_by(CarrierQuoteLine.line_no))
        charges = tuple(ChargeInput(line.charge_type_code or "OTHER", line.amount, line.currency, line.basis,
                                    {"kind": "CARRIER_OFFER", "carrier_quote_id": str(offer.id),
                                     "line_id": str(line.id)})
                        for line in lines
                        if line.amount is not None and line.currency and line.basis in OFFER_BASES
                        and line.equipment_type_id in (None, self.request.equipment_type_id))
        if not charges:
            if explicit:
                raise InvalidSourcingRequest("The offer has no accepted lines for this component")
            return None
        if offer.valid_to:
            self.valid_to.append(offer.valid_to)
        return ComponentInput(component, "PRICED", "CARRIER_OFFER", charges), {
            "source_label": "Carrier offer", "carrier_quote_id": str(offer.id)}

    # --- stored rates ---------------------------------------------------------------------------------------
    def _price(self, rate_id=None):
        request = self.pricing if rate_id is None else self.pricing.model_copy(update={"pinned_rate_id": rate_id})
        try:
            result = price_quote(self.session, request, persist=False)
        except InvalidPricingRequest as error:
            if rate_id is not None:
                raise InvalidSourcingRequest(str(error)) from None
            # Automatic path: the shipment cannot use stored rates (e.g. dangerous goods); other sources still may.
            return None, "STORED_RATE_NOT_APPLICABLE"
        except PricingError:
            return None, "STORED_RATE_UNUSABLE"
        if result.status != "PRICED":
            return None, f"STORED_RATE_{result.status}"
        by_component, unresolved = {}, []
        for line in result.line_items:
            if not line.source_total_amount:
                continue  # a zero charge (e.g. THC 0, or a percentage of an empty base) costs nothing
            component = self._stored_component(line.charge_type, line.category)
            if component is None:
                unresolved.append(line.charge_type)
                continue
            by_component.setdefault(component, []).append(ChargeInput(
                line.charge_type, line.source_total_amount, line.source_currency, "FLAT",
                {"kind": "STORED_RATE", "rate_id": str(result.selected_rate_id),
                 "rate_charge_id": str(line.rate_charge_id), "basis": line.basis, "quantity": str(line.quantity)}))
        return {"rate_id": result.selected_rate_id, "charges": by_component, "unresolved": sorted(set(unresolved)),
                "valid_to": self._rate_valid_to(result)}, None

    def _rate_valid_to(self, result):
        """Earliest end of the rate, its sheet and the charges actually priced (None when all are open)."""
        ends = []
        end = (result.rate_selection_metadata or {}).get("effective_valid_to")
        if end:
            ends.append(date.fromisoformat(end))
        charge_ids = [line.rate_charge_id for line in result.line_items]
        if charge_ids:
            ends.extend(value for value in self.session.scalars(select(RateCharge.valid_to).where(
                RateCharge.tenant_id == self.tenant_id, RateCharge.id.in_(charge_ids))) if value)
        return min(ends) if ends else None

    def _stored_component(self, code, category):
        choices = CHARGE_COMPONENTS.get(code, ())
        if category in choices or (not choices and category in ("FREIGHT", "ORIGIN", "DESTINATION")):
            return category
        if len(choices) == 1:
            return choices[0]
        hits = [choice for choice in choices if choice in self.scope]
        return hits[0] if len(hits) == 1 else None

    def stored(self):
        if self._stored is None:
            self._stored, code = self._price()
            if code and code != "STORED_RATE_NO_RATE_FOUND":
                self.issues.append(_issue(code, "INFO"))
            self._stored = self._stored or {}
        return self._stored

    def rate_charges(self, component, stored):
        charges = stored.get("charges", {}).get(component) if stored else None
        if not charges:
            return None
        if stored["valid_to"]:
            self.valid_to.append(stored["valid_to"])
        if stored["unresolved"]:
            self._once(_issue("STORED_CHARGE_UNRESOLVED", "ACK", rate_id=str(stored["rate_id"]),
                              charge_codes=stored["unresolved"]))
        percentages = sorted({c.code for c in charges if c.source.get("basis") == "PERCENTAGE"})
        if percentages:
            # The engine computes the percentage base over the whole rate, including components that are out of
            # scope, excluded or priced from another source here: the operator confirms the amount.
            self._once(_issue("STORED_PERCENTAGE_CHARGE", "ACK", component=component, charge_codes=percentages))
        return ComponentInput(component, "PRICED", "STORED_RATE", tuple(charges)), {
            "source_label": "Stored rate", "rate_id": str(stored["rate_id"])}

    # --- inland haulage tariffs -----------------------------------------------------------------------------
    def _port(self, side):
        return self.request.origin_location_id if side == PICKUP else self.request.destination_location_id

    def _row_component(self, side, family, version, row):
        self.valid_to.extend([version.valid_to] if version.valid_to else [])
        charge = ChargeInput("INLAND_HAULAGE", row.amount, row.currency, row.basis,
                             {"kind": "TARIFF_ROW", "row_id": str(row.id), "version_id": str(version.id),
                              "family_id": str(family.id), "version_no": version.version_no})
        return ComponentInput(side, "PRICED", "TARIFF", (charge,)), {
            "source_label": f"Tariff {family.name} v{version.version_no}", "row_id": str(row.id),
            "version_id": str(version.id), "place_text": row.place_text}

    def tariff_row(self, side, row_id):
        row = tariffs.get_row(self.session, self.tenant_id, row_id)
        if not row:
            raise SourcingNotFound()
        version = tariffs.get_version(self.session, self.tenant_id, row.version_id)
        family = tariffs.get_family(self.session, self.tenant_id, version.family_id)
        if (version.status != "ACTIVE" or not _valid_on(version, self.request.effective_date)
                or family.archived_at is not None or family.direction not in INLAND_DIRECTIONS[side]
                or row.port_location_id != self._port(side) or row.equipment_type_id != self.request.equipment_type_id
                or row.amount is None):
            raise InvalidSourcingRequest("The tariff row does not apply to this shipment")
        return self._row_component(side, family, version, row)

    def haulage(self, side):
        address = self.request.pickup_address if side == PICKUP else self.request.delivery_address
        tokens = set(fold_place(address).split())
        count = self.request.container_count
        weight = self.request.gross_weight_kg / count if self.request.gross_weight_kg else None
        chosen, unknown_weight, above = [], [], False
        for family in tariffs.list_families(self.session, self.tenant_id):
            if family.direction not in INLAND_DIRECTIONS[side]:
                continue
            version = tariffs.active_version(self.session, self.tenant_id, family.id)
            if not version or not _valid_on(version, self.request.effective_date):
                continue
            rows = self.session.scalars(scoped_statement(InlandTariffRow, self.tenant_id).where(
                InlandTariffRow.version_id == version.id, InlandTariffRow.port_location_id == self._port(side),
                InlandTariffRow.equipment_type_id == self.request.equipment_type_id,
                InlandTariffRow.amount.is_not(None)).order_by(InlandTariffRow.place_key, InlandTariffRow.row_key))
            places = {}
            for row in rows:
                if row.place_key and set(row.place_key.split()) <= tokens:
                    places.setdefault(row.place_key, []).append(row)
            for group in places.values():
                banded = sorted((r for r in group if r.weight_max_kg is not None), key=lambda r: r.weight_max_kg)
                flat = [r for r in group if r.weight_max_kg is None]
                if banded and weight is None:
                    unknown_weight.extend((family, version, r) for r in banded + flat)
                    continue
                fitting = [r for r in banded if r.weight_max_kg >= weight] if banded else []
                pick = fitting[:1] or flat
                if not pick:
                    above = True
                chosen.extend((family, version, r) for r in pick)
        if len(chosen) == 1 and not unknown_weight:
            return self._row_component(side, *chosen[0])
        candidates = self._ranked([{"row_id": str(r.id), "family": f.name, "version_no": v.version_no,
                                    "place_text": r.place_text,
                                    "weight_max_kg": str(r.weight_max_kg) if r.weight_max_kg is not None else None,
                                    "amount": str(r.amount), "currency": r.currency, "basis": r.basis,
                                    "_cost": self._shipment_cost(r)}
                                   for f, v, r in chosen + unknown_weight], comparable=not unknown_weight)
        if unknown_weight:
            self.issues.append(_issue("HAULAGE_WEIGHT_UNKNOWN", "ACK", component=side))
        if len(chosen) > 1:
            self.issues.append(_issue("HAULAGE_PLACE_AMBIGUOUS", "ACK", component=side))
        elif not chosen and not unknown_weight:
            self.issues.append(_issue("HAULAGE_WEIGHT_ABOVE_BANDS" if above else "HAULAGE_NO_TARIFF", "INFO",
                                      component=side))
        return None, {"candidates": candidates} if candidates else {}

    def _shipment_cost(self, row):
        """Shipment cost of one tariff row in the quote currency, for ranking only; None when FX is missing."""
        units = self.request.container_count if row.basis in PER_UNIT else 1
        try:
            return money(self._fx().convert(row.amount * units, row.currency))
        except PricingError:  # includes MissingFX
            return None

    def _fx(self):
        if self._fx_service is None:
            self._fx_service = FXService(self.session, self.tenant_id, self.request.effective_date,
                                         self.request.requested_currency)
        return self._fx_service

    @staticmethod
    def _ranked(candidates, *, comparable=True):
        """Cheapest first; rows without a comparable cost go last. The operator still picks: nothing is chosen.

        Not comparable (weight unknown): the lightest band is nearly always cheapest but may not fit the cargo,
        so no row is flagged. Rows of equal lowest cost are all flagged."""
        candidates.sort(key=lambda c: (c["_cost"] is None, c["_cost"] or 0))
        costs = [c["_cost"] for c in candidates if c["_cost"] is not None]
        cheapest = min(costs) if costs else None
        for c in candidates:
            cost = c.pop("_cost")
            c["shipment_cost"] = str(cost) if cost is not None else None
            c["cheapest"] = comparable and cost is not None and len(candidates) > 1 and cost == cheapest
        return candidates

    # --- export customs clearance service fee ---------------------------------------------------------------
    def clearance(self, item):
        if any(charge.code == "EXPORT_CUSTOMS_CLEARANCE" for charge in item.charges):
            return item
        day = self.request.effective_date
        fees = [fee for fee in self.session.scalars(scoped_statement(ServiceFee, self.tenant_id).where(
                    ServiceFee.code == "EXPORT_CUSTOMS_CLEARANCE", ServiceFee.is_active.is_(True)))
                if _valid_on(fee, day) and fee.port_location_id in (None, self.request.origin_location_id)]
        specific = [fee for fee in fees if fee.port_location_id is not None]
        pick = specific or fees
        if len(pick) != 1:
            self.issues.append(_issue("EXPORT_CLEARANCE_NOT_PRICED", "ACK"))
            return item
        fee = pick[0]
        if fee.valid_to:
            self.valid_to.append(fee.valid_to)
        charge = ChargeInput("EXPORT_CUSTOMS_CLEARANCE", fee.amount, fee.currency, fee.basis,
                             {"kind": "SERVICE_FEE", "fee_id": str(fee.id)})
        return ComponentInput(item.component, item.status, item.source_kind, (*item.charges, charge))

    # --- one component --------------------------------------------------------------------------------------
    def component(self, name):
        override = self.form.overrides.get(name)
        if name not in self.scope:
            return ComponentInput(name, "OUT_OF_SCOPE"), {}
        if name in self.form.excluded:
            return ComponentInput(name, "EXCLUDED"), {}
        found, detail = None, {}
        if override:
            if override.kind == "TARIFF_ROW":
                found, detail = self.tariff_row(name, override.id)
            elif override.kind == "CARRIER_OFFER":
                found, detail = self.offer_charges(override.id, name, explicit=True)
            else:
                if not self.session.scalar(scoped_statement(Rate, self.tenant_id).where(Rate.id == override.id)):
                    raise SourcingNotFound()
                stored, code = self._price(override.id)
                if not stored or not stored["charges"].get(name):
                    raise InvalidSourcingRequest("The rate cannot price this component", metadata={"code": code})
                found, detail = self.rate_charges(name, stored)
            detail = {**detail, "override": True}
        if found is None and self.request.selected_carrier_quote_id:
            found, detail = self.offer_charges(self.request.selected_carrier_quote_id, name, explicit=False) or (None, {})
        if found is None and name in (PICKUP, DELIVERY):
            found, detail = self.haulage(name)
        elif found is None:
            found, detail = self.rate_charges(name, self.stored()) or (None, {})
        if found is None:
            return ComponentInput(name, "MISSING"), detail
        if name == "ORIGIN":
            found = self.clearance(found)
        return found, detail


def _structured(request):
    if not all((request.origin_location_id, request.destination_location_id, request.equipment_type_id,
                request.container_count, request.effective_date, request.requested_currency)):
        raise InvalidSourcingRequest("The quote request needs reviewed shipment details")


def _validate(form, scope):
    for name, override in form.overrides.items():
        if name not in OVERRIDE_KINDS[override.kind]:
            raise InvalidSourcingRequest(f"{override.kind} cannot price {name}")
        if name in form.excluded:
            raise InvalidSourcingRequest("A component cannot be overridden and excluded")
    outside = (set(form.overrides) | set(form.excluded)) - scope
    if outside:
        raise InvalidSourcingRequest("Components outside the customer's scope cannot be priced or excluded",
                                     metadata={"components": sorted(outside)})


def _text(value):
    return str(value) if isinstance(value, Decimal) else value


def _build(session, tenant_id, request, form):
    _structured(request)
    resolver = _Resolver(session, tenant_id, request, form)
    if not resolver.scope:
        raise InvalidSourcingRequest("The customer pays no carriage under this incoterm and role")
    _validate(form, resolver.scope)
    inputs = []
    for name in COMPONENT_ORDER:
        item, detail = resolver.component(name)
        inputs.append(item)
        resolver.details[name] = detail
    fx = FXService(session, tenant_id, request.effective_date, request.requested_currency)
    try:
        rules = select_rules(session, resolver.pricing)
    except AmbiguousPricingRule as error:
        rules = None
        resolver.issues.append(_issue("AMBIGUOUS_PRICING_RULE", "BLOCKING", slot=error.metadata.get("slot")))
    except PricingError:
        rules = None
        resolver.issues.append(_issue("PRICING_RULE_INVALID", "BLOCKING"))
    result = assemble_components(inputs, container_count=request.container_count, fx=fx, rules=rules or ())
    if rules is None:
        result.status = "BLOCKED"
        result.buy_total = result.sell_total = result.margin_amount = None
        result.sell_by_group = {}
    issues = resolver.issues + result.issues
    components = []
    for entry in result.components:
        name = entry["component"]
        components.append({**entry, "buy_amount": _text(money(entry["buy_amount"])) if entry["buy_amount"] is not None else None,
                           "sell_amount": _text(result.sell_by_group.get(name)),
                           **resolver.details.get(name, {})})
    payload = {"engine_version": ENGINE_VERSION, "quote_request_id": str(request.id), "status": result.status,
               "currency": result.currency, "container_count": request.container_count,
               "effective_date": request.effective_date.isoformat(), "scope": sorted(resolver.scope),
               "components": components, "lines": result.lines,
               "buy_total": _text(result.buy_total), "sell_total": _text(result.sell_total),
               "margin_amount": _text(result.margin_amount),
               "sell_by_group": {k: str(v) for k, v in result.sell_by_group.items()},
               "excluded": result.excluded, "issues": issues,
               "applied_pricing_rules": result.applied_pricing_rules,
               "fx_conversions": result.fx_conversions,
               "valid_until": min(resolver.valid_to).isoformat() if resolver.valid_to else None}
    payload = json.loads(json.dumps(payload, default=str))
    token = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {**payload, "preview_token": token}, result


def preview(session, tenant_id, quote_request_id, payload):
    """Operator-only, read-only door-to-door breakdown with buy amounts and sources."""
    if not isinstance(tenant_id, UUID):
        raise InvalidSourcingRequest("An explicit tenant UUID is required")
    try:
        form = PreviewInput.model_validate(payload or {})
    except ValidationError as error:
        raise InvalidSourcingRequest("Invalid door-to-door input", metadata={
            "errors": error.errors(include_context=False, include_input=False, include_url=False)}) from None
    request = get_quote_request(session, tenant_id, quote_request_id)
    if not request:
        raise SourcingNotFound()
    return _build(session, tenant_id, request, form)[0]


@command
def assemble(session, tenant_id, quote_request_id, payload, *, channel="CLI"):
    form = AssembleInput.model_validate(payload)
    request = get_quote_request(session, tenant_id, quote_request_id, for_update=True)
    if not request:
        raise SourcingNotFound()
    current, result = _build(session, tenant_id, request, form)
    if current["preview_token"] != form.preview_token:
        raise _conflict("STALE_PREVIEW", "Sources changed since the preview; preview again")
    blocking = sorted({item["code"] for item in current["issues"] if item["severity"] == "BLOCKING"})
    if blocking or result.status != "PRICED":
        raise _conflict("VALIDATION_FAILED", "Resolve the blocking issues first", blocking=blocking)
    required = {item["code"] for item in current["issues"] if item["severity"] == "ACK"}
    supplied = set(form.acknowledged_warnings)
    if supplied - required:
        raise InvalidSourcingRequest("Acknowledgement references an absent warning",
                                     metadata={"unknown": sorted(supplied - required)})
    if required - supplied:
        raise _conflict("WARNINGS_NOT_ACKNOWLEDGED", "Review and acknowledge outstanding warnings",
                        missing=sorted(required - supplied))
    valid_until = current["valid_until"]
    # A repeated submit of the same preview (double click, retry) returns the quote it already created.
    for existing in session.scalars(scoped_statement(Quote, tenant_id).where(
            Quote.quote_request_id == request.id, Quote.quote_kind == "DOOR_TO_DOOR", Quote.status == "DRAFT")):
        if (existing.calculation_json or {}).get("preview_token") == form.preview_token:
            return {"quote_id": str(existing.id), "sell_total": str(money(existing.sell_total)), "currency": existing.currency,
                    "valid_until": valid_until, "existing": True}
    quote = Quote(tenant_id=tenant_id, customer_id=request.customer_id, quote_request_id=request.id,
                  currency=result.currency, quote_kind="DOOR_TO_DOOR", buy_total=result.buy_total,
                  sell_total=result.sell_total, margin_amount=result.margin_amount,
                  margin_percent=margin_percent(result), status="DRAFT",
                  quote_valid_until=request.effective_date.fromisoformat(valid_until) if valid_until else None,
                  calculation_json={**current, "acknowledged_warnings": sorted(supplied)})
    session.add(quote)
    session.flush()
    for line in result.lines:
        source = line["source"]
        stored = source.get("kind") == "STORED_RATE"
        # Stored charges enter the engine as their bounded total; keep the rate's own quantity on the line.
        quantity = Decimal(source["quantity"] if stored else line["quantity"])
        total = Decimal(line["converted_total"])
        session.add(QuoteLine(tenant_id=tenant_id, quote_id=quote.id,
                              rate_id=UUID(source["rate_id"]) if stored else None,
                              rate_charge_id=UUID(source["rate_charge_id"]) if stored else None,
                              description=f"{line['component']} {line['charge_code']}"[:500], quantity=quantity,
                              unit_amount=money(total / quantity), total_amount=total, currency=result.currency,
                              basis=source.get("basis", line["basis"]), calculation_json=line))
    session.flush()
    record_event(session, tenant_id, "QUOTE_REQUEST", request.id, "D2D_QUOTE_ASSEMBLED", channel,
                 details={"quote_id": str(quote.id), "status_counts": {
                     status: sum(1 for c in current["components"] if c["status"] == status)
                     for status in ("PRICED", "EXCLUDED", "OUT_OF_SCOPE")}})
    return {"quote_id": str(quote.id), "sell_total": str(result.sell_total), "currency": result.currency,
            "valid_until": valid_until, "existing": False}
