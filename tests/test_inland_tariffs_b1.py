"""Door-to-door group B1: migration 0012, inland tariff repository, haulage XLSX reader and tariff diff."""
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
from uuid import UUID, uuid4
from zipfile import ZipFile

import pytest
from alembic import command
from alembic.config import Config
from openpyxl import Workbook
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError

from database.models import InlandTariffRow, InlandTariffVersion, LocationAlias, Tenant
from database.pilot_rls import TENANT_TABLES
from database.repositories import inland_tariff_repository as repo
from sourcing.exceptions import SourcingConfigurationError
from sourcing.inbound_files import FileRejected
from sourcing.inland_tariff_diff import diff_rows
from sourcing.inland_tariff_xlsx import fold_place, port_resolver, read_inland_tariff

NEW_TABLES = {"inland_tariff_families", "inland_tariff_versions", "inland_tariff_rows", "service_fees"}
AMBARLI, MERSIN = UUID(int=1), UUID(int=2)
PORTS = {"ambarli": AMBARLI, "ambarli limani": AMBARLI, "mersin": MERSIN}


def resolve(text_):
    return [PORTS[fold_place(text_)]] if fold_place(text_) in PORTS else []


def xlsx(*rows, title="Tarife"):
    book = Workbook()
    sheet = book.active
    sheet.title = title
    for row in rows:
        sheet.append(list(row))
    output = BytesIO()
    book.save(output)
    return output.getvalue()


HEADER = ("İL", "İLÇE", "LİMAN", "20'", "40'", "40HC", "DÖVİZ")


def codes(result, severity=None):
    return [i["code"] for i in result["issues"] if severity is None or i["severity"] == severity]


def config(connection):
    cfg = Config("alembic.ini")
    cfg.attributes["connection"] = connection
    return cfg


# --- Migration 0012 ----------------------------------------------------------------------------------------

def test_0012_up_down_up_on_sqlite_and_tenant_setting(sourcing_world, sourcing_engine):
    w = sourcing_world
    assert w.session.get(Tenant, w.tenant_id).inland_fees_vat_display == "EXCLUDED_WITH_NOTE"
    w.session.close()
    with sourcing_engine.begin() as connection:
        assert NEW_TABLES <= set(inspect(connection).get_table_names())
        indexes = {i["name"]: i for i in inspect(connection).get_indexes("inland_tariff_versions")}
        assert indexes["uq_inland_tariff_versions_one_active"]["unique"]
        command.downgrade(config(connection), "0011_selection")
        assert not NEW_TABLES & set(inspect(connection).get_table_names())
        assert "inland_fees_vat_display" not in {c["name"] for c in inspect(connection).get_columns("tenants")}
        command.upgrade(config(connection), "head")
        assert NEW_TABLES <= set(inspect(connection).get_table_names())
        # Existing tenants receive the default through the server default.
        assert connection.execute(text("SELECT DISTINCT inland_fees_vat_display FROM tenants")).scalars().all() == [
            "EXCLUDED_WITH_NOTE"]
        with pytest.raises(IntegrityError):
            with connection.begin_nested():
                connection.execute(text("UPDATE tenants SET inland_fees_vat_display = 'SOMETIMES'"))


def _family(w, tenant_id, name="Kocaeli trucks", **values):
    return repo.create_family(w.session, tenant_id, name=name, direction="PRE_CARRIAGE", default_currency="TRY", **values)


def _version(w, tenant_id, family, status="DRAFT", **values):
    values = {"version_no": repo.next_version_no(w.session, tenant_id, family.id), "status": status,
              "valid_from": date(2027, 1, 1), "created_from": "UPLOAD", "checksum": uuid4().hex, **values}
    return repo.create_version(w.session, tenant_id, family_id=family.id, **values)


def _row(w, key="k1", **values):
    return {"row_key": key, "place_text": "Gebze, Kocaeli", "province": "Kocaeli", "district": "Gebze",
            "place_key": "gebze kocaeli", "port_location_id": w.locations["TRAMR"], "port_text": "Ambarlı",
            "equipment_type_id": w.equipment["40HC"], "amount": Decimal("1250.00"), "amount_text": "1.250,00",
            "currency": "TRY", "basis": "PER_CONTAINER", "sheet_name": "Tarife", "cell_ref": "F2", **values}


