"""Multi-transaction extraction against migrated, tenant-scoped SQLite."""
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy.orm import Session

from conftest import FIXED_NOW
from database.models import CarrierQuote
from database.repositories import carrier_reply_repository as repo
from database.repositories.sourcing_repository import list_carrier_rfqs
from sourcing.exceptions import CarrierExtractionError
from sourcing.extraction import ExtractionLimit, StaleExtraction, prepare_extraction, record_extraction, run_extraction
from sourcing.replies import ingest_pasted
from sourcing.service import start_sourcing


@pytest.fixture
def offer(sourcing_world):
    world = sourcing_world
    session, tenant = world.session, world.tenant_id
    request = start_sourcing(session, tenant, world.request(), now=FIXED_NOW)
    rfq = list_carrier_rfqs(session, tenant, quote_request_id=UUID(request["quote_request_id"]))[0]
    data = Path(__file__).resolve().parents[1] / "evaluation" / "carrier_replies"
    raw = json.loads(next((data / "recorded" / "reference").glob("01*.json")).read_text(encoding="utf-8"))
    body = next((data / "cases").glob("01*.txt")).read_text(encoding="utf-8")
    result = ingest_pasted(session, tenant, body, subject=rfq.reference_code, from_address=rfq.recipient_email)
    session.commit()
    return SimpleNamespace(tenant=tenant, id=UUID(result["carrier_quote_id"]), raw=raw, body=body,
                           session=session, engine=session.get_bind())


def run(offer, callback, **options):
    sessions = []
    def factory():
        session = Session(offer.engine)
        sessions.append(session)
        return session

    def extract(item):
        assert not any(session.in_transaction() for session in sessions)
        with Session(offer.engine) as check:
            assert check.get(CarrierQuote, offer.id).extraction_attempts == item.attempt_no
            events = repo.list_sourcing_events(check, offer.tenant, entity_id=offer.id)
            assert any(e.action == "EXTRACTION_STARTED" and e.details["attempt_no"] == item.attempt_no for e in events)
        assert item.reply_text.strip() == offer.body.strip()
        assert set(item.context) == {"origin_name", "origin_locode", "destination_name", "destination_locode",
                                     "equipment_code", "requested_currency"}
        return callback(item)
    extractor = SimpleNamespace(name="synthetic", model="fixture", extract=extract)
    return run_extraction(factory, offer.tenant, offer.id, extractor, now=FIXED_NOW, **options)


def test_success_audit_and_reviewed_lines_survive_rerun(offer):
    assert run(offer, lambda _: offer.raw)["status"] == "NEEDS_REVIEW"
    session, tenant = offer.session, offer.tenant
    quote = session.get(CarrierQuote, offer.id)
    assert quote.extraction_raw == offer.raw and quote.extracted_at == FIXED_NOW
    assert quote.extraction_model == "fixture" and quote.extraction_schema_version == "carrier_reply_v1"
    freight, thc = repo.list_quote_lines(session, tenant, offer.id)
    assert freight.amount == Decimal("1070") and freight.equipment_type_id and freight.status == "PROPOSED"
    freight.status, freight.raw_label = "EDITED", "Reviewed ocean"
    old_thc_id, freight_id = thc.id, freight.id
    manual = repo.create_quote_line(session, tenant, carrier_quote_id=offer.id, line_no=3, line_source="MANUAL",
                                    raw_label="Custom charge", amount_text="25", status="EDITED")
    manual_id = manual.id
    session.commit()
    assert run(offer, lambda _: offer.raw)["attempt_no"] == 2
    session.expire_all()
    rows = repo.list_quote_lines(session, tenant, offer.id)
    assert {r.raw_label for r in rows} == {"Reviewed ocean", "Custom charge", "Destination THC"}
    assert {freight_id, manual_id} <= {r.id for r in rows} and old_thc_id not in {r.id for r in rows}
    session.commit()
    assert run(offer, lambda _: offer.raw, replace_reviewed=True)["attempt_no"] == 3
    session.expire_all()
    rows = repo.list_quote_lines(session, tenant, offer.id)
    assert manual_id in {r.id for r in rows} and freight_id not in {r.id for r in rows}
    assert {r.raw_label for r in rows} == {"Ocean freight", "Custom charge", "Destination THC"}
    with pytest.raises(ExtractionLimit) as error:
        run(offer, lambda _: pytest.fail("must not call extractor"))
    assert error.value.http_status == 409


@pytest.mark.parametrize("mode,code", [("bad", "SCHEMA_MISMATCH"), ("provider", "LLM_ERROR"),
                                       ("timeout", "LLM_TIMEOUT")])
def test_failure_recorded_and_prior_lines_preserved(offer, mode, code):
    def fail(_):
        if mode == "bad":
            return {**offer.raw, "declined": 1}
        if mode == "timeout":
            raise TimeoutError("private detail")
        raise RuntimeError("private detail")
    with pytest.raises(CarrierExtractionError) as error:
        run(offer, fail)
    assert error.value.code == code and error.value.http_status == 502
    session = offer.session
    quote = session.get(CarrierQuote, offer.id)
    assert quote.status == "EXTRACTION_FAILED" and quote.extraction_error_code == code
    events = repo.list_sourcing_events(session, offer.tenant, entity_id=offer.id)
    assert any(e.action == "EXTRACTION_FAILED" and e.details["code"] == code for e in events)
    assert "private detail" not in str([e.details for e in events])
    session.commit()
    assert run(offer, lambda _: offer.raw)["status"] == "NEEDS_REVIEW"
    with pytest.raises(CarrierExtractionError):
        run(offer, fail)
    session.expire_all()
    assert quote.status == "NEEDS_REVIEW" and len(repo.list_quote_lines(session, offer.tenant, offer.id)) == 2


def test_stale_attempt_cannot_overwrite_newer_result(offer):
    session, tenant = offer.session, offer.tenant
    old = prepare_extraction(session, tenant, offer.id)
    current = prepare_extraction(session, tenant, offer.id)
    with pytest.raises(StaleExtraction) as error:
        record_extraction(session, tenant, offer.id, old.attempt_no, model="old", error_code="LLM_TIMEOUT")
    assert error.value.code == "STALE_EXTRACTION" and error.value.http_status == 409
    quote = session.get(CarrierQuote, offer.id)
    assert quote.extraction_attempts == current.attempt_no and quote.extraction_error_code is None
    assert quote.status == "PENDING_EXTRACTION"
    record_extraction(session, tenant, offer.id, current.attempt_no, model="current", raw=offer.raw, now=FIXED_NOW)
    with pytest.raises(StaleExtraction):
        record_extraction(session, tenant, offer.id, current.attempt_no, model="replay", error_code="LLM_ERROR")
    assert quote.extraction_model == "current" and quote.status == "NEEDS_REVIEW"


@pytest.mark.parametrize("manual", [False, True])
def test_declined_quote_with_and_without_existing_operator_line(offer, manual):
    session = offer.session
    if manual:
        repo.create_quote_line(session, offer.tenant, carrier_quote_id=offer.id, line_no=1, line_source="MANUAL",
                               raw_label="Manual freight", amount_text="90", status="EDITED")
        session.commit()
    declined = {**offer.raw, "declined": True, "decline_reason": "No space", "lines": []}
    assert run(offer, lambda _: declined)["status"] == ("NEEDS_REVIEW" if manual else "DECLINED")
    quote = session.get(CarrierQuote, offer.id)
    assert ("CARRIER_DECLINED_BUT_LINES_PRESENT" in {i["code"] for i in quote.validation_issues}) == manual
