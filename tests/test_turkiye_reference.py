from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import Workbook
from pydantic import ValidationError
from sqlalchemy import func, select

from app.gtip import explicit_gtip, normalize_gtip
from database.models import ExchangeRate, LocationAlias
from database.repositories.exchange_rate_repository import create_exchange_rate
from database.turkiye_reference import bulletin_rates, import_bulletin, install_ports
from evaluation.evaluate_carrier_reply import DATA, evaluate
from pricing.api_models import StructuredSpotRFQ
from pricing.exceptions import InvalidPricingRequest, MissingFX
from pricing.fx_service import FXService
from pricing.resolvers import resolve_location
from sourcing.exceptions import InvalidSourcingRequest
from sourcing.tariff_xlsx import read_tariff

# Minimal excerpt of the TCMB 04.10.2024 bulletin (ForexBuying, TRY per unit).
XML = b"""<Tarih_Date Tarih="04.10.2024" Date="10/04/2024">
<Currency CurrencyCode="USD"><Unit>1</Unit><ForexBuying>34.1398</ForexBuying></Currency>
<Currency CurrencyCode="EUR"><Unit>1</Unit><ForexBuying>37.6516</ForexBuying></Currency>
</Tarih_Date>"""


def test_ports_and_terminals_resolve_on_normal_path(sourcing_world):
    w = sourcing_world
    added = install_ports(w.session, w.tenant_id)
    assert added["ports_added"] == 5 and added["aliases_added"] > 7
    assert resolve_location(w.session, w.tenant_id, "Marport Ambarlı").un_locode == "TRMPT"
    assert resolve_location(w.session, w.tenant_id, "Ambarlı Limanı").un_locode == "TRAMR"
    assert resolve_location(w.session, w.tenant_id, "Asyaport").un_locode == "TRTEK"
    assert resolve_location(w.session, w.tenant_id, "Mersin International Port").id == w.locations["TRMER"]
    assert resolve_location(w.session, w.tenant_id, "Aliaga").un_locode == "TRALI"
    assert install_ports(w.session, w.tenant_id) == {"ports_added": 0, "aliases_added": 0}
    with pytest.raises(InvalidPricingRequest):
        resolve_location(w.session, w.new_tenant("without-tr-aliases"), "Asyaport")


def test_conflicting_alias_is_never_overwritten(sourcing_world):
    w = sourcing_world
    w.session.add(LocationAlias(tenant_id=w.tenant_id, location_id=w.locations["TRMER"], alias="Marport"))
    w.session.flush()
    with pytest.raises(InvalidSourcingRequest):
        install_ports(w.session, w.tenant_id)
    assert resolve_location(w.session, w.tenant_id, "Marport").id == w.locations["TRMER"]
    assert w.session.scalar(select(func.count()).select_from(LocationAlias).where(
        LocationAlias.tenant_id == w.tenant_id, LocationAlias.alias == "AMBARLI LİMANI")) == 0


def test_dated_fx_bidirectional_and_absence_outside_date(sourcing_world):
    w = sourcing_world
    output = import_bulletin(w.session, w.tenant_id, XML)
    assert output["rates_added"] == 6 and output["bulletin_date"] == "2024-10-04"
    when = date(2024, 10, 4)
    pairs = {(r.base_currency, r.quote_currency): r for r in w.session.scalars(select(ExchangeRate).where(
        ExchangeRate.tenant_id == w.tenant_id, ExchangeRate.effective_from == when))}
    assert len(pairs) == 6 and all(r.effective_to == when and output["sha256"] in r.source for r in pairs.values())
    assert FXService(w.session, w.tenant_id, when, "TRY").convert(Decimal("2"), "USD") == Decimal("68.27960000")
    assert FXService(w.session, w.tenant_id, when, "USD").lookup("EUR")["rate"] == Decimal("1.10286528")
    assert import_bulletin(w.session, w.tenant_id, XML)["rates_added"] == 0
    for tenant, day in ((w.tenant_id, date(2024, 10, 5)), (w.new_tenant("other-fx"), when)):
        with pytest.raises(MissingFX):
            FXService(w.session, tenant, day, "TRY").lookup("EUR")