@pytest.mark.parametrize("kind", ["version", "fee"])
def test_0012_downgrade_guard_blocks_active_version_or_fee(sourcing_world, sourcing_engine, kind):
    w = sourcing_world
    if kind == "version":
        _version(w, w.tenant_id, _family(w, w.tenant_id), status="ACTIVE")
    else:
        repo.create_service_fee(w.session, w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE", amount=Decimal("2500"),
                                currency="TRY", valid_from=date(2027, 1, 1))
        repo.create_service_fee(w.session, w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE", amount=Decimal("2000"),
                                currency="TRY", valid_from=date(2026, 1, 1), is_active=False)
    w.session.commit()
    w.session.close()
    with pytest.raises(RuntimeError, match="inland tariff version is ACTIVE" if kind == "version" else "service fee"):
        with sourcing_engine.begin() as connection:
            command.downgrade(config(connection), "0011_selection")
    with sourcing_engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0015_llm"  # head; the whole failed downgrade rolled back
        table = "inland_tariff_versions" if kind == "version" else "service_fees"
        assert connection.execute(text(f"SELECT count(*) FROM {table}")).scalar() >= 1
    with sourcing_engine.begin() as connection:  # closed fees and draft versions do not block
        connection.execute(text("UPDATE service_fees SET is_active = FALSE"))
        connection.execute(text("UPDATE inland_tariff_versions SET status = 'SUPERSEDED'"))
        command.downgrade(config(connection), "0011_selection")
        assert not NEW_TABLES & set(inspect(connection).get_table_names())


def test_one_active_version_per_family(sourcing_world):
    w = sourcing_world
    family, other = _family(w, w.tenant_id), _family(w, w.tenant_id, name="Mersin trucks")
    _version(w, w.tenant_id, family, status="ACTIVE")
    _version(w, w.tenant_id, family, status="SUPERSEDED")
    _version(w, w.tenant_id, family, status="SUPERSEDED")
    _version(w, w.tenant_id, family, status="DRAFT")
    _version(w, w.tenant_id, other, status="ACTIVE")  # another family is independent
    with pytest.raises(IntegrityError):
        with w.session.begin_nested():
            _version(w, w.tenant_id, family, status="ACTIVE")
    draft = _version(w, w.tenant_id, family)
    with pytest.raises(IntegrityError):
        with w.session.begin_nested():
            draft.status = "ACTIVE"
            w.session.flush()


def test_version_checks_and_unique_checksum(sourcing_world):
    w = sourcing_world
    family = _family(w, w.tenant_id)
    first = _version(w, w.tenant_id, family)
    for values in ({"checksum": first.checksum}, {"checksum": None}, {"created_from": "PERCENT_ADJUSTMENT"},
                   {"valid_to": date(2026, 12, 31)}, {"content": b"x" * (5 * 1024**2 + 1)}):
        with pytest.raises(IntegrityError):
            with w.session.begin_nested():
                _version(w, w.tenant_id, family, **values)
    _version(w, w.tenant_id, family, created_from="PERCENT_ADJUSTMENT", checksum=None, parent_version_id=first.id,
             adjustment_percent=Decimal("8.0000"), adjustment_reason="Fuel +8%")
    version = _version(w, w.tenant_id, family)
    repo.add_rows(w.session, w.tenant_id, version.id, [_row(w), _row(w, "k2", amount=None, amount_text="1.250")])
    for values in ({"row_key": "k1"}, {"row_key": "k3", "amount": Decimal("0")},
                   {"row_key": "k4", "amount": None, "amount_text": None}):
        with pytest.raises(IntegrityError):
            with w.session.begin_nested():
                repo.add_rows(w.session, w.tenant_id, version.id, [_row(w, **values)])


def test_cross_tenant_references_are_rejected(sourcing_world):
    w = sourcing_world
    other = w.new_tenant("tenant-b")
    family = _family(w, w.tenant_id)
    version = _version(w, w.tenant_id, family)
    trucker_b = w.carrier(other, "Trucker B", supplier_type="TRUCKER")
    for action in (lambda: _family(w, w.tenant_id, name="Borrowed trucker", supplier_id=trucker_b.id),
                   lambda: _version(w, other, family),
                   lambda: repo.add_rows(w.session, other, version.id, [_row(w)]),
                   lambda: _version(w, w.tenant_id, family, parent_version_id=_version(w, other, _family(w, other)).id)):
        with pytest.raises(IntegrityError):
            with w.session.begin_nested():
                action()


