"""Offline regression for four synthetic document/channel examples and their stored model outputs."""
import json
from pathlib import Path
from uuid import UUID

from sourcing.amount_text import parse_amount_text
from sourcing.document_extraction import Job, _parse
from sourcing.inbound import normalize_chat
from sourcing.inbound_files import inspect_file
from sourcing.quote_contract import ExtractedReply, from_extraction
from sourcing.quote_checks import validate_lines_pure

DATA = Path(__file__).with_name("carrier_documents")


def evaluate(*, recorded=None):
    directory = Path(recorded) if recorded else DATA / "recorded"
    checks = {}
    for spec in json.loads((DATA / "expected.json").read_text(encoding="utf-8")):
        name, kind = spec["name"], spec["kind"]
        path = DATA / "cases" / name
        reference = json.loads((directory / (path.stem + ".json")).read_text(encoding="utf-8"))
        context = {"origin_names": ["Mersin", "TRMER"], "destination_names": ["Shanghai", "CNSHA"],
                   "equipment_code": "40HC", "requested_currency": "USD", "requested_components": ["FREIGHT"],
                   "effective_date": "2026-11-20", "today": "2026-11-09"}
        def extract(text):
            return from_extraction(ExtractedReply.model_validate(reference["extraction"]))
        if kind == "CHAT_TEXT":
            body = normalize_chat(path.read_text(encoding="utf-8"))["reply_text"]
            blocks = [extract(body)]
            locators = ["EXACT" if line.evidence in body else "NOT_FOUND" for line in blocks[0].lines]
        else:
            inspected = inspect_file(path.read_bytes())
            job = Job(None, inspected.kind, inspected.content, UUID(int=1), UUID(int=2), 1, context)
            result = _parse(job, extract, None, lambda _: reference["transcript"])
            blocks = result["blocks"]
            locators = [s["locator"] for s in result["sources"]]
            body = result.get("parsed_text", "")
            if kind == "XLSX":
                from sourcing.tariff_xlsx import cell_window
                cells = cell_window(inspected.content, result["sources"][0]["sheet_name"], spec["cell"])
                body = next(c["text"] for c in cells if c["ref"] == spec["cell"])
        actual = []
        issues = []
        for block in blocks:
            lines = [dict(line.model_dump(), status="ACCEPTED") for line in block.lines]
            issues.extend(validate_lines_pure(lines, body, dict(context, valid_from=block.valid_from, valid_to=block.valid_to)))
            actual.extend([line["charge_code"], str(parse_amount_text(line["amount_text"])), line["currency"],
                           line["equipment_code"], line["basis"]] for line in lines)
        checks[name] = actual == spec["lines"] and locators == spec["locators"] and {i["code"] for i in issues} == set(spec["issues"])
    return {"case_count": len(checks), "case_accuracy": sum(checks.values()) / len(checks), "cases": checks}


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2))
