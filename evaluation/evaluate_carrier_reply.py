"""Evaluate normalized carrier offers against synthetic reference annotations. Offline by default."""
import argparse
from collections import Counter
from decimal import Decimal
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.email_intake import decode_email_envelope
from sourcing.amount_text import parse_amount_text
from sourcing.charge_components import resolve_component
from sourcing.quote_checks import validate_lines_pure
from sourcing.inbound import normalize_pasted
from sourcing.quote_contract import ExtractedReply, from_extraction
from sourcing.reply_text import strip_quoted

DATA = Path(__file__).with_name("carrier_replies")
REPLY_FIELDS = ("valid_from", "valid_to", "transit_days_min", "transit_days_max")
LINE_FIELDS = ("charge_code", "component", "equipment", "amount", "currency", "basis", "all_in")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _body(path):
    if path.suffix == ".eml":
        body = decode_email_envelope(path.read_bytes())["body"]
    else:
        body = normalize_pasted(path.read_text(encoding="utf-8"))["body"]
    return strip_quoted(body)[0]


def _lines_counter(lines):
    return Counter(tuple(line[key] for key in LINE_FIELDS) for line in lines)


def _decimal_key(value):
    return format(value.normalize(), "f")


def evaluate(outputs, *, dataset=DATA):
    outputs = Path(outputs)
    matched = actual = expected = correct_fields = declines = issues_agree = hallucinations = 0
    cases = {}
    for path in sorted((dataset / "cases").iterdir()):
        name = path.stem
        reference = _read(dataset / "expected" / (name + ".json"))
        context = _read(dataset / "context" / (name + ".json"))
        case_text = _body(path)
        targets = _lines_counter(reference["lines"])
        expected += targets.total()
        raw_path = outputs / (name + ".json")
        try:
            output = from_extraction(ExtractedReply.model_validate(_read(raw_path))).model_dump(mode="json")
        except (ValueError, OSError):
            cases[name] = {"error": "MISSING_OR_INVALID_OUTPUT"}
            continue
        rows = [{**line, "status": "ACCEPTED"} for line in output["lines"]]
        snapshot = {**context, **{key: output[key] for key in ("valid_from", "valid_to", "declined")}}
        codes = {i["code"] for i in validate_lines_pure(rows, case_text, snapshot)}
        predicted = []
        for row in rows:
            amount = parse_amount_text(row["amount_text"])
            component, _ = resolve_component(row["charge_code"], row["component"])
            predicted.append({"charge_code": row["charge_code"], "component": component,
                "equipment": row["equipment_code"] or context["equipment_code"],
                "amount": _decimal_key(amount) if isinstance(amount, Decimal) else None,
                "currency": row["currency"], "basis": row["basis"], "all_in": row["all_in"]})
        forecast = _lines_counter(predicted)
        matched += (forecast & targets).total()
        actual += forecast.total()
        correct_fields += sum(output[key] == reference[key] for key in REPLY_FIELDS)
        declines += output["declined"] == reference["declined"]
        issues_agree += codes == set(reference["issues"])
        predicted_amounts = Counter(row["amount"] for row in predicted if row["amount"] is not None)
        expected_amounts = Counter(row["amount"] for row in reference["lines"] if row["amount"] is not None)
        extras = (predicted_amounts - expected_amounts).total()
        hallucinations += extras
        cases[name] = {"issue_codes": sorted(codes), "hallucinated_amounts": extras,
                       "missing_lines": (targets - forecast).total(), "extra_lines": (forecast - targets).total()}
    n = len(cases)
    return {"case_count": n, "line_precision": matched / actual if actual else float(not expected),
            "line_recall": matched / expected if expected else 1.0,
            "reply_field_accuracy": correct_fields / (n * len(REPLY_FIELDS)),
            "declined_accuracy": declines / n, "expected_issue_agreement": issues_agree / n,
            "hallucinated_amounts": hallucinations, "cases": cases}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=("carrier_replies", "turkiye_replies"), default="carrier_replies")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--outputs", type=Path)
    mode.add_argument("--live", action="store_true", help="Explicitly submit synthetic cases to the configured model")
    parser.add_argument("--record", metavar="RUN", help="New directory name under the selected dataset's recorded directory")
    args = parser.parse_args(argv)
    if args.live != bool(args.record):
        parser.error("--live and --record RUN must be used together")
    dataset = DATA.with_name(args.dataset)
    path = args.outputs or dataset / "recorded" / "reference"
    if args.live:
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not key or key == "offline-test-placeholder":
            parser.error("Live evaluation requires an OpenAI API key")
        if Path(args.record).name != args.record or args.record in (".", ".."):
            parser.error("RUN must be a single directory name")
        path = dataset / "recorded" / args.record
        if path.exists():
            parser.error("Select a fresh run name to preserve recorded results")
        from app.carrier_reply_parser import extract_carrier_quote
        path.mkdir()
        for case in sorted((dataset / "cases").iterdir()):
            context = _read(dataset / "context" / (case.stem + ".json"))
            output = extract_carrier_quote(_body(case), context)
            (path / (case.stem + ".json")).write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(evaluate(path, dataset=dataset), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