def test_repository_tenant_isolation(sourcing_world):
    w = sourcing_world
    other = w.new_tenant("tenant-b")
    family = _family(w, w.tenant_id)
    version = _version(w, w.tenant_id, family, status="ACTIVE")
    row, = repo.add_rows(w.session, w.tenant_id, version.id, [_row(w)])
    fee = repo.create_service_fee(w.session, w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE", amount=Decimal("2500"),
                                  currency="TRY", valid_from=date(2027, 1, 1))
    assert repo.get_family(w.session, other, family.id) is None
    assert repo.find_family_by_name(w.session, other, family.name) is None
    assert repo.list_families(w.session, other) == []
    assert repo.get_version(w.session, other, version.id) is None
    assert repo.active_version(w.session, other, family.id) is None
    assert repo.list_versions(w.session, other, family.id) == []
    assert repo.find_version_by_checksum(w.session, other, family.id, version.checksum) is None
    assert repo.next_version_no(w.session, other, family.id) == 1
    assert repo.update_version(w.session, other, version.id, status="REJECTED") is None
    assert repo.list_rows(w.session, other, version.id) == [] and repo.count_rows(w.session, other, version.id) == 0
    assert repo.get_row(w.session, other, row.id) is None
    assert repo.get_service_fee(w.session, other, fee.id) is None
    assert repo.list_service_fees(w.session, other) == []
    assert repo.list_service_fees(w.session, other, code="EXPORT_CUSTOMS_CLEARANCE", active_only=True) == []
    w.session.expire_all()
    assert repo.get_version(w.session, w.tenant_id, version.id).status == "ACTIVE"
    assert repo.active_version(w.session, w.tenant_id, family.id).id == version.id
    assert repo.list_rows(w.session, w.tenant_id, version.id)[0].amount == Decimal("1250.000000")
    assert repo.list_service_fees(w.session, w.tenant_id, code="EXPORT_CUSTOMS_CLEARANCE", active_only=True) == [fee]
    with pytest.raises(ValueError):
        repo.update_version(w.session, w.tenant_id, version.id, family_id=uuid4())
    with pytest.raises(ValueError):
        repo.get_family(w.session, None, family.id)


