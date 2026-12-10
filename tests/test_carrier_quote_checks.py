from decimal import Decimal

import pytest
from pydantic import ValidationError

from sourcing.amount_text import AMBIGUOUS, INVALID, parse_amount_text
from sourcing.exceptions import SourcingConfigurationError
from sourcing.outliers import thresholds
from sourcing.quote_checks import validate_lines_pure
from sourcing.quote_contract import ExtractedReply, from_extraction


@pytest.mark.parametrize(("text", "result"), [
    ("1,250.00", Decimal("1250.00")), ("1.250,00", Decimal("1250.00")), ("12.500,5", Decimal("12500.5")),
    ("1 250,00", Decimal("1250.00")), ("1'250.00", Decimal("1250.00")), ("1'250", Decimal(1250)),
    ("1 250", Decimal(1250)), ("1250,50", Decimal("1250.50")), ("1250.5", Decimal("1250.5")),
    ("1.250.000", Decimal(1250000)), ("1,250,000", Decimal(1250000)),
    ("1.250", AMBIGUOUS), ("1,250", AMBIGUOUS), ("12,5,000", AMBIGUOUS), ("12.50,00", AMBIGUOUS),
    ("123.123456", Decimal("123.123456")), ("999999999999.99", Decimal("999999999999.99")),
    ("1000000000000", INVALID), ("1.1234567", INVALID), ("NaN", INVALID), ("0", INVALID),
    (1.5, INVALID), ("-5", INVALID), ("1e2", INVALID),
])
def test_amount_parser(text, result):
    assert parse_amount_text(text) == result


LINE = {"raw_label": "Freight", "charge_code": "OCEAN_FREIGHT", "component": "FREIGHT", "amount_text": "1250",
        "currency": "USD", "basis": "PER_CONTAINER", "equipment_code": "40HC", "quoted_pol_text": None,
        "quoted_pod_text": None, "all_in": False, "evidence": "Freight USD 1250"}
SNAPSHOT = {"requested_components": ["FREIGHT"], "equipment_code": "40HC", "requested_currency": "USD",
            "origin_names": ["Mersin"], "destination_names": ["Shanghai", "Shanghai Port"],
            "valid_from": "2026-11-01", "valid_to": "2026-11-30", "effective_date": "2026-11-20",
            "today": "2026-11-09"}


def test_strict_structured_contract():
    raw = {"declined": False, "decline_reason": None, "valid_from": "2026-11-01", "valid_to": "2026-11-30",
           "transit_days_min": 12, "transit_days_max": 19, "free_time_text": None, "notes": None, "lines": [LINE]}
    form = from_extraction(ExtractedReply.model_validate(raw))
    assert form.lines[0].amount_text == "1250" and form.valid_from.isoformat() == "2026-11-01"
    for invalid in ({**raw, "lines": [{**LINE, "amount_text": 1250.0}]}, {**raw, "transit_days_min": 12.0},
                    {**raw, "lines": [{**LINE, "supplier": "secret"}]}, {**raw, "declined": "false"},
                    {**raw, "valid_from": "2026-02-31"}):
        with pytest.raises(ValidationError):
            ExtractedReply.model_validate(invalid)


