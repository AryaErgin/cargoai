"""Door-to-door quote assembly (plan B.4, T-B9). Deterministic Decimal arithmetic only; no LLM, no database writes.

Input is one entry per charge component (PICKUP, ORIGIN, FREIGHT, DESTINATION, DELIVERY) with its resolved
status and source charges. The sourcing layer decides where each component comes from (stored tariff, carrier
offer, stored rate, service fee); this module only converts, totals and applies the pricing rules.

- Quantity: PER_CONTAINER and PER_TRIP x container count (one container per truck assumed, INFO), PER_SHIPMENT
  and FLAT x 1.
- Conversion: `FXService.lookup` on the request's effective date; a missing rate is BLOCKING `FX_MISSING`.
- Markup: the existing pricing rules (same selection and semantics as port-to-port, `apply_rules`) are applied
  once to the buy total; the sell total is then spread over the component groups in proportion to their buy
  cost, rounding cumulative shares so the groups sum exactly to the sell total (decision 19.13 #3).
- Customs duties and taxes are never priced: `DUTIES_AND_TAXES` is always in `excluded`.
"""
from dataclasses import dataclass, field
from decimal import Decimal, localcontext

from pricing.exceptions import MissingFX, PricingError
from pricing.money import HUNDRED, PRECISION, ZERO, money
from pricing.pricing_engine import apply_rules

COMPONENT_ORDER = ("PICKUP", "ORIGIN", "FREIGHT", "DESTINATION", "DELIVERY")
STATUSES = ("PRICED", "MISSING", "EXCLUDED", "OUT_OF_SCOPE")
PER_UNIT = {"PER_CONTAINER", "PER_TRIP"}
PER_ONE = {"PER_SHIPMENT", "FLAT"}
DUTIES = "DUTIES_AND_TAXES"


@dataclass(frozen=True)
class ChargeInput:
    code: str
    amount: Decimal
    currency: str
    basis: str
    source: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ComponentInput:
    component: str
    status: str
    source_kind: str | None = None
    charges: tuple[ChargeInput, ...] = ()


@dataclass
class D2DResult:
    status: str
    currency: str
    components: list[dict]
    lines: list[dict]
    buy_total: Decimal | None
    sell_total: Decimal | None
    margin_amount: Decimal | None
    buy_by_group: dict[str, Decimal]
    sell_by_group: dict[str, Decimal]
    excluded: list[str]
    issues: list[dict]
    applied_pricing_rules: list[dict]
    fx_conversions: list[dict]


def _issue(code, severity, **params):
    return {"code": code, "severity": severity, "params": params}


def allocate(parts, total):
    """Spread `total` over (key, weight) parts by weight; cumulative rounding keeps every share nonnegative and
    makes the shares sum exactly to `total`. Zero total weight allocates nothing."""
    weight = sum((value for _, value in parts), ZERO)
    if not weight:
        return {}
    allocated, running, shares = ZERO, ZERO, {}
    with localcontext() as context:
        context.prec = PRECISION
        for key, value in parts:
            running += value
            cumulative = money(total * running / weight)
            shares[key] = cumulative - allocated
            allocated = cumulative
    return shares


