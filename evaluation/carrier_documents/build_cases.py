"""Build the small fictional workbook, text-layer PDFs and PNG used by document regression tests.

The optional --encrypted switch regenerates the password-protected derivative using pypdf.
"""
from io import BytesIO
from pathlib import Path
import sys

from openpyxl import Workbook
from PIL import Image, ImageDraw

CASES = Path(__file__).with_name("cases")


def make_pdf(text):
    # One page of synthetic ASCII text in a standard built-in font.
    stream = ("BT /F1 12 Tf 45 700 Td (" + text + ") Tj ET").encode("ascii")
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"]
    output = BytesIO(b"%PDF-1.4\n")
    output.seek(0, 2)
    offsets = [0]
    for n, obj in enumerate(objects, 1):
        offsets.append(output.tell())
        output.write(b"%d 0 obj\n" % n + obj + b"\nendobj\n")
    start = output.tell()
    output.write(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.write(b"%010d 00000 n \n" % offset)
    output.write(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start)
    return output.getvalue()


def main():
    CASES.mkdir(exist_ok=True)
    book = Workbook()
    sheet = book.active
    sheet.title = "Ocean"
    sheet.append(["POL", "POD", "40HQ", "Currency", "Valid from", "Valid until"])
    sheet.append(["Mersin", "Shanghai", 1175, "USD", "2026-11-09", "2026-12-09"])
    sheet.append(["Mersin", "Ningbo", 930, "USD", "2026-11-09", "2026-12-09"])
    book.save(CASES / "ocean-tariff.xlsx")
    (CASES / "paper-offer.pdf").write_bytes(make_pdf("Ocean freight USD 1160 per 40HC."))
    (CASES / "empty-page.pdf").write_bytes(make_pdf(""))
    if "--encrypted" in sys.argv:
        from pypdf import PdfWriter
        writer = PdfWriter(clone_from=CASES / "paper-offer.pdf")
        writer.encrypt("synthetic-fixture")
        writer.write(CASES / "protected-paper.pdf")
    image = Image.new("RGB", (480, 100), "white")
    ImageDraw.Draw(image).text((12, 37), "Ocean freight USD 1140 per 40HC.", fill="black")
    image.save(CASES / "chat-image.png")


if __name__ == "__main__":
    main()
