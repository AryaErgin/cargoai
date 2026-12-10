"""Door-to-door group B2: inland tariff service, column mapping (fake LLM), service fees and operator API."""
from datetime import date
from io import BytesIO
import re
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import func, select

from database.models import InlandTariffVersion, SourcingEvent
from database.session import tenant_session_factory
from sourcing import inland_tariffs as svc, llm_budget, service_fees
from sourcing.exceptions import CarrierExtractionError, InvalidSourcingRequest, InvalidTransition, SourcingConflict, SourcingNotFound
from sourcing.inbound_files import FileRejected
from test_inland_tariffs_b1 import HEADER, xlsx

pytestmark = pytest.mark.usefixtures("no_network")
D = date(2027, 1, 1)
MESSY = ("Yer adı", "Varış", "Kap 1", "Kap 2")
MAPPING = {"header_row": 1, "place_col": "A", "province_col": None, "district_col": None, "port_col": "B",
           "currency_col": None, "weight_col": None, "weight_unit": None,
           "equipment_columns": [{"equipment": "40GP", "column": "C", "currency": "TRY"}]}


def tariff(*rows):
    return xlsx(HEADER, *rows)


def clean(gebze="1.250,00", catalca="9.800,50"):
    return tariff(("Kocaeli", "Gebze", "Ambarlı", gebze, None, None, "TRY"),
                  ("İstanbul", "Çatalca", "Ambarlı", catalca, None, None, "TRY"))


def upload(w, content, tenant=None, **values):
    values = {"family_name": "Kocaeli trucks", "direction": "PRE_CARRIAGE", "valid_from": D, **values}
    return svc.upload_version(w.session, tenant or w.tenant_id, content, **values)


def activate(w, version, acks=(), tenant=None):
    return svc.activate_version(w.session, tenant or w.tenant_id, UUID(version["version_id"]), list(acks))


def events(w, action):
    return w.session.scalar(select(func.count()).select_from(SourcingEvent).where(SourcingEvent.action == action))


def active_count(w, family_id):
    return w.session.scalar(select(func.count()).select_from(InlandTariffVersion).where(
        InlandTariffVersion.family_id == UUID(family_id), InlandTariffVersion.status == "ACTIVE"))


# --- upload, activation, supersede -------------------------------------------------------------------------

def test_upload_is_idempotent_on_checksum(sourcing_world):
    w = sourcing_world
    content = clean()  # openpyxl stamps the save time: reuse the same bytes for an identical file
    first = upload(w, content, original_filename="C:\\Users\\op\\ocak.xlsx")
    assert first["created"] and first["rows_count"] == 2 and first["status"] == "DRAFT" and first["version_no"] == 1
    assert first["mapping_source"] == "HEADER_SYNONYMS" and first["original_filename"] == "ocak.xlsx"
    assert first["issues"] == [] and "content" not in first and first["content_available"]
    again = upload(w, content, original_filename="renamed.xlsx")
    assert not again["created"] and again["version_id"] == first["version_id"]
    assert events(w, "VERSION_UPLOADED") == 1
    by_id = svc.upload_version(w.session, w.tenant_id, clean("1.300,00"), family_id=UUID(first["family_id"]), valid_from=D)
    assert by_id["created"] and by_id["version_no"] == 2 and by_id["family_id"] == first["family_id"]
    for bad in ({"family_id": UUID(first["family_id"])}, {"family_name": None}, {"family_name": "New", "direction": None},
                {"family_name": "New", "default_currency": "KDV"}, {"valid_to": date(2026, 1, 1)}):
        with pytest.raises(InvalidSourcingRequest):
            upload(w, clean("1.400,00"), **bad)
    with pytest.raises(FileRejected) as error:
        upload(w, b"%PDF-1.4 x")
    assert error.value.code in {"INVALID_DOCUMENT", "UNSUPPORTED_FILE_TYPE"}


def test_activation_acks_and_atomic_supersede(sourcing_world):
    w = sourcing_world
    v1 = upload(w, clean())
    assert activate(w, v1)["status"] == "ACTIVE"
    v2 = upload(w, clean("1.500,00"))  # +20 %
    assert v2["diff_summary"]["summary"]["pct_max"] == "20.00"
    with pytest.raises(svc.WarningsNotAcknowledged) as error:
        activate(w, v2)
    assert error.value.metadata == {"missing": ["TARIFF_LARGE_CHANGE"]} and error.value.http_status == 409
    assert active_count(w, v1["family_id"]) == 1
    assert svc.version_detail(w.session, w.tenant_id, UUID(v1["version_id"]))["status"] == "ACTIVE"
    done = activate(w, v2, ["TARIFF_LARGE_CHANGE", "IRRELEVANT"])
    assert done["status"] == "ACTIVE" and done["acknowledged_warnings"] == ["TARIFF_LARGE_CHANGE"]
    assert svc.version_detail(w.session, w.tenant_id, UUID(v1["version_id"]))["status"] == "SUPERSEDED"
    assert active_count(w, v1["family_id"]) == 1
    with pytest.raises(InvalidTransition):
        activate(w, v1)
    # A draft compared with an older ACTIVE version is compared again at activation.
    v3 = upload(w, clean("1.200,00"))
    v4 = upload(w, clean("1.210,00"))
    activate(w, v3, ["TARIFF_LARGE_CHANGE"])
    assert activate(w, v4)["diff_summary"]["baseline_version_id"] == v3["version_id"]
    assert active_count(w, v1["family_id"]) == 1


