"""Match quoted port names and LOCODEs at word boundaries."""
import re
import unicodedata


def _fold(text):
    normalized = unicodedata.normalize("NFKD", text.casefold().replace("ı", "i"))
    return " ".join("".join(ch for ch in normalized if not unicodedata.combining(ch)).split())


def text_matches_location(text, names):
    quoted = _fold(text)
    return any(re.search(r"(?<!\w)" + re.escape(_fold(name)) + r"(?!\w)", quoted) for name in names if name.strip())