@pytest.mark.parametrize(("changes", "code", "severity"), [
    ({"amount_text": "bad"}, "AMOUNT_INVALID", "BLOCKING"),
    ({"amount_text": "1,250"}, "AMBIGUOUS_NUMBER_FORMAT", "ACK"),
    ({"evidence": "From old RFQ: USD 1250"}, "EVIDENCE_NOT_FOUND", "BLOCKING"),
    ({"line_source": "MANUAL"}, "MANUAL_LINE", "INFO"),
    ({"currency": None}, "CURRENCY_MISSING", "BLOCKING"), ({"currency": "us"}, "CURRENCY_INVALID", "BLOCKING"),
    ({"currency": "CAD"}, "CURRENCY_DIFFERS", "INFO"), ({"basis": None}, "BASIS_MISSING", "BLOCKING"),
    ({"basis": "PERCENTAGE"}, "BASIS_UNSUPPORTED", "BLOCKING"), ({"charge_code": "OTHER"}, "UNMAPPED_CHARGE", "BLOCKING"),
    ({"equipment_code": "OTHER"}, "EQUIPMENT_UNRESOLVED", "BLOCKING"),
    ({"equipment_code": "20GP"}, "EQUIPMENT_NOT_REQUESTED", "BLOCKING"),
    ({"equipment_code": None}, "EQUIPMENT_ASSUMED_FROM_REQUEST", "INFO"),
    ({"quoted_pod_text": "Ningbo"}, "LANE_DIFFERS_FROM_REQUEST", "BLOCKING"),
    ({"component": "ORIGIN"}, "COMPONENT_CORRECTED", "INFO"),
    ({"charge_code": "ISPS", "component": "FREIGHT"}, "COMPONENT_UNRESOLVED", "BLOCKING"),
    ({"charge_code": "ORIGIN_THC", "component": "ORIGIN"}, "COMPONENT_NOT_REQUESTED", "BLOCKING"),
    ({"charge_code": "ORIGIN_THC", "component": "ORIGIN", "mandatory": False}, "COMPONENT_NOT_REQUESTED_OPTIONAL", "INFO"),
])
def test_line_codes(changes, code, severity):
    found = validate_lines_pure([{**LINE, "status": "ACCEPTED", **changes}], LINE["evidence"], SNAPSHOT)
    assert {"code": code, "severity": severity, "line_id": "1", "params": {}} in found


@pytest.mark.parametrize(("changes", "code", "severity"), [
    ({"valid_to": None}, "VALIDITY_REQUIRED", "BLOCKING"),
    ({"valid_from": "2027-01-01"}, "VALIDITY_REQUIRED", "BLOCKING"),
    ({"today": "2026-12-01"}, "ALREADY_EXPIRED", "BLOCKING"),
    ({"effective_date": "2026-10-01"}, "VALIDITY_EXCLUDES_REQUEST_DATE", "ACK"),
    ({"valid_to": "2027-11-01"}, "LONG_SPOT_VALIDITY", "ACK"),
    ({"requested_components": ["DESTINATION"]}, "SCOPE_WITHOUT_FREIGHT", "BLOCKING"),
    ({"requested_components": ["FREIGHT", "PICKUP"]}, "REQUESTED_COMPONENT_MISSING", "ACK"),
    ({"declined": True}, "CARRIER_DECLINED_BUT_LINES_PRESENT", "ACK"),
])
def test_quote_codes(changes, code, severity):
    found = validate_lines_pure([{**LINE, "status": "ACCEPTED"}], LINE["evidence"], {**SNAPSHOT, **changes})
    assert (code, severity) in [(item["code"], item["severity"]) for item in found if item["line_id"] is None]


def test_evidence_boundaries_and_whitespace_normalization():
    for text in ("Freight USD 21250", "Freight USD 1250.65"):
        issues = validate_lines_pure([{**LINE, "evidence": text}], text, SNAPSHOT)
        assert "EVIDENCE_NOT_FOUND" in {i["code"] for i in issues}
    assert not validate_lines_pure([{**LINE, "status": "ACCEPTED", "quoted_pod_text": "POD Shanghai Port"}],
                                   "Freight  USD\n1250", SNAPSHOT)


def test_duplicates_surcharges_and_discarded_rows():
    line = {**LINE, "status": "ACCEPTED", "all_in": True}
    surcharge = {**LINE, "status": "ACCEPTED", "charge_code": "BAF"}
    issues = validate_lines_pure([line, line, surcharge], line["evidence"], SNAPSHOT)
    assert {i["line_id"] for i in issues if i["code"] == "DUPLICATE_LINE"} == {"1", "2"}
    assert ("POSSIBLE_DOUBLE_COUNT", "ACK") in [(i["code"], i["severity"]) for i in issues]
    issues = validate_lines_pure([{**line, "status": "DISCARDED"}], line["evidence"], SNAPSHOT)
    assert [i["code"] for i in issues] == ["FREIGHT_LINE_MISSING"]


@pytest.mark.parametrize(("low", "high"), [("0", "2"), ("1", "2"), (".5", "1"), (".5", "11"), ("NaN", "2"), (".5", "bad")])
def test_ratio_configuration(monkeypatch, low, high):
    monkeypatch.setenv("CARGOAI_SOURCING_OUTLIER_LOW_RATIO", low)
    monkeypatch.setenv("CARGOAI_SOURCING_OUTLIER_HIGH_RATIO", high)
    with pytest.raises(SourcingConfigurationError):
        thresholds()
