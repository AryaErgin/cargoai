"""Detect the first quoted mail boundary before extracting prices from a reply."""
import re


_GMAIL_EN = re.compile(r"^On\s.+\bwrote:\s*$", re.IGNORECASE)
_GMAIL_TR = re.compile(r"\btarihinde\b.+\bşunu yazdı:\s*$", re.IGNORECASE)
_OUTLOOK_FROM = re.compile(r"^(?:From|Gönderen|Kimden):", re.IGNORECASE)
_OUTLOOK_SENT = re.compile(r"^(?:Sent|Date|Gönderildi|Gönderme Tarihi|Tarih):", re.IGNORECASE)
_OUTLOOK_SUBJECT = re.compile(r"^(?:Subject|Konu):", re.IGNORECASE)
_OUTLOOK_OTHER = re.compile(r"^(?:To|Kime|Cc|Bilgi):", re.IGNORECASE)


def _outlook_block(lines, start):
    seen_sent = False
    for raw_line in lines[start + 1:start + 12]:
        line = raw_line.strip()
        if _OUTLOOK_SENT.match(line):
            seen_sent = True
        elif _OUTLOOK_SUBJECT.match(line):
            return seen_sent
        elif line and not _OUTLOOK_OTHER.match(line):
            break
    return False


def strip_quoted(body: str) -> tuple[str, list[str]]:
    lines = body.splitlines(keepends=True)
    for index, raw_line in enumerate(lines):
        line = raw_line.strip()
        if (line.startswith((">", "--- CargoAI reference:")) or line.lower() == "-----original message-----"
                or _GMAIL_EN.match(line) or _GMAIL_TR.search(line)
                or (_OUTLOOK_FROM.match(line) and _outlook_block(lines, index))):
            reply = "".join(lines[:index]).strip()
            if len("".join(reply.split())) < 20:
                return body, ["QUOTED_TEXT_NOT_STRIPPED"]
            return reply, []
    return body, []
