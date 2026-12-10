"""Read bounded workbook cells and select the requested lane and equipment deterministically."""
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
import re

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, coordinate_to_tuple, get_column_letter

from sourcing.charge_components import CHARGE_COMPONENTS, DEFAULT_COMPONENT
from sourcing.inbound_files import FileRejected
from sourcing.llm_budget import LlmBudgetExhausted, LlmLimitReached, limit_issue
from sourcing.lane_check import text_matches_location
from sourcing.tariff_mapping import TariffMapping
from sourcing.turkiye_tariff import FIELDS as TURKISH_FIELDS, currency_code, header_token, local_charge

_EQUIPMENT = {"20": "20GP", "20GP": "20GP", "20DC": "20GP", "20FT": "20GP",
              "40": "40GP", "40GP": "40GP", "40DC": "40GP", "40FT": "40GP",
              "40HC": "40HC", "40HQ": "40HC", "40HIGHCUBE": "40HC"}
_FIELDS = {"POL": "pol_col", "ORIGIN": "pol_col", "PORTOFLOADING": "pol_col", "LOADPORT": "pol_col",
           "POD": "pod_col", "DESTINATION": "pod_col", "PORTOFDISCHARGE": "pod_col", "DISCHARGEPORT": "pod_col",
           "CURRENCY": "currency_col", "CCY": "currency_col", "CURR": "currency_col",
           "VALIDFROM": "valid_from_col", "VALIDUNTIL": "valid_to_col", "VALIDTO": "valid_to_col",
           "EXPIRY": "valid_to_col"}
_CHARGES = {code.replace("_", ""): code for code in CHARGE_COMPONENTS if code != "OCEAN_FREIGHT"}


def _cell_text(value):
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return format(Decimal(str(value)), "f")
    return str(value).strip()


def workbook_grid(content):
    formulas = load_workbook(BytesIO(content), data_only=False, read_only=True, keep_links=False)
    try:
        values = load_workbook(BytesIO(content), data_only=True, read_only=True, keep_links=False)
        try:
            if len(values.sheetnames) > 20:
                raise FileRejected("TARIFF_SHEET_LIMIT")
            sheets = {}
            for ws in values.worksheets:
                formula_ws = formulas[ws.title]
                if (ws.max_row or 0) > 5000 or (ws.max_column or 0) > 100:
                    raise FileRejected("TARIFF_GRID_LIMIT")
                ws.reset_dimensions()
                formula_ws.reset_dimensions()
                grid = {}
                for number, (row, expressions) in enumerate(zip(ws.rows, formula_ws.rows), 1):
                    if number > 5000 or len(row) > 100:
                        raise FileRejected("TARIFF_GRID_LIMIT")
                    cells = {}
                    for index, (cell, expression) in enumerate(zip(row, expressions), 1):
                        value = cell.value
                        col = get_column_letter(index)
                        if value is None and expression.data_type != "f":
                            continue
                        issue = None
                        if value is None:
                            issue = "FORMULA_WITHOUT_VALUE"
                        elif isinstance(value, (int, float)) and not isinstance(value, bool):
                            if Decimal(str(value)).as_tuple().exponent < -6:
                                issue = "XLSX_NUMERIC_CELL"
                        cells[col] = {"text": _cell_text(value), "ref": f"{col}{number}", "issue": issue}
                    if cells:
                        grid[number] = cells
                sheets[ws.title] = grid
            return sheets
        finally:
            values.close()
    finally:
        formulas.close()


def cell_window(content, sheet_name, cell_ref):
    sheet = workbook_grid(content).get(sheet_name, {})
    row, col = coordinate_to_tuple(cell_ref)
    return [{"ref": cell["ref"], "text": cell["text"]}
            for r in range(max(1, row - 3), row + 4) for key, cell in sheet.get(r, {}).items()
            if abs(column_index_from_string(key) - col) <= 3]


