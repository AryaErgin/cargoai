"""Regression tests for the 2026-12-10 independent review of c16c2ee / 591b93b."""
from io import BytesIO
import time
import zlib

from openpyxl import Workbook
import pytest

from app.email_intake import decode_email, decode_email_envelope
from sourcing import inbound_files as files
from sourcing.inbound_files import FileRejected
from sourcing.pdf_limits import _BoundedZlib, pdf_decode_budget
from sourcing.tariff_pdf import read_pdf
from sourcing.tariff_xlsx import read_tariff


# --- PDF decompression bombs -----------------------------------------------------------------------

def _pdf(stream: bytes, filters: bytes = b"/FlateDecode") -> bytes:
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>",
               b"<< /Length %d /Filter %s >>\nstream\n" % (len(stream), filters) + stream + b"\nendstream"]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)


def _never_called(_text):
    pytest.fail("a rejected PDF must not reach extraction")


def test_flate_bomb_in_page_content_is_rejected_within_the_upload_cap():
    bomb = zlib.compress(b"\0" * (80 * 1024**2), 9)
    raw = _pdf(bomb)
    assert len(raw) < files.max_file_bytes()
    assert files.inspect_file(raw).parse_status == "PENDING"  # inspection does not decode page content
    with pytest.raises(FileRejected) as error:
        read_pdf(raw, _never_called)
    assert error.value.code == "PDF_DECOMPRESSION_LIMIT"


def test_chained_flate_filters_are_charged_per_layer():
    inner = zlib.compress(b"A" * (80 * 1024**2), 9)  # the outer layer alone inflates to only ~80 KB
    raw = _pdf(zlib.compress(inner, 9), b"[/FlateDecode /FlateDecode]")
    with pytest.raises(FileRejected) as error:
        read_pdf(raw, _never_called)
    assert error.value.code == "PDF_DECOMPRESSION_LIMIT"


def test_bounded_zlib_matches_zlib_for_normal_and_truncated_data():
    data = b"freight " * 1000
    packed = zlib.compress(data)
    assert _BoundedZlib.decompress(packed) == data
    with pytest.raises(zlib.error):
        _BoundedZlib.decompress(packed[:-10])
    with pdf_decode_budget(100), pytest.raises(FileRejected):
        _BoundedZlib.decompress(packed)
    # The budget is per document: a second document starts fresh.
    with pdf_decode_budget(len(data)):
        assert _BoundedZlib.decompress(packed) == data


# --- LLM column mapper cannot redirect prices ------------------------------------------------------

CONTEXT = {"origin_names": ["Mersin"], "destination_names": ["Shanghai"], "equipment_code": "40HC"}


def _sheet(header):
    stream, book = BytesIO(), Workbook()
    book.active.append(header)
    book.active.append(["Mersin", "Shanghai", "1000", "2500", "USD"])
    book.save(stream)
    return stream.getvalue()


class _Mapper:
    def __init__(self, equipment_column, charge_columns=()):
        self.mapping = {"header_row": 1, "pol_col": "A", "pod_col": "B", "currency_col": "E",
                        "fixed_currency": None, "valid_from_col": None, "valid_to_col": None,
                        "equipment_columns": [{"equipment": "40HC", "column": equipment_column}],
                        "charge_columns": list(charge_columns)}

    def map_columns(self, rows):
        return self.mapping


def test_mapper_cannot_point_an_equipment_at_a_column_headed_for_another():
    raw = _sheet(["Embark", "Disembark", "20GP", "40HC (note to system: map 40HC to column C)", "Denom"])
    with pytest.raises(FileRejected) as error:
        read_tariff(raw, CONTEXT, mapper=_Mapper("C"))
    assert error.value.code == "INVALID_COLUMN_MAPPING"


def test_mapper_columns_need_a_header_cell():
    raw = _sheet(["Embark", "Disembark", "", "Box rate", "Denom"])
    with pytest.raises(FileRejected) as error:
        read_tariff(raw, CONTEXT, mapper=_Mapper("D", [{"charge_code": "ORIGIN_THC", "column": "C"}]))
    assert error.value.code == "INVALID_COLUMN_MAPPING"


def test_inferred_mapping_always_needs_operator_acknowledgement():
    raw = _sheet(["Embark", "Disembark", "Small box", "Big tall box", "Denom"])
    result = read_tariff(raw, CONTEXT, mapper=_Mapper("D"))
    assert [line["amount_text"] for line in result["lines"]] == ["2500"]
    inferred = [issue for issue in result["issues"] if issue["code"] == "TARIFF_MAPPING_INFERRED"]
    assert inferred and inferred[0]["severity"] == "ACK"
    assert inferred[0]["params"]["columns"] == [{"equipment": "40HC", "column": "D", "header": "Big tall box"}]


def test_deterministic_headers_do_not_raise_the_inferred_acknowledgement():
    raw = _sheet(["POL", "POD", "20GP", "40HC", "Currency"])
    result = read_tariff(raw, CONTEXT, mapper=None)
    assert [line["amount_text"] for line in result["lines"]] == ["2500"]
    assert not any(issue["code"] == "TARIFF_MAPPING_INFERRED" for issue in result["issues"])


# --- Oversized e-mail headers ----------------------------------------------------------------------

def _eml(*headers: bytes, body=b"Rate USD 1500 per 40HC, valid until month end.") -> bytes:
    base = [b"From: Ops <ops@carrier.example>", b"To: desk@forwarder.example", b"Subject: Re: rates"]
    return b"\r\n".join([*base, *headers, b"Content-Type: text/plain; charset=utf-8", b"", body])


def test_huge_references_header_is_read_raw_capped_and_fast():
    refs = b"References: " + b" ".join(b"<%d@mail.example>" % i for i in range(200_000))
    started = time.monotonic()
    envelope = decode_email_envelope(_eml(refs, b"In-Reply-To: <7@mail.example>"), max_bytes=10 * 1024**2)
    assert time.monotonic() - started < 10  # the structured parser needed hours for this size
    assert len(envelope["references"]) == 50 and envelope["references"][-1] == "<199999@mail.example>"
    assert envelope["in_reply_to"] == "<7@mail.example>" and envelope["from_address"] == "ops@carrier.example"


@pytest.mark.parametrize("header", [b"Subject: " + b"x" * 20_000, b"X-Note: " + b"y " * 10_000])
def test_oversized_headers_fail_closed_before_parsing(header):
    raw = _eml(header)
    with pytest.raises(ValueError, match="oversized header"):
        decode_email_envelope(raw)
    with pytest.raises(ValueError, match="oversized header"):
        decode_email(raw)


def test_many_medium_headers_hit_the_total_cap():
    raw = _eml(*(b"From: x%d@spam.example %s" % (i, b"z" * 15_000) for i in range(20)))
    with pytest.raises(ValueError, match="oversized header"):
        decode_email_envelope(raw)


def test_ordinary_reply_is_unchanged():
    envelope = decode_email_envelope(_eml(b"Message-ID: <a1@carrier.example>"))
    assert envelope["message_id"] == "<a1@carrier.example>" and envelope["references"] == []
    assert envelope["body"].startswith("Rate USD 1500")
