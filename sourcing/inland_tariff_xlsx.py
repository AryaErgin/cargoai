"""Read inland haulage tariff workbooks deterministically: Turkish headers, Decimal amounts, cell provenance.

No LLM here. Amounts come only from cell text through `parse_amount_text`, so an ambiguous `1.250` stays
unconfirmed (ACK) instead of being guessed. Rows that cannot be stored (unknown port, unreadable amount, ...)
are left out of `rows` and reported as BLOCKING issues with their cell reference.
"""
from decimal import Decimal
from hashlib import sha256
import json
import re
import unicodedata

from sqlalchemy import or_, select

from database.models import Location, LocationAlias
from database.repositories._scoped import require_tenant
from sourcing.amount_text import AMBIGUOUS, parse_amount_text
from sourcing.config import inland_tariff_max_rows
from sourcing.inbound_files import FileRejected, inspect_file
from sourcing.tariff_xlsx import _EQUIPMENT, workbook_grid
from sourcing.turkiye_tariff import header_token

_ROLES = {
    "place_col": {"YUKLEMEYERI", "TESLIMYERI", "YER", "LOKASYON", "MAHAL", "PLACE", "LOCATION"},
    "province_col": {"IL", "SEHIR", "PROVINCE", "CITY"},
    "district_col": {"ILCE", "DISTRICT"},
    "port_col": {"LIMAN", "LIMANI", "PORT", "POL", "POD", "YUKLEMELIMANI", "BOSALTMALIMANI", "CIKISLIMANI",
                 "VARISLIMANI"},
    "currency_col": {"DOVIZ", "DOVIZCINSI", "PARABIRIMI", "CURRENCY", "CCY", "CURR"},
}
_WEIGHT_PREFIXES = ("TONAJ", "AGIRLIK", "WEIGHT", "TONNAGE")
# ISO codes accepted in a currency column; TL/YTL/symbols are mapped, anything else (KDV, YOK, ...) is unreadable.
ISO_CURRENCIES = frozenset({"TRY", "USD", "EUR", "GBP", "CHF", "CNY", "JPY", "AED", "SAR", "RUB"})
_CURRENCIES = {**{code: code for code in ISO_CURRENCIES}, "TL": "TRY", "YTL": "TRY", "₺": "TRY", "€": "EUR", "$": "USD"}
_AFFIX = r"(TRY|YTL|TL|USD|EUR|₺|€|\$)"
_AFFIXED = re.compile(_AFFIX + r"?\s*([0-9][0-9.,' ]*?)\s*" + _AFFIX + "?")
_COLUMN = re.compile(r"[A-Z]{1,2}")
_COLUMN_ROLES = ("place_col", "province_col", "district_col", "port_col", "currency_col", "weight_col")
_WEIGHT_UNIT = re.compile(r"(?<![A-Z])(KG|TON|T)(?![A-Z])")
WEIGHT_MIN_KG, WEIGHT_MAX_KG = Decimal(100), Decimal(60000)
_NOT_OFFERED = {"-", "--", "—", "YOK", "N/A", "NA", "X"}
_TEXT_LIMITS = {"place_text": 255, "province": 100, "district": 100, "port_text": 255}
_KG_PER_TON = Decimal(1000)


def fold_place(text):
    """Turkish-folded, accent-free, lower-case words: `İstanbul / ÇATALCA` -> `istanbul catalca`."""
    plain = unicodedata.normalize("NFKD", (text or "").replace("ı", "i").replace("İ", "i").casefold())
    plain = "".join(char for char in plain if not unicodedata.combining(char))
    return " ".join(re.sub(r"[^0-9a-z]+", " ", plain).split())


def _issue(code, severity, **params):
    return {"code": code, "severity": severity, "params": params}


def currency_of(text):
    """ISO code for a currency cell or header suffix, or None when it is not a known currency."""
    return _CURRENCIES.get((text or "").strip().upper())


class _RowLimit(Exception):
    pass


def _equipment(token):
    for suffix, currency in (("", None), *_CURRENCIES.items()):
        if suffix and not token.endswith(suffix):
            continue
        code = _EQUIPMENT.get(token[:len(token) - len(suffix)] if suffix else token)
        if code:
            return code, currency
    return None, None