def test_activation_blocked_by_blocking_issues_and_unconfirmed_amounts(sourcing_world):
    w = sourcing_world
    broken = upload(w, tariff(("Kocaeli", "Gebze", "Haydarpaşa", "1.000,00", None, None, "TRY"),
                              ("Kocaeli", "Körfez", "Ambarlı", "1.000,00", None, None, "TRY")))
    with pytest.raises(svc.BlockingIssues) as error:
        activate(w, broken)
    assert error.value.metadata == {"codes": ["UNKNOWN_PORT"]}
    ambiguous = upload(w, tariff(("Kocaeli", "Gebze", "Ambarlı", "1.250", "1.500,00", None, "TRY")), family_name="Other")
    with pytest.raises(svc.UnconfirmedAmounts):
        activate(w, ambiguous, ["AMBIGUOUS_NUMBER_FORMAT"])
    detail = svc.version_detail(w.session, w.tenant_id, UUID(ambiguous["version_id"]))
    row = next(r for r in detail["rows"] if r["amount"] is None)
    other = next(r for r in detail["rows"] if r["amount"] is not None)
    with pytest.raises(InvalidTransition):
        svc.confirm_amount(w.session, w.tenant_id, UUID(ambiguous["version_id"]), UUID(other["row_id"]), "1500")
    with pytest.raises(SourcingNotFound):
        svc.confirm_amount(w.session, w.tenant_id, UUID(broken["version_id"]), UUID(row["row_id"]), "1250")
    with pytest.raises(InvalidSourcingRequest):
        svc.confirm_amount(w.session, w.tenant_id, UUID(ambiguous["version_id"]), UUID(row["row_id"]), "0")
    confirmed = svc.confirm_amount(w.session, w.tenant_id, UUID(ambiguous["version_id"]), UUID(row["row_id"]), "1250")
    assert confirmed["issues"] == [] and events(w, "AMOUNT_CONFIRMED") == 1
    assert activate(w, ambiguous)["status"] == "ACTIVE"
    rows = svc.version_detail(w.session, w.tenant_id, UUID(ambiguous["version_id"]))["rows"]
    assert {r["amount"] for r in rows} == {"1250.000000", "1500.000000"}


def test_reject_version(sourcing_world):
    w = sourcing_world
    content = clean()
    version = upload(w, content)
    with pytest.raises(InvalidSourcingRequest):
        svc.reject_version(w.session, w.tenant_id, UUID(version["version_id"]), "  ")
    rejected = svc.reject_version(w.session, w.tenant_id, UUID(version["version_id"]), "Wrong trucker")
    assert rejected["status"] == "REJECTED" and events(w, "VERSION_REJECTED") == 1
    event = w.session.scalar(select(SourcingEvent).where(SourcingEvent.action == "VERSION_REJECTED"))
    assert "Wrong trucker" not in str(event.details)
    for action in (lambda: svc.reject_version(w.session, w.tenant_id, UUID(version["version_id"]), "again"),
                   lambda: activate(w, version)):
        with pytest.raises(InvalidTransition):
            action()
    with pytest.raises(svc.FileAlreadyUploaded) as error:
        upload(w, content)
    assert error.value.metadata == {"version_id": version["version_id"], "status": "REJECTED"}
    assert error.value.http_status == 409


def test_reupload_of_superseded_file_conflicts_and_family_attributes_must_match(sourcing_world):
    w = sourcing_world
    content = clean()
    first = upload(w, content)
    activate(w, first)
    assert not upload(w, content)["created"]  # ACTIVE: idempotent
    activate(w, upload(w, clean("1.260,00")))
    with pytest.raises(svc.FileAlreadyUploaded) as error:
        upload(w, content)
    assert error.value.metadata["status"] == "SUPERSEDED"
    for values in ({"direction": "ON_CARRIAGE"}, {"default_currency": "USD"},
                   {"family_name": None, "family_id": UUID(first["family_id"]), "supplier_id": uuid4()}):
        with pytest.raises(svc.FamilyMismatch):
            upload(w, clean("1.270,00"), **values)


