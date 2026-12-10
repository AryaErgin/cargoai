"""LLM call caps and daily budget, kept operator terms, free-time contact guard and maintenance mode."""
from datetime import date
from decimal import Decimal
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from conftest import FIXED_NOW
from database import pilot_rls
from database.models import CarrierQuote, CarrierReplyDocument, SourcingEvent, Tenant
from database.repositories.pricing_rule_repository import create_pricing_rule
from sourcing import llm_budget
from sourcing.customer_drafts import create_customer_draft
from sourcing.customer_quote_template import assert_no_contact_details
from sourcing.document_extraction import parse_document
from sourcing.exceptions import SourcingConflict
from sourcing.extraction import ExtractionLimit
from sourcing.llm_budget import LlmBudgetExhausted, LlmLimitReached
from sourcing.offer_comparison import select_offer
from sourcing.quote_review import update_quote
from sourcing.tariff_pdf import read_pdf
from sourcing.tariff_xlsx import read_tariff
from test_carrier_quote_review import accept, offer as reviewed_offer
from test_carrier_reply_extraction import offer, run  # noqa: F401 -- fixture
from test_document_extraction import attached  # noqa: F401 -- fixture
from test_offer_selection import approve
from test_review_hardening import _Mapper, _sheet


def _budget_events(session, tenant):
    return session.scalars(select(SourcingEvent).where(SourcingEvent.tenant_id == tenant,
                                                       SourcingEvent.entity_type == "LLM_BUDGET")).all()


# --- Per-document LLM call cap -----------------------------------------------------------------------

