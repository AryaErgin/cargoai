"""Q1: the per-tenant LLM gate (central guard in `charge_llm_call`; routes and /parse in later sections)."""
import json
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from auth.llm_consent import CURRENT_VERSION, text_sha256
from conftest import FIXED_NOW
from database.models import CarrierQuote, CarrierReplyDocument, SourcingEvent
from database.repositories import llm_consent_repository as consent
from evaluation.evaluate_carrier_documents import DATA
from sourcing import documents, llm_budget
from sourcing import inland_tariffs as inland
from sourcing.document_extraction import parse_document
from sourcing.inbound_files import inspect_file
from sourcing.llm_budget import LlmBudgetExhausted, LlmDisabled
from test_carrier_reply_extraction import offer, run  # noqa: F401 -- fixture
from test_document_extraction import attached  # noqa: F401 -- fixture
from test_inland_tariffs_b2 import MAPPING, MESSY, FakeMapper, factory as inland_factory, upload
from test_inland_tariffs_b1 import xlsx
from test_review_hardening import _Mapper, _sheet
from test_should_fix_group import _text_pdf
from test_auth_operator_access import pilot_world  # noqa: F401 -- fixture

REFERENCE = {name: json.loads((DATA / "recorded" / f"{name}.json").read_text())
             for name in ("chat-image", "paper-offer")}


def set_llm(session, tenant_id, enabled):
    consent.record_change(session, tenant_id, enabled=enabled, channel="CLI", admin_name="Test Admin",
                          consent_version=CURRENT_VERSION, consent_text_sha256=text_sha256(CURRENT_VERSION))
    session.commit()


def budget_events(session, tenant_id):
    session.expire_all()
    return session.scalars(select(SourcingEvent).where(SourcingEvent.tenant_id == tenant_id,
                                                       SourcingEvent.entity_type == llm_budget.ENTITY)).all()


def tripwire(calls, name, result=None):
    def call(*args, **kwargs):
        calls.append(name)
        return result
    return call


# --- central gate ---------------------------------------------------------------------------------------------

def test_llm_disabled_is_a_409_budget_refusal():
    error = LlmDisabled("off")
    assert isinstance(error, LlmBudgetExhausted) and isinstance(error, llm_budget.LlmLimitReached)
    assert error.code == "LLM_DISABLED" and error.http_status == 409


def test_charge_refuses_an_off_tenant_before_recording(sourcing_world):
    w = sourcing_world
    tenant = w.new_tenant("llm-off")
    w.session.commit()
    with pytest.raises(LlmDisabled):
        llm_budget.charge_llm_call(w.session, tenant, "SPOT_PARSE", "API")
    assert budget_events(w.session, tenant) == []
    w.enable_llm(tenant)
    llm_budget.charge_llm_call(w.session, tenant, "SPOT_PARSE", "API")
    assert [e.details["purpose"] for e in budget_events(w.session, tenant)] == ["SPOT_PARSE"]
    set_llm(w.session, tenant, False)
    with pytest.raises(LlmDisabled):
        llm_budget.charge_llm_call(w.session, tenant, "SPOT_PARSE", "API")
    assert len(budget_events(w.session, tenant)) == 1


def test_gate_runs_after_the_tenant_lock(sourcing_world, monkeypatch):
    w = sourcing_world
    order = []
    original_execute = w.session.execute

    def execute(statement, *args, **kwargs):
        if getattr(statement, "_for_update_arg", None) is not None:
            order.append("lock")
        return original_execute(statement, *args, **kwargs)

    monkeypatch.setattr(w.session, "execute", execute)
    monkeypatch.setattr(consent, "llm_enabled", lambda session, tenant: order.append("gate") or False)
    with pytest.raises(LlmDisabled):
        llm_budget.charge_llm_call(w.session, w.tenant_id, "SPOT_PARSE", "API")
    assert order == ["lock", "gate"]