@pytest.mark.parametrize("value", ["abc", "1e", "", "NaN", "Infinity", None])
def test_unparsable_decimals_are_invalid_requests(sourcing_world, value):
    w = sourcing_world
    version = upload(w, tariff(("Kocaeli", "Gebze", "Ambarlı", "1.250", None, None, "TRY")))
    activate(w, upload(w, clean(), family_name="Active family"))
    row = svc.version_detail(w.session, w.tenant_id, UUID(version["version_id"]))["rows"][0]
    family = svc.list_families(w.session, w.tenant_id)[0]["family_id"]
    for call in (lambda: svc.confirm_amount(w.session, w.tenant_id, UUID(version["version_id"]), UUID(row["row_id"]), value),
                 lambda: svc.create_adjusted_version(w.session, w.tenant_id, UUID(family), value, D, "Fuel"),
                 lambda: service_fees.create_fee(w.session, w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE", amount=value,
                                                 currency="TRY", valid_from=D)):
        with pytest.raises(InvalidSourcingRequest):
            call()


def test_adjusted_version_diff_equals_percent(sourcing_world):
    w = sourcing_world
    family = upload(w, clean("999,99", "1.250,00"))
    with pytest.raises(InvalidTransition):
        svc.create_adjusted_version(w.session, w.tenant_id, UUID(family["family_id"]), "8", D, "Fuel +8%")
    activate(w, family)
    for bad in ("0", "-60", "150", "1.23456"):
        with pytest.raises(InvalidSourcingRequest):
            svc.create_adjusted_version(w.session, w.tenant_id, UUID(family["family_id"]), bad, D, "Fuel")
    adjusted = svc.create_adjusted_version(w.session, w.tenant_id, UUID(family["family_id"]), "8", date(2027, 2, 1), "Fuel +8%")
    assert adjusted["created_from"] == "PERCENT_ADJUSTMENT" and adjusted["parent_version_id"] == family["version_id"]
    assert adjusted["adjustment_percent"] == "8.0000" and adjusted["mapping_source"] == "HEADER_SYNONYMS"
    diff = svc.version_diff(w.session, w.tenant_id, UUID(adjusted["version_id"]))
    assert [item["pct"] for item in diff["items"]] == ["8.00", "8.00"]
    assert sorted(item["new_amount"] for item in diff["items"]) == ["1079.990000", "1350.000000"]  # 999.99 x 1.08 = 1079.9892
    assert diff["issues"] == []
    assert activate(w, adjusted)["status"] == "ACTIVE"
    big = svc.create_adjusted_version(w.session, w.tenant_id, UUID(family["family_id"]), "20", date(2027, 3, 1), "Fuel +20%")
    with pytest.raises(svc.WarningsNotAcknowledged):
        activate(w, big)
    assert activate(w, big, ["TARIFF_LARGE_CHANGE"])["status"] == "ACTIVE"
    assert active_count(w, family["family_id"]) == 1


def test_adjustment_cannot_replace_a_newer_active_version(sourcing_world):
    w = sourcing_world
    v1 = upload(w, clean())
    activate(w, v1)
    v2 = svc.create_adjusted_version(w.session, w.tenant_id, UUID(v1["family_id"]), "8", date(2027, 2, 1), "Fuel +8%")
    v3 = upload(w, clean("1.300,00"))
    activate(w, v3)
    with pytest.raises(svc.AdjustmentBaseChanged) as error:
        activate(w, v2, ["TARIFF_LARGE_CHANGE", "TARIFF_ROWS_REMOVED"])
    assert error.value.code == "ADJUSTMENT_BASE_CHANGED" and error.value.http_status == 409
    assert error.value.metadata == {"parent_version_id": v1["version_id"], "active_version_id": v3["version_id"]}
    assert svc.version_detail(w.session, w.tenant_id, UUID(v3["version_id"]))["status"] == "ACTIVE"


# --- mapping reuse and LLM mapper ---------------------------------------------------------------------------

def messy(amount="1.000,00"):
    return xlsx(MESSY, ("Gebze", "Ambarlı", amount, "x"), ("Çorlu", "Mersin", "900,00", "y"))


def test_operator_mapping_is_reused_by_header_fingerprint(sourcing_world):
    w = sourcing_world
    first = upload(w, messy())
    assert first["rows_count"] == 0 and first["mapping_source"] is None
    assert [i["code"] for i in first["issues"]] == ["TARIFF_HEADERS_UNRESOLVED", "TARIFF_NO_READABLE_SHEET"]
    with pytest.raises(InvalidSourcingRequest):
        svc.confirm_mapping(w.session, w.tenant_id, UUID(first["version_id"]), {"Nope": MAPPING})
    with pytest.raises(FileRejected):  # equipment column header must exist
        svc.confirm_mapping(w.session, w.tenant_id, UUID(first["version_id"]),
                            {"Tarife": {**MAPPING, "equipment_columns": [{"equipment": "40GP", "column": "F", "currency": None}]}})
    confirmed = svc.confirm_mapping(w.session, w.tenant_id, UUID(first["version_id"]), {"Tarife": MAPPING})
    assert confirmed["mapping_source"] == "MANUAL" and confirmed["rows_count"] == 2 and confirmed["issues"] == []
    activate(w, confirmed)
    second = upload(w, messy("1.050,00"))
    assert second["mapping_source"] == "PREVIOUS_VERSION" and second["rows_count"] == 2
    assert second["mapping"]["sheets"][0]["mapping"]["equipment_columns"][0]["column"] == "C"
    event = w.session.scalars(select(SourcingEvent).where(SourcingEvent.action == "VERSION_UPLOADED")
                              .order_by(SourcingEvent.created_at)).all()[-1]
    assert event.details["mapping_from_version_id"] == first["version_id"]
    assert activate(w, second)["status"] == "ACTIVE"
    other_layout = upload(w, xlsx(("Yer adı", "Liman?", "Kap"), ("Gebze", "Ambarlı", "1.000,00")))
    assert other_layout["mapping_source"] is None and other_layout["rows_count"] == 0