def _detect(grid):
    rows = list(grid.items())[:10]
    for index, (number, cells) in enumerate(rows):
        headers = dict(rows[index - 1][1]) if index and rows[index - 1][0] == number - 1 else {}
        headers.update({col: cell for col, cell in cells.items() if cell["text"]})  # two-row (merged) headers
        mapping = {"header_row": number, "place_col": None, "province_col": None, "district_col": None,
                   "port_col": None, "currency_col": None, "weight_col": None, "weight_unit": None,
                   "equipment_columns": []}
        for col, cell in sorted(headers.items(), key=lambda item: (len(item[0]), item[0])):
            token = header_token(cell["text"])
            role = next((name for name, tokens in _ROLES.items() if token in tokens), None)
            if role and not mapping[role]:
                mapping[role] = col
            elif token.startswith(_WEIGHT_PREFIXES) and not mapping["weight_col"]:
                # Unit only from an explicit unit after the label (`TONAJ (KG)`, `AĞIRLIK TON`), never `TONAJ` itself.
                unit = next((token[len(p):] for p in _WEIGHT_PREFIXES if token.startswith(p)), "")
                mapping["weight_col"] = col
                mapping["weight_unit"] = {"KG": "KG", "TON": "TON", "T": "TON"}.get(unit)
            else:
                code, currency = _equipment(token)
                if code and all(c["equipment"] != code for c in mapping["equipment_columns"]):
                    mapping["equipment_columns"].append({"equipment": code, "column": col, "currency": currency})
        if mapping["port_col"] and mapping["equipment_columns"] and (
                mapping["place_col"] or mapping["province_col"] or mapping["district_col"]):
            return mapping, [header_token(cell["text"]) for _, cell in sorted(
                headers.items(), key=lambda item: (len(item[0]), item[0]))]
    return None, None


def _weight(text, unit):
    """Return (upper bound kg | None for the open top band, band key, issue code)."""
    upper = text.upper()
    units = _WEIGHT_UNIT.findall(upper)
    unit = ("KG" if units[-1] == "KG" else "TON") if units else unit or "KG"
    numbers = re.findall(r"[0-9][0-9.,]*", text)
    if not numbers:
        return None, None, "WEIGHT_UNREADABLE"
    value = parse_amount_text(numbers[-1].rstrip(".,"))
    if not isinstance(value, Decimal):
        return None, None, "WEIGHT_AMBIGUOUS_FORMAT" if value == AMBIGUOUS else "WEIGHT_UNREADABLE"
    kg = (value * _KG_PER_TON if unit == "TON" else value).quantize(Decimal("0.001"))
    if not WEIGHT_MIN_KG <= kg <= WEIGHT_MAX_KG:
        return None, None, "WEIGHT_IMPLAUSIBLE"
    # "20 TON ÜZERİ" / "> 20" / "20+" is the open top band: no upper bound, keyed separately.
    folded = header_token(text)
    open_top = any(mark in upper for mark in (">", "+")) or any(word in folded for word in ("UZERI", "USTU", "OVER"))
    return (None if open_top else kg), ("+" if open_top else "") + format(kg.normalize(), "f"), None


def _amount(text):
    """Return (amount | AMBIGUOUS | INVALID, affixed currency)."""
    match = _AFFIXED.fullmatch(text.strip().upper())
    if not match or (match[1] and match[3] and _CURRENCIES[match[1]] != _CURRENCIES[match[3]]):
        return "AMOUNT_INVALID", None
    affix = match[1] or match[3]
    return parse_amount_text(match[2]), _CURRENCIES[affix] if affix else None


def _row_key(place_key, port_location_id, equipment, band):
    return sha256("\x1f".join((place_key, str(port_location_id), equipment, band or "")).encode("utf-8")).hexdigest()


def _valid_mapping(mapping, grid):
    """A supplied mapping (previous version, operator, LLM) normalized, or None if any part is invalid."""
    if not isinstance(mapping, dict) or set(mapping) - {"header_row", "weight_unit", "equipment_columns", *_COLUMN_ROLES}:
        return None
    columns = {col: mapping.get(col) for col in _COLUMN_ROLES}
    equipment = mapping.get("equipment_columns")
    header_row = mapping.get("header_row")
    if (type(header_row) is not int or header_row not in grid or mapping.get("weight_unit") not in (None, "KG", "TON")
            or any(v is not None and not (isinstance(v, str) and _COLUMN.fullmatch(v)) for v in columns.values())
            or not columns["port_col"] or not (columns["place_col"] or columns["province_col"] or columns["district_col"])
            or not isinstance(equipment, list) or not equipment):
        return None
    normalized = []
    for item in equipment:
        if (not isinstance(item, dict) or set(item) - {"equipment", "column", "currency"}
                or item.get("equipment") not in set(_EQUIPMENT.values())
                or not (isinstance(item.get("column"), str) and _COLUMN.fullmatch(item["column"]))
                or (item.get("currency") is not None and item.get("currency") not in ISO_CURRENCIES)):
            return None
        normalized.append({"equipment": item["equipment"], "column": item["column"], "currency": item.get("currency")})
    return {"header_row": header_row, **columns, "weight_unit": mapping.get("weight_unit"), "equipment_columns": normalized}


