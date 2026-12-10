"""Reviewed road inquiries for the Türkiye–Europe corridor."""
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
import re
import unicodedata

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

# European destinations (UN M49), plus Cyprus for the Türkiye–EU corridor.
# Availability and routing are confirmed by the carrier at inquiry time.
EUROPE_CODES = frozenset(
    "AD AL AT AX BA BE BG BY CH CY CZ DE DK EE ES FI FO FR GB GG GI GR HR HU "
    "IE IM IS IT JE LI LT LU LV MC MD ME MK MT NL NO PL PT RO RS RU SE SI SJ "
    "SK SM UA VA".split()
)
ROAD_COUNTRIES = sorted(EUROPE_CODES | {"TR"})


def _one_line(value: str) -> str:
    if any(unicodedata.category(c) in {"Cc", "Cf", "Zp", "Zl"} for c in value):
        raise ValueError("Enter a single line of plain text.")
    value = value.strip()
    if not value:
        raise ValueError("Enter a value.")
    return value


def _measurement(value: object) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", value):
        raise ValueError("Enter the measurement as a decimal string, for example 1.25.")
    return Decimal(value)


def _date_text(value: object):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Enter a calendar date as YYYY-MM-DD.")
    return value


ShortText = Annotated[str, Field(strict=True, max_length=120), AfterValidator(_one_line)]
CargoText = Annotated[str, Field(strict=True, max_length=500), AfterValidator(_one_line)]
Measurement = Annotated[Decimal, Field(gt=0), BeforeValidator(_measurement)]
Day = Annotated[date, BeforeValidator(_date_text)]
Count = Annotated[int, Field(strict=True, gt=0, le=1_000_000)]


class RoadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RoadPlace(RoadInput):
    country: str = Field(pattern=r"^[A-Z]{2}$")
    city: ShortText
    postal_code: Annotated[str, Field(max_length=20), AfterValidator(_one_line)] | None = None


class Truckload(RoadInput):
    mode: Literal["FTL"]
    vehicle_type: ShortText
    vehicle_count: Count


class PartLoad(RoadInput):
    mode: Literal["LTL"]
    package_count: Count
    package_type: ShortText
    volume_m3: Measurement | None = None
    loading_meters: Measurement | None = None


class RoadRFQ(RoadInput):
    language: Literal["tr", "en"]
    origin: RoadPlace
    destination: RoadPlace
    pickup_date: Day
    delivery_by: Day | None = None
    commodity: CargoText
    gross_weight_kg: Measurement
    load: Annotated[Truckload | PartLoad, Field(discriminator="mode")]

    @model_validator(mode="after")
    def check_itinerary(self):
        countries = {self.origin.country, self.destination.country}
        if "TR" not in countries or not countries.intersection(EUROPE_CODES):
            raise ValueError("Choose Türkiye at one end and a supported European country at the other.")
        if self.delivery_by and self.delivery_by < self.pickup_date:
            raise ValueError("Delivery cannot precede pickup.")
        return self


def _place(place: RoadPlace) -> str:
    return ", ".join(value for value in (place.city, place.postal_code, place.country) if value)


def road_inquiry(data: RoadRFQ) -> dict[str, str]:
    tr = data.language == "tr"
    load = data.load
    title = "Karayolu fiyat talebi" if tr else "Road freight inquiry"
    subject = f"{title} ({load.mode}) | {_place(data.origin)} → {_place(data.destination)}"
    body = ["Merhaba," if tr else "Hello,", "",
            "Aşağıdaki yük için taşıma teklifinizi rica ederiz." if tr else
            "Please quote carriage for the following shipment.", ""]
    fields = [("Yükleme" if tr else "Pickup", _place(data.origin)),
              ("Teslim" if tr else "Delivery", _place(data.destination)),
              ("Yükleme tarihi" if tr else "Pickup date", data.pickup_date.isoformat())]
    if data.delivery_by:
        fields.append(("Son teslim tarihi" if tr else "Deliver by", data.delivery_by.isoformat()))
    fields.extend([("Yük" if tr else "Cargo", data.commodity),
                   ("Toplam brüt ağırlık" if tr else "Total gross weight", f"{data.gross_weight_kg:f} kg")])
    if isinstance(load, Truckload):
        fields.append(("Araç talebi" if tr else "Vehicles requested", f"{load.vehicle_count} × {load.vehicle_type}"))
    else:
        fields.append(("Yük birimleri" if tr else "Packages", f"{load.package_count} × {load.package_type}"))
        if load.volume_m3 is not None:
            fields.append(("Hacim" if tr else "Volume", f"{load.volume_m3:f} m³"))
        if load.loading_meters is not None:
            fields.append(("Yükleme metresi" if tr else "Loading metres", f"{load.loading_meters:f} m"))
    body.extend(f"{name}: {value}" for name, value in fields)
    body.extend(["", "Teklifinizde para birimini, geçerlilik süresini, transit süreyi, dahil ve hariç masrafları belirtiniz."
                 if tr else "Please specify currency, offer validity, transit time, and included and excluded charges."])
    return {"mode": load.mode, "language": data.language, "subject": subject, "body": "\n".join(body)}
