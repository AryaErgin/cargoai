"""pricing/door_to_door.py (plan T-B9): hand-computed Decimal totals, per-group markup, FX_MISSING, duties."""
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from pricing.door_to_door import ChargeInput, ComponentInput, allocate, assemble, margin_percent
from pricing.exceptions import MissingFX

D = Decimal


class FakeFX:
    def __init__(self, quote_currency="USD", rates=None):
        self.quote_currency = quote_currency
        self.rates = {"USD": D("1"), "TRY": D("0.03"), "EUR": D("1.08"), **(rates or {})}
        self.seen = {}

    def lookup(self, currency):
        currency = currency.upper()
        if currency not in self.rates:
            raise MissingFX("missing", metadata={"base_currency": currency, "quote_currency": self.quote_currency})
        value = {"rate": self.rates[currency], "rate_id": None if currency == self.quote_currency else uuid4(),
                 "base_currency": currency}
        self.seen[currency] = value
        return value

    def convert(self, amount, currency):
        return amount * self.lookup(currency)["rate"]

    def metadata(self):
        return [self.seen[c] for c in sorted(self.seen)]


def _rule(rule_type, value, currency=None):
    rule = SimpleNamespace(id=uuid4(), name=rule_type, rule_type=rule_type, value=D(value), currency=currency)
    slot = {"PERCENT_MARKUP": "markup", "FIXED_MARKUP": "markup", "MINIMUM_MARGIN": "minimum_margin",
            "DISCOUNT": "discount"}[rule_type]
    return slot, rule, {"specificity_level": 8, "priority": 0, "rejected_rule_ids": []}


def _priced(component, *charges, kind="TARIFF"):
    return ComponentInput(component, "PRICED", kind, tuple(ChargeInput(*c) for c in charges))


def _golden():
    return [
        _priced("PICKUP", ("INLAND_HAULAGE", D("15000"), "TRY", "PER_CONTAINER", {"row_id": "r1"})),
        _priced("ORIGIN", ("ORIGIN_THC", D("150"), "USD", "PER_CONTAINER"),
                ("EXPORT_CUSTOMS_CLEARANCE", D("2500"), "TRY", "PER_SHIPMENT"), kind="STORED_RATE"),
        _priced("FREIGHT", ("OCEAN_FREIGHT", D("1200"), "USD", "PER_CONTAINER"), kind="CARRIER_OFFER"),
        _priced("DESTINATION", ("DESTINATION_THC", D("180"), "EUR", "PER_CONTAINER"), kind="CARRIER_OFFER"),
        _priced("DELIVERY", ("INLAND_HAULAGE", D("9000"), "TRY", "PER_TRIP")),
    ]


def test_golden_totals_with_fx_and_percent_markup():
    result = assemble(_golden(), container_count=2, fx=FakeFX(), rules=[_rule("PERCENT_MARKUP", "10")])
    assert result.status == "PRICED"
    # 30000 TRY*0.03=900; 300+2500*0.03=375; 2400; 360 EUR*1.08=388.80; 18000 TRY*0.03=540
    assert result.buy_by_group == {"PICKUP": D("900.00"), "ORIGIN": D("375.00"), "FREIGHT": D("2400.00"),
                                   "DESTINATION": D("388.80"), "DELIVERY": D("540.00")}
    assert result.buy_total == D("4603.80")
    assert result.sell_total == D("5064.18") and result.margin_amount == D("460.38")
    assert result.sell_by_group == {"PICKUP": D("990.00"), "ORIGIN": D("412.50"), "FREIGHT": D("2640.00"),
                                    "DESTINATION": D("427.68"), "DELIVERY": D("594.00")}
    assert margin_percent(result) == D("9.09")
    assert result.excluded == ["DUTIES_AND_TAXES"]
    assert {i["code"] for i in result.issues} == {"PER_TRIP_ONE_CONTAINER_PER_TRUCK"}
    haulage = result.lines[0]
    assert haulage == {"component": "PICKUP", "charge_code": "INLAND_HAULAGE", "basis": "PER_CONTAINER",
                       "quantity": "2", "source_amount": "15000", "source_currency": "TRY", "source_total": "30000",
                       "fx_rate": "0.03", "fx_rate_id": haulage["fx_rate_id"], "converted_total": "900.00",
                       "source": {"row_id": "r1"}}
    assert all(isinstance(v, Decimal) for v in result.sell_by_group.values())


def test_fixed_markup_groups_sum_exactly_to_sell_and_stay_nonnegative():
    result = assemble(_golden(), container_count=2, fx=FakeFX(), rules=[_rule("FIXED_MARKUP", "100", "USD")])
    assert result.sell_total == D("4703.80")
    assert sum(result.sell_by_group.values()) == result.sell_total
    assert all(v >= 0 for v in result.sell_by_group.values())
    assert list(result.sell_by_group) == ["PICKUP", "ORIGIN", "FREIGHT", "DESTINATION", "DELIVERY"]


