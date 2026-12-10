"""A column mapper identifies coordinates only. The tariff reader obtains values from workbook cells."""
from typing import Annotated, Literal, Protocol

from pydantic import Field, model_validator

from sourcing.quote_contract import ChargeCode, Currency, StrictModel

Column = Annotated[str, Field(pattern="^[A-Z]{1,2}$")]


class EquipmentColumn(StrictModel):
    equipment: Literal["20GP", "40GP", "40HC"]
    column: Column


class ChargeColumn(StrictModel):
    charge_code: ChargeCode
    column: Column


class TariffMapping(StrictModel):
    header_row: Annotated[int, Field(ge=1, le=10)]
    pol_col: Column
    pod_col: Column
    currency_col: Column | None
    fixed_currency: Currency | None
    equipment_columns: list[EquipmentColumn]
    charge_columns: list[ChargeColumn]
    valid_from_col: Column | None
    valid_to_col: Column | None

    @model_validator(mode="after")
    def distinct_columns(self):
        cols = [self.pol_col, self.pod_col, *(x.column for x in self.equipment_columns),
                *(x.column for x in self.charge_columns)]
        cols.extend(c for c in [self.currency_col, self.valid_from_col, self.valid_to_col] if c)
        if len(set(cols)) != len(cols) or len({x.equipment for x in self.equipment_columns}) != len(self.equipment_columns):
            raise ValueError("Repeated tariff column or equipment")
        if self.currency_col and self.fixed_currency:
            raise ValueError("Specify either a currency column or an explicitly printed currency")
        return self


class TariffColumnMapper(Protocol):
    def map_columns(self, rows: list[list[dict]]) -> dict: ...