def test_daily_budget_is_checked_only_for_on_tenants(sourcing_world, monkeypatch):
    w = sourcing_world
    monkeypatch.setenv("CARGOAI_LLM_DAILY_CALLS_PER_TENANT", "1")
    llm_budget.charge_llm_call(w.session, w.tenant_id, "SPOT_PARSE", "API")
    with pytest.raises(LlmBudgetExhausted) as error:
        llm_budget.charge_llm_call(w.session, w.tenant_id, "SPOT_PARSE", "API")
    assert error.value.code == "LLM_DAILY_BUDGET_EXHAUSTED"
    set_llm(w.session, w.tenant_id, False)
    with pytest.raises(LlmDisabled):
        llm_budget.charge_llm_call(w.session, w.tenant_id, "SPOT_PARSE", "API")


def test_reply_extraction_on_an_off_tenant(offer):
    set_llm(offer.session, offer.tenant, False)
    with pytest.raises(LlmDisabled) as error:
        run(offer, lambda _: pytest.fail("the provider must not be called"))
    assert error.value.http_status == 409
    offer.session.expire_all()
    quote = offer.session.get(CarrierQuote, offer.id)
    assert quote.extraction_attempts == 0 and quote.status == "PENDING_EXTRACTION"
    assert budget_events(offer.session, offer.tenant) == []


def _store(a, name, content):
    quote = a.session.get(CarrierQuote, a.quote)
    documents.store_files(a.session, a.tenant, quote.reply_message_id, [(name, content, inspect_file(content))])
    doc = next(d for d in documents.documents_for(a.session, a.tenant, quote.reply_message_id)
               if d.original_filename == name)
    a.session.commit()
    return doc.id


@pytest.mark.parametrize("kind", ["PDF", "IMAGE", "XLSX"])
def test_document_parse_on_an_off_tenant(attached, kind):
    a = attached
    if kind == "PDF":
        doc_id = a.docs["paper-offer.pdf"]
    elif kind == "IMAGE":
        doc_id = a.docs["chat-image.png"]
    else:  # unknown headers: only the (LLM) mapper could read it
        doc_id = _store(a, "messy.xlsx", _sheet(["Embark", "Disembark", "Small box", "Big tall box", "Denom"]))
    set_llm(a.session, a.tenant, False)
    calls = []
    mapper = _Mapper("D")
    mapper.map_columns = tripwire(calls, "map", mapper.mapping)
    with pytest.raises(LlmDisabled) as error:
        parse_document(a.factory, a.tenant, doc_id, pii_confirmed=True, now=FIXED_NOW,
                       extractor=SimpleNamespace(model="fixture", extract=tripwire(calls, "extract")),
                       transcriber=SimpleNamespace(transcribe=tripwire(calls, "transcribe")), mapper=mapper)
    assert error.value.http_status == 409 and calls == []
    a.session.expire_all()
    assert a.session.get(CarrierReplyDocument, doc_id).parse_status == "PENDING"
    assert a.session.get(CarrierQuote, a.quote).extraction_attempts == 0
    assert budget_events(a.session, a.tenant) == []


def test_xlsx_with_known_headers_needs_no_consent(attached):
    a = attached
    set_llm(a.session, a.tenant, False)
    calls = []
    result = parse_document(a.factory, a.tenant, a.docs["ocean-tariff.xlsx"], now=FIXED_NOW, mapper=None,
                            extractor=SimpleNamespace(model="fixture", extract=tripwire(calls, "extract")))
    assert result["parse_status"] == "PARSED" and calls == []


def test_off_committed_between_pdf_pages_stops_the_second_call(attached):
    a = attached
    doc_id = _store(a, "two-pages.pdf", _text_pdf(2))
    calls = []

    def extract(item):
        calls.append(item.reply_text)
        with Session(a.session.get_bind()) as other:  # the host CLI turns LLM use off meanwhile
            set_llm(other, a.tenant, False)
        return REFERENCE["paper-offer"]["extraction"]

    with pytest.raises(LlmDisabled) as error:
        parse_document(a.factory, a.tenant, doc_id, now=FIXED_NOW,
                       extractor=SimpleNamespace(model="fixture", extract=extract))
    assert error.value.http_status == 409 and len(calls) == 1 and "Page 1" in calls[0]
    a.session.expire_all()
    assert a.session.get(CarrierReplyDocument, doc_id).parse_status == "PENDING"
    assert len(budget_events(a.session, a.tenant)) == 1