def assemble(components, *, container_count, fx, rules=()) -> D2DResult:
    """Price the PRICED components and apply `rules` (selected (slot, rule, selection) triples).

    `fx` is an `FXService` for the quote currency and effective date.
    """
    if not isinstance(container_count, int) or isinstance(container_count, bool) or container_count <= 0:
        raise ValueError("container_count must be a positive integer")
    by_name = {}
    for item in components:
        if item.component not in COMPONENT_ORDER or item.status not in STATUSES:
            raise ValueError(f"Unknown component or status: {item.component} {item.status}")
        if item.component in by_name:
            raise ValueError(f"Duplicate component: {item.component}")
        by_name[item.component] = item
    issues, lines, summary = [], [], []
    group_raw = {}
    count = Decimal(container_count)
    per_trip = False
    with localcontext() as context:
        context.prec = PRECISION
        for name in COMPONENT_ORDER:
            item = by_name.get(name)
            if item is None:
                continue
            entry = {"component": name, "status": item.status, "source_kind": item.source_kind,
                     "buy_amount": None, "currency": fx.quote_currency}
            summary.append(entry)
            if item.status == "MISSING":
                issues.append(_issue("COMPONENT_MISSING", "BLOCKING", component=name))
                continue
            if item.status == "EXCLUDED":
                issues.append(_issue("COMPONENT_EXCLUDED", "ACK", component=name))
                continue
            if item.status != "PRICED":
                continue
            if not item.charges:
                raise ValueError(f"A priced component needs charges: {name}")
            total, complete = ZERO, True
            for charge in item.charges:
                if not isinstance(charge.amount, Decimal) or not charge.amount.is_finite() or charge.amount <= ZERO:
                    raise ValueError("Charge amounts must be finite positive Decimals")
                if charge.basis in PER_UNIT:
                    quantity = count
                    per_trip = per_trip or charge.basis == "PER_TRIP"
                elif charge.basis in PER_ONE:
                    quantity = Decimal(1)
                else:
                    raise ValueError(f"Unsupported basis: {charge.basis}")
                source_total = charge.amount * quantity
                try:
                    conversion = fx.lookup(charge.currency)
                except MissingFX:
                    issues.append(_issue("FX_MISSING", "BLOCKING", component=name, currency=charge.currency.upper()))
                    complete = False
                    continue
                converted = money(source_total * conversion["rate"])
                total += converted
                lines.append({"component": name, "charge_code": charge.code, "basis": charge.basis,
                              "quantity": str(quantity), "source_amount": str(charge.amount),
                              "source_currency": charge.currency, "source_total": str(source_total),
                              "fx_rate": str(conversion["rate"]),
                              "fx_rate_id": str(conversion["rate_id"]) if conversion["rate_id"] else None,
                              "converted_total": str(converted), "source": dict(charge.source)})
            if complete:
                group_raw[name] = total
                entry["buy_amount"] = total
    if per_trip:
        issues.append(_issue("PER_TRIP_ONE_CONTAINER_PER_TRUCK", "INFO"))
    excluded = [item.component for item in (by_name.get(name) for name in COMPONENT_ORDER)
                if item is not None and item.status == "EXCLUDED"] + [DUTIES]
    result = D2DResult(status="BLOCKED", currency=fx.quote_currency, components=summary, lines=lines,
                       buy_total=None, sell_total=None, margin_amount=None, buy_by_group=dict(group_raw),
                       sell_by_group={}, excluded=excluded, issues=issues, applied_pricing_rules=[],
                       fx_conversions=[])
    if not group_raw and not any(i["severity"] == "BLOCKING" for i in issues):
        issues.append(_issue("NOTHING_TO_PRICE", "BLOCKING"))
    if any(i["severity"] == "BLOCKING" for i in issues):
        result.fx_conversions = fx.metadata()
        return result
    buy = money(sum(group_raw.values(), ZERO))
    try:
        with localcontext() as context:
            context.prec = PRECISION
            _, _, sell, margin, applied = apply_rules(rules, buy, fx)
    except MissingFX as error:
        issues.append(_issue("FX_MISSING", "BLOCKING", component=None,
                             currency=(error.metadata or {}).get("base_currency")))
        result.fx_conversions = fx.metadata()
        return result
    except PricingError:
        # Unsafe rule configuration (negative value, fixed rule without currency, ...): never price with it.
        issues.append(_issue("PRICING_RULE_INVALID", "BLOCKING"))
        result.fx_conversions = fx.metadata()
        return result
    result.status = "PRICED"
    result.buy_total, result.sell_total, result.margin_amount = buy, sell, margin
    result.sell_by_group = allocate([(name, group_raw[name]) for name in COMPONENT_ORDER if name in group_raw], sell)
    result.applied_pricing_rules = applied
    result.fx_conversions = fx.metadata()
    return result


def margin_percent(result: D2DResult):
    if result.sell_total is None or not result.sell_total:
        return None
    return money(result.margin_amount / result.sell_total * HUNDRED)