class FakeMapper:
    model = "fake-haulage-mapper"

    def __init__(self, result):
        self.result, self.calls = result, []

    def map_columns(self, rows):
        self.calls.append(rows)
        return self.result


def factory(w, sourcing_engine):
    w.session.commit()
    return tenant_session_factory(sourcing_engine, w.tenant_id)


def test_llm_mapping_is_charged_bounded_and_needs_ack(sourcing_world, sourcing_engine):
    w = sourcing_world
    rows = [("Gebze", "Ambarlı", "1.000,00", "x")] + [(f"Yer {n}", "Mersin", "900,00", "y") for n in range(13)]
    version = upload(w, xlsx(MESSY, *rows))
    mapper = FakeMapper(MAPPING)
    result = svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=mapper)
    sample, = mapper.calls
    assert len(sample) == 12 and all(set(cell) == {"ref", "text"} for row in sample for cell in row)
    assert max(int(re.sub("[A-Z]", "", row[0]["ref"])) for row in sample) == 12
    assert result["mapping_source"] is None and result["rows_count"] == 14
    assert [i["code"] for i in result["issues"]] == ["MAPPING_BY_LLM_CONFIRM"]
    w.session.expire_all()
    assert llm_budget.calls_today(w.session, w.tenant_id) == 1 and events(w, "LLM_MAPPING_CALL") == 1
    with pytest.raises(svc.WarningsNotAcknowledged) as error:
        activate(w, version)
    assert error.value.metadata == {"missing": ["MAPPING_BY_LLM_CONFIRM"]}
    done = activate(w, version, ["MAPPING_BY_LLM_CONFIRM"])
    assert done["mapping_source"] == "LLM_CONFIRMED" and done["mapping"]["sheets"][0]["origin"] == "LLM_CONFIRMED"
    with pytest.raises(InvalidTransition):  # not a draft any more
        svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=mapper)


@pytest.mark.parametrize("result", [
    {**MAPPING, "amount": "1000"},  # schema violation: amounts are never mapped
    {**MAPPING, "equipment_columns": [{"equipment": "20GP", "column": "C", "currency": None}]},
    {**MAPPING, "port_col": "Z"}])
def test_llm_mapping_rejections(sourcing_world, sourcing_engine, result):
    w = sourcing_world
    header = ("Yer adı", "Varış", "40' konteyner", "Kap 2") if result["equipment_columns"][0]["equipment"] == "20GP" else MESSY
    version = upload(w, xlsx(header, ("Gebze", "Ambarlı", "1.000,00", "x")))
    with pytest.raises(FileRejected) as error:
        svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=FakeMapper(result))
    assert error.value.code == "INVALID_COLUMN_MAPPING"
    w.session.expire_all()
    assert llm_budget.calls_today(w.session, w.tenant_id) == 1 and events(w, "LLM_MAPPING_FAILED") == 1
    assert svc.version_detail(w.session, w.tenant_id, UUID(version["version_id"]))["rows_count"] == 0


def test_llm_mapping_budget_and_provider_errors(sourcing_world, sourcing_engine, monkeypatch):
    w = sourcing_world
    version = upload(w, messy())
    monkeypatch.setenv("CARGOAI_LLM_DAILY_CALLS_PER_TENANT", "1")
    llm_budget.charge_llm_call(w.session, w.tenant_id, "OTHER", "API")
    mapper = FakeMapper(MAPPING)
    with pytest.raises(llm_budget.LlmBudgetExhausted):
        svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=mapper)
    assert mapper.calls == []
    monkeypatch.setenv("CARGOAI_LLM_DAILY_CALLS_PER_TENANT", "100")

    class Broken(FakeMapper):
        def map_columns(self, rows):
            raise TimeoutError

    with pytest.raises(CarrierExtractionError) as error:
        svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=Broken(None))
    assert error.value.code == "LLM_ERROR"
    monkeypatch.setenv("CARGOAI_LLM_MAX_CALLS_PER_DOCUMENT", "2")
    with pytest.raises(FileRejected):
        svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=FakeMapper({}))
    with pytest.raises(llm_budget.LlmLimitReached):
        svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=mapper)