def test_inland_column_mapping_on_an_off_tenant(sourcing_world, sourcing_engine):
    w = sourcing_world
    version = upload(w, xlsx(MESSY, ("Gebze", "Ambarlı", "1.000,00", "x")))
    set_llm(w.session, w.tenant_id, False)
    mapper = FakeMapper(MAPPING)
    with pytest.raises(LlmDisabled):
        inland.map_columns(inland_factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=mapper)
    assert mapper.calls == [] and budget_events(w.session, w.tenant_id) == []


# --- route gates, provider factories and the state endpoint ---------------------------------------------------

LOOPBACK = {"base_url": "http://127.0.0.1", "client": ("127.0.0.1", 32100)}
SETTINGS = "/internal/sourcing/settings/llm"
OFF = {"status": "LLM_DISABLED", "error": llm_budget.LLM_DISABLED_MESSAGE, "metadata": {}}


@pytest.fixture
def openai_constructions(monkeypatch):
    import openai
    built = []

    def refuse(*args, **kwargs):
        built.append(1)
        raise AssertionError("A real OpenAI client cannot be used in tests")

    monkeypatch.setattr(openai.OpenAI, "__init__", refuse)
    return built


@pytest.fixture
def operator_api(sourcing_world, sourcing_engine, monkeypatch):
    from fastapi.testclient import TestClient
    from api import internal_sourcing, main
    monkeypatch.setenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", "1")
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(sourcing_world.tenant_id))
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: sourcing_engine)
    sourcing_world.session.commit()
    yield TestClient(main.app, **LOOPBACK)
    main.app.dependency_overrides.clear()


def _doc(a, client, filename, **body):
    return client.post(f"/internal/sourcing/documents/{a.docs[filename]}/parse", json=body)


def test_off_routes_refuse_without_constructing_a_provider(attached, operator_api, openai_constructions,
                                                           sourcing_world):
    a, api = attached, operator_api
    version = upload(sourcing_world, xlsx(MESSY, ("Gebze", "Ambarlı", "1.000,00", "x")))
    set_llm(a.session, a.tenant, False)
    responses = [api.post(f"/internal/sourcing/quotes/{a.quote}/extract", json={}),
                 api.post(f"/internal/inland-tariffs/versions/{version['version_id']}/map-columns"),
                 _doc(a, api, "paper-offer.pdf"), _doc(a, api, "chat-image.png", pii_confirmed=True)]
    for response in responses:
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": OFF}
    assert openai_constructions == []
    a.session.expire_all()
    for name in ("paper-offer.pdf", "chat-image.png"):
        assert a.session.get(CarrierReplyDocument, a.docs[name]).parse_status == "PENDING"
    assert a.session.get(CarrierQuote, a.quote).extraction_attempts == 0
    assert budget_events(a.session, a.tenant) == []


def test_off_xlsx_parse_stays_deterministic(attached, operator_api, openai_constructions):
    a, api = attached, operator_api
    set_llm(a.session, a.tenant, False)
    response = _doc(a, api, "ocean-tariff.xlsx")
    assert response.status_code == 200, response.text
    assert response.json()["parse_status"] == "PARSED" and openai_constructions == []


def test_off_factories_return_no_mapper_and_refusing_sentinels():
    from api.internal_sourcing import get_extractor
    from api.llm_access import DisabledProvider
    from api.operator_inland import get_haulage_mapper
    from api.operator_offers import get_mapper, get_transcriber
    assert get_mapper(False) is None
    for provider in (get_extractor(False), get_transcriber(False), get_haulage_mapper(False)):
        assert isinstance(provider, DisabledProvider) and provider.model == "disabled"
        for method in (provider.extract, provider.map_columns, provider.transcribe):
            with pytest.raises(LlmDisabled):
                method("anything")