@pytest.mark.parametrize("invalid", [XML.replace(b"<Unit>1", b"<Unit>0"), XML.replace(b"34.1398", b"Infinity"),
                                     XML.replace(b"10/04/2024", b"10/05/2024"), XML.replace(b'Code="USD"', b'Code="EUR"'),
                                     b'<!DOCTYPE x [<!ENTITY x "data">]><Tarih_Date/>'])
def test_unsafe_or_incomplete_bulletin(invalid):
    with pytest.raises(ValueError):
        bulletin_rates(invalid)


def test_overlapping_bulletin_rolls_back_all_pairs(sourcing_world):
    w = sourcing_world
    create_exchange_rate(w.session, w.tenant_id, base_currency="EUR", quote_currency="USD", rate=Decimal("1.2"),
                         effective_from=date(2024, 10, 1), effective_to=date(2024, 10, 31), source="contract rate")
    with pytest.raises(InvalidSourcingRequest, match="covers"):
        import_bulletin(w.session, w.tenant_id, XML)
    assert not w.session.scalar(select(ExchangeRate.id).where(ExchangeRate.tenant_id == w.tenant_id,
                                ExchangeRate.effective_from == date(2024, 10, 4)))


@pytest.mark.parametrize(("raw", "expected"), [
    ("GTİP kodu: 0101.21.00.00.00", "010121000000"), ("G.T.İ.P. no: 010121000000.", "010121000000"),
    ("GTIP: 010121000000\nGTIP: 010121000000", "010121000000"),
    ("HS code 010121", None), ("GTIP 123456", None), ("GTIP: 1234567890123", None),
    ("GTİP: 010121000000 veya 010122000000", None), ("GTİP: 010121000000\nGTİP: 010122000000", None),
])
def test_labelled_gtip_source(raw, expected):
    assert explicit_gtip(raw) == expected


def test_normal_spot_intake_preserves_gtip_and_distinct_hs(monkeypatch):
    from app import spot_parser
    data = {field: None for field in spot_parser.SCHEMA_FIELDS}
    data.update(origin="Mersin", destination="Shanghai", commodity="sample cargo", hs_code="010121", dangerous_goods=False)
    monkeypatch.setattr(spot_parser, "extract_rfq", lambda text: data.copy())
    parsed = spot_parser.parse_spot_rfq("Mersin to Shanghai, 2x40HC. HS 010121. GTIP: 0101.21.00.00.00")
    assert parsed["gtip"] == "010121000000" and parsed["hs_code"] == "010121"
    fields = dict(origin="Mersin", destination="Shanghai", container_type="40HC", container_count=2)
    assert StructuredSpotRFQ(**fields, gtip="0101.21.00.00.00").gtip == "010121000000"
    for invalid in (10121000000, "01012100000", "01012.10.00.00.0", "٠١٠١٢١٠٠٠٠٠٠"):
        with pytest.raises(ValueError):
            normalize_gtip(invalid)
        with pytest.raises(ValidationError):
            StructuredSpotRFQ(**fields, gtip=invalid)


def test_turkish_workbook_preserves_amount_basis_and_unsupported_charges():
    stream = BytesIO()
    book = Workbook()
    book.active.append(["Yükleme limanı", "Varış limanı", "40HC", "Döviz", "Çıkış THC / konteyner", "Ordino ücreti", "Ardiye"])
    book.active.append(["Asyaport", "Shanghai", "3.250,00", "₺", "350,75", "100", "1.250"])
    book.save(stream)
    output = read_tariff(stream.getvalue(), dict(equipment_code="40HC", origin_names=["Asyaport"], destination_names=["Shanghai"]))
    assert [(line["charge_code"], line["amount_text"], line["currency"], line["basis"]) for line in output["lines"]] == [
        ("OCEAN_FREIGHT", "3.250,00", "TRY", "PER_CONTAINER"), ("ORIGIN_THC", "350,75", "TRY", "PER_CONTAINER"),
        ("DELIVERY_ORDER", "100", "TRY", None), ("OTHER", "1.250", "TRY", None)]


def test_mixed_correspondence_benchmark_annotations():
    dataset = DATA.with_name("turkiye_replies")
    report = evaluate(dataset / "recorded" / "reference", dataset=dataset)
    assert report["case_count"] == 4 and report["hallucinated_amounts"] == 0
    assert all(report[key] == 1 for key in ("line_precision", "line_recall", "reply_field_accuracy",
                                            "declined_accuracy", "expected_issue_agreement"))