def test_new_tables_are_tenant_tables_and_setting_is_grantable(monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy.dialects import postgresql
    import database.pilot_rls as rls
    assert NEW_TABLES <= set(TENANT_TABLES)
    statements = []
    connection = SimpleNamespace(dialect=postgresql.dialect(), scalar=lambda *a, **k: True,
                                 exec_driver_sql=lambda sql, *a: statements.append(" ".join(sql.split())))
    monkeypatch.setattr(rls, "_role_is_unsafe", lambda *a: False)
    monkeypatch.setattr(rls, "_state", lambda *a: [None] * len(rls.PROTECTED_TABLES))
    rls.provision(connection, "cargoai_app")
    grant, = [s for s in statements if s.startswith("GRANT") and "public.\"tenants\" " in s]
    assert grant == ("GRANT SELECT, UPDATE (rfq_sender_name,rfq_sender_email,rfq_sender_phone,default_customer_role,"
                     "quote_presentation,inland_fees_vat_display,updated_at) ON public.\"tenants\" TO \"cargoai_app\"")
    for name in NEW_TABLES:
        assert f'ALTER TABLE public."{name}" FORCE ROW LEVEL SECURITY' in statements
        assert f'GRANT SELECT, INSERT, UPDATE, DELETE ON public."{name}" TO "cargoai_app"' in statements


def test_postgresql_offline_0012():
    output = StringIO()
    cfg = Config("alembic.ini", output_buffer=output)
    cfg.attributes["database_url"] = "postgresql+psycopg://localhost/cargoai"
    command.upgrade(cfg, "0011_selection:0012_inland", sql=True)
    sql = " ".join(output.getvalue().split())
    assert ("CREATE UNIQUE INDEX uq_inland_tariff_versions_one_active ON inland_tariff_versions (tenant_id, family_id) "
            "WHERE status = 'ACTIVE'") in sql
    for name in ("fk_family_id_inland_tariff_families_tenant", "fk_version_id_inland_tariff_versions_tenant",
                 "fk_parent_version_id_inland_tariff_versions_tenant", "fk_supplier_id_suppliers_tenant",
                 "ck_tenants_inland_fees_vat_display", "ck_inland_tariff_rows_positive_amount"):
        assert name in sql
    assert "_alembic_tmp" not in sql
    down = StringIO()
    cfg = Config("alembic.ini", output_buffer=down)
    cfg.attributes["database_url"] = "postgresql+psycopg://localhost/cargoai"
    command.downgrade(cfg, "0012_inland:0011_selection", sql=True)
    assert "DROP COLUMN inland_fees_vat_display" in down.getvalue()


# --- Reader ------------------------------------------------------------------------------------------------

def _no_float(value):
    if isinstance(value, float):
        return False
    if isinstance(value, dict):
        return all(_no_float(v) for v in value.values())
    if isinstance(value, list):
        return all(_no_float(v) for v in value)
    return True


def test_reader_clean_turkish_tariff():
    content = xlsx(("Örnek Nakliyat 2027",), HEADER,
                   ("Kocaeli", "Gebze", "Ambarlı Limanı", "1.250,00", "1.500,00", "1.550,00", "TL"),
                   ("İstanbul", "Çatalca", "AMBARLI", "9.800,50", 11000, None, "TRY"),
                   ("Mersin", "Tarsus", "Mersin", "-", "2,100.00", "2.150,00", "USD"))
    result = read_inland_tariff(content, resolve_port=resolve)
    assert result["issues"] == [] and result["mapping_source"] == "HEADER_SYNONYMS"
    assert result["column_mapping"]["Tarife"]["header_row"] == 2
    got = [(r["place_key"], r["port_location_id"], r["equipment"], r["amount"], r["currency"], r["cell_ref"])
           for r in result["rows"]]
    assert got == [
        ("gebze kocaeli", AMBARLI, "20GP", Decimal("1250.00"), "TRY", "D3"),
        ("gebze kocaeli", AMBARLI, "40GP", Decimal("1500.00"), "TRY", "E3"),
        ("gebze kocaeli", AMBARLI, "40HC", Decimal("1550.00"), "TRY", "F3"),
        ("catalca istanbul", AMBARLI, "20GP", Decimal("9800.50"), "TRY", "D4"),
        ("catalca istanbul", AMBARLI, "40GP", Decimal("11000"), "TRY", "E4"),
        ("tarsus mersin", MERSIN, "40GP", Decimal("2100.00"), "USD", "E5"),
        ("tarsus mersin", MERSIN, "40HC", Decimal("2150.00"), "USD", "F5")]
    first = result["rows"][0]
    assert first["place_text"] == "Gebze, Kocaeli" and first["province"] == "Kocaeli" and first["district"] == "Gebze"
    assert first["sheet_name"] == "Tarife" and first["basis"] == "PER_CONTAINER" and first["weight_max_kg"] is None
    assert len(first["row_key"]) == 64 and len({r["row_key"] for r in result["rows"]}) == 7
    assert len(result["header_fingerprint"]) == 64
    assert _no_float(result)


def test_reader_ambiguous_amount_is_kept_unconfirmed():
    result = read_inland_tariff(xlsx(HEADER, ("Kocaeli", "Gebze", "Ambarlı", "1.250", None, None, "TRY")),
                                resolve_port=resolve)
    row, = result["rows"]
    assert row["amount"] is None and row["amount_text"] == "1.250"
    issue = {"code": "AMBIGUOUS_NUMBER_FORMAT", "severity": "ACK", "params": {"sheet": "Tarife", "cell": "D2"}}
    assert result["issues"] == [issue] and row["row_issues"] == [issue]


def test_reader_formula_without_cached_value_blocks():
    result = read_inland_tariff(xlsx(HEADER, ("Kocaeli", "Gebze", "Ambarlı", "=1000*1.25", "1.500,00", None, "TRY")),
                                resolve_port=resolve)
    assert [r["cell_ref"] for r in result["rows"]] == ["E2"]
    assert result["issues"] == [{"code": "FORMULA_WITHOUT_VALUE", "severity": "BLOCKING",
                                 "params": {"sheet": "Tarife", "cell": "D2"}}]


def test_reader_weight_bands():
    content = xlsx(("İL", "İLÇE", "LİMAN", "TONAJ (TON)", "40'", "DOVIZ"),
                   ("Kocaeli", "Gebze", "Ambarlı", "0-20", "1.000,00", "TRY"),
                   ("Kocaeli", "Gebze", "Ambarlı", "20-26,5", "1.200,00", "TRY"),
                   ("Kocaeli", "Gebze", "Ambarlı", "26,5 TON ÜZERİ", "1.400,00", "TRY"),
                   ("Kocaeli", "Gebze", "Ambarlı", "18000 KG", "990,00", "TRY"),
                   ("Kocaeli", "Gebze", "Ambarlı", "26.000 KG", "1.500,00", "TRY"))
    result = read_inland_tariff(content, resolve_port=resolve)
    assert [(r["weight_max_kg"], r["weight_band"]) for r in result["rows"]] == [
        (Decimal("20000.000"), "20000"), (Decimal("26500.000"), "26500"), (None, "+26500"), (Decimal("18000.000"), "18000")]
    assert len({r["row_key"] for r in result["rows"]}) == 4
    assert codes(result) == ["WEIGHT_AMBIGUOUS_FORMAT"]  # `26.000` is ambiguous: never guessed
    assert result["issues"][0]["params"] == {"sheet": "Tarife", "row": 6, "cell": "D6"}


def test_reader_weight_unit_comes_only_from_explicit_tokens():
    # `TONAJ` names the column, not the unit: bare numbers are kilograms, so 18000 stays 18,000 kg.
    content = xlsx(("İL", "İLÇE", "LİMAN", "TONAJ", "40'", "DOVIZ"),
                   ("Kocaeli", "Gebze", "Ambarlı", "18000", "1.000,00", "TRY"),
                   ("Kocaeli", "Gebze", "Ambarlı", "24 T", "1.100,00", "TRY"),
                   ("Kocaeli", "Gebze", "Ambarlı", "0-20", "1.200,00", "TRY"),
                   ("Kocaeli", "Gebze", "Ambarlı", "70.000,00 KG", "1.300,00", "TRY"),
                   ("Kocaeli", "Gebze", "Ambarlı", "ağır", "1.300,00", "TRY"))
    result = read_inland_tariff(content, resolve_port=resolve)
    assert result["column_mapping"]["Tarife"]["weight_unit"] is None
    assert [r["weight_max_kg"] for r in result["rows"]] == [Decimal("18000.000"), Decimal("24000.000")]
    assert codes(result) == ["WEIGHT_IMPLAUSIBLE", "WEIGHT_IMPLAUSIBLE", "WEIGHT_UNREADABLE"]
    kg = read_inland_tariff(xlsx(("İL", "LİMAN", "AĞIRLIK (KG)", "40'", "DOVIZ"),
                                 ("Bursa", "Mersin", "26000", "1.000,00", "TRY")), resolve_port=resolve)
    assert kg["column_mapping"]["Tarife"]["weight_unit"] == "KG" and kg["rows"][0]["weight_max_kg"] == Decimal("26000.000")


def test_reader_duplicates_with_turkish_spelling_variants_block():
    content = xlsx(HEADER, ("İSTANBUL", "ÇATALCA", "Ambarlı", "1.000,00", None, None, "TRY"),
                   ("istanbul", "catalca", "AMBARLI LİMANI", "1.100,00", None, None, "TRY"))
    result = read_inland_tariff(content, resolve_port=resolve)
    assert [r["cell_ref"] for r in result["rows"]] == ["D2"]
    assert result["issues"] == [{"code": "DUPLICATE_TARIFF_ROW", "severity": "BLOCKING",
                                 "params": {"sheet": "Tarife", "cell": "D3", "first_cell": "D2"}}]


def test_fold_place_turkish_characters():
    assert fold_place("İSTANBUL / Çatalca") == "istanbul catalca"
    assert fold_place("IĞDIR") == fold_place("Iğdır") == "igdir"
    assert fold_place("Şile-Ağva  Ömerli Üsküdar") == "sile agva omerli uskudar"


def test_reader_unknown_port_and_missing_values_block():
    content = xlsx(HEADER, ("Kocaeli", "Gebze", "Haydarpaşa", "1.000,00", None, None, "TRY"),
                   ("Kocaeli", "Dilovası", None, "1.000,00", None, None, "TRY"),
                   ("Kocaeli", "Körfez", "Ambarlı", "abc", "1.000,00", None, "XX"),
                   ("Kocaeli", "İzmit", "Ambarlı", "on bin", "1.000,00", None, "TRY"),
                   (None, None, None, None, None, None, None))
    result = read_inland_tariff(content, resolve_port=resolve)
    assert [r["cell_ref"] for r in result["rows"]] == ["E5"]
    assert codes(result, "BLOCKING") == ["UNKNOWN_PORT", "TARIFF_PORT_MISSING", "CURRENCY_UNREADABLE",
                                         "TARIFF_AMOUNT_UNREADABLE"]
    assert result["issues"][0]["params"] == {"sheet": "Tarife", "row": 2, "port": "Haydarpaşa"}


def test_reader_currency_sources_and_merged_two_row_header():
    content = xlsx(("YÜKLEME YERİ", "LİMAN", "KONTEYNER TİPİ", None),
                   (None, None, "20' USD", "40HC"),
                   ("Gebze OSB", "Mersin", "900", "1.250,00 TL"),
                   ("Çorlu", "Mersin", "₺950", "€1.000,00"))
    result = read_inland_tariff(content, resolve_port=resolve, default_currency="EUR")
    assert [(r["place_key"], r["equipment"], r["amount"], r["currency"]) for r in result["rows"]] == [
        ("gebze osb", "20GP", Decimal("900"), "USD"), ("gebze osb", "40HC", Decimal("1250.00"), "TRY"),
        ("corlu", "40HC", Decimal("1000.00"), "EUR")]
    assert codes(result) == ["CURRENCY_CONFLICT"]  # `₺950` under a USD column
    assert result["issues"][0]["params"]["currencies"] == ["TRY", "USD"]
    assert read_inland_tariff(xlsx(("YER", "LİMAN", "40'"), ("Gebze", "Mersin", "900")),
                              resolve_port=resolve)["issues"][0]["code"] == "CURRENCY_MISSING"


def test_reader_fingerprint_and_supplied_mapping():
    january = read_inland_tariff(xlsx(HEADER, ("Kocaeli", "Gebze", "Ambarlı", "1.000,00", None, None, "TRY")),
                                 resolve_port=resolve)
    february = read_inland_tariff(xlsx(HEADER, ("Bursa", "Nilüfer", "Mersin", "2.000,00", None, None, "TRY")),
                                  resolve_port=resolve)
    assert january["header_fingerprint"] == february["header_fingerprint"]
    messy = xlsx(("Yer adı", "Varış", "Kap 1"), ("Gebze", "Ambarlı", "1.000,00"))
    unmapped = read_inland_tariff(messy, resolve_port=resolve)
    assert unmapped["rows"] == [] and codes(unmapped) == ["TARIFF_HEADERS_UNRESOLVED", "TARIFF_NO_READABLE_SHEET"]
    mapping = {"header_row": 1, "place_col": "A", "port_col": "B", "currency_col": None, "weight_col": None,
               "equipment_columns": [{"equipment": "40GP", "column": "C", "currency": None}]}
    mapped = read_inland_tariff(messy, resolve_port=resolve, default_currency="TRY", mappings={"Tarife": mapping})
    assert mapped["header_fingerprint"] == unmapped["header_fingerprint"] and mapped["mapping_source"] == "SUPPLIED"
    assert [(r["amount"], r["cell_ref"]) for r in mapped["rows"]] == [(Decimal("1000.00"), "C2")]
    broken = read_inland_tariff(messy, resolve_port=resolve, mappings={"Tarife": {"header_row": 9}})
    assert "INVALID_COLUMN_MAPPING" in codes(broken, "BLOCKING")


@pytest.mark.parametrize("header, column", [("20' USD", "TRY"), ("20' TL", "USD")])
def test_reader_header_and_currency_column_must_agree(header, column):
    content = xlsx(("İL", "LİMAN", header, "40'", "DÖVİZ"), ("Bursa", "Mersin", "900,00", "1.000,00", column))
    result = read_inland_tariff(content, resolve_port=resolve)
    assert [(r["equipment"], r["currency"]) for r in result["rows"]] == [("40GP", column)]
    assert result["issues"] == [{"code": "CURRENCY_CONFLICT", "severity": "BLOCKING", "params": {
        "sheet": "Tarife", "cell": "C2", "currencies": sorted({"USD", "TRY"})}}]
    agree = read_inland_tariff(xlsx(("İL", "LİMAN", "20' USD", "DÖVİZ"), ("Bursa", "Mersin", "900,00", "usd")),
                               resolve_port=resolve)
    assert agree["issues"] == [] and agree["rows"][0]["currency"] == "USD"


def test_reader_currency_allow_list():
    content = xlsx(HEADER, ("Bursa", "Nilüfer", "Mersin", "900,00", None, None, "YTL"),
                   ("Bursa", "Gemlik", "Mersin", "900,00", None, None, "KDV"),
                   ("Bursa", "İnegöl", "Mersin", "900,00", None, None, "YOK"))
    result = read_inland_tariff(content, resolve_port=resolve)
    assert [r["currency"] for r in result["rows"]] == ["TRY"]
    assert codes(result) == ["CURRENCY_UNREADABLE", "CURRENCY_UNREADABLE"]
    with pytest.raises(ValueError):
        read_inland_tariff(xlsx(HEADER), resolve_port=resolve, default_currency="KDV")


@pytest.mark.parametrize("mapping", [
    {"col": "C"}, "A,B,C", {"header_row": "1", "place_col": "A", "port_col": "B",
                            "equipment_columns": [{"equipment": "40GP", "column": "C"}]},
    {"header_row": 1, "place_col": "A", "port_col": "B", "equipment_columns": [{"equipment": "53HC", "column": "C"}]},
    {"header_row": 1, "place_col": "a1", "port_col": "B", "equipment_columns": [{"equipment": "40GP", "column": "C"}]},
    {"header_row": 1, "port_col": "B", "equipment_columns": [{"equipment": "40GP", "column": "C"}]},
    {"header_row": 1, "place_col": "A", "port_col": "B", "equipment_columns": [{"equipment": "40GP", "column": "C",
                                                                               "currency": "KDV"}]},
    {"header_row": 1, "place_col": "A", "port_col": "B", "equipment_columns": "C"}])
def test_reader_invalid_supplied_mapping_is_an_issue_not_an_error(mapping):
    result = read_inland_tariff(xlsx(("Yer adı", "Varış", "Kap 1"), ("Gebze", "Ambarlı", "1.000,00")),
                                resolve_port=resolve, default_currency="TRY", mappings={"Tarife": mapping})
    assert result["rows"] == [] and codes(result, "BLOCKING") == ["INVALID_COLUMN_MAPPING", "TARIFF_NO_READABLE_SHEET"]


def test_reader_mixed_mapping_source_and_row_limit(monkeypatch):
    book = Workbook()
    book.active.title = "A"
    for row in (HEADER, *[("Kocaeli", f"İlçe {n}", "Ambarlı", "1.000,00", None, None, "TRY") for n in range(3)]):
        book.active.append(row)
    other = book.create_sheet("B")
    for row in (("Yer", "Varış", "Kap"), ("Gebze", "Mersin", "900,00")):
        other.append(row)
    output = BytesIO()
    book.save(output)
    mapping = {"header_row": 1, "place_col": "A", "port_col": "B",
               "equipment_columns": [{"equipment": "40GP", "column": "C", "currency": "TRY"}]}
    result = read_inland_tariff(output.getvalue(), resolve_port=resolve, mappings={"B": mapping})
    assert result["mapping_source"] == "MIXED" and len(result["rows"]) == 4
    monkeypatch.setenv("CARGOAI_INLAND_TARIFF_MAX_ROWS", "2")
    capped = read_inland_tariff(output.getvalue(), resolve_port=resolve, mappings={"B": mapping})
    assert len(capped["rows"]) == 2 and capped["issues"] == [{"code": "TARIFF_ROW_LIMIT", "severity": "BLOCKING",
                                                             "params": {"sheet": "A", "row": 4, "limit": 2}}]


def test_reader_rejects_macros_and_non_xlsx():
    content = BytesIO()
    with ZipFile(BytesIO(xlsx(HEADER))) as source, ZipFile(content, "w") as target:
        for item in source.infolist():
            target.writestr(item, source.read(item))
        target.writestr("xl/vbaProject.bin", b"macro")
    with pytest.raises(FileRejected) as error:
        read_inland_tariff(content.getvalue(), resolve_port=resolve)
    assert error.value.code == "MACRO_CONTAINER"
    for data, code in ((b"%PDF-1.4 broken", "INVALID_DOCUMENT"), (b"IL;ILCE;LIMAN", "UNSUPPORTED_FILE_TYPE")):
        with pytest.raises(FileRejected) as error:
            read_inland_tariff(data, resolve_port=resolve)
        assert error.value.code == code


def test_port_resolver_uses_aliases_and_tenant_override(sourcing_world):
    w = sourcing_world
    other = w.new_tenant("tenant-b")
    w.session.add_all([LocationAlias(location_id=w.locations["TRAMR"], alias="Ambarlı Limanı", source="TR reference"),
                       LocationAlias(tenant_id=w.tenant_id, location_id=w.locations["TRMER"], alias="Liman A"),
                       LocationAlias(tenant_id=other, location_id=w.locations["TRAMR"], alias="Liman A")])
    w.session.flush()
    mine, theirs = port_resolver(w.session, w.tenant_id), port_resolver(w.session, other)
    assert mine("AMBARLI LİMANI") == mine("ambarli") == mine("TRAMR") == [w.locations["TRAMR"]]
    assert mine("Mersin Port") == [w.locations["TRMER"]]
    assert mine("liman a") == [w.locations["TRMER"]] and theirs("LİMAN A") == [w.locations["TRAMR"]]
    assert mine("Haydarpaşa") == []
    with pytest.raises(ValueError):
        port_resolver(w.session, None)


# --- Diff --------------------------------------------------------------------------------------------------

def r(key, amount, currency="TRY", **extra):
    return {"row_key": key, "amount": None if amount is None else Decimal(amount), "currency": currency, **extra}


def test_diff_hand_computed():
    previous = [r("a", "1000"), r("b", "1250.00"), r("c", "200"), r("d", "500"), r("e", "700"), r("x", "10")]
    current = [r("a", "1150"), r("b", "1187.50"), r("c", "200.01"), r("d", "500.00"), r("e", "700", "USD"),
               r("n", "99", place_text="Yeni")]
    result = diff_rows(previous, current)
    changed = {c["row_key"]: c for c in result["changed"]}
    assert (changed["a"]["delta"], changed["a"]["pct"]) == (Decimal("150"), Decimal("15.00"))
    assert (changed["b"]["delta"], changed["b"]["pct"]) == (Decimal("-62.50"), Decimal("-5.00"))
    assert (changed["c"]["delta"], changed["c"]["pct"]) == (Decimal("0.01"), Decimal("0.01"))  # 0.005 -> HALF_UP
    assert changed["e"]["kind"] == "CURRENCY_CHANGED" and changed["e"]["pct"] is None and changed["e"]["delta"] is None
    assert [row["row_key"] for row in result["added"]] == ["n"] and [row["row_key"] for row in result["removed"]] == ["x"]
    assert result["summary"] == {"added": 1, "removed": 1, "changed": 4, "unchanged": 1, "currency_changed": 1,
                                 "pct_min": Decimal("-5.00"), "pct_median": Decimal("0.01"), "pct_max": Decimal("15.00")}
    # Exactly 15 % is not above the default threshold; removed rows and currency changes need an ACK.
    assert [(i["code"], i["severity"]) for i in result["issues"]] == [
        ("TARIFF_ROWS_REMOVED", "ACK"), ("CURRENCY_CHANGED", "ACK")]


def test_diff_threshold_boundary_and_configuration(monkeypatch):
    result = diff_rows([r("a", "1000"), r("b", "1000")], [r("a", "1150.10"), r("b", "849.90")])
    assert [c["pct"] for c in result["changed"]] == [Decimal("15.01"), Decimal("-15.01")]
    assert result["issues"] == [{"code": "TARIFF_LARGE_CHANGE", "severity": "ACK",
                                 "params": {"count": 2, "threshold_pct": "15", "max_abs_pct": "15.01"}}]
    assert result["summary"]["pct_median"] == Decimal("0.00")
    monkeypatch.setenv("CARGOAI_TARIFF_CHANGE_ACK_PCT", "20")
    assert diff_rows([r("a", "1000")], [r("a", "1150.10")])["issues"] == []
    monkeypatch.setenv("CARGOAI_TARIFF_CHANGE_ACK_PCT", "0")
    with pytest.raises(SourcingConfigurationError):
        diff_rows([], [])


def test_diff_unchanged_first_version_and_unconfirmed_amounts():
    same = [r("a", "1000"), r("b", None, amount_text="1.250")]
    result = diff_rows(same, [r("a", "1000.00"), r("b", None, amount_text="1.250")])
    assert result["summary"]["unchanged"] == 2 and result["issues"] == [
        {"code": "TARIFF_NO_CHANGES", "severity": "INFO", "params": {}}]
    first = diff_rows([], same)
    assert first["summary"]["added"] == 2 and first["issues"] == [] and first["summary"]["pct_median"] is None
    pending = diff_rows([r("a", "1000")], [r("a", None, amount_text="1.000")])
    assert pending["changed"][0]["kind"] == "AMOUNT_UNCONFIRMED" and pending["changed"][0]["pct"] is None


def test_diff_json_safe():
    from sourcing.inland_tariff_diff import json_safe
    import json
    result = diff_rows([r("a", "1000")], [r("a", "1150.10")])
    safe = json_safe(result)
    assert safe["summary"]["pct_max"] == "15.01" and safe["changed"][0]["delta"] == "150.10"
    assert json.loads(json.dumps(safe)) == safe


def test_diff_accepts_stored_rows(sourcing_world):
    w = sourcing_world
    family = _family(w, w.tenant_id)
    old, new = _version(w, w.tenant_id, family), _version(w, w.tenant_id, family)
    repo.add_rows(w.session, w.tenant_id, old.id, [_row(w)])
    repo.add_rows(w.session, w.tenant_id, new.id, [_row(w, amount=Decimal("1500"))])
    w.session.expire_all()
    result = diff_rows(repo.list_rows(w.session, w.tenant_id, old.id), repo.list_rows(w.session, w.tenant_id, new.id))
    assert result["changed"][0]["pct"] == Decimal("20.00") and result["changed"][0]["place_text"] == "Gebze, Kocaeli"
    assert result["issues"][0]["code"] == "TARIFF_LARGE_CHANGE"
