"""Pure diff of inland tariff rows keyed by `row_key` (no database, no LLM, Decimal only).

Rows may be reader dicts or `InlandTariffRow` objects. A currency change is reported without a percentage;
rows changing by more than `CARGOAI_TARIFF_CHANGE_ACK_PCT` percent and removed rows need an operator ACK.
"""
from decimal import ROUND_HALF_UP, Decimal
from statistics import median

from sourcing.config import tariff_change_ack_pct

CENT = Decimal("0.01")
HUNDRED = Decimal(100)


def json_safe(value):
    """Decimals as strings (exact), recursively, for storing a diff in JSON columns (`diff_summary`)."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


def _get(row, field):
    return row.get(field) if isinstance(row, dict) else getattr(row, field, None)


def _issue(code, severity, **params):
    return {"code": code, "severity": severity, "params": params}


def _entry(key, kind, old, new, *, delta=None, pct=None):
    return {"row_key": key, "kind": kind, "place_text": _get(new, "place_text"), "port_text": _get(new, "port_text"),
            "cell_ref": _get(new, "cell_ref"), "old_amount": _get(old, "amount"), "new_amount": _get(new, "amount"),
            "old_currency": _get(old, "currency"), "new_currency": _get(new, "currency"), "delta": delta, "pct": pct}


def diff_rows(previous, current, *, threshold=None):
    threshold = Decimal(tariff_change_ack_pct() if threshold is None else threshold)
    old = {_get(row, "row_key"): row for row in previous}
    new = {_get(row, "row_key"): row for row in current}
    changed, unchanged = [], 0
    for key in sorted(old.keys() & new.keys()):
        before, after = old[key], new[key]
        old_amount, new_amount = _get(before, "amount"), _get(after, "amount")
        if _get(before, "currency") != _get(after, "currency"):
            changed.append(_entry(key, "CURRENCY_CHANGED", before, after))
        elif old_amount is None or new_amount is None:
            # An unconfirmed (ambiguous) amount cannot be compared yet.
            if old_amount is None and new_amount is None and _get(before, "amount_text") == _get(after, "amount_text"):
                unchanged += 1
            else:
                changed.append(_entry(key, "AMOUNT_UNCONFIRMED", before, after))
        elif old_amount == new_amount:
            unchanged += 1
        else:
            delta = new_amount - old_amount
            pct = (delta / old_amount * HUNDRED).quantize(CENT, ROUND_HALF_UP)
            changed.append(_entry(key, "AMOUNT_CHANGED", before, after, delta=delta, pct=pct))
    added = [new[key] for key in sorted(new.keys() - old.keys())]
    removed = [old[key] for key in sorted(old.keys() - new.keys())]
    pcts = sorted(entry["pct"] for entry in changed if entry["pct"] is not None)
    summary = {"added": len(added), "removed": len(removed), "changed": len(changed), "unchanged": unchanged,
               "currency_changed": sum(entry["kind"] == "CURRENCY_CHANGED" for entry in changed),
               "pct_min": pcts[0] if pcts else None,
               "pct_median": Decimal(median(pcts)).quantize(CENT, ROUND_HALF_UP) if pcts else None,
               "pct_max": pcts[-1] if pcts else None}
    issues = []
    large = [entry for entry in changed if entry["pct"] is not None and abs(entry["pct"]) > threshold]
    if large:
        issues.append(_issue("TARIFF_LARGE_CHANGE", "ACK", count=len(large), threshold_pct=str(threshold),
                             max_abs_pct=str(max(abs(entry["pct"]) for entry in large))))
    if removed:
        issues.append(_issue("TARIFF_ROWS_REMOVED", "ACK", count=len(removed)))
    if summary["currency_changed"]:
        issues.append(_issue("CURRENCY_CHANGED", "ACK", count=summary["currency_changed"]))
    if old and not (added or removed or changed):
        issues.append(_issue("TARIFF_NO_CHANGES", "INFO"))
    return {"added": added, "removed": removed, "changed": changed, "summary": summary, "issues": issues}