def read_inland_tariff(content, *, resolve_port, default_currency=None, basis="PER_CONTAINER", mappings=None):
    """Pure reader. `resolve_port(text)` returns the matching port location ids (see `port_resolver`).

    Returns rows (exact Decimals, equipment codes, cell refs), issues, the column mapping per sheet and a
    header fingerprint that identifies the layout for mapping reuse.
    """
    inspected = inspect_file(content)
    if inspected.parse_status == "REJECTED":
        raise FileRejected(inspected.parse_error_code)
    if inspected.kind != "XLSX":
        raise FileRejected("UNSUPPORTED_FILE_TYPE")
    try:
        sheets = workbook_grid(content)
    except FileRejected:
        raise
    except Exception:  # openpyxl raises many unrelated types for damaged workbooks
        raise FileRejected("INVALID_DOCUMENT") from None
    if default_currency is not None and default_currency not in ISO_CURRENCIES:
        raise ValueError("default_currency must be a supported ISO currency code")
    result = {"rows": [], "issues": [], "column_mapping": {}, "sheet_count": len(sheets),
              "sheets": [name for name, grid in sheets.items() if grid],
              "mapping_source": None, "header_fingerprint": None}
    fingerprint, seen, ports, sources = [], {}, {}, set()
    limit = inland_tariff_max_rows()
    for name, grid in sheets.items():
        if not grid:
            continue
        detected, headers = _detect(grid)
        # The fingerprint never depends on a supplied mapping, so the same layout always gives the same value.
        fingerprint.append(headers or [header_token(cell["text"]) for cell in next(iter(grid.values())).values()])
        mapping = None
        if mappings and name in mappings:
            mapping = _valid_mapping(mappings[name], grid)
            if mapping is None:
                result["issues"].append(_issue("INVALID_COLUMN_MAPPING", "BLOCKING", sheet=name))
                continue
            sources.add("SUPPLIED")
        elif detected:
            mapping = detected
            sources.add("HEADER_SYNONYMS")
        if not mapping:
            result["issues"].append(_issue("TARIFF_HEADERS_UNRESOLVED", "ACK", sheet=name))
            continue
        result["column_mapping"][name] = mapping
        try:
            for number, cells in grid.items():
                if number > mapping["header_row"]:
                    _read_row(result, name, number, cells, mapping, resolve_port, ports, seen,
                              default_currency=default_currency, basis=basis, limit=limit)
        except _RowLimit:
            result["issues"].append(_issue("TARIFF_ROW_LIMIT", "BLOCKING", sheet=name, row=number, limit=limit))
            break
    # SUPPLIED: every mapped sheet used a caller mapping (the service records PREVIOUS_VERSION/MANUAL/LLM).
    result["mapping_source"] = "MIXED" if len(sources) > 1 else next(iter(sources), None)
    if not result["column_mapping"]:
        result["issues"].append(_issue("TARIFF_NO_READABLE_SHEET", "BLOCKING"))
    elif not result["rows"]:
        result["issues"].append(_issue("TARIFF_NO_ROWS", "BLOCKING"))
    result["header_fingerprint"] = sha256(json.dumps(fingerprint).encode("utf-8")).hexdigest()
    return result


