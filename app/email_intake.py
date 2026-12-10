"""Decode a bounded .eml message without processing attachments."""
from collections import deque
from datetime import timezone
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from hashlib import sha256
import re

MAX_EMAIL_BYTES = 1_000_000
# Python's structured header parser is superlinear in the header length: a 190 KB Subject or References
# value takes seconds and a 10 MB one hours. Headers are checked raw before any parsed access.
MAX_HEADER_CHARS = 16_384
MAX_TOTAL_HEADER_CHARS = 262_144
_UNPARSED_HEADERS = {"references"}  # read raw with a regex, never through the structured parser


def _parse(raw: bytes):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    total = 0
    for part in message.walk():
        for name, value in part.raw_items():
            if name.lower() in _UNPARSED_HEADERS:
                continue
            total += len(value)
            if len(value) > MAX_HEADER_CHARS or total > MAX_TOTAL_HEADER_CHARS:
                raise ValueError("Email has an oversized header.")
    return message


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"p", "div", "br", "li", "tr"} and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1
        if tag in {"p", "div", "li", "tr"} and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def decode_email(raw: bytes) -> dict:
    if not raw or len(raw) > MAX_EMAIL_BYTES:
        raise ValueError("Email must be nonempty and at most 1 MB.")
    message = _parse(raw)
    return _decoded(message)


def _decoded(message, *, allow_attachment_only=False):
    if not any(message.get(key) for key in ("From", "Subject", "To")):
        raise ValueError("Upload a valid .eml email with message headers.")
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None and allow_attachment_only and next(message.iter_attachments(), None) is not None:
        return {"subject": str(message.get("Subject", "")), "sender": str(message.get("From", "")),
                "text": f"Subject: {message.get('Subject', '')}\n\n",
                "attachments_ignored": sum(1 for _ in message.iter_attachments())}
    if part is None or part.get_content_disposition() == "attachment":
        raise ValueError("Email has no readable text body.")
    body = part.get_content()
    if not isinstance(body, str):
        raise ValueError("Email has no readable text body.")
    if part.get_content_type() == "text/html":
        parser = VisibleText()
        parser.feed(body)
        body = "".join(parser.parts)
    subject = str(message.get("Subject", ""))
    text = f"Subject: {subject}\n\n{body.strip()}"
    if not body.strip() and not (allow_attachment_only and next(message.iter_attachments(), None) is not None):
        raise ValueError("Email has an empty body.")
    if len(text) > 20_000:
        raise ValueError("Email text must be at most 20,000 characters.")
    return {"subject": subject, "sender": str(message.get("From", "")), "text": text,
            "attachments_ignored": sum(1 for _ in message.iter_attachments())}


_MESSAGE_ID = re.compile(r"<[^<>\s@]+@[^<>\s@]+>")


def _single_message_id(headers, name):
    values = headers.get_all(name, [])
    if len(values) == 1:
        value = str(values[0]).strip()
        if len(value) <= 998 and _MESSAGE_ID.fullmatch(value):
            return value
    return None


def decode_email_envelope(raw: bytes, *, max_bytes=MAX_EMAIL_BYTES, include_attachments=False) -> dict:
    """Decode a carrier reply. The public mail decoder keeps its original four fields."""
    if not raw or len(raw) > max_bytes:
        raise ValueError("Email exceeds the configured size limit or is empty")
    headers = _parse(raw)
    decoded = _decoded(headers, allow_attachment_only=include_attachments)
    attachments = []
    if include_attachments:
        from sourcing.inbound_files import check_document_count
        check_document_count(decoded["attachments_ignored"])
        for part in headers.iter_attachments():
            attachments.append((part.get_filename(), part.get_payload(decode=True) or b""))
    senders = headers.get_all("From", [])
    address = display_name = None
    if len(senders) == 1 and not senders[0].defects and len(senders[0].addresses) == 1:
        sender = senders[0].addresses[0]
        if (sender.username and sender.domain and len(sender.addr_spec) <= 320
                and all(group.display_name is None for group in senders[0].groups)):
            address = sender.addr_spec.lower()
            display_name = sender.display_name[:255] or None
    dates = headers.get_all("Date", [])
    date = dates[0].datetime if len(dates) == 1 and not dates[0].defects else None
    references = deque((match.group() for name, value in headers.raw_items() if name.lower() == "references"
                        for match in _MESSAGE_ID.finditer(value) if len(match.group()) <= 998), maxlen=50)
    return {**decoded, "body": decoded["text"].removeprefix(f"Subject: {decoded['subject']}\n\n"),
            "message_id": _single_message_id(headers, "Message-ID"),
            "in_reply_to": _single_message_id(headers, "In-Reply-To"), "references": list(references),
            "from_address": address, "from_display_name": display_name,
            "date_header": date.astimezone(timezone.utc) if date and date.tzinfo else None,
            "checksum": sha256(raw).hexdigest(), "attachments": attachments}
