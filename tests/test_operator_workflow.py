from io import StringIO
import json
import re
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from api import internal_sourcing, main
from sourcing import cli
from test_reply_commands import draft_rfqs, raw_offer
from test_sourcing_api import payload

pytestmark = pytest.mark.usefixtures("no_network")
PREFIX = "/internal/sourcing"


@pytest.fixture
def operator(sourcing_engine, sourcing_world, monkeypatch):
    monkeypatch.setenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", "1")
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(sourcing_world.tenant_id))
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: sourcing_engine)
    return TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100))


@pytest.mark.parametrize("path,method", [(path, method) for path, methods in main.app.openapi()["paths"].items()
                                        if path.startswith(PREFIX) for method in methods])
def test_every_internal_route_closed_by_default(path, method, monkeypatch):
    monkeypatch.delenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", raising=False)
    client = TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100))
    response = client.request(method, re.sub(r"\{[^}]+\}", str(uuid4()), path))
    assert response.status_code == 403 and response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("peer,host,headers", [("203.0.113.10", "localhost", {}), ("::1", "example.com", {}),
    ("127.0.0.1", "localhost", {"Forwarded": "for=127.0.0.1"}), ("::1", "localhost", {"X-Forwarded-Host": "localhost"}),
    ("127.0.0.1", "localhost", {"Origin": "https://example.com"})])
def test_operator_requires_local_client(peer, host, headers, operator):
    response = TestClient(main.app, base_url="http://" + host, client=(peer, 3456)).get(PREFIX + "/replies", headers=headers)
    assert response.status_code == 403


def test_operator_requires_active_synthetic_tenant(operator, sourcing_world, monkeypatch):
    monkeypatch.delenv("CARGOAI_DEMO_TENANT_ID")
    assert operator.get(PREFIX + "/replies").status_code == 503
    other = sourcing_world.new_tenant("foreign-operator-test")
    sourcing_world.session.commit()
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(other))
    assert operator.get(PREFIX + "/replies").status_code == 403


def test_operator_ingest_assign_and_review(operator, sourcing_world):
    rfq = draft_rfqs(sourcing_world)[0]
    sourcing_world.session.commit()
    ident = rfq.id
    response = operator.post(f"{PREFIX}/rfqs/{ident}/approve")
    assert response.status_code == 200, response.text
    assert operator.get(f"{PREFIX}/rfqs/{ident}/eml").headers["content-type"].startswith("message/rfc822")
    assert operator.post(f"{PREFIX}/rfqs/{ident}/mark-sent").json()["status"] == "SENT"
    url = PREFIX + "/replies/eml"
    body = raw_offer(rfq)
    msg = operator.post(url, content=body).json()
    assert operator.post(url, content=body).json()["duplicate"]
    quote_id = msg["carrier_quote_id"]
    assert operator.get(f"{PREFIX}/quotes/{quote_id}").json()["reply_text"]
    assert operator.get(PREFIX + "/quotes").json()[0]["quote_id"] == quote_id
    message_id = operator.post(PREFIX + "/replies/text", json={"text": "A different carrier offer"}).json()["message_id"]
    assert operator.post(f"{PREFIX}/replies/{message_id}/assign", json={"carrier_rfq_id": str(ident)}).json()["match_method"] == "MANUAL"
    assert operator.get(f"{PREFIX}/replies/{message_id}").json()["body_text"] == "A different carrier offer"
    assert operator.post(f"{PREFIX}/replies/{message_id}/ignore", json={"reason": "Withdrawn"}).json()["match_status"] == "IGNORED"
    assert operator.get(f"{PREFIX}/replies/{uuid4()}").status_code == 404
    assert operator.post(url, content=b"x", headers={"Content-Length": str(10 * 1024**2 + 1)}).status_code == 413
    assert operator.post(PREFIX + "/replies/text", json={"text": "x" * 20001}).status_code == 422