def _mapping(grid, mapper):
    for number, cells in list(grid.items())[:10]:
        result = {"header_row": number, "pol_col": None, "pod_col": None, "currency_col": None,
                  "fixed_currency": None, "valid_from_col": None, "valid_to_col": None,
                  "equipment_columns": [], "charge_columns": []}
        for col, cell in cells.items():
            token = header_token(cell["text"])
            if token in TURKISH_FIELDS:
                result[TURKISH_FIELDS[token]] = col
            if token in _FIELDS:
                result[_FIELDS[token]] = col
            if token in _EQUIPMENT:
                result["equipment_columns"].append({"equipment": _EQUIPMENT[token], "column": col})
            tr_charge = local_charge(cell["text"])
            if tr_charge:
                result["charge_columns"].append({"charge_code": tr_charge[0], "column": col})
            elif token in _CHARGES:
                result["charge_columns"].append({"charge_code": _CHARGES[token], "column": col})
        if result["pol_col"] and result["pod_col"] and result["equipment_columns"]:
            return TariffMapping.model_validate(result), False
    if not mapper or not grid:
        return None, False
    sample = [list(cells.values()) for cells in list(grid.values())[:6]]
    mapped = TariffMapping.model_validate(mapper.map_columns(sample))
    columns = {cell["ref"].rstrip("0123456789") for row in sample for cell in row}
    requested = [mapped.pol_col, mapped.pod_col, mapped.currency_col, mapped.valid_from_col, mapped.valid_to_col,
                 *(c.column for c in mapped.equipment_columns), *(c.column for c in mapped.charge_columns)]
    if any(col and col not in columns for col in requested) or mapped.header_row not in grid:
        raise FileRejected("INVALID_COLUMN_MAPPING")
    if mapped.fixed_currency and not any(re.search(r"\b" + mapped.fixed_currency + r"\b", cell["text"])
                                        for row in sample for cell in row):
        raise FileRejected("INVALID_COLUMN_MAPPING")
    # Header text is untrusted input to the mapper. Every price column it picks must carry a header, and
    # an equipment column whose own header names a different container type is rejected, so text hidden
    # in another cell cannot redirect one container type's price to another.
    headers = grid[mapped.header_row]
    for column in (*mapped.equipment_columns, *mapped.charge_columns):
        if not headers.get(column.column, {}).get("text"):
            raise FileRejected("INVALID_COLUMN_MAPPING")
    if any(names_other_equipment(headers[c.column]["text"], c.equipment) for c in mapped.equipment_columns):
        raise FileRejected("INVALID_COLUMN_MAPPING")
    return mapped, True


def names_other_equipment(text, equipment):
    named = set()
    if re.search(r"(?<![0-9])20(?![0-9])", text):
        named.add("20GP")
    if re.search(r"(?<![0-9])40(?![0-9])", text):
        token = header_token(text)
        named.add("40HC" if any(marker in token for marker in ("HC", "HQ", "HIGH")) else "40GP")
    return bool(named) and named != {equipment}


def _issue(code, severity, **params):
    return {"code": code, "severity": severity, "params": params, "line_id": None}


