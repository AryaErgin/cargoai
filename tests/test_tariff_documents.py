from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from openpyxl import Workbook
from PIL import Image
import pytest

from app.image_transcriber import OpenAIImageTranscriber
from app.tariff_column_mapper import OpenAITariffColumnMapper
from evaluation.evaluate_carrier_documents import DATA, evaluate
from sourcing.exceptions import CarrierExtractionError
from sourcing import inbound_files as files
from sourcing.tariff_pdf import read_pdf
from sourcing.tariff_xlsx import cell_window, read_tariff
from sourcing.quote_contract import ExtractedReply


CONTEXT = {"origin_names": ["Mersin"], "destination_names": ["Shanghai"], "equipment_code": "40HC"}


def spreadsheet(rows):
    stream = BytesIO()
    book = Workbook()
    for line in rows:
        book.active.append(line)
    book.save(stream)
    return stream.getvalue()


def test_inspection_caps_magic_and_image_metadata(monkeypatch):
    raw = (DATA / "cases" / "ocean-tariff.xlsx").read_bytes()
    assert files.inspect_file(raw).kind == "XLSX"
    assert files.inspect_file(b"plain text").kind == "UNSUPPORTED"
    assert files.inspect_file(b"\x89PNG\r\n\x1a\n").parse_status == "REJECTED"
    with pytest.raises(files.FileRejected, match="Inbound"):
        files.check_document_count(6)
    im = Image.new("RGB", (40, 30), "white")
    metadata = Image.Exif()
    metadata[315] = "Fictional Person"
    buf = BytesIO()
    im.save(buf, format="JPEG", exif=metadata)
    inspected = files.inspect_file(buf.getvalue())
    assert inspected.kind == "IMAGE" and inspected.sniffed_type == "image/png"
    with Image.open(BytesIO(inspected.content)) as fresh:
        assert not fresh.getexif() and fresh.size == (40, 30)
    monkeypatch.setenv("CARGOAI_INBOUND_MAX_FILE_BYTES", "100")
    assert files.inspect_file(raw).parse_error_code == "FILE_TOO_LARGE"


def test_archive_limits_use_only_directory_metadata(monkeypatch):
    def dir_entry(name, size=1, compressed=1):
        return SimpleNamespace(filename=name, file_size=size, compress_size=compressed)
    fake = MagicMock()
    fake.__enter__.return_value = fake
    monkeypatch.setattr(files, "ZipFile", lambda *args: fake)
    workbook = dir_entry("xl/workbook.xml")
    for extra, code in [(dir_entry("xl/vbaProject.bin"), "MACRO_CONTAINER"),
                        (dir_entry("payload", 101), "ARCHIVE_LIMIT"),
                        (dir_entry("payload", 51 * 1024**2, 20 * 1024**2), "ARCHIVE_LIMIT")]:
        fake.infolist.return_value = [workbook, extra]
        assert files.inspect_file(b"PK\x03\x04").parse_error_code == code
        fake.open.assert_not_called()


def test_encrypted_pdf_rejected_before_reading_pages():
    protected = (DATA / "cases" / "protected-paper.pdf").read_bytes()
    result = files.inspect_file(protected)
    assert result.parse_error_code == "ENCRYPTED_DOCUMENT" and result.content is None


def test_workbook_amounts_row_filter_provenance_and_formula():
    raw = spreadsheet([["Ocean tariffs"], ["POL", "POD", "20DC", "40'HC", "CCY"],
                       ["Mersin", "Shanghai", "850", "1.250,00", "EUR"],
                       ["Mersin", "Shanghai", "850", "=1+1", "EUR"],
                       ["Mersin", "Ningbo", "820", "1800", "EUR"]])
    result = read_tariff(raw, CONTEXT)
    assert [(x["amount_text"], x["equipment_code"]) for x in result["lines"]] == [("1.250,00", "40HC")]
    assert result["sources"] == [{"source_kind": "SHEET_CELL", "sheet_name": "Sheet", "cell_ref": "D3", "locator": "EXACT"}]
    assert {i["code"] for i in result["issues"]} == {"TARIFF_ROWS_IGNORED", "MULTIPLE_TARIFF_ROWS", "FORMULA_WITHOUT_VALUE"}
    assert {"ref": "D3", "text": "1.250,00"} in cell_window(raw, "Sheet", "D3")