def test_review_cli_paths(sourcing_engine, sourcing_world, tmp_path):
    tenant = str(sourcing_world.tenant_id)
    rfqs = draft_rfqs(sourcing_world)
    sourcing_world.session.commit()

    def run(*args, extractor=None):
        out, err = StringIO(), StringIO()
        assert cli.main(["--tenant-id", tenant, *args], engine=sourcing_engine, stdout=out, stderr=err,
                        extractor=extractor) == 0, err.getvalue()
        return json.loads(out.getvalue())

    text_file = tmp_path / "offer.txt"
    text_file.write_text("Rate subject to review", encoding="utf-8")
    message = run("ingest-reply", "--text", str(text_file))
    mid = message["message_id"]
    assert run("replies")[0]["message_id"] == mid
    assert run("reply-show", mid)["reply_text"] == "Rate subject to review"
    quote_id = run("assign", mid, str(rfqs[0].id))["carrier_quote_id"]
    assert run("reassign", mid, str(rfqs[1].id))["carrier_quote_id"] == quote_id
    assert run("quotes")[0]["quote_id"] == quote_id
    assert run("quote-show", quote_id)["status"] == "PENDING_EXTRACTION"
    assert run("ignore", mid, "--reason", "test")["match_status"] == "IGNORED"
    assert "counts" in run("purge")
    assert run("erase-contact", "--contact-id", str(rfqs[0].supplier_contact_id))["contacts"] == 1
    err = StringIO()
    assert cli.main(["extract", quote_id], stderr=err) != 0 and "app.carrier_reply_cli" in err.getvalue()
    assert cli.main(["--tenant-id", tenant, "reply-show", str(uuid4())], engine=sourcing_engine, stderr=err) != 0

    class EmptyOffer:
        model = "fixture"
        def extract(self, item):
            return dict(declined=False, decline_reason=None, valid_from=None, valid_to=None, transit_days_min=None,
                        transit_days_max=None, notes=None, free_time_text=None, lines=[])

    eml = tmp_path / "manual.eml"
    eml.write_bytes(raw_offer(rfqs[0]))
    quote_id = run("ingest-reply", "--eml", str(eml))["carrier_quote_id"]
    assert run("extract", quote_id, extractor=EmptyOffer())["status"] == "NEEDS_REVIEW"
    run("quote-edit", quote_id, "--json", json.dumps({"valid_from": "2026-10-01", "valid_to": "2099-12-31"}))
    line = run("line-add", quote_id, "--json", json.dumps({"raw_label": "Freight", "charge_code": "OCEAN_FREIGHT",
               "component": "FREIGHT", "amount_text": "1090.77", "currency": "USD", "basis": "PER_CONTAINER"}))
    run("line-edit", quote_id, line["line_id"], "--json", '{"status":"ACCEPTED","reason_code":"OPERATOR_CHOICE"}')
    details = run("quote-show", quote_id)
    ack = {i["code"] for i in details["validation_issues"] + details["lines"][0]["validation_issues"] if i["severity"] == "ACK"}
    assert run("approve-quote", quote_id, "--ack", *sorted(ack))["status"] == "APPROVED"
    for cmd, expected in (("reject-quote", "REJECTED"), ("decline-quote", "DECLINED")):
        text_file.write_text("Another offer " + cmd, encoding="utf-8")
        new_quote = run("ingest-reply", "--text", str(text_file), "--subject", rfqs[0].reference_code)["carrier_quote_id"]
        assert run(cmd, new_quote, "--reason", "Withdrawn")["status"] == expected


def test_extraction_review_prices_request_without_leaking_carrier_data(operator, sourcing_engine, sourcing_world, monkeypatch):
    from api import sourcing as public

    monkeypatch.setattr(main, "get_engine", lambda: sourcing_engine)
    monkeypatch.setattr(public, "get_engine", lambda: sourcing_engine)
    monkeypatch.setenv("CARGOAI_LOCAL_DEMO", "1")
    shipment = payload(sourcing_world, incoterm="FOB", customer_role="BUYER")
    started = operator.post("/sourcing/requests", json=shipment).json()
    request_id = started["quote_request_id"]
    rfq = operator.get(f"{PREFIX}/requests/{request_id}").json()["rfqs"][0]
    rfq_path = f"{PREFIX}/rfqs/{rfq['rfq_id']}"
    assert operator.post(rfq_path + "/approve").status_code == 200
    assert operator.post(rfq_path + "/mark-sent").status_code == 200
    raw = (f"From: {rfq['recipient_email']}\r\nSubject: Re: {rfq['reference_code']}\r\n\r\n"
           "Ocean freight USD 1284.75 per 40HC").encode()
    receipt = operator.post(PREFIX + "/replies/eml", content=raw).json()
    url = f"{PREFIX}/quotes/{receipt['carrier_quote_id']}"

    class Extractor:
        model = "offline-carrier-fixture"
        def extract(self, item):
            return dict(declined=False, decline_reason=None, valid_from="2026-10-01", valid_to="2099-12-31",
                        transit_days_min=None, transit_days_max=None, notes=None, free_time_text=None,
                        lines=[dict(raw_label="Ocean freight", charge_code="OCEAN_FREIGHT", component="FREIGHT",
                            amount_text="1284.75", currency="USD", basis="PER_CONTAINER", equipment_code="40HC",
                            quoted_pol_text=None, quoted_pod_text=None, all_in=False, evidence=item.reply_text)])

    class Unavailable(Extractor):
        def extract(self, item):
            raise TimeoutError()

    monkeypatch.setitem(main.app.dependency_overrides, internal_sourcing.get_extractor, Unavailable)
    response = operator.post(url + "/extract")
    assert response.status_code == 502, response.text
    assert operator.get(url).json()["status"] == "EXTRACTION_FAILED"
    monkeypatch.setitem(main.app.dependency_overrides, internal_sourcing.get_extractor, Extractor)
    response = operator.post(url + "/extract")
    assert response.status_code == 200, response.text
    line = response.json()["lines"][0]
    response = operator.post(f"{url}/lines/{line['line_id']}/update",
                             json={"status": "ACCEPTED", "reason_code": "OPERATOR_CHOICE"})
    assert response.status_code == 200, response.text
    details = operator.get(url).json()
    issues = details["validation_issues"] + details["lines"][0]["validation_issues"]
    ack = sorted({item["code"] for item in issues if item["severity"] == "ACK"})
    response = operator.post(url + "/approve", json={"acknowledged_warnings": ack})
    assert response.status_code == 200, response.text
    assert response.json()["quote_request_priceable"]
    status = operator.get("/sourcing/requests/" + request_id)
    assert status.json()["sourcing_status"] == "RATE_RECEIVED"
    priced = operator.post("/quote/spot", json=shipment)
    assert priced.status_code == 200, priced.text
    assert operator.post("/quote/spot", json={**shipment, "pinned_rate_id": str(uuid4())}).status_code == 422
    for secret in [rfq["carrier"], rfq["reference_code"], rfq["recipient_email"], "1284.75", "CAI-RFQ-"]:
        assert secret not in priced.text and secret not in status.text