def read_tariff(content, context, *, mapper=None):
    sheets = workbook_grid(content)
    result = {"sheet_count": len(sheets), "column_mapping": {}, "lines": [], "sources": [], "issues": [],
              "valid_from": None, "valid_to": None}
    dates = {"valid_from": set(), "valid_to": set()}
    matches = ignored = 0
    limit, skipped = None, []
    for name, grid in sheets.items():
        if not grid:
            continue
        try:
            mapping, inferred = _mapping(grid, mapper if not limit else None)
        except LlmBudgetExhausted:
            raise  # the document stays pending and can be parsed again tomorrow
        except LlmLimitReached as error:
            limit, mapping = error, None
        if not mapping and limit:
            skipped.append(name)
            continue
        if not mapping:
            result["issues"].append(_issue("TARIFF_HEADERS_UNRESOLVED", "ACK", sheet=name))
            continue
        if inferred:
            # The mapper (LLM) chose the columns: the operator must confirm them before approval.
            headers = grid[mapping.header_row]
            result["issues"].append(_issue("TARIFF_MAPPING_INFERRED", "ACK", sheet=name, columns=[
                {"equipment": c.equipment, "column": c.column, "header": headers[c.column]["text"][:80]}
                for c in mapping.equipment_columns]))
        result["column_mapping"][name] = mapping.model_dump()
        freight = next((c for c in mapping.equipment_columns if c.equipment == context["equipment_code"]), None)
        for number, cells in grid.items():
            if number <= mapping.header_row:
                continue
            def val(col):
                return cells.get(col, {}).get("text", "")
            origin, destination = val(mapping.pol_col), val(mapping.pod_col)
            if not freight or not text_matches_location(origin, context["origin_names"]) or not text_matches_location(
                    destination, context["destination_names"]):
                ignored += 1
                continue
            matches += 1
            for key, col in (("valid_from", mapping.valid_from_col), ("valid_to", mapping.valid_to_col)):
                if val(col):
                    try:
                        dates[key].add(date.fromisoformat(val(col)).isoformat())
                    except ValueError:
                        result["issues"].append(_issue("TARIFF_DATE_UNRESOLVED", "ACK", sheet=name, cell=f"{col}{number}"))
            currency = currency_code(val(mapping.currency_col).upper()) or mapping.fixed_currency
            if currency and not re.fullmatch(r"[A-Z]{3}", currency):
                currency = None
            columns = [(freight.column, "OCEAN_FREIGHT")] + [(c.column, c.charge_code) for c in mapping.charge_columns]
            for col, code in columns:
                cell = cells.get(col)
                if not cell:
                    continue
                if cell["issue"]:
                    result["issues"].append(_issue(cell["issue"], "BLOCKING" if not cell["text"] else "ACK",
                                                   sheet=name, cell=cell["ref"]))
                if not cell["text"]:
                    continue
                if not re.fullmatch(r"[0-9][0-9 .,']{0,24}", cell["text"]):
                    result["issues"].append(_issue("TARIFF_AMOUNT_UNREADABLE", "BLOCKING", sheet=name, cell=cell["ref"]))
                    continue
                local = local_charge(grid[mapping.header_row].get(col, {}).get("text", ""))
                basis = local[1] if local else "PER_CONTAINER"
                parts = CHARGE_COMPONENTS.get(code, ())
                result["lines"].append({"raw_label": grid[mapping.header_row][col]["text"][:255] if local else code, "charge_code": code, "component": parts[0] if len(parts) == 1 else DEFAULT_COMPONENT.get(code, "UNKNOWN"),
                    "amount_text": cell["text"], "currency": currency, "basis": basis,
                    "equipment_code": context["equipment_code"], "quoted_pol_text": origin, "quoted_pod_text": destination,
                    "all_in": False, "evidence": cell["text"]})
                result["sources"].append({"source_kind": "SHEET_CELL", "sheet_name": name, "cell_ref": cell["ref"],
                                         "locator": "EXACT"})
    if limit:
        if not result["lines"]:
            raise limit
        result["issues"].append(limit_issue(limit, skipped_sheets=skipped[:20], skipped_count=len(skipped)))
    if ignored:
        result["issues"].append(_issue("TARIFF_ROWS_IGNORED", "INFO", count=ignored))
    if matches > 1:
        result["issues"].append(_issue("MULTIPLE_TARIFF_ROWS", "ACK", count=matches))
    for key, candidates in dates.items():
        if len(candidates) == 1:
            result[key] = next(iter(candidates))
        elif candidates:
            result["issues"].append(_issue("TARIFF_DATES_DIFFER", "ACK", field=key))
    return result