def test_fallback_mapper_receives_bounded_sample_and_returns_only_columns():
    raw = spreadsheet([["Embark", "Disembark", "Our box", "Denom"]] + [["Mersin", "Shanghai", "2100", "USD"]] * 10)
    mapped = {"header_row": 1, "pol_col": "A", "pod_col": "B", "currency_col": "D", "fixed_currency": None,
              "equipment_columns": [{"equipment": "40HC", "column": "C"}], "charge_columns": [],
              "valid_from_col": None, "valid_to_col": None}
    fake = MagicMock()
    fake.responses.create.return_value = SimpleNamespace(output_text=json.dumps(mapped), output=[])
    mapper = OpenAITariffColumnMapper(client=fake)
    result = read_tariff(raw, CONTEXT, mapper=mapper)
    assert all(line["amount_text"] == "2100" for line in result["lines"]) and len(result["lines"]) == 10
    request = fake.responses.create.call_args.kwargs
    assert len(json.loads(request["input"][1]["content"])) == 6
    assert request["text"]["format"]["name"] == "tariff_mapping_v1"
    assert result["column_mapping"]["Sheet"] == mapped
    fake.responses.create.return_value.output_text = json.dumps(dict(mapped, amount="999"))
    with pytest.raises(CarrierExtractionError) as error:
        read_tariff(raw, CONTEXT, mapper=mapper)
    assert error.value.code == "SCHEMA_MISMATCH"


def test_pdf_page_bbox_and_nontext_fallback():
    data = DATA / "cases"
    raw = json.loads((DATA / "recorded" / "paper-offer.json").read_text())["extraction"]
    result = read_pdf((data / "paper-offer.pdf").read_bytes(), lambda text: ExtractedReply.model_validate(raw))
    source = result["sources"][0]
    assert source["locator"] == "EXACT" and source["page_no"] == 1 and len(source["bbox"]) == 4
    assert result["parsed_text"][source["char_start"]:source["char_end"]] == raw["lines"][0]["evidence"]
    empty = read_pdf((data / "empty-page.pdf").read_bytes(), lambda _: pytest.fail("scanned page must skip text extraction"))
    assert empty["parse_status"] == "NO_TEXT_LAYER" and empty["issues"][0]["code"] == "PDF_SCANNED_USE_SCREENSHOT"


def test_image_transcriber_schema_and_bad_box():
    client = MagicMock()
    transcript = {"lines": [{"text": "Untrusted text", "bbox": [0.1, 0.2, 0.8, 0.4]}]}
    client.responses.create.return_value = SimpleNamespace(output_text=json.dumps(transcript), output=[])
    transcriber = OpenAIImageTranscriber(client=client, model="vision-test")
    assert transcriber.transcribe(b"abc") == transcript
    request = client.responses.create.call_args.kwargs
    assert request["model"] == "vision-test" and request["text"]["format"]["name"] == "image_transcript_v1"
    assert request["input"][1]["content"][0]["image_url"].startswith("data:image/png;base64,")
    transcript["lines"][0]["bbox"] = [0.8, 0.4, 0.2, 0.9]
    client.responses.create.return_value.output_text = json.dumps(transcript)
    with pytest.raises(CarrierExtractionError) as error:
        transcriber.transcribe(b"abc")
    assert error.value.code == "SCHEMA_MISMATCH"


def test_synthetic_four_channel_reference():
    result = evaluate()
    assert result["case_count"] == 4 and result["case_accuracy"] == 1
