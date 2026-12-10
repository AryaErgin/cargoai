"""Inland haulage column mapping contract. A mapper (operator or LLM) names coordinates only; amounts always
come from workbook cells through the deterministic reader. No LLM in this module."""
import re
from typing import Annotated, Literal, Protocol

from pydantic import Field, model_validator

from sourcing.inbound_files import FileRejected
from sourcing.quote_contract import StrictModel
from sourcing.tariff_xlsx import names_other_equipment

Column = Annotated[str, Field(pattern="^[A-Z]{1,2}$")]
IsoCurrency = Literal["TRY", "USD", "EUR", "GBP", "CHF", "CNY", "JPY", "AED", "SAR", "RUB"]
SAMPLE_ROWS = 12  # header rows (<= 10) + two data rows
SAMPLE_COLUMNS = 40
SAMPLE_TEXT = 80


class HaulageEquipmentColumn(StrictModel):
    equipment: Literal["20GP", "40GP", "40HC"]
    column: Column
    currency: IsoCurrency | None


class HaulageMapping(StrictModel):
    header_row: Annotated[int, Field(ge=1, le=10)]
    place_col: Column | None
    province_col: Column | None
    district_col: Column | None
    port_col: Column
    currency_col: Column | None
    weight_col: Column | None
    weight_unit: Literal["KG", "TON"] | None
    equipment_columns: Annotated[list[HaulageEquipmentColumn], Field(min_length=1, max_length=3)]

    @model_validator(mode="after")
    def distinct_columns(self):
        cols = [c for c in (self.place_col, self.province_col, self.district_col, self.port_col, self.currency_col,
                            self.weight_col) if c] + [x.column for x in self.equipment_columns]
        if len(set(cols)) != len(cols) or len({x.equipment for x in self.equipment_columns}) != len(self.equipment_columns):
            raise ValueError("Repeated haulage column or equipment")
        if not (self.place_col or self.province_col or self.district_col):
            raise ValueError("A place, province or district column is required")
        return self


class HaulageColumnMapper(Protocol):
    model: str

    def map_columns(self, rows: list[list[dict]]) -> dict: ...


def _clean(text):
    # Header text is untrusted: no control characters, single spaces, bounded length.
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", text).split())[:SAMPLE_TEXT]


def sample_rows(grid):
    """The only data a mapper sees: rows 1..12 (a header may sit up to row 10, plus two data rows), at most
    12 rows and 40 columns, with cell refs and cleaned text."""
    return [[{"ref": cell["ref"], "text": _clean(cell["text"])} for cell in list(cells.values())[:SAMPLE_COLUMNS]]
            for number, cells in list(grid.items())[:SAMPLE_ROWS] if number <= SAMPLE_ROWS]


def checked_mapping(raw, grid):
    """Validate a mapper result against the sheet: columns exist, labelled, and do not name other equipment."""
    mapping = HaulageMapping.model_validate(raw)
    # Same two-row (merged) header rule as the reader: a blank header cell falls back to the row above.
    headers = {**grid.get(mapping.header_row - 1, {}),
               **{col: cell for col, cell in grid.get(mapping.header_row, {}).items() if cell["text"]}}
    if mapping.header_row not in grid or not headers:
        raise FileRejected("INVALID_COLUMN_MAPPING")
    labelled = [mapping.port_col, *(c.column for c in mapping.equipment_columns),
                *(c for c in (mapping.place_col, mapping.province_col, mapping.district_col) if c)]
    if any(not headers.get(col, {}).get("text") for col in labelled):
        raise FileRejected("INVALID_COLUMN_MAPPING")
    if any(names_other_equipment(headers[c.column]["text"], c.equipment) for c in mapping.equipment_columns):
        raise FileRejected("INVALID_COLUMN_MAPPING")
    return mapping.model_dump()
