"""Strict extraction contract shared by the parser, operator commands and offline benchmark."""
from datetime import date
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ChargeCode = Literal["OCEAN_FREIGHT", "BAF", "GRI", "ORIGIN_THC", "DESTINATION_THC", "DOCUMENTATION",
                     "DELIVERY_ORDER", "ISPS", "ENS", "INLAND_HAULAGE", "EXPORT_CUSTOMS_CLEARANCE", "OTHER"]
Component = Literal["PICKUP", "ORIGIN", "FREIGHT", "DESTINATION", "UNKNOWN"]
Basis = Literal["PER_CONTAINER", "PER_SHIPMENT", "FLAT"]
Equipment = Literal["20GP", "40GP", "40HC", "OTHER"]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$", min_length=3, max_length=3)]
ShortText = Annotated[str, Field(max_length=255)]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class StructuredQuoteLine(StrictModel):
    raw_label: Annotated[ShortText, Field(min_length=1)]
    charge_code: ChargeCode
    component: Component
    amount_text: Annotated[str, Field(pattern=r"^[0-9][0-9 .,']{0,24}$", max_length=25)]
    currency: Currency | None
    basis: Basis | None
    equipment_code: Equipment | None
    quoted_pol_text: ShortText | None
    quoted_pod_text: ShortText | None
    all_in: bool
    evidence: Annotated[str, Field(max_length=20_000)]


def iso_date(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value)
    return value


class StructuredCarrierQuote(StrictModel):
    declined: bool
    decline_reason: Annotated[str, Field(max_length=2000)] | None
    valid_from: date | None
    valid_to: date | None
    transit_days_min: Annotated[int, Field(ge=0, le=2147483647)] | None
    transit_days_max: Annotated[int, Field(ge=0, le=2147483647)] | None
    free_time_text: ShortText | None
    notes: Annotated[str, Field(max_length=20_000)] | None
    lines: Annotated[list[StructuredQuoteLine], Field(max_length=200)]

    @field_validator("valid_from", "valid_to", mode="before")
    @classmethod
    def parse_date(cls, value):
        return iso_date(value)

    @model_validator(mode="after")
    def ordered_ranges(self):
        if self.valid_from and self.valid_to and self.valid_from > self.valid_to:
            raise ValueError("Validity interval is reversed")
        if self.transit_days_min is not None and self.transit_days_max is not None and self.transit_days_min > self.transit_days_max:
            raise ValueError("Transit interval is reversed")
        return self


class ExtractedReply(StructuredCarrierQuote):
    """Shape accepted from the reply extractor."""


def from_extraction(reply: ExtractedReply) -> StructuredCarrierQuote:
    return StructuredCarrierQuote.model_validate(reply.model_dump())
