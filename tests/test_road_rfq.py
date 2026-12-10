"""Synthetic road freight inquiries never contact a carrier or look up a rate."""
from copy import deepcopy

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from api import internal_sourcing, main
from sourcing.road import RoadRFQ, road_inquiry


def shipment():
    return {"language": "tr", "origin": {"country": "TR", "city": "Bursa", "postal_code": "01600"},
            "destination": {"country": "DE", "city": "Leipzig"}, "pickup_date": "2027-01-10",
            "delivery_by": "2027-01-14", "commodity": "Test kumaşı", "gross_weight_kg": "1250.75",
            "load": {"mode": "FTL", "vehicle_type": "Tenteli", "vehicle_count": 2}}


def test_turkish_truckload_draft_reflects_reviewed_values():
    data = RoadRFQ.model_validate(shipment())
    preview = road_inquiry(data)
    assert preview == road_inquiry(data)
    assert preview["subject"] == "Karayolu fiyat talebi (FTL) | Bursa, 01600, TR → Leipzig, DE"
    for field in ["2 × Tenteli", "1250.75 kg", "Test kumaşı", "2027-01-10", "2027-01-14", "para birimini"]:
        assert field in preview["body"]


def test_english_groupage_reverse_direction_keeps_actual_measures():
    values = shipment()
    values.update(language="en", delivery_by=None, load={"mode": "LTL", "package_type": "pallet",
                  "package_count": 4, "volume_m3": "3.400", "loading_meters": "1.65"})
    values["origin"], values["destination"] = values["destination"], values["origin"]
    preview = road_inquiry(RoadRFQ.model_validate(values))
    assert preview["subject"].startswith("Road freight inquiry (LTL) | Leipzig, DE")
    for field in ["4 × pallet", "3.400 m³", "1.65 m", "1250.75 kg", "offer validity"]:
        assert field in preview["body"]
    assert "Deliver by" not in preview["body"]
    assert set(preview) == {"subject", "body", "language", "mode"}
    del values["load"]["volume_m3"], values["load"]["loading_meters"]
    preview = road_inquiry(RoadRFQ.model_validate(values))
    assert "Volume" not in preview["body"] and "Loading metres" not in preview["body"]


@pytest.mark.parametrize("path,value", [
    ("origin.country", "NL"), ("destination.country", "TR"), ("destination.country", "CN"),
    ("origin.city", " "), ("origin.city", "Bursa\r\nBcc: a@example.test"),
    ("commodity", "Goods\u2028Other"), ("pickup_date", 1800000000), ("pickup_date", "2027-02-30"),
    ("delivery_by", "2026-12-01"), ("gross_weight_kg", "0"), ("gross_weight_kg", 1.1),
    ("gross_weight_kg", "-1"), ("gross_weight_kg", "NaN"), ("gross_weight_kg", "9999999999999"),
    ("load.vehicle_count", True), ("load.vehicle_type", " "), ("load.package_count", 2),
    ("load", {"mode": "LTL", "package_count": 2}), ("load", {"mode": "LTL", "package_type": "palet",
      "package_count": 3, "loading_meters": "0"}), ("load", {"mode": "OCEAN_FCL"}), ("rate", "2200"),
])
def test_rejects_invalid_route_fields_or_load(path, value):
    values = deepcopy(shipment())
    field = values
    keys = path.split(".")
    for key in keys[:-1]:
        field = field[key]
    field[keys[-1]] = value
    with pytest.raises(ValidationError):
        RoadRFQ.model_validate(values)


@pytest.mark.usefixtures("no_network")
def test_routes_enforce_local_synthetic_tenant(sourcing_engine, sourcing_world, monkeypatch):
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: sourcing_engine)
    local = TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32101))
    options, draft = "/internal/road/options", "/internal/road/rfq-preview"
    monkeypatch.delenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", raising=False)
    assert local.get(options).status_code == local.post(draft, json=shipment()).status_code == 403
    monkeypatch.setenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", "1")
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(sourcing_world.tenant_id))
    assert "TR" in local.get(options).json()["countries"]
    response = local.post(draft, json=shipment())
    assert response.status_code == 200 and response.json()["mode"] == "FTL"
    assert response.headers["cache-control"] == "no-store"
    assert local.post(draft, json=shipment(), headers={"Forwarded": "for=127.0.0.1"}).status_code == 403
    other = sourcing_world.new_tenant("road-other-demo")
    sourcing_world.session.commit()
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(other))
    assert local.post(draft, json=shipment()).status_code == 403
