"""Extract PDF text in page order and locate evidence using text-layer coordinates."""
from io import BytesIO
import re

import pdfplumber
from pdfplumber.utils.exceptions import PdfminerException

from sourcing.inbound_files import FileRejected
from sourcing.llm_budget import LlmBudgetExhausted, LlmLimitReached, limit_issue
from sourcing.pdf_limits import pdf_decode_budget


def read_pdf(content, extract):
    try:
        return _read_pdf(content, extract)
    except PdfminerException as error:
        # pdfplumber wraps errors raised inside pdfminer, including the decode-budget rejection.
        if error.args and isinstance(error.args[0], FileRejected):
            raise error.args[0] from None
        raise


def _read_pdf(content, extract):
    pages, blocks, sources, issues = [], [], [], []
    limit, skipped = None, []
    with pdf_decode_budget(), pdfplumber.open(BytesIO(content)) as pdf:
        if len(pdf.pages) > 100:
            raise FileRejected("PDF_PAGE_LIMIT")
        for page in pdf.pages:
            try:
                text = page.extract_text() or ""
                if len(text) > 20_000:
                    raise FileRejected("PDF_TEXT_LIMIT")
                pages.append(text)
                if len("".join(text.split())) < 20:
                    issues.append({"code": "PDF_SCANNED_USE_SCREENSHOT", "severity": "ACK",
                                   "line_id": None, "params": {"page": page.page_number}})
                    continue
                if limit:
                    skipped.append(page.page_number)
                    continue
                try:
                    block = extract(text)
                except LlmBudgetExhausted:
                    raise  # the document stays pending and can be parsed again tomorrow
                except LlmLimitReached as error:
                    limit = error
                    skipped.append(page.page_number)
                    continue
                blocks.append(block)
                for line in block.lines:
                    evidence = line.evidence.split()
                    pattern = r"\s+".join(re.escape(word) for word in evidence)
                    hits = page.search(pattern, case=True, return_chars=False) if pattern else []
                    source = {"source_kind": "PDF_TEXT", "page_no": page.page_number, "locator": "NOT_FOUND"}
                    found = re.search(pattern, text) if pattern else None
                    if found and len(hits) == 1:
                        hit = hits[0]
                        source.update(locator="EXACT", char_start=found.start(), char_end=found.end(),
                                      bbox=[hit["x0"], hit["top"], hit["x1"], hit["bottom"]])
                    sources.append(source)
            finally:
                page.close()
    if not pages:
        raise FileRejected("EMPTY_DOCUMENT")
    if limit:
        if not blocks:
            raise limit
        # Pages past the limit were not read: the operator must check them by hand before approval.
        issues.append(limit_issue(limit, skipped_pages=skipped[:20], skipped_count=len(skipped)))
    return {"page_count": len(pages), "parsed_text": "\f".join(pages), "blocks": blocks,
            "sources": sources, "issues": issues,
            "parse_status": "PARSED" if blocks else "NO_TEXT_LAYER"}