def sheets(*names, amount="1.000,00"):
    book = Workbook()
    book.remove(book.active)
    for name in names:
        sheet = book.create_sheet(name)
        for row in (MESSY, (f"Gebze {name}", "Ambarlı", amount, "x")):
            sheet.append(row)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def test_partial_manual_mapping_keeps_the_llm_ack_of_other_sheets(sourcing_world, sourcing_engine):
    w = sourcing_world
    content = sheets("A", "B")
    version = upload(w, content)
    proposed = svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=FakeMapper(MAPPING))
    assert [i for i in proposed["issues"] if i["code"] == "MAPPING_BY_LLM_CONFIRM"][0]["params"] == {"sheets": ["A", "B"]}
    partial = svc.confirm_mapping(w.session, w.tenant_id, UUID(version["version_id"]), {"A": MAPPING})
    assert partial["mapping_source"] is None and partial["amounts_to_confirm"] == 0
    assert [i["params"] for i in partial["issues"] if i["code"] == "MAPPING_BY_LLM_CONFIRM"] == [{"sheets": ["B"]}]
    assert {item["sheet"]: item["origin"] for item in partial["mapping"]["sheets"]} == {"A": "MANUAL", "B": "LLM"}
    with pytest.raises(svc.WarningsNotAcknowledged):
        activate(w, partial)
    full = svc.confirm_mapping(w.session, w.tenant_id, UUID(version["version_id"]), {"B": MAPPING})
    assert full["mapping_source"] == "MANUAL" and full["issues"] == []
    # The unconfirmed proposal of a draft is never reused by the next upload of the same layout.
    w2 = upload(w, sheets("A", "B"), family_name="Second")
    svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(w2["version_id"]), mapper=FakeMapper(MAPPING))
    again = upload(w, sheets("A", "B", amount="1.100,00"), family_name="Second")
    assert again["mapping_source"] is None and again["rows_count"] == 0


def test_llm_mapping_is_stale_when_a_manual_mapping_is_saved_meanwhile(sourcing_world, sourcing_engine):
    w = sourcing_world
    version = upload(w, messy())
    sessions = factory(w, sourcing_engine)

    class Racing(FakeMapper):
        def map_columns(self, rows):
            with sessions() as session:
                svc.confirm_mapping(session, w.tenant_id, UUID(version["version_id"]), {"Tarife": MAPPING})
                session.commit()
            return super().map_columns(rows)

    with pytest.raises(svc.MappingChanged):
        svc.map_columns(sessions, w.tenant_id, UUID(version["version_id"]), mapper=Racing(MAPPING))
    w.session.expire_all()
    assert svc.version_detail(w.session, w.tenant_id, UUID(version["version_id"]))["mapping_source"] == "MANUAL"


def test_llm_mapping_refuses_up_front_when_calls_do_not_suffice(sourcing_world, sourcing_engine, monkeypatch):
    w = sourcing_world
    monkeypatch.setenv("CARGOAI_LLM_MAX_CALLS_PER_DOCUMENT", "2")
    version = upload(w, sheets("A", "B"))
    three = upload(w, sheets("A", "B", "C"), family_name="Three")
    mapper = FakeMapper(MAPPING)
    with pytest.raises(llm_budget.LlmLimitReached):
        svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(three["version_id"]), mapper=mapper)
    w.session.expire_all()
    assert mapper.calls == [] and llm_budget.calls_today(w.session, w.tenant_id) == 0
    assert svc.map_columns(factory(w, sourcing_engine), w.tenant_id, UUID(version["version_id"]), mapper=mapper)["rows_count"] == 2


def test_haulage_schema_file_matches_contract():
    import json
    from pathlib import Path
    from sourcing.haulage_mapping import HaulageMapping
    schema = json.loads((Path(__file__).resolve().parents[1] / "app" / "haulage_mapping.schema.json").read_text("utf-8"))
    assert set(schema["properties"]) == set(schema["required"]) == set(HaulageMapping.model_fields)
    assert schema["additionalProperties"] is False
    assert not any("amount" in key for key in json.dumps(schema).split('"'))


# --- service fees -------------------------------------------------------------------------------------------