def test_overridden_providers_still_hit_the_central_gate(attached, operator_api, sourcing_world):
    from api import internal_sourcing, main, operator_inland
    from api.llm_access import require_llm
    a, api = attached, operator_api
    version = upload(sourcing_world, xlsx(MESSY, ("Gebze", "Ambarlı", "1.000,00", "x")))
    set_llm(a.session, a.tenant, False)
    calls = []
    fake = SimpleNamespace(model="fake", extract=tripwire(calls, "extract"), transcribe=tripwire(calls, "transcribe"))
    mapper = FakeMapper(MAPPING)
    main.app.dependency_overrides.update({
        require_llm: lambda: None, internal_sourcing.get_extractor: lambda: fake,
        operator_inland.get_haulage_mapper: lambda: mapper})
    responses = [api.post(f"/internal/sourcing/quotes/{a.quote}/extract", json={}),
                 api.post(f"/internal/inland-tariffs/versions/{version['version_id']}/map-columns"),
                 _doc(a, api, "paper-offer.pdf")]
    for response in responses:
        assert response.status_code == 409 and response.json()["detail"]["status"] == "LLM_DISABLED", response.text
    assert calls == [] and mapper.calls == []


def test_settings_endpoint_in_demo_mode(operator_api, sourcing_world):
    w, api = sourcing_world, operator_api
    body = api.get(SETTINGS).json()
    assert set(body) == {"enabled", "changed_at", "consent_version"}
    assert body["enabled"] is True and body["consent_version"] == "demo-synthetic-v1" and body["changed_at"]
    consent.record_change(w.session, w.tenant_id, enabled=False, channel="CLI", admin_name="Secret Admin Name",
                          evidence_ref="signed form 2026-12-15", reason="Paused by admin",
                          consent_version=CURRENT_VERSION, consent_text_sha256=text_sha256(CURRENT_VERSION))
    w.session.commit()
    response = api.get(SETTINGS)
    assert response.status_code == 200
    assert response.json()["enabled"] is False and response.json()["consent_version"] == CURRENT_VERSION
    for secret in ("Secret Admin Name", "signed form", "Paused", "admin_name", "evidence_ref"):
        assert secret not in response.text


@pytest.mark.parametrize("error", [RuntimeError("db down"), "isolation"])
def test_consent_db_errors_are_503_and_never_reach_a_provider(attached, operator_api, openai_constructions,
                                                              monkeypatch, error):
    """Review fix 4: a DB outage / pilot isolation error is 503 (not a misleading 409 LLM_DISABLED), fail closed."""
    from api import internal_sourcing, main
    from database.pilot_rls import PilotIsolationError
    a, api = attached, operator_api
    failure = PilotIsolationError("The pilot tenant policy set is incomplete") if error == "isolation" else error

    def broken(*args, **kwargs):
        raise failure

    monkeypatch.setattr(consent, "_state", broken)
    calls = []
    main.app.dependency_overrides[internal_sourcing.get_extractor] = lambda: SimpleNamespace(
        model="fake", extract=tripwire(calls, "extract"))
    for response in (api.get(SETTINGS), api.post(f"/internal/sourcing/quotes/{a.quote}/extract", json={}),
                     _doc(a, api, "paper-offer.pdf")):
        assert response.status_code == 503, response.text
        assert response.json() == {"detail": "Sourcing database/service unavailable"}
    assert calls == [] and openai_constructions == []
    assert budget_events(a.session, a.tenant) == []


def test_tenant_llm_enabled_maps_session_failures_to_503(monkeypatch):
    from fastapi import HTTPException
    from api import internal_sourcing, llm_access
    from uuid import uuid4

    def no_engine():
        raise RuntimeError("DATABASE_URL unreachable")

    monkeypatch.setattr(internal_sourcing, "get_engine", no_engine)
    with pytest.raises(HTTPException) as refused:
        llm_access.tenant_llm_enabled(uuid4())
    assert refused.value.status_code == 503 and refused.value.detail == "Sourcing database/service unavailable"


