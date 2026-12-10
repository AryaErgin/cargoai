"""Structural validation of an explicitly supplied Turkish tariff identifier."""
import re


_CODE = re.compile(r"(?:[0-9]{12}|[0-9]{4}(?:\.[0-9]{2}){4})")
_LABEL = re.compile(r"(?<!\w)G\.?T\.?[İIıi]\.?P\.?(?:\s+(?:kodu|code|no(?:su)?))?\s*[:=#-]?\s*", re.IGNORECASE)
_TOKEN = re.compile(r"[0-9]+(?:[.][0-9]+)*")


def normalize_gtip(value):
    if not isinstance(value, str) or not _CODE.fullmatch(value.strip()):
        raise ValueError("GTİP must be twelve ASCII digits or use the 4.2.2.2.2 grouping")
    return value.strip().replace(".", "")


def explicit_gtip(text):
    """Return one unambiguous source value; HS labels and product descriptions are not GTİP evidence."""
    codes = set()
    for label in _LABEL.finditer(text):
        token = _TOKEN.match(text, label.end())
        if not token or re.match(r"[\w/-]", text[token.end():]):
            return None
        if re.match(r"\s*(?:/|,|;|or\b|veya\b|ve\b|and\b)\s*[0-9]{4}", text[token.end():], re.IGNORECASE):
            return None
        try:
            codes.add(normalize_gtip(token.group()))
        except ValueError:
            return None
    return codes.pop() if len(codes) == 1 else None