def _read_row(result, sheet, number, cells, mapping, resolve_port, ports, seen, *, default_currency, basis, limit):
    def text(role):
        return cells.get(mapping[role], {}).get("text", "") if mapping.get(role) else ""

    def block(code, **params):
        result["issues"].append(_issue(code, "BLOCKING", sheet=sheet, row=number, **params))

    place, province, district, port = text("place_col"), text("province_col"), text("district_col"), text("port_col")
    priced = [(c, cells[c["column"]]) for c in mapping["equipment_columns"] if c["column"] in cells]
    if not (place or province or district or port) and not any(cell["text"] for _, cell in priced):
        return  # blank or decorative row
    fields = {"place_text": place or ", ".join(part for part in (district, province) if part),
              "province": province or None, "district": district or None, "port_text": port}
    if not fields["place_text"]:
        return block("TARIFF_PLACE_MISSING")
    if not port:
        return block("TARIFF_PORT_MISSING")
    if any(len(fields[key] or "") > limit for key, limit in _TEXT_LIMITS.items()):
        return block("TARIFF_TEXT_TOO_LONG")
    if port not in ports:
        ports[port] = sorted(set(resolve_port(port)), key=str)
    if len(ports[port]) != 1:
        return block("UNKNOWN_PORT" if not ports[port] else "AMBIGUOUS_PORT", port=port[:80])
    weight_text, weight_max, band = text("weight_col"), None, None
    if weight_text:
        weight_max, band, problem = _weight(weight_text, mapping.get("weight_unit"))
        if problem:
            return block(problem, cell=cells[mapping["weight_col"]]["ref"])
    row_currency = None
    if text("currency_col"):
        row_currency = currency_of(text("currency_col"))
        if row_currency is None:
            return block("CURRENCY_UNREADABLE", cell=cells[mapping["currency_col"]]["ref"])
    place_key = fold_place(" ".join(part for part in (place, district, province) if part))[:255]
    for column, cell in priced:
        issues = []
        if cell["issue"]:
            issue = _issue(cell["issue"], "BLOCKING" if not cell["text"] else "ACK", sheet=sheet, cell=cell["ref"])
            if not cell["text"]:
                result["issues"].append(issue)
                continue
            issues.append(issue)
        if not cell["text"] or cell["text"].strip().upper() in _NOT_OFFERED:
            continue
        amount, affixed = _amount(cell["text"])
        if amount != AMBIGUOUS and not isinstance(amount, Decimal):
            result["issues"].append(_issue("TARIFF_AMOUNT_UNREADABLE", "BLOCKING", sheet=sheet, cell=cell["ref"]))
            continue
        stated = {code for code in (row_currency, column.get("currency"), affixed) if code}
        if len(stated) > 1:  # currency column, header and cell must agree; none of them silently wins
            result["issues"].append(_issue("CURRENCY_CONFLICT", "BLOCKING", sheet=sheet, cell=cell["ref"],
                                           currencies=sorted(stated)))
            continue
        currency = next(iter(stated), None) or default_currency
        if not currency:
            result["issues"].append(_issue("CURRENCY_MISSING", "BLOCKING", sheet=sheet, cell=cell["ref"]))
            continue
        if amount == AMBIGUOUS:
            issues.append(_issue(AMBIGUOUS, "ACK", sheet=sheet, cell=cell["ref"]))
        key = _row_key(place_key, ports[port][0], column["equipment"], band)
        if key in seen:
            result["issues"].append(_issue("DUPLICATE_TARIFF_ROW", "BLOCKING", sheet=sheet, cell=cell["ref"],
                                           first_cell=seen[key]))
            continue
        if len(result["rows"]) >= limit:
            raise _RowLimit
        seen[key] = cell["ref"]
        result["issues"].extend(issues)
        result["rows"].append({**fields, "row_key": key, "place_key": place_key, "port_location_id": ports[port][0],
                               "equipment": column["equipment"], "weight_max_kg": weight_max, "weight_band": band,
                               "amount": amount if isinstance(amount, Decimal) else None,
                               "amount_text": cell["text"][:50], "currency": currency, "basis": basis,
                               "sheet_name": sheet[:100], "cell_ref": cell["ref"], "row_issues": issues})


def port_resolver(session, tenant_id):
    """Folded port names, UN/LOCODEs and visible aliases (incl. the installed Türkiye reference) -> ids.

    A tenant's private alias overrides a shared one with the same folded spelling, like `resolve_location_aliases`.
    """
    require_tenant(tenant_id)
    shared, private = {}, {}
    for location_id, *names in session.execute(select(Location.id, Location.name, Location.un_locode, Location.code)
                                               .where(Location.location_type == "PORT")):
        for name in names:
            if name:
                shared.setdefault(fold_place(name), set()).add(location_id)
    for alias, location_id, owner in session.execute(
            select(LocationAlias.alias, LocationAlias.location_id, LocationAlias.tenant_id)
            .join(Location, Location.id == LocationAlias.location_id)
            .where(Location.location_type == "PORT",
                   or_(LocationAlias.tenant_id == tenant_id, LocationAlias.tenant_id.is_(None)))):
        (private if owner == tenant_id else shared).setdefault(fold_place(alias), set()).add(location_id)
    table = {**shared, **private}

    def resolve(text):
        folded = fold_place(text)
        for candidate in (folded, re.sub(r"\s+(limani|liman|port|terminal)$", "", folded)):
            if candidate in table:
                return sorted(table[candidate], key=str)
        return []
    return resolve
