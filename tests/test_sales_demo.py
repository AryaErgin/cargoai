from datetime import date
from email import policy
from email.parser import BytesParser
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from database.models import CarrierQuote, CustomerQuotationDraft, QuoteLineSource, Supplier
from database.sales_demo import prepare
from database.session import build_engine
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
            assert session.scalar(select(func.count()).select_from(CarrierQuote)) == 3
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
                                                  "whatsapp.txt", "musteri-satis-teklifi.eml"}
    draft = BytesParser(policy=policy.default).parsebytes((inputs / "musteri-satis-teklifi.eml").read_bytes())
    body = draft.get_body().get_content()
    assert "2777.60 USD" in body and "Kıyı Atlası" not in body and "2480.00" not in body


def test_existing_unrecognized_scene_is_preserved(tmp_path):
    existing = tmp_path / "2027-02-v1"
    existing.mkdir()
    db = existing / "sales-demo.db"
    db.write_bytes(b"unrelated data")
    with pytest.raises(RuntimeError):
        prepare(output=tmp_path, today=date(2027, 2, 3))
    assert db.read_bytes() == b"unrelated data"
