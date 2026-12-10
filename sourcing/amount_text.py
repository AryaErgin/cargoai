"""Parse bounded freight amounts without selecting a locale on the operator's behalf."""
from decimal import Decimal
import re

INVALID = "AMOUNT_INVALID"
AMBIGUOUS = "AMBIGUOUS_NUMBER_FORMAT"


def parse_amount_text(text):
    if not isinstance(text, str) or len(text) > 50 or not re.fullmatch(r"[0-9][0-9.,' ]*", text):
        return INVALID
    separators = [ch for ch in text if not ch.isdigit()]
    decimal_mark = None
    punctuation = [ch for ch in separators if ch in ".,"]
    if punctuation:
        last = punctuation[-1]
        if len(set(punctuation)) == 2 or (len(punctuation) == 1 and len(separators) > 1):
            decimal_mark = last
        elif len(punctuation) == 1:
            if len(text.rsplit(last, 1)[1]) == 3:
                return AMBIGUOUS
            decimal_mark = last
    integer, fraction = text, None
    if decimal_mark:
        integer, fraction = text.rsplit(decimal_mark, 1)
        if not fraction.isdigit() or decimal_mark in integer:
            return AMBIGUOUS
        if len(fraction) > 6:
            return INVALID
    grouping = set(ch for ch in integer if not ch.isdigit())
    if grouping:
        if len(grouping) != 1:
            return AMBIGUOUS
        groups = integer.split(grouping.pop())
        if not 1 <= len(groups[0]) <= 3 or any(len(group) != 3 for group in groups[1:]):
            return AMBIGUOUS
        integer = "".join(groups)
    if len(integer.lstrip("0")) > 12:
        return INVALID
    amount = Decimal(integer + ("." + fraction if fraction else ""))
    return amount if amount > 0 else INVALID