def _text_pdf(pages):
    """A synthetic PDF with one line of standard-font text per page."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(pages)), pages),
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for number in range(pages):
        content = b"BT /F1 12 Tf 72 700 Td (Page %d ocean freight USD 1500 per 40HC Mersin Shanghai) Tj ET" % (number + 1)
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                       b"/Contents %d 0 R >>" % (5 + 2 * number))
        objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)


def _capped(limit):
    calls = []
    def extract(text):
        if len(calls) >= limit:
            raise LlmLimitReached("cap")
        calls.append(text)
        return SimpleNamespace(lines=[])
    return extract, calls


def test_pdf_pages_past_the_call_cap_are_skipped_with_an_ack():
    extract, calls = _capped(2)
    result = read_pdf(_text_pdf(5), extract)
    assert len(calls) == 2 and len(result["blocks"]) == 2
    limit = [issue for issue in result["issues"] if issue["code"] == "LLM_CALL_LIMIT_REACHED"]
    assert limit == [{"code": "LLM_CALL_LIMIT_REACHED", "severity": "ACK", "line_id": None,
                      "params": {"skipped_pages": [3, 4, 5], "skipped_count": 3}}]
    with pytest.raises(LlmLimitReached):
        read_pdf(_text_pdf(2), _capped(0)[0])


def test_workbook_sheets_past_the_call_cap_are_skipped_with_an_ack():
    from io import BytesIO
    from openpyxl import load_workbook
    book = load_workbook(BytesIO(_sheet(["Embark", "Disembark", "Small box", "Big tall box", "Denom"])))
    for title in ("Second", "Third"):
        copy = book.copy_worksheet(book.active)
        copy.title = title
    stream = BytesIO()
    book.save(stream)

    class Capped(_Mapper):
        calls = 0
        def map_columns(self, rows):
            if Capped.calls >= 1:
                raise LlmLimitReached("cap")
            Capped.calls += 1
            return self.mapping
    result = read_tariff(stream.getvalue(), {"origin_names": ["Mersin"], "destination_names": ["Shanghai"],
                                             "equipment_code": "40HC"}, mapper=Capped("D"))
    assert Capped.calls == 1 and [line["amount_text"] for line in result["lines"]] == ["2500"]
    limit = next(issue for issue in result["issues"] if issue["code"] == "LLM_CALL_LIMIT_REACHED")
    assert limit["severity"] == "ACK" and limit["params"] == {"skipped_sheets": ["Second", "Third"], "skipped_count": 2}


def test_call_cap_config_keeps_room_for_image_transcription(monkeypatch):
    monkeypatch.setenv("CARGOAI_LLM_MAX_CALLS_PER_DOCUMENT", "1")
    with pytest.raises(Exception, match="between 2 and 50"):
        llm_budget.max_calls_per_document()


# --- Tenant daily budget -----------------------------------------------------------------------------

def test_document_calls_charge_the_tenant_budget_and_stop_cleanly(attached, monkeypatch):
    a = attached
    import json
    from evaluation.evaluate_carrier_documents import DATA
    reference = json.loads((DATA / "recorded" / "chat-image.json").read_text())
    calls = []
    args = dict(extractor=SimpleNamespace(model="fixture", extract=lambda item: calls.append("extract") or reference["extraction"]),
                transcriber=SimpleNamespace(transcribe=lambda content: calls.append("transcribe") or reference["transcript"]),
                pii_confirmed=True, now=FIXED_NOW)
    monkeypatch.setenv("CARGOAI_LLM_DAILY_CALLS_PER_TENANT", "1")
    with pytest.raises(LlmBudgetExhausted) as error:
        parse_document(a.factory, a.tenant, a.docs["chat-image.png"], **args)
    # An image needs two calls; with one left nothing is spent and the attempt is not consumed.
    assert error.value.code == "LLM_DAILY_BUDGET_EXHAUSTED" and error.value.http_status == 409
    assert calls == []
    a.session.expire_all()
    assert _budget_events(a.session, a.tenant) == []
    assert a.session.get(CarrierQuote, a.quote).extraction_attempts == 0
    monkeypatch.setenv("CARGOAI_LLM_DAILY_CALLS_PER_TENANT", "2")
    assert parse_document(a.factory, a.tenant, a.docs["chat-image.png"], **args)["parse_status"] == "PARSED"
    assert calls == ["transcribe", "extract"]
    a.session.expire_all()
    assert [event.details["purpose"] for event in _budget_events(a.session, a.tenant)] == [
        "IMAGE_TRANSCRIPTION", "DOCUMENT_EXTRACTION"]
    with pytest.raises(LlmBudgetExhausted):
        parse_document(a.factory, a.tenant, a.docs["paper-offer.pdf"], **args)
    # Another tenant's budget is unaffected.
    other = uuid4()
    assert llm_budget.calls_today(a.session, other) == 0
    monkeypatch.setenv("CARGOAI_LLM_DAILY_CALLS_PER_TENANT", "10")
    calls.clear()
    assert parse_document(a.factory, a.tenant, a.docs["paper-offer.pdf"], **args)["parse_status"] == "PARSED"
    assert calls == ["extract"]


def test_budget_running_out_mid_pdf_keeps_the_document_pending():
    def extract(text):
        raise LlmBudgetExhausted("used up")
    with pytest.raises(LlmBudgetExhausted):
        read_pdf(_text_pdf(3), extract)


def test_reply_extraction_refused_when_the_budget_is_used_up(offer, monkeypatch):
    monkeypatch.setenv("CARGOAI_LLM_DAILY_CALLS_PER_TENANT", "1")
    run(offer, lambda _: offer.raw)
    with pytest.raises(LlmBudgetExhausted):
        run(offer, lambda _: pytest.fail("no provider call after the budget is used up"))
    offer.session.expire_all()
    quote = offer.session.get(CarrierQuote, offer.id)
    assert quote.extraction_attempts == 1  # the refused attempt was not consumed


# --- Re-extraction keeps operator and document terms -------------------------------------------------

def test_reextraction_keeps_operator_terms_and_flags_the_difference(offer):
    run(offer, lambda _: offer.raw)
    session = offer.session
    session.expire_all()
    update_quote(session, offer.tenant, offer.id, {"valid_to": "2026-12-20", "free_time_text": "14 days",
                                                    "reason_code": "CARRIER_CLARIFIED"}, now=FIXED_NOW)
    session.commit()
    changed = {**offer.raw, "valid_to": "2026-12-31", "valid_from": None, "free_time_text": None}
    run(offer, lambda _: changed)
    session.expire_all()
    quote = session.get(CarrierQuote, offer.id)
    assert quote.valid_to == date(2026, 12, 20) and quote.free_time_text == "14 days"
    assert quote.valid_from == date(2026, 11, 9)  # absent from the new extraction: kept
    assert {"code": "EXTRACTED_TERMS_DIFFER", "severity": "ACK", "line_id": None,
            "params": {"field": "valid_to", "resolution": "KEPT_OPERATOR_VALUE"}} in quote.validation_issues
    # Agreement with the operator value raises nothing.
    run(offer, lambda _: {**offer.raw, "valid_to": "2026-12-20", "free_time_text": " 14  DAYS"})
    session.expire_all()
    quote = session.get(CarrierQuote, offer.id)
    assert not any(i["code"] == "EXTRACTED_TERMS_DIFFER" for i in quote.validation_issues)


def test_reextraction_without_operator_edit_updates_terms_with_an_ack(offer):
    run(offer, lambda _: {**offer.raw, "transit_days_min": 20, "transit_days_max": 25})
    run(offer, lambda _: {**offer.raw, "valid_to": "2026-12-31", "transit_days_min": 22, "transit_days_max": None})
    offer.session.expire_all()
    quote = offer.session.get(CarrierQuote, offer.id)
    assert quote.valid_to == date(2026, 12, 31)
    assert (quote.transit_days_min, quote.transit_days_max) == (22, 25)  # a missing half is never erased
    differ = [i["params"] for i in quote.validation_issues if i["code"] == "EXTRACTED_TERMS_DIFFER"]
    assert differ == [{"field": "valid_to", "resolution": "REPLACED"}, {"field": "transit", "resolution": "REPLACED"}]


# --- Free time contact details -----------------------------------------------------------------------

@pytest.mark.parametrize("text", ["14 days, ask ops@carrier.example", "call +90 532 123 45 67", "0532 123 45 67 arayın",
                                  "see www.carrier.example/tariff", "+44 20 7946 0958", "(0212) 555 12 34",
                                  "https://carrier.example/dnd"])
def test_free_time_with_contact_details_is_blocked(text):
    with pytest.raises(SourcingConflict) as error:
        assert_no_contact_details(text)
    assert error.value.code == "CUSTOMER_DRAFT_CONTACT_DETAILS"


@pytest.mark.parametrize("text", ["14 days free time at destination", "21 gün serbest süre, 01.12.2026 - 31.12.2026",
                                  "valid 01.12.2026-31.12.2026, 14 days", "combined 2026-12-01/2026-12-31",
                                  "USD 75/day 1-5, USD 150/day thereafter", "14+7 days (DEM/DET), 20GP 40HC"])
def test_ordinary_free_time_passes(text):
    assert_no_contact_details(text)


def test_customer_draft_refuses_free_time_with_contact(sourcing_world):
    w = sourcing_world
    q, line, rfq = reviewed_offer(w)
    accept(w, q, line)
    approve(w, q)
    select_offer(w.session, w.tenant_id, rfq.quote_request_id, q.id)
    create_pricing_rule(w.session, w.tenant_id, name="Margin", priority=200, mode="OCEAN_FCL", rule_type="PERCENT_MARKUP",
                        currency=None, value=Decimal("20"), **w.lane("TRMER", "CNSHA"))
    payload = {"language": "en", "acknowledged_warnings": ["RATE_SCOPE_INCOMPLETE"], "confirm_free_time": True}
    q.free_time_text = "14 days; questions to dnd@line.example"
    with pytest.raises(SourcingConflict) as error:
        create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, payload)
    assert error.value.code == "CUSTOMER_DRAFT_CONTACT_DETAILS"
    q.free_time_text = "14 days combined"
    assert "14 days combined" in create_customer_draft(w.session, w.tenant_id, rfq.quote_request_id, payload)["body"]


# --- Maintenance mode (logic; the real-PostgreSQL test is in test_pilot_rls.py) ----------------------

class _FakeConnection:
    def __init__(self, role="demo_maint", login="demo_maint", problem=None):
        self.dialect = SimpleNamespace(name="postgresql")
        self.role, self.login, self.problem = role, login, problem

    def exec_driver_sql(self, sql):
        return SimpleNamespace(one=lambda: (self.role, self.login))


@pytest.mark.parametrize("connection, message", [
    (_FakeConnection(), None),
    (_FakeConnection(login="someone_else"), "SET ROLE"),
    (_FakeConnection(problem="The maintenance role needs BYPASSRLS"), "BYPASSRLS"),
])
def test_maintenance_mode_checks_the_login(monkeypatch, connection, message):
    monkeypatch.setenv("CARGOAI_DB_MAINTENANCE", "1")
    monkeypatch.setattr(pilot_rls, "_maintenance_problem", lambda conn, role: conn.problem)
    monkeypatch.setattr(pilot_rls, "_state", lambda conn: pytest.fail("maintenance skips tenant policy checks"))
    if message is None:
        pilot_rls.begin_tenant_transaction(connection, None)
    else:
        with pytest.raises(pilot_rls.PilotIsolationError, match=message):
            pilot_rls.begin_tenant_transaction(connection, None)


def test_maintenance_flag_is_validated(monkeypatch):
    monkeypatch.setenv("CARGOAI_DB_MAINTENANCE", "yes")
    with pytest.raises(pilot_rls.PilotIsolationError):
        pilot_rls.maintenance()


def test_api_refuses_to_start_in_maintenance_mode():
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "CARGOAI_DB_MAINTENANCE": "1", "OPENAI_API_KEY": "offline-test-placeholder"}
    result = subprocess.run([sys.executable, "-c", "import api.main"], cwd=root, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode != 0 and "CARGOAI_DB_MAINTENANCE=1 is for host maintenance tools" in result.stderr