def test_settings_endpoint_requires_operator_access(sourcing_world, monkeypatch):
    from fastapi.testclient import TestClient
    from api import main
    monkeypatch.delenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", raising=False)
    monkeypatch.delenv("CARGOAI_PASSWORD_LOGIN", raising=False)
    assert TestClient(main.app, **LOOPBACK).get(SETTINGS).status_code == 403


def test_pilot_tenant_isolation_of_llm_state(pilot_world, openai_constructions):
    from api import internal_sourcing, main
    from test_auth_operator_access import ORIGIN, client
    a, b = client("ops@a.example"), client("ops@b.example")
    assert a.get(SETTINGS).json()["enabled"] is True  # demo tenant: SEED consent
    assert b.get(SETTINGS).json() == {"enabled": False, "changed_at": None, "consent_version": None}
    quote = "00000000-0000-0000-0000-000000000000"
    refused = b.post(f"/internal/sourcing/quotes/{quote}/extract", json={}, headers={"Origin": ORIGIN})
    assert refused.status_code == 409 and refused.json() == {"detail": OFF}
    main.app.dependency_overrides[internal_sourcing.get_extractor] = lambda: SimpleNamespace(model="fake")
    try:
        passed = a.post(f"/internal/sourcing/quotes/{quote}/extract", json={}, headers={"Origin": ORIGIN})
        assert passed.status_code == 404  # past the gate: the quote does not exist
    finally:
        main.app.dependency_overrides.clear()
    assert openai_constructions == []


# --- /parse/*: tenant resolution, gate and budget ------------------------------------------------------------

@pytest.fixture
def parse_api(sourcing_world, sourcing_engine, monkeypatch):
    from fastapi.testclient import TestClient
    from api import internal_sourcing, main
    calls = []
    monkeypatch.setattr(main, "parse_spot_rfq", lambda text: calls.append(("spot", text)) or {"origin": "Shanghai"})
    monkeypatch.setattr(main, "parse_freight_tender", lambda text: calls.append(("tender", text)) or {"lots": []})
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: sourcing_engine)
    monkeypatch.setenv("CARGOAI_LOCAL_DEMO", "1")
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(sourcing_world.tenant_id))
    sourcing_world.session.commit()
    return SimpleNamespace(client=TestClient(main.app, **LOOPBACK), calls=calls, world=sourcing_world)


def _purposes(world, tenant_id=None):
    return [e.details["purpose"] for e in budget_events(world.session, tenant_id or world.tenant_id)]


def test_parse_needs_a_tenant(monkeypatch):
    from fastapi.testclient import TestClient
    from api import main
    for flag in ("CARGOAI_LOCAL_DEMO", "CARGOAI_PASSWORD_LOGIN"):
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setattr(main, "parse_spot_rfq", lambda text: pytest.fail("no provider call without a tenant"))
    client = TestClient(main.app, **LOOPBACK)
    assert client.post("/parse/spot", json={"text": "40HC Shanghai"}).status_code == 403
    assert client.post("/parse/tender", json={"text": "40HC Shanghai"}).status_code == 403


def test_parse_on_demo_charges_one_call_each(parse_api):
    p = parse_api
    spot = p.client.post("/parse/spot", json={"text": "40HC Shanghai to Mersin"})
    assert spot.status_code == 200 and spot.json() == {"type": "spot_rfq", "result": {"origin": "Shanghai"}}
    assert _purposes(p.world) == ["SPOT_PARSE"]
    assert p.client.post("/parse/tender", json={"text": "Tender lots"}).status_code == 200
    assert _purposes(p.world) == ["SPOT_PARSE", "TENDER_PARSE"]
    assert p.calls == [("spot", "40HC Shanghai to Mersin"), ("tender", "Tender lots")]


