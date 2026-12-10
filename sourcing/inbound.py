"""Normalize manually pasted carrier mail for matching and tenant-scoped deduplication."""
from email.errors import HeaderParseError
from email.headerregistry import Address
from hashlib import sha256
import re
import unicodedata


def normalize_pasted(text, subject=None, from_address=None):
    if not isinstance(text, str) or len(text) > 20_000 or not text.strip() or "\0" in text:
        raise ValueError("Pasted text must be nonempty, without NUL, and at most 20,000 characters")
    body = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    body = "\n".join(line.rstrip() for line in body.split("\n")).rstrip("\n")
    if subject is not None:
        if not isinstance(subject, str) or len(subject) > 998 or any(ch in subject for ch in "\0\r\n"):
            raise ValueError("Subject must be a single line of at most 998 characters")
        subject = unicodedata.normalize("NFC", subject).strip() or None
    if from_address is not None:
        if not isinstance(from_address, str) or len(from_address) > 320 or not from_address.isprintable():
            raise ValueError("Invalid sender address")
        try:
            sender = Address(addr_spec=unicodedata.normalize("NFC", from_address).strip())
        except (ValueError, HeaderParseError, IndexError):
            raise ValueError("Invalid sender address") from None
        if not sender.domain or not sender.username:
            raise ValueError("Invalid sender address")
        from_address = sender.addr_spec.lower()
    payload = "\0".join(("pasted-v1", subject or "", from_address or "", body))
    return {"subject": subject, "body": body, "from_address": from_address, "message_id": None,
            "in_reply_to": None, "references": [], "attachments_ignored": 0,
            "checksum": sha256(payload.encode("utf-8")).hexdigest()}


_CHAT_PREFIX = re.compile(
    r"^\s*\[?\d{1,4}[./-]\d{1,2}[./-]\d{1,4},?\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AP]M)?"
    r"(?:\]\s*|\s+[-–]\s+)[^:\n]{1,100}:\s*", re.IGNORECASE | re.MULTILINE)


def normalize_chat(text):
    envelope = normalize_pasted(text)
    envelope["reply_text"] = _CHAT_PREFIX.sub("", envelope["body"])
    envelope["checksum"] = sha256(("chat-v1\0" + envelope["body"]).encode()).hexdigest()
    return envelope