def test_service_fee_overlap_and_close_keep_history(sourcing_world):
    w = sourcing_world
    fee = dict(code="EXPORT_CUSTOMS_CLEARANCE", amount="2500.00", currency="TRY", valid_from=D)
    general = service_fees.create_fee(w.session, w.tenant_id, **fee)
    assert general["amount"] == "2500.00" and general["port_location_id"] is None
    with pytest.raises(SourcingConflict):
        service_fees.create_fee(w.session, w.tenant_id, **{**fee, "valid_from": date(2027, 6, 1)})
    mersin = service_fees.create_fee(w.session, w.tenant_id, **fee, port_location_id=w.locations["TRMER"])
    assert mersin["port_name"] == "Mersin"
    with pytest.raises(SourcingConflict):
        service_fees.create_fee(w.session, w.tenant_id, **fee, port_location_id=w.locations["TRMER"])
    bounded = service_fees.create_fee(w.session, w.tenant_id, **{**fee, "valid_from": date(2026, 1, 1),
                                                                 "valid_to": date(2026, 12, 31)},
                                      port_location_id=w.locations["TRAMR"])
    assert bounded["valid_to"] == "2026-12-31"
    for bad in ({"currency": "KDV"}, {"amount": "0"}, {"code": "DUTY"}, {"valid_to": date(2026, 1, 1)}):
        with pytest.raises(InvalidSourcingRequest):
            service_fees.create_fee(w.session, w.tenant_id, **{**fee, **bad})
    with pytest.raises(SourcingNotFound):
        service_fees.create_fee(w.session, w.tenant_id, **fee, port_location_id=uuid4())
    closed = service_fees.close_fee(w.session, w.tenant_id, UUID(general["fee_id"]), valid_to=date(2027, 5, 31))
    assert not closed["is_active"] and closed["valid_to"] == "2027-05-31"
    with pytest.raises(InvalidTransition):
        service_fees.close_fee(w.session, w.tenant_id, UUID(general["fee_id"]))
    with pytest.raises(SourcingConflict):  # the closed fee still covers May 2027
        service_fees.create_fee(w.session, w.tenant_id, **{**fee, "valid_from": date(2027, 5, 1)})
    replacement = service_fees.create_fee(w.session, w.tenant_id, **{**fee, "amount": "2750", "valid_from": date(2027, 6, 1)})
    history = service_fees.list_fees(w.session, w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE")
    assert {f["fee_id"] for f in history} == {general["fee_id"], mersin["fee_id"], bounded["fee_id"], replacement["fee_id"]}
    assert len(service_fees.list_fees(w.session, w.tenant_id, active_only=True)) == 3
    assert events(w, "FEE_CREATED") == 4 and events(w, "FEE_CLOSED") == 1


def test_close_fee_always_records_an_end_date(sourcing_world):
    w = sourcing_world
    fee = service_fees.create_fee(w.session, w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE", amount="100", currency="TRY",
                                  valid_from=date(2026, 1, 1))
    closed = service_fees.close_fee(w.session, w.tenant_id, UUID(fee["fee_id"]), today=date(2026, 12, 11))
    assert closed["valid_to"] == "2026-12-11"
    future = service_fees.create_fee(w.session, w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE", amount="120",
                                     currency="TRY", valid_from=date(2027, 1, 1), valid_to=date(2027, 12, 31))
    for kwargs in ({"today": date(2026, 12, 11)}, {"valid_to": date(2028, 1, 1)}):
        with pytest.raises(InvalidSourcingRequest):
            service_fees.close_fee(w.session, w.tenant_id, UUID(future["fee_id"]), **kwargs)
    assert service_fees.close_fee(w.session, w.tenant_id, UUID(future["fee_id"]),
                                  valid_to=date(2027, 1, 1))["valid_to"] == "2027-01-01"


# --- tenant isolation ---------------------------------------------------------------------------------------

def test_two_tenant_isolation_over_every_service_function(sourcing_world, sourcing_engine):
    w = sourcing_world
    other = w.new_tenant("tenant-b")
    version = upload(w, tariff(("Kocaeli", "Gebze", "Ambarlı", "1.250", None, None, "TRY")))
    row = svc.version_detail(w.session, w.tenant_id, UUID(version["version_id"]))["rows"][0]
    fee = service_fees.create_fee(w.session, w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE", amount="1", currency="TRY",
                                  valid_from=D)
    family_id, version_id, row_id = UUID(version["family_id"]), UUID(version["version_id"]), UUID(row["row_id"])
    calls = [
        lambda: svc.upload_version(w.session, other, clean(), family_id=family_id, valid_from=D),
        lambda: svc.version_detail(w.session, other, version_id),
        lambda: svc.version_diff(w.session, other, version_id),
        lambda: svc.row_source(w.session, other, row_id),
        lambda: svc.confirm_mapping(w.session, other, version_id, {"Tarife": MAPPING}),
        lambda: svc.confirm_amount(w.session, other, version_id, row_id, "1250"),
        lambda: svc.activate_version(w.session, other, version_id, []),
        lambda: svc.reject_version(w.session, other, version_id, "no"),
        lambda: svc.create_adjusted_version(w.session, other, family_id, "5", D, "fuel"),
        lambda: service_fees.close_fee(w.session, other, UUID(fee["fee_id"])),
        lambda: svc.map_columns(tenant_session_factory(sourcing_engine, other), other, version_id, mapper=FakeMapper(MAPPING)),
    ]
    for index, call in enumerate(calls):
        if index == len(calls) - 1:
            w.session.commit()
        with pytest.raises(SourcingNotFound):
            call()
    assert svc.list_families(w.session, other) == [] and service_fees.list_fees(w.session, other) == []
    # Tenant B uploading the same file into its own family of the same name is independent.
    own = svc.upload_version(w.session, other, clean(), family_name="Kocaeli trucks", direction="PRE_CARRIAGE", valid_from=D)
    assert own["created"] and own["family_id"] != version["family_id"]
    assert svc.version_detail(w.session, w.tenant_id, version_id)["status"] == "DRAFT"
    source = svc.row_source(w.session, w.tenant_id, row_id)
    assert source["cell_ref"] == "D2" and any(cell["text"] == "1.250" for cell in source["cells"])


# --- API -----------------------------------------------------------------------------------------------------

TARIFFS = "/internal/inland-tariffs"


@pytest.fixture
def api(sourcing_engine, sourcing_world, monkeypatch):
    from api import internal_sourcing, main
    monkeypatch.setenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", "1")
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(sourcing_world.tenant_id))
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: sourcing_engine)
    sourcing_world.session.commit()
    yield TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100))
    main.app.dependency_overrides.clear()