def test_no_rules_sell_equals_buy_and_minimum_margin_applies():
    plain = assemble(_golden(), container_count=2, fx=FakeFX())
    assert plain.sell_total == plain.buy_total and plain.margin_amount == D("0.00")
    floored = assemble(_golden(), container_count=2, fx=FakeFX(),
                       rules=[_rule("PERCENT_MARKUP", "1"), _rule("MINIMUM_MARGIN", "250", "USD")])
    assert floored.margin_amount == D("250.00") and floored.sell_total == D("4853.80")


def test_missing_fx_is_blocking_and_gives_no_totals():
    fx = FakeFX(rates={})
    del fx.rates["TRY"]
    result = assemble(_golden(), container_count=2, fx=fx, rules=[_rule("PERCENT_MARKUP", "10")])
    assert result.status == "BLOCKED" and result.buy_total is None and result.sell_total is None
    missing = [i for i in result.issues if i["code"] == "FX_MISSING"]
    assert {(i["params"]["component"], i["params"]["currency"]) for i in missing} == {
        ("PICKUP", "TRY"), ("ORIGIN", "TRY"), ("DELIVERY", "TRY")}
    assert "PICKUP" not in result.buy_by_group and result.buy_by_group["FREIGHT"] == D("2400.00")


def test_fixed_markup_in_currency_without_fx_is_blocking():
    result = assemble(_golden(), container_count=2, fx=FakeFX(), rules=[_rule("FIXED_MARKUP", "50", "GBP")])
    assert result.status == "BLOCKED"
    assert [i for i in result.issues if i["code"] == "FX_MISSING"][0]["params"]["currency"] == "GBP"


def test_missing_excluded_and_out_of_scope_components():
    components = [_priced("FREIGHT", ("OCEAN_FREIGHT", D("1000"), "USD", "PER_CONTAINER")),
                  ComponentInput("PICKUP", "OUT_OF_SCOPE"), ComponentInput("DESTINATION", "EXCLUDED"),
                  ComponentInput("DELIVERY", "MISSING")]
    blocked = assemble(components, container_count=1, fx=FakeFX())
    assert blocked.status == "BLOCKED"
    assert ("COMPONENT_MISSING", "BLOCKING") in {(i["code"], i["severity"]) for i in blocked.issues}
    components[-1] = ComponentInput("DELIVERY", "EXCLUDED")
    result = assemble(components, container_count=1, fx=FakeFX())
    assert result.status == "PRICED" and result.buy_total == D("1000.00")
    assert result.excluded == ["DESTINATION", "DELIVERY", "DUTIES_AND_TAXES"]
    assert [i["params"]["component"] for i in result.issues if i["code"] == "COMPONENT_EXCLUDED"] == [
        "DESTINATION", "DELIVERY"]
    assert [c["status"] for c in result.components] == ["OUT_OF_SCOPE", "PRICED", "EXCLUDED", "EXCLUDED"]
    assert set(result.sell_by_group) == {"FREIGHT"}


def test_nothing_priced_is_blocking():
    result = assemble([ComponentInput("FREIGHT", "EXCLUDED")], container_count=1, fx=FakeFX())
    assert result.status == "BLOCKED" and "NOTHING_TO_PRICE" in {i["code"] for i in result.issues}


@pytest.mark.parametrize("bad", [
    lambda: [_priced("FREIGHT", ("OCEAN_FREIGHT", D("0"), "USD", "PER_CONTAINER"))],
    lambda: [_priced("FREIGHT", ("OCEAN_FREIGHT", 100.0, "USD", "PER_CONTAINER"))],
    lambda: [_priced("FREIGHT", ("OCEAN_FREIGHT", D("NaN"), "USD", "PER_CONTAINER"))],
    lambda: [_priced("FREIGHT", ("OCEAN_FREIGHT", D("1"), "USD", "PER_KG"))],
    lambda: [ComponentInput("CUSTOMS", "PRICED")],
    lambda: [ComponentInput("FREIGHT", "PRICED")],
    lambda: [ComponentInput("FREIGHT", "MISSING"), ComponentInput("FREIGHT", "EXCLUDED")],
])
def test_invalid_input_is_rejected(bad):
    with pytest.raises(ValueError):
        assemble(bad(), container_count=1, fx=FakeFX())


@pytest.mark.parametrize("count", [0, -1, True, 1.0])
def test_container_count_must_be_positive_int(count):
    with pytest.raises(ValueError):
        assemble(_golden(), container_count=count, fx=FakeFX())


def test_allocate_rounds_cumulatively():
    shares = allocate([("a", D("1")), ("b", D("1")), ("c", D("1"))], D("100.00"))
    assert shares == {"a": D("33.33"), "b": D("33.34"), "c": D("33.33")} and sum(shares.values()) == D("100.00")
    assert allocate([("a", D("0"))], D("5")) == {}


@pytest.mark.parametrize("rule", [_rule("FIXED_MARKUP", "50"), _rule("PERCENT_MARKUP", "5", "USD"),
                                  _rule("DISCOUNT", "120")])
def test_invalid_rule_configuration_is_blocking(rule):
    result = assemble(_golden(), container_count=2, fx=FakeFX(), rules=[rule])
    assert result.status == "BLOCKED" and result.sell_total is None
    assert ("PRICING_RULE_INVALID", "BLOCKING") in {(i["code"], i["severity"]) for i in result.issues}
