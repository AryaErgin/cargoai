"""Door-to-door operator routes (plan T-B12): shapes, errors, operator-only, customer routes unchanged."""
import re
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from test_door_to_door_sourcing import _request, _world

pytestmark = pytest.mark.usefixtures("no_network")

BASE = "/internal/sourcing/quote-requests/{id}/door-to-door"


@pytest.fixture
def api(sourcing_engine, sourcing_world, monkeypatch):
    from api import internal_sourcing, main
    monkeypatch.setenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", "1")
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(sourcing_world.tenant_id))
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: sourcing_engine)
    _world(sourcing_world)
    request = _request(sourcing_world)
    sourcing_world.session.commit()
    yield TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100)), request.id


def _paths():
    from api import main
    return [(path, method) for path, methods in main.app.openapi()["paths"].items()
            if "door-to-door" in path for method in methods]


def test_routes_exist_only_under_internal_operator_prefix():
    paths = _paths()
    assert {p for p, _ in paths} == {"/internal/sourcing/quote-requests/{request_id}/door-to-door/" + name
                                     for name in ("preview", "assemble", "customer-draft")}


@pytest.mark.parametrize("path,method", _paths())
def test_closed_outside_operator_mode(path, method, monkeypatch):
    from api import main
    monkeypatch.delenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", raising=False)
    client = TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100))
    response = client.request(method, re.sub(r"\{[^}]+\}", str(uuid4()), path), json={})
    assert response.status_code == 403


def test_preview_assemble_draft_shapes_and_errors(api):
    client, request_id = api
    base = BASE.format(id=request_id)
    body = {"excluded": ["DELIVERY"]}
    preview = client.post(base + "/preview", json=body)
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["status"] == "PRICED" and data["sell_total"] == "4551.46" and len(data["preview_token"]) == 64
    assert {c["component"]: c["status"] for c in data["components"]} == {
        "PICKUP": "PRICED", "ORIGIN": "PRICED", "FREIGHT": "PRICED", "DESTINATION": "PRICED", "DELIVERY": "EXCLUDED"}
    assert all(isinstance(c["buy_amount"], (str, type(None))) for c in data["components"])
    assert client.post(base + "/preview", json={"excluded": ["CUSTOMS"]}).status_code == 422
    assert client.post(BASE.format(id=uuid4()) + "/preview", json={}).status_code == 404
    stale = client.post(base + "/assemble", json={**body, "preview_token": "0" * 64,
                                                  "acknowledged_warnings": ["COMPONENT_EXCLUDED"]})
    assert stale.status_code == 409 and stale.json()["detail"]["status"] == "STALE_PREVIEW"
    missing_ack = client.post(base + "/assemble", json={**body, "preview_token": data["preview_token"]})
    assert missing_ack.status_code == 409 and missing_ack.json()["detail"]["status"] == "WARNINGS_NOT_ACKNOWLEDGED"
    assembled = client.post(base + "/assemble", json={**body, "preview_token": data["preview_token"],
                                                      "acknowledged_warnings": ["COMPONENT_EXCLUDED"]})
    assert assembled.status_code == 200, assembled.text
    quote_id = assembled.json()["quote_id"]
    draft = client.post(base + "/customer-draft", json={"quote_id": quote_id, "language": "en"})
    assert draft.status_code == 200, draft.text
    assert draft.json()["subject"].startswith("Door-to-door quotation") and draft.json()["sell_total"] == "4551.46"
    assert client.post(base + "/customer-draft", json={"quote_id": str(uuid4()), "language": "en"}).status_code == 404


def test_customer_routes_expose_no_door_to_door_data():
    from api import main
    public = [path for path in main.app.openapi()["paths"] if not path.startswith("/internal/")]
    assert not any("door" in path or "inland" in path or "tariff" in path for path in public)