def _inland_routes():
    from api import main
    return [(path, method) for path, methods in main.app.openapi()["paths"].items()
            if path.startswith((TARIFFS, "/internal/service-fees")) for method in methods]


@pytest.mark.parametrize("path,method", _inland_routes())
def test_inland_routes_closed_outside_operator_mode(path, method, monkeypatch):
    from api import main
    monkeypatch.delenv("CARGOAI_LOCAL_INTERNAL_OPERATOR", raising=False)
    client = TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100))
    response = client.request(method, re.sub(r"\{[^}]+\}", str(uuid4()), path))
    assert response.status_code == 403 and response.headers["Cache-Control"] == "no-store"


def test_api_upload_activate_diff_and_shapes(api, sourcing_world):
    params = {"family_name": "Kocaeli trucks", "direction": "PRE_CARRIAGE", "valid_from": "2027-01-01", "filename": "ocak.xlsx"}
    content = clean()  # same bytes for the idempotency check (openpyxl stamps the save time)
    response = api.post(TARIFFS + "/upload", params=params, content=content)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] and body["rows_count"] == 2 and "content" not in body and body["original_filename"] == "ocak.xlsx"
    assert api.post(TARIFFS + "/upload", params=params, content=content).json()["created"] is False
    assert api.post(TARIFFS + "/upload", params={**params, "surprise": "1"}, content=clean()).status_code == 422
    assert api.post(TARIFFS + "/upload", params=params, content=b"%PDF-1.4").status_code == 422
    version_id = body["version_id"]
    assert api.post(f"{TARIFFS}/versions/{version_id}/activate", json={}).json()["status"] == "ACTIVE"
    second = api.post(TARIFFS + "/upload", params=params, content=clean("1.500,00")).json()
    refused = api.post(f"{TARIFFS}/versions/{second['version_id']}/activate", json={"acknowledged_warnings": []})
    assert refused.status_code == 409 and refused.json()["detail"]["status"] == "WARNINGS_NOT_ACKNOWLEDGED"
    assert refused.json()["detail"]["metadata"] == {"missing": ["TARIFF_LARGE_CHANGE"]}
    diff = api.get(f"{TARIFFS}/versions/{second['version_id']}/diff", params={"kind": "changed", "limit": 1}).json()
    assert diff["total"] == 1 and diff["items"][0]["pct"] == "20.00" and diff["items"][0]["old_amount"] == "1250.000000"
    assert api.get(f"{TARIFFS}/versions/{second['version_id']}/diff", params={"kind": "bogus"}).status_code == 422
    detail = api.get(f"{TARIFFS}/versions/{version_id}", params={"limit": 1, "offset": 1}).json()
    assert len(detail["rows"]) == 1 and detail["rows"][0]["equipment"] == "20GP" and "content" not in detail
    families = api.get(TARIFFS).json()
    assert families[0]["active_version"]["version_id"] == version_id and families[0]["draft_version_ids"] == [second["version_id"]]
    source = api.get(f"{TARIFFS}/rows/{detail['rows'][0]['row_id']}/source").json()
    assert source["cell_ref"] and source["cells"]
    assert api.post(f"{TARIFFS}/versions/{second['version_id']}/reject", json={"reason": "typo"}).json()["status"] == "REJECTED"
    adjusted = api.post(f"{TARIFFS}/families/{body['family_id']}/adjust",
                        json={"percent": "8", "valid_from": "2027-02-01", "reason": "Fuel +8%"})
    assert adjusted.status_code == 200 and adjusted.json()["adjustment_percent"] == "8.0000"
    assert api.post(f"{TARIFFS}/families/{body['family_id']}/adjust",
                    json={"percent": 8, "valid_from": "2027-02-01", "reason": "x"}).status_code == 422


