"""Bound and identify inbound document bytes before storage or parsing."""
from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePosixPath
import re
import warnings
from zipfile import BadZipFile, ZipFile

from defusedxml.ElementTree import iterparse
from defusedxml.common import DefusedXmlException
from pdfminer.pdfdocument import PDFDocument, PDFPasswordIncorrect
from pdfminer.pdfparser import PDFParser
from PIL import Image, ImageOps, UnidentifiedImageError

from sourcing.config import _bounded_int
from sourcing.exceptions import InvalidSourcingRequest


class FileRejected(InvalidSourcingRequest):
    def __init__(self, code):
        self.code = code
        super().__init__("Inbound document failed validation")


def max_file_bytes():
    return _bounded_int("CARGOAI_INBOUND_MAX_FILE_BYTES", 5 * 1024**2, 1, 5 * 1024**2)


def max_eml_bytes():
    return _bounded_int("CARGOAI_INBOUND_MAX_EML_BYTES", 10 * 1024**2, 1, 10 * 1024**2)


def check_document_count(n):
    if n > _bounded_int("CARGOAI_INBOUND_MAX_DOCUMENTS", 5, 1, 5):
        raise FileRejected("TOO_MANY_DOCUMENTS")


@dataclass(frozen=True)
class InspectedFile:
    kind: str
    sniffed_type: str
    content: bytes | None
    parse_status: str
    parse_error_code: str | None


def _xlsx(content):
    with ZipFile(BytesIO(content)) as archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        if "xl/workbook.xml" not in names:
            raise FileRejected("UNSUPPORTED_FILE_TYPE")
        if any(PurePosixPath(name.replace("\\", "/")).name.lower() == "vbaproject.bin" for name in names):
            raise FileRejected("MACRO_CONTAINER")
        if len(entries) > 2048 or len(set(names)) != len(entries):
            raise FileRejected("ARCHIVE_LIMIT")
        expanded = sum(e.file_size for e in entries)
        if expanded > 50 * 1024**2 or any(e.file_size > 100 * max(e.compress_size, 1) for e in entries):
            raise FileRejected("ARCHIVE_LIMIT")
        # All workbook XML passes through defusedxml even if openpyxl is configured to use lxml.
        for entry in entries:
            if entry.flag_bits & 1:
                raise FileRejected("ENCRYPTED_DOCUMENT")
            if entry.filename.lower().endswith((".xml", ".rels")):
                with archive.open(entry) as source:
                    for _, node in iterparse(source, events=("end",), forbid_dtd=True):
                        if entry.filename.startswith("xl/worksheets/") and node.tag.endswith("}c"):
                            ref = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", node.get("r", ""))
                            if ref is None or int(ref[2]) > 5000 or (len(ref[1]), ref[1]) > (2, "CV"):
                                raise FileRejected("TARIFF_GRID_LIMIT")
                        node.clear()


def _png(content):
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(content), formats=("JPEG", "PNG")) as image:
            if max(image.size) > 4096 or getattr(image, "n_frames", 1) != 1:
                raise FileRejected("IMAGE_SIZE_LIMIT")
            image.verify()
        with Image.open(BytesIO(content), formats=("JPEG", "PNG")) as image:
            corrected = ImageOps.exif_transpose(image)
            mode = "RGBA" if "A" in corrected.getbands() or "transparency" in corrected.info else "RGB"
            pixels = corrected.convert(mode)
            pixels.info.clear()
            output = BytesIO()
            pixels.save(output, format="PNG")
            result = output.getvalue()
            if len(result) > max_file_bytes():
                raise FileRejected("FILE_TOO_LARGE")
            return result


def inspect_file(content: bytes) -> InspectedFile:
    kind, mime = "UNSUPPORTED", "application/octet-stream"
    try:
        if len(content) > max_file_bytes():
            raise FileRejected("FILE_TOO_LARGE")
        if content.startswith(b"PK\x03\x04"):
            kind, mime = "XLSX", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            _xlsx(content)
        elif content.startswith(b"%PDF-"):
            kind, mime = "PDF", "application/pdf"
            from sourcing.pdf_limits import pdf_decode_budget  # imports FileRejected from this module
            with pdf_decode_budget():
                document = PDFDocument(PDFParser(BytesIO(content)))
            if document.encryption:
                raise FileRejected("ENCRYPTED_DOCUMENT")
        elif content.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
            kind, mime = "IMAGE", "image/png"
            content = _png(content)
        else:
            raise FileRejected("UNSUPPORTED_FILE_TYPE")
    except FileRejected as error:
        return InspectedFile("UNSUPPORTED" if error.code == "UNSUPPORTED_FILE_TYPE" else kind,
                             mime, None, "REJECTED", error.code)
    except PDFPasswordIncorrect:
        return InspectedFile(kind, mime, None, "REJECTED", "ENCRYPTED_DOCUMENT")
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        return InspectedFile(kind, mime, None, "REJECTED", "IMAGE_SIZE_LIMIT")
    except (BadZipFile, DefusedXmlException, UnidentifiedImageError, OSError, ValueError, SyntaxError,
            KeyError, RuntimeError):
        return InspectedFile(kind, mime, None, "REJECTED", "INVALID_DOCUMENT")
    except Exception:
        # pdfminer exposes several syntax and EOF exceptions unrelated to ValueError.
        return InspectedFile(kind, mime, None, "REJECTED", "INVALID_DOCUMENT")
    return InspectedFile(kind, mime, content, "PENDING", None)