@pytest.mark.parametrize("text", ["   ", "x" * 20_001])
def test_parse_rejects_bad_text_without_a_charge(parse_api, text):
    p = parse_api
    assert p.client.post("/parse/spot", json={"text": text}).status_code == 400
    assert p.client.post("/parse/tender", json={"text": text}).status_code == 400
    assert _purposes(p.world) == [] and p.calls == []


def test_parse_on_an_off_demo_tenant(parse_api):
    p = parse_api
    set_llm(p.world.session, p.world.tenant_id, False)
    for path in ("/parse/spot", "/parse/tender"):
        response = p.client.post(path, json={"text": "40HC Shanghai"})
        assert response.status_code == 409 and response.json() == {"detail": OFF}
    assert p.calls == [] and _purposes(p.world) == []


def test_parse_daily_budget_exhausted(parse_api, monkeypatch):
    p = parse_api
    monkeypatch.setenv("CARGOAI_LLM_DAILY_CALLS_PER_TENANT", "1")
    assert p.client.post("/parse/spot", json={"text": "first"}).status_code == 200
    response = p.client.post("/parse/spot", json={"text": "second"})
    assert response.status_code == 409 and response.json()["detail"]["status"] == "LLM_DAILY_BUDGET_EXHAUSTED"
    assert p.calls == [("spot", "first")]


def test_parse_central_gate_when_consent_changes_after_the_route_gate(parse_api, monkeypatch):
    from api import llm_access
    p = parse_api
    set_llm(p.world.session, p.world.tenant_id, False)
    monkeypatch.setattr(llm_access, "tenant_llm_enabled", lambda tenant_id: True)  # stale early check
    response = p.client.post("/parse/spot", json={"text": "40HC"})
    assert response.status_code == 409 and response.json()["detail"]["status"] == "LLM_DISABLED"
    assert p.calls == []


def test_parse_in_pilot_mode(pilot_world, monkeypatch, sourcing_world):
    from api import main
    from test_auth_operator_access import ORIGIN, client
    calls = []
    monkeypatch.setattr(main, "parse_spot_rfq", lambda text: calls.append(text) or {"origin": "Shanghai"})
    headers = {"Origin": ORIGIN}
    anonymous = client()
    response = anonymous.post("/parse/spot", json={"text": "40HC"}, headers=headers)
    assert response.status_code == 401 and response.json() == {"status": "LOGIN_REQUIRED"}
    b = client("ops@b.example")  # pilot-b: no consent
    response = b.post("/parse/spot", json={"text": "40HC"}, headers=headers)
    assert response.status_code == 409 and response.json() == {"detail": OFF}
    a = client("ops@a.example")  # demo tenant: SEED consent
    assert a.post("/parse/spot", json={"text": "40HC"}, headers=headers).status_code == 200
    assert calls == ["40HC"] and _purposes(sourcing_world, pilot_world["a"]) == ["SPOT_PARSE"]
    assert _purposes(sourcing_world, pilot_world["b"]) == []
    # The env tenant is never used in pilot mode, even on loopback with the demo tenant configured.
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(pilot_world["a"]))
    from fastapi.testclient import TestClient
    local = TestClient(main.app, **LOOPBACK)
    assert local.post("/parse/spot", json={"text": "40HC"}, headers=headers).status_code == 401


def test_parse_pilot_origin_and_body_bound(pilot_world):
    from api import main
    from test_auth_operator_access import ORIGIN, client
    a = client("ops@a.example")
    for headers in ({}, {"Origin": "https://evil.example"}):
        response = a.post("/parse/spot", json={"text": "40HC"}, headers=headers)
        assert response.status_code == 403 and response.json() == {"status": "ORIGIN_REJECTED"}
    too_big = str(main.pilot_max_body_bytes() + 1)
    response = a.post("/parse/tender", content=b"{}", headers={"Origin": ORIGIN, "Content-Type": "application/json",
                                                              "Content-Length": too_big})
    assert response.status_code == 413 and response.json() == {"status": "BODY_TOO_LARGE"}