def test_api_mapping_llm_and_amount_routes(api, sourcing_world):
    from api import main, operator_inland
    mapper = FakeMapper(MAPPING)
    main.app.dependency_overrides[operator_inland.get_haulage_mapper] = lambda: mapper
    params = {"family_name": "Messy", "direction": "ON_CARRIAGE", "valid_from": "2027-01-01"}
    version = api.post(TARIFFS + "/upload", params=params, content=messy()).json()
    mapped = api.post(f"{TARIFFS}/versions/{version['version_id']}/map-columns")
    assert mapped.status_code == 200 and mapped.json()["rows_count"] == 2 and len(mapper.calls) == 1
    assert api.post(f"{TARIFFS}/versions/{version['version_id']}/mapping",
                    json={"mappings": {"Tarife": {**MAPPING, "amount": "1"}}}).status_code == 422
    manual = api.post(f"{TARIFFS}/versions/{version['version_id']}/mapping", json={"mappings": {"Tarife": MAPPING}})
    assert manual.status_code == 200 and manual.json()["mapping_source"] == "MANUAL"
    ambiguous = api.post(TARIFFS + "/upload", params={**params, "family_name": "Amb"},
                         content=tariff(("Kocaeli", "Gebze", "Ambarlı", "1.250", None, None, "TRY"))).json()
    row = api.get(f"{TARIFFS}/versions/{ambiguous['version_id']}").json()["rows"][0]
    path = f"{TARIFFS}/versions/{ambiguous['version_id']}/rows/{row['row_id']}/confirm-amount"
    assert api.post(path, json={"amount": 1250}).status_code == 422
    assert api.post(path, json={"amount": "1250"}).json()["issues"] == []

    class Exploding(FakeMapper):
        def map_columns(self, rows):
            raise RuntimeError("boom")

    def broken_factory(*args, **kwargs):
        raise RuntimeError("database down")

    main.app.dependency_overrides[operator_inland.get_haulage_mapper] = lambda: Exploding(None)
    fresh = api.post(TARIFFS + "/upload", params={**params, "family_name": "Fresh"}, content=messy("2,00")).json()
    original = svc.map_columns
    try:
        svc.map_columns = lambda *a, **k: broken_factory()
        response = api.post(f"{TARIFFS}/versions/{fresh['version_id']}/map-columns")
    finally:
        svc.map_columns = original
    assert response.status_code == 503
    assert api.post(f"{TARIFFS}/versions/{fresh['version_id']}/map-columns").status_code == 502  # LLM_ERROR


def test_api_cross_tenant_404_and_upload_cap(api, sourcing_world):
    w = sourcing_world
    other = w.new_tenant("tenant-b")
    foreign = upload(w, clean(), tenant=other)
    fee = service_fees.create_fee(w.session, other, code="EXPORT_CUSTOMS_CLEARANCE", amount="1", currency="TRY", valid_from=D)
    w.session.commit()
    row_id = svc.version_detail(w.session, other, UUID(foreign["version_id"]))["rows"][0]["row_id"]
    vid = foreign["version_id"]
    for method, path, body in (("get", f"{TARIFFS}/versions/{vid}", None), ("get", f"{TARIFFS}/versions/{vid}/diff", None),
                               ("post", f"{TARIFFS}/versions/{vid}/activate", {}),
                               ("post", f"{TARIFFS}/versions/{vid}/reject", {"reason": "x"}),
                               ("post", f"{TARIFFS}/versions/{vid}/map-columns", None),
                               ("post", f"{TARIFFS}/versions/{vid}/mapping", {"mappings": {"Tarife": MAPPING}}),
                               ("post", f"{TARIFFS}/versions/{vid}/rows/{row_id}/confirm-amount", {"amount": "1"}),
                               ("post", f"{TARIFFS}/families/{foreign['family_id']}/adjust",
                                {"percent": "5", "valid_from": "2027-01-01", "reason": "x"}),
                               ("get", f"{TARIFFS}/rows/{row_id}/source", None),
                               ("post", f"/internal/service-fees/{fee['fee_id']}/close", {})):
        response = api.request(method, path, json=body)
        assert response.status_code == 404, (path, response.text)
    response = api.post(TARIFFS + "/upload", params={"family_id": foreign["family_id"], "valid_from": "2027-01-01"},
                        content=clean("1.111,00"))
    assert response.status_code == 404
    assert api.get(TARIFFS).json() == [] and api.get("/internal/service-fees").json() == []
    too_big = b"PK\x03\x04" + b"0" * (5 * 1024**2)
    response = api.post(TARIFFS + "/upload", params={"family_name": "Big", "direction": "BOTH", "valid_from": "2027-01-01"},
                        content=too_big)
    assert response.status_code == 413


def test_api_service_fee_routes(api, sourcing_world):
    body = {"code": "EXPORT_CUSTOMS_CLEARANCE", "amount": "2500.00", "currency": "TRY", "valid_from": "2027-01-01"}
    created = api.post("/internal/service-fees", json=body)
    assert created.status_code == 200 and created.json()["amount"] == "2500.00"
    assert api.post("/internal/service-fees", json=body).status_code == 409
    assert api.post("/internal/service-fees", json={**body, "amount": 2500}).status_code == 422
    assert api.post("/internal/service-fees", json={**body, "extra": 1}).status_code == 422
    closed = api.post(f"/internal/service-fees/{created.json()['fee_id']}/close", json={"valid_to": "2027-03-31"})
    assert closed.json()["is_active"] is False
    assert len(api.get("/internal/service-fees", params={"active_only": True}).json()) == 0
    assert len(api.get("/internal/service-fees").json()) == 1
