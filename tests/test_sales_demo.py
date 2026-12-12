from datetime import date
from email import policy
from email.parser import BytesParser
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from database.models import CarrierQuote, CustomerQuotationDraft, QuoteLineSource, Supplier
from database.sales_demo import SCENE_VERSION, prepare
from database.session import build_engine
from sourcing import door_to_door as d2d
from sourcing.customer_drafts import create_d2d_customer_draft
from sourcing.offer_comparison import compare_offers

pytestmark = pytest.mark.usefixtures("no_network")


def test_isolated_offline_setup_reuses_dated_scene_and_prices_real_approved_rate(tmp_path, monkeypatch):
    other = tmp_path / "operator.db"
    other.write_bytes(b"existing user database")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + other.as_posix())
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    options = {"output": tmp_path / "sales", "today": date(2027, 2, 23)}
    first = prepare(**options)
    assert prepare(**options) == first
    assert other.read_bytes() == b"existing user database"
    assert first["sell_total"] == "2777.60" and first["shipment_date"] == "2027-03-07"
    tenant, request = UUID(first["tenant_id"]), UUID(first["request_id"])
    engine = build_engine(first["database_url"])
    try:
        with Session(engine) as session:
            assert session.scalar(select(func.count()).select_from(Supplier)) == 6
            assert session.scalar(select(func.count()).select_from(CarrierQuote)) == 4  # 3 + the door-to-door offer
            assert session.scalar(select(func.count()).select_from(CustomerQuotationDraft)) == 1
            comparison = compare_offers(session, tenant, request)
            assert [row["total"] for row in comparison["rows"]] == ["2480.00", "2560.00", "2620.00"]
            assert comparison["selected_carrier_quote_id"] == comparison["rows"][0]["quote_id"]
            assert set(session.scalars(select(QuoteLineSource.source_kind))) == {"MESSAGE_TEXT", "SHEET_CELL"}
            assert all(not row["missing_components"] for row in comparison["rows"])
    finally:
        engine.dispose()
    inputs = Path(first["inputs"])
    assert {p.name for p in inputs.iterdir()} == {"deniz-teklifi.eml", "excel-teklifi.eml", "mersin-shanghai.xlsx",
                                                  "whatsapp.txt", "musteri-satis-teklifi.eml", "korfez-nakliyat.xlsx",
                                                  "marmara-kara.xlsx", "kapidan-kapiya-navlun.eml"}
    draft = BytesParser(policy=policy.default).parsebytes((inputs / "musteri-satis-teklifi.eml").read_bytes())
    body = draft.get_body().get_content()
    assert "2777.60 USD" in body and "Kıyı Atlası" not in body and "2480.00" not in body


def test_door_to_door_scene_ranks_truckers_and_assembles_a_customer_draft(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    scene = prepare(output=tmp_path / "sales", today=date(2027, 2, 23))
    door = scene["door_to_door"]
    assert door["lane"] == "Gebze → Mersin → Shanghai" and door["shipment_date"] == "2027-04-03"
    tenant, request = UUID(scene["tenant_id"]), UUID(door["request_id"])
    engine = build_engine(scene["database_url"])
    try:
        with Session(engine) as session:
            preview = d2d.preview(session, tenant, request, {})
            parts = {c["component"]: c for c in preview["components"]}
            assert preview["scope"] == ["FREIGHT", "ORIGIN", "PICKUP"] and preview["status"] == "BLOCKED"
            # Two truckers serve Gebze: the operator picks, the cheaper one is only flagged.
            candidates = parts["PICKUP"]["candidates"]
            assert [(c["family"], c["shipment_cost"], c["cheapest"]) for c in candidates] == [
                ("Demo Marmara Kara", "2025.00", True), ("Demo Körfez Nakliyat", "2100.00", False)]
            assert parts["ORIGIN"]["buy_amount"] == "417.50"  # 2 x 165 USD THC + 3,500 TRY clearance
            assert parts["FREIGHT"]["buy_amount"] == "2300.00"
            form = {"overrides": {"PICKUP": {"kind": "TARIFF_ROW", "id": candidates[0]["row_id"]}}}
            picked = d2d.preview(session, tenant, request, form)
            assert picked["status"] == "PRICED" and not picked["issues"]
            assert (picked["buy_total"], picked["sell_total"]) == ("4742.50", "5311.60")
            quote = d2d.assemble(session, tenant, request, {**form, "preview_token": picked["preview_token"],
                                                            "acknowledged_warnings": []})
            draft = create_d2d_customer_draft(session, tenant, request, {"quote_id": quote["quote_id"], "language": "tr"})
            session.commit()
    finally:
        engine.dispose()
    assert draft["sell_total"] == "5311.60"
    # The lines quoted in docs/demo-script.md.
    for line in ("Toplam: 5311.60 USD", "Ön taşıma: 2268.00 USD", "Çıkış masrafları (gümrükleme dahil): 467.60 USD",
                 "Navlun: 2576.00 USD", "Hariç: Gümrük vergi ve harçları"):
        assert line in draft["body"]
    for secret in ("Marmara", "Körfez", "Kıyı Atlası", "4742.50", "2025.00", "2300.00"):
        assert secret not in draft["body"]


def test_existing_unrecognized_scene_is_preserved(tmp_path):
    existing = tmp_path / f"2027-02-v{SCENE_VERSION}"
    existing.mkdir()
    db = existing / "sales-demo.db"
    db.write_bytes(b"unrelated data")
    with pytest.raises(RuntimeError):
        prepare(output=tmp_path, today=date(2027, 2, 3))
    assert db.read_bytes() == b"unrelated data"
