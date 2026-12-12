"""Phase 2a (P2-B2/P2-B3): reply/quote/line/event models, migration 0009, scope snapshot, seed, repository."""
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from conftest import FIXED_NOW
from database.models import (CarrierQuote, CarrierQuoteLine, CarrierReplyMessage, ChargeType, Rate, RateCharge,
                             SourceDocument, SourcingEvent)
from database.repositories import carrier_reply_repository as repo
from database.repositories import sourcing_repository as sourcing_repo
from database.seed import seed_demo
from sourcing import service
from sourcing.charge_components import legacy_requested_components, normalize_components, requested_components
from sourcing.rfq_template import charge_scope

pytestmark = pytest.mark.usefixtures("no_network")
REPLY_TABLES = {"carrier_reply_messages", "carrier_quotes", "carrier_quote_lines", "sourcing_events"}


def migration_config(connection):
    config_ = Config("alembic.ini")
    config_.attributes["connection"] = connection
    return config_


def _columns(connection, table):
    return {column["name"] for column in inspect(connection).get_columns(table)}


def _rfqs(world, tenant_id=None, **request):
    tenant_id = tenant_id or world.tenant_id
    result = service.start_sourcing(world.session, tenant_id, world.request(**request), now=FIXED_NOW)
    return sourcing_repo.list_carrier_rfqs(world.session, tenant_id, quote_request_id=UUID(result["quote_request_id"]))


def _other_tenant_rfq(world, slug="other"):
    other = world.new_tenant(slug)
    world.carrier(other, "Other Tenant Carrier", capabilities=[world.lane("TRMER", "CNSHA")])
    return other, _rfqs(world, other)[0]


def _document(world, tenant_id):
    row = SourceDocument(tenant_id=tenant_id, source_type="EMAIL", checksum="0" * 64)
    world.session.add(row)
    world.session.flush()
    return row


def _message(world, tenant_id, rfq=None, *, checksum="a" * 64, message_id="<reply-1@example.com>"):
    document = _document(world, tenant_id)
    return repo.create_reply_message(world.session, tenant_id, source_document_id=document.id, channel="EML_UPLOAD",
        message_id=message_id, checksum=checksum, raw_size_bytes=120, received_at=FIXED_NOW,
        match_status="MATCHED" if rfq else "UNMATCHED", match_method="REFERENCE_CODE" if rfq else None,
        carrier_rfq_id=rfq.id if rfq else None, supplier_id=rfq.supplier_id if rfq else None,
        match_evidence={"codes": [rfq.reference_code] if rfq else [], "header_hits": 0, "candidate_rfq_ids": []},
        match_warnings=[])


def _quote(world, tenant_id, rfq, message=None, **values):
    values = {"submission_channel": "EMAIL", "supplier_id": rfq.supplier_id,
              "reply_message_id": message.id if message else None, **values}
    return repo.create_carrier_quote(world.session, tenant_id, carrier_rfq_id=rfq.id, **values)


def _line(world, tenant_id, quote, line_no=1, **values):
    values = {"line_source": "EXTRACTED", "raw_label": "Ocean freight", "amount_text": "1,250.00",
              "amount": Decimal("1250.00"), "currency": "USD", "basis": "PER_CONTAINER", "component": "FREIGHT",
              **values}
    return repo.create_quote_line(world.session, tenant_id, carrier_quote_id=quote.id, line_no=line_no, **values)


def _integrity_error(world, action):
    with pytest.raises(IntegrityError):
        with world.session.begin_nested():
            action()


# --- Migration 0009 ------------------------------------------------------------------------------

def test_migration_0009_revision_chain():
    from alembic.script import ScriptDirectory
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision("0009_replies").down_revision == "0008_pickup_address"
    assert script.get_revision("0010_documents").down_revision == "0009_replies"
    assert script.get_revision("0011_selection").down_revision == "0010_documents"
    assert script.get_revision("0012_inland").down_revision == "0011_selection"
    assert script.get_revision("0013_d2d").down_revision == "0012_inland"
    assert script.get_revision("0014_auth").down_revision == "0013_d2d"
    assert script.get_revision("0015_llm").down_revision == "0014_auth"
    assert script.get_heads() == ["0015_llm"]


def test_migration_0009_round_trip_keeps_rfqs(sourcing_world, sourcing_engine):
    world = sourcing_world
    rfqs = _rfqs(world, incoterm="FOB", customer_role="BUYER")
    world.session.commit()
    world.session.close()
    with sourcing_engine.begin() as connection:
        config_ = migration_config(connection)
        assert REPLY_TABLES <= set(inspect(connection).get_table_names())
        command.downgrade(config_, "0008_pickup_address")
        assert not REPLY_TABLES & set(inspect(connection).get_table_names())
        assert not {"requested_components", "purged_at"} & _columns(connection, "carrier_rfqs")
        assert "charge_components" not in _columns(connection, "rates")
        uniques = {c["name"] for c in inspect(connection).get_unique_constraints("carrier_rfqs")}
        assert "uq_carrier_rfqs_supplier_provenance" not in uniques
        # The SQLite batch rebuild keeps rows, checks and indexes of carrier_rfqs.
        assert connection.execute(text("SELECT count(*) FROM carrier_rfqs")).scalar() == len(rfqs) == 2
        assert "ck_carrier_rfqs_rfq_status" in {c["name"] for c in inspect(connection).get_check_constraints("carrier_rfqs")}
        assert "ix_carrier_rfqs_status" in {i["name"] for i in inspect(connection).get_indexes("carrier_rfqs")}
        command.downgrade(config_, "0007_customer_role")
        command.upgrade(config_, "head")
        assert REPLY_TABLES <= set(inspect(connection).get_table_names())
        assert {"requested_components", "purged_at"} <= _columns(connection, "carrier_rfqs")
        assert "charge_components" in _columns(connection, "rates")
        uniques = {c["name"] for c in inspect(connection).get_unique_constraints("carrier_rfqs")}
        assert {"uq_carrier_rfqs_supplier_provenance", "uq_carrier_rfqs_reference_code"} <= uniques
        assert "ck_carrier_rfqs_rfq_status" in {c["name"] for c in inspect(connection).get_check_constraints("carrier_rfqs")}
        # The snapshot column was dropped with the downgrade: re-upgraded rows are legacy (NULL).
        assert connection.execute(text("SELECT count(*) FROM carrier_rfqs WHERE requested_components IS NULL")
                                  ).scalar() == 2


def test_migration_0009_check_constraints_exist(sourcing_engine):
    checks = {table: {c["name"] for c in inspect(sourcing_engine).get_check_constraints(table)} for table in REPLY_TABLES}
    assert {"ck_carrier_reply_messages_inbound_channel", "ck_carrier_reply_messages_reply_match_status",
            "ck_carrier_reply_messages_match_method"} <= checks["carrier_reply_messages"]
    assert {"ck_carrier_quotes_email_requires_message", "ck_carrier_quotes_validity_order",
            "ck_carrier_quotes_transit_order", "ck_carrier_quotes_carrier_quote_status"} <= checks["carrier_quotes"]
    assert {"ck_carrier_quote_lines_charge_component", "ck_carrier_quote_lines_charge_basis",
            "ck_carrier_quote_lines_charge_requires_rate"} <= checks["carrier_quote_lines"]


def test_downgrade_refuses_to_discard_sourcing_events(sourcing_world, sourcing_engine):
    world = sourcing_world
    repo.create_sourcing_event(world.session, world.tenant_id, entity_type="TENANT", action="PURGE_EXECUTED",
                               channel="CLI", details={"messages": 0})
    world.session.commit()
    world.session.close()
    with sourcing_engine.begin() as connection:
        with pytest.raises(RuntimeError, match="sourcing audit history"):
            command.downgrade(migration_config(connection), "0008_pickup_address")


def test_downgrade_refuses_to_discard_quotes_approved_into_rates(sourcing_world, sourcing_engine):
    world = sourcing_world
    rfq = _rfqs(world, incoterm="FOB", customer_role="BUYER")[0]
    sheet = world.rate(world.tenant_id, rfq.supplier_id, "TRMER", "CNSHA")
    _quote(world, world.tenant_id, rfq, submission_channel="MANUAL_ENTRY", status="APPROVED",
           created_rate_sheet_id=sheet.rate_sheet_id)
    world.session.commit()
    world.session.close()
    with sourcing_engine.begin() as connection:
        with pytest.raises(RuntimeError, match="approved into rates"):
            command.downgrade(migration_config(connection), "0008_pickup_address")


def test_postgresql_offline_migration_0009():
    output = StringIO()
    config_ = Config("alembic.ini", output_buffer=output)
    config_.attributes["database_url"] = "postgresql+psycopg://localhost/cargoai"
    command.upgrade(config_, "0008_pickup_address:0009_replies", sql=True)
    sql = " ".join(output.getvalue().split())
    for table in sorted(REPLY_TABLES):
        assert f"CREATE TABLE {table} " in sql
    assert sql.count("CREATE TABLE ") == 4
    assert "ALTER TABLE carrier_rfqs ADD COLUMN requested_components JSON" in sql
    assert "ALTER TABLE carrier_rfqs ADD COLUMN purged_at TIMESTAMP WITH TIME ZONE" in sql
    assert ("ALTER TABLE carrier_rfqs ADD CONSTRAINT uq_carrier_rfqs_supplier_provenance "
            "UNIQUE (tenant_id, supplier_id, id)") in sql
    assert "ALTER TABLE rates ADD COLUMN charge_components JSON" in sql
    assert ("FOREIGN KEY(tenant_id, supplier_id, carrier_rfq_id) REFERENCES carrier_rfqs "
            "(tenant_id, supplier_id, id)") in sql
    assert "CHECK (submission_channel <> 'EMAIL' OR reply_message_id IS NOT NULL)" in sql
    assert "NUMERIC(18, 6)" in sql and "DEFAULT false" in sql
    assert "_alembic_tmp" not in sql  # no table rebuild on PostgreSQL
    down = StringIO()
    config_ = Config("alembic.ini", output_buffer=down)
    config_.attributes["database_url"] = "postgresql+psycopg://localhost/cargoai"
    command.downgrade(config_, "0009_replies:0008_pickup_address", sql=True)
    sql = " ".join(down.getvalue().split())
    for table in sorted(REPLY_TABLES):
        assert f"DROP TABLE {table}" in sql
    assert "ALTER TABLE rates DROP COLUMN charge_components" in sql
    assert "ALTER TABLE carrier_rfqs DROP CONSTRAINT uq_carrier_rfqs_supplier_provenance" in sql
    assert "_alembic_tmp" not in sql


# --- Constraints -----------------------------------------------------------------------------------

def test_reply_message_quote_and_lines_round_trip(sourcing_world):
    world = sourcing_world
    rfq = _rfqs(world, incoterm="FOB", customer_role="BUYER")[0]
    message = _message(world, world.tenant_id, rfq)
    quote = _quote(world, world.tenant_id, rfq, message, source_document_id=message.source_document_id,
                   valid_from=date(2026, 11, 20), valid_to=date(2026, 12, 20), transit_days_min=20,
                   transit_days_max=25)
    _line(world, world.tenant_id, quote)
    _line(world, world.tenant_id, quote, 2, raw_label="THD", amount_text="180", amount=Decimal("180"),
          component="DESTINATION", mandatory=False)
    world.session.commit()
    world.session.expire_all()
    loaded = repo.get_carrier_quote(world.session, world.tenant_id, quote.id)
    assert (loaded.status, loaded.declined, loaded.extraction_attempts) == ("PENDING_EXTRACTION", False, 0)
    lines = repo.list_quote_lines(world.session, world.tenant_id, quote.id)
    assert [line.amount for line in lines] == [Decimal("1250.000000"), Decimal("180.000000")]
    assert [(line.status, line.all_in, line.mandatory) for line in lines] == [("PROPOSED", False, True),
                                                                              ("PROPOSED", False, False)]
    assert repo.get_reply_message(world.session, world.tenant_id, message.id).match_evidence["codes"] == [
        rfq.reference_code]


def test_quote_supplier_must_be_the_rfq_supplier(sourcing_world):
    world = sourcing_world
    first, second = _rfqs(world, incoterm="FOB", customer_role="BUYER")
    assert first.supplier_id != second.supplier_id
    _integrity_error(world, lambda: _quote(world, world.tenant_id, first, submission_channel="MANUAL_ENTRY",
                                           supplier_id=second.supplier_id))


def test_quote_cannot_reference_another_tenants_rfq(sourcing_world):
    world = sourcing_world
    own = _rfqs(world, incoterm="FOB", customer_role="BUYER")[0]
    other, foreign = _other_tenant_rfq(world)
    # Own supplier with the foreign RFQ, and the foreign pair written under our tenant: both rejected.
    _integrity_error(world, lambda: repo.create_carrier_quote(world.session, world.tenant_id, carrier_rfq_id=foreign.id,
                                                              supplier_id=own.supplier_id,
                                                              submission_channel="MANUAL_ENTRY"))
    _integrity_error(world, lambda: repo.create_carrier_quote(world.session, world.tenant_id, carrier_rfq_id=foreign.id,
                                                              supplier_id=foreign.supplier_id,
                                                              submission_channel="MANUAL_ENTRY"))
    assert _quote(world, other, foreign, submission_channel="MANUAL_ENTRY").tenant_id == other


def test_email_quote_requires_a_message(sourcing_world):
    world = sourcing_world
    rfq = _rfqs(world, incoterm="FOB", customer_role="BUYER")[0]
    _integrity_error(world, lambda: _quote(world, world.tenant_id, rfq))
    assert _quote(world, world.tenant_id, rfq, submission_channel="MANUAL_ENTRY").reply_message_id is None


def test_one_quote_per_message_and_cross_tenant_message_rejected(sourcing_world):
    world = sourcing_world
    rfq = _rfqs(world, incoterm="FOB", customer_role="BUYER")[0]
    message = _message(world, world.tenant_id, rfq)
    _quote(world, world.tenant_id, rfq, message)
    _integrity_error(world, lambda: _quote(world, world.tenant_id, rfq, message))
    other, foreign = _other_tenant_rfq(world)
    _integrity_error(world, lambda: _quote(world, other, foreign, message))


@pytest.mark.parametrize("values", [
    {"valid_from": date(2026, 12, 1), "valid_to": date(2026, 11, 1)},
    {"transit_days_min": -1}, {"transit_days_min": 30, "transit_days_max": 20},
    {"extraction_attempts": -1}, {"status": "ACTIVE"}, {"submission_channel": "FAX"},
])
def test_quote_checks(sourcing_world, values):
    world = sourcing_world
    rfq = _rfqs(world, incoterm="FOB", customer_role="BUYER")[0]
    statement = text("UPDATE carrier_quotes SET " + ", ".join(f"{key} = :{key}" for key in values) + " WHERE id = :id")
    quote = _quote(world, world.tenant_id, rfq, submission_channel="MANUAL_ENTRY")
    world.session.flush()
    params = {key: (value.isoformat() if isinstance(value, date) else value) for key, value in values.items()}
    _integrity_error(world, lambda: world.session.execute(statement, {**params, "id": quote.id.hex}))


def test_message_checksum_unique_per_tenant_only(sourcing_world):
    world = sourcing_world
    _message(world, world.tenant_id)
    _integrity_error(world, lambda: _message(world, world.tenant_id, message_id="<other@example.com>"))
    other = world.new_tenant("other")
    assert _message(world, other).checksum == "a" * 64


def test_message_rejects_foreign_document_and_rfq(sourcing_world):
    world = sourcing_world
    other, foreign = _other_tenant_rfq(world)
    _integrity_error(world, lambda: _message(world, world.tenant_id, foreign))
    document = _document(world, other)
    _integrity_error(world, lambda: repo.create_reply_message(world.session, world.tenant_id,
        source_document_id=document.id, channel="PASTED_TEXT", checksum="b" * 64, received_at=FIXED_NOW,
        match_status="UNMATCHED", match_evidence={}, match_warnings=[]))


def test_quote_line_constraints(sourcing_world):
    world = sourcing_world
    rfq = _rfqs(world, incoterm="FOB", customer_role="BUYER")[0]
    quote = _quote(world, world.tenant_id, rfq, submission_channel="MANUAL_ENTRY")
    _line(world, world.tenant_id, quote)
    _integrity_error(world, lambda: _line(world, world.tenant_id, quote))  # duplicate line_no
    _integrity_error(world, lambda: _line(world, world.tenant_id, quote, 0))
    _integrity_error(world, lambda: _line(world, world.tenant_id, quote, 3, created_rate_charge_id=uuid4()))
    rate = world.rate(world.tenant_id, rfq.supplier_id, "TRMER", "CNSHA")
    other_rate = world.rate(world.tenant_id, rfq.supplier_id, "TRMER", "CNSHA")
    charge_id = world.session.scalar(select(RateCharge.id).where(RateCharge.rate_id == rate.id))
    # The charge must belong to the linked rate.
    _integrity_error(world, lambda: _line(world, world.tenant_id, quote, 4, created_rate_id=other_rate.id,
                                          created_rate_charge_id=charge_id))
    assert _line(world, world.tenant_id, quote, 5, created_rate_id=rate.id,
                 created_rate_charge_id=charge_id).created_rate_charge_id == charge_id


def test_rate_charge_components_column(sourcing_world):
    world = sourcing_world
    rate = world.rate(world.tenant_id, None, "TRMER", "CNSHA", charge_components=["DESTINATION", "FREIGHT"])
    legacy = world.rate(world.tenant_id, None, "TRMER", "CNSHA")
    world.session.commit()
    world.session.expire_all()
    assert world.session.get(Rate, rate.id).charge_components == ["DESTINATION", "FREIGHT"]
    assert world.session.get(Rate, legacy.id).charge_components is None


# --- Scope snapshot on new drafts ------------------------------------------------------------------

@pytest.mark.parametrize("request_values, expected", [
    ({"incoterm": "EXW", "customer_role": "BUYER"}, ["DESTINATION", "FREIGHT", "ORIGIN", "PICKUP"]),
    ({"incoterm": "FOB", "customer_role": "BUYER"}, ["DESTINATION", "FREIGHT"]),
    ({"incoterm": "CIF", "customer_role": "BUYER"}, ["DESTINATION"]),
    ({"incoterm": "FOB", "customer_role": "SELLER"}, ["ORIGIN"]),
    ({"incoterm": "FCA", "customer_role": "SELLER", "pickup_address": "Street 1, Mersin"}, ["ORIGIN", "PICKUP"]),
    ({"incoterm": "CFR", "customer_role": "SELLER"}, ["FREIGHT", "ORIGIN"]),
    ({"incoterm": "DDP", "customer_role": "SELLER"}, ["DESTINATION", "FREIGHT", "ORIGIN"]),
    ({"incoterm": None, "customer_role": "UNKNOWN"}, ["DESTINATION", "FREIGHT", "ORIGIN"]),
])
def test_new_drafts_snapshot_requested_components(sourcing_world, request_values, expected):
    world = sourcing_world
    rfqs = _rfqs(world, **request_values)
    assert len(rfqs) == 2
    scope = charge_scope(request_values["incoterm"], request_values["customer_role"],
                         has_pickup_address="pickup_address" in request_values)
    for rfq in rfqs:
        assert rfq.requested_components == expected == sorted(scope.components)
    world.session.commit()
    world.session.expire_all()
    assert repo.find_rfqs_by_reference_codes(world.session, world.tenant_id, [rfqs[0].reference_code]
                                             )[0].requested_components == expected


def test_redraft_of_legacy_request_without_role_snapshots_default_scope(sourcing_world):
    """A legacy request (NULL customer_role) re-drafted after carriers appear gets the UNKNOWN-role scope."""
    world = sourcing_world
    request = sourcing_repo.create_quote_request(world.session, world.tenant_id, mode="OCEAN_FCL",
        **world.request(), incoterm="FOB", sourcing_status="NO_CARRIER_AVAILABLE", request_fingerprint="e" * 64)
    world.session.flush()
    created = service._draft_rfqs(world.session, world.tenant_id, request, FIXED_NOW)
    assert created == 2
    rfqs = sourcing_repo.list_carrier_rfqs(world.session, world.tenant_id, quote_request_id=request.id)
    assert {tuple(rfq.requested_components) for rfq in rfqs} == {("DESTINATION", "FREIGHT", "ORIGIN")}


# --- Legacy derivation (pure) ----------------------------------------------------------------------

@pytest.mark.parametrize("version, incoterm, role, pickup, expected", [
    ("rfq_ocean_fcl_en_v1", "EXW", "BUYER", False, ["DESTINATION", "FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v2", None, None, False, ["DESTINATION", "FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v2", "FOB", "SELLER", True, ["DESTINATION", "FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v3", "EXW Mersin", None, False, ["DESTINATION", "FREIGHT", "ORIGIN", "PICKUP"]),
    ("rfq_ocean_fcl_en_v3", "FCA", None, False, ["DESTINATION", "FREIGHT"]),
    ("rfq_ocean_fcl_en_v3", "FOB, Shanghai", "SELLER", False, ["DESTINATION", "FREIGHT"]),
    ("rfq_ocean_fcl_en_v3", "CIF", None, False, ["FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v3", "CPT", None, False, ["FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v3", "DAP", None, False, ["DESTINATION", "FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v3", "FOB or CIF", None, False, ["DESTINATION", "FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v3", None, None, False, ["DESTINATION", "FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v4", "CIF", "BUYER", False, ["DESTINATION"]),
    ("rfq_ocean_fcl_en_v4", "FOB", "SELLER", True, ["ORIGIN"]),  # v4 had no pickup-address rule
    ("rfq_ocean_fcl_en_v4", "EXW", "BUYER", False, ["DESTINATION", "FREIGHT", "ORIGIN", "PICKUP"]),
    ("rfq_ocean_fcl_en_v4", "FOB", None, False, ["DESTINATION", "FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v5", "FOB", "SELLER", True, ["ORIGIN", "PICKUP"]),
    ("rfq_ocean_fcl_en_v5", "FOB", "SELLER", False, ["ORIGIN"]),
    ("rfq_ocean_fcl_en_v5", "CIF", "SELLER", True, ["FREIGHT", "ORIGIN"]),
    ("rfq_ocean_fcl_en_v5", "DDP", "SELLER", True, ["DESTINATION", "FREIGHT", "ORIGIN"]),
])
def test_legacy_requested_components(version, incoterm, role, pickup, expected):
    assert legacy_requested_components(version, incoterm, role, has_pickup_address=pickup) == expected


@pytest.mark.parametrize("version", ["rfq_ocean_fcl_en_v8", "rfq_ocean_fcl_en_v0", "rfq_air_en_v1", "", None])
def test_legacy_requested_components_unknown_version_fails_closed(version):
    with pytest.raises(ValueError, match="template version"):
        legacy_requested_components(version, "FOB", "BUYER", has_pickup_address=False)


@pytest.mark.parametrize("version", ["rfq_ocean_fcl_en_v3\n", "rfq_ocean_fcl_en_v05", "rfq_ocean_fcl_en_v00",
                                     "xrfq_ocean_fcl_en_v3", b"rfq_ocean_fcl_en_v3"])
def test_legacy_version_parsing_is_exact(version):
    with pytest.raises(ValueError, match="template version"):
        legacy_requested_components(version, "FOB", "BUYER", has_pickup_address=False)


def test_legacy_requested_components_requires_explicit_pickup_flag():
    with pytest.raises(TypeError):
        legacy_requested_components("rfq_ocean_fcl_en_v5", "FOB", "SELLER")
    with pytest.raises(TypeError):
        requested_components("FOB", "SELLER")


def test_normalize_components():
    assert normalize_components(("FREIGHT", "PICKUP", "ORIGIN", "FREIGHT")) == ["FREIGHT", "ORIGIN", "PICKUP"]
    assert requested_components("EXW", "SELLER", has_pickup_address=True) == []
    with pytest.raises(ValueError, match="Unknown charge components"):
        normalize_components(["FREIGHT", "CUSTOMS"])


# --- Seed -------------------------------------------------------------------------------------------

def test_seed_adds_export_customs_clearance_once(sourcing_world):
    world = sourcing_world
    count = lambda: world.session.scalar(select(func.count()).select_from(ChargeType).where(
        ChargeType.canonical_code == "EXPORT_CUSTOMS_CLEARANCE"))
    row = world.session.scalar(select(ChargeType).where(ChargeType.canonical_code == "EXPORT_CUSTOMS_CLEARANCE"))
    assert row.category == "CUSTOMS" and count() == 1
    seed_demo(world.session)
    seed_demo(world.session)
    assert count() == 1
    # A database seeded before the type existed receives it on re-seed.
    world.session.delete(row)
    world.session.flush()
    assert count() == 0
    assert seed_demo(world.session)["created"] is False
    assert count() == 1


# --- Repository (P2-B3) -----------------------------------------------------------------------------

def _two_tenant_world(world):
    rfq = _rfqs(world, incoterm="FOB", customer_role="BUYER")[0]
    message = _message(world, world.tenant_id, rfq)
    quote = _quote(world, world.tenant_id, rfq, message)
    line = _line(world, world.tenant_id, quote)
    event = repo.create_sourcing_event(world.session, world.tenant_id, entity_type="CARRIER_QUOTE",
                                       entity_id=quote.id, action="INGESTED", channel="CLI", details={"lines": 1})
    other, foreign_rfq = _other_tenant_rfq(world)
    world.session.flush()
    return rfq, message, quote, line, event, other, foreign_rfq


def test_repository_getters_and_lists_are_tenant_scoped(sourcing_world):
    world = sourcing_world
    rfq, message, quote, line, event, other, _ = _two_tenant_world(world)
    session = world.session
    assert repo.get_reply_message(session, world.tenant_id, message.id) is message
    assert repo.get_carrier_quote(session, world.tenant_id, quote.id, for_update=True) is quote
    assert repo.get_quote_line(session, world.tenant_id, line.id) is line
    assert repo.get_carrier_quote_by_reply_message(session, world.tenant_id, message.id) is quote
    assert repo.list_sourcing_events(session, world.tenant_id, entity_type="CARRIER_QUOTE", entity_id=quote.id) == [event]
    assert repo.get_reply_message(session, other, message.id) is None
    assert repo.get_carrier_quote(session, other, quote.id) is None
    assert repo.get_quote_line(session, other, line.id) is None
    assert repo.get_carrier_quote_by_reply_message(session, other, message.id) is None
    assert repo.get_reply_message_by_checksum(session, other, message.checksum) is None
    assert repo.get_reply_message_by_message_id(session, other, message.message_id) is None
    assert repo.list_reply_messages(session, other) == []
    assert repo.list_carrier_quotes(session, other) == []
    assert repo.list_quote_lines(session, other, quote.id) == []
    assert repo.list_sourcing_events(session, other) == []
    assert repo.count_reply_messages(session, other) == 0
    assert repo.next_line_no(session, other, quote.id) == 1
    assert repo.next_line_no(session, world.tenant_id, quote.id) == 2
    assert repo.find_rfqs_by_reference_codes(session, other, [rfq.reference_code]) == []
    assert repo.find_rfqs_by_outbound_message_ids(session, other, [rfq.outbound_message_id]) == []
    assert repo.find_rfqs_by_reference_codes(session, world.tenant_id, [rfq.reference_code, "CAI-RFQ-UNKNOWN0"]) == [rfq]
    assert repo.find_rfqs_by_outbound_message_ids(session, world.tenant_id, [rfq.outbound_message_id, None]) == [rfq]


def test_repository_queue_and_status_filters(sourcing_world):
    world = sourcing_world
    rfq, message, quote, *_ = _two_tenant_world(world)
    unmatched = _message(world, world.tenant_id, checksum="c" * 64, message_id=None)
    unmatched.received_at = FIXED_NOW + timedelta(hours=1)
    world.session.flush()
    session = world.session
    assert repo.list_reply_messages(session, world.tenant_id) == [unmatched, message]
    assert repo.list_reply_messages(session, world.tenant_id, match_statuses=("UNMATCHED", "AMBIGUOUS")) == [unmatched]
    assert repo.list_reply_messages(session, world.tenant_id, carrier_rfq_id=rfq.id) == [message]
    assert repo.count_reply_messages(session, world.tenant_id, match_statuses=("MATCHED",)) == 1
    assert repo.count_reply_messages(session, world.tenant_id, carrier_rfq_ids=[rfq.id]) == 1
    assert repo.list_carrier_quotes(session, world.tenant_id, statuses=("PENDING_EXTRACTION",)) == [quote]
    assert repo.list_carrier_quotes(session, world.tenant_id, statuses=("APPROVED",)) == []
    assert repo.list_carrier_quotes(session, world.tenant_id, carrier_rfq_id=rfq.id) == [quote]
    assert repo.get_reply_message_by_message_id(session, world.tenant_id, None) is None
    with pytest.raises(ValueError, match="limit"):
        repo.list_reply_messages(session, world.tenant_id, limit=0)
    with pytest.raises(ValueError, match="lookup values"):
        repo.find_rfqs_by_reference_codes(session, world.tenant_id, [f"CAI-RFQ-{i:08d}" for i in range(101)])


def test_same_checksum_and_message_id_in_two_tenants_are_two_rows(sourcing_world):
    world = sourcing_world
    first = _message(world, world.tenant_id)
    other = world.new_tenant("other")
    second = _message(world, other)
    assert first.id != second.id
    session = world.session
    assert repo.get_reply_message_by_checksum(session, world.tenant_id, "a" * 64) is first
    assert repo.get_reply_message_by_checksum(session, other, "a" * 64) is second
    assert repo.get_reply_message_by_message_id(session, world.tenant_id, "<reply-1@example.com>") is first
    assert repo.get_reply_message_by_message_id(session, other, "<reply-1@example.com>") is second
    assert session.scalar(select(func.count()).select_from(CarrierReplyMessage)) == 2


@pytest.mark.parametrize("tenant_id", [None, "", "not-a-uuid", str(uuid4())])
def test_repository_requires_uuid_tenant(sourcing_world, tenant_id):
    session = sourcing_world.session
    calls = [
        lambda: repo.get_reply_message(session, tenant_id, uuid4()),
        lambda: repo.get_reply_message_by_checksum(session, tenant_id, "a" * 64),
        lambda: repo.get_reply_message_by_message_id(session, tenant_id, "<x@example.com>"),
        lambda: repo.get_reply_message_by_message_id(session, tenant_id, None),
        lambda: repo.list_reply_messages(session, tenant_id),
        lambda: repo.count_reply_messages(session, tenant_id),
        lambda: repo.get_carrier_quote(session, tenant_id, uuid4()),
        lambda: repo.get_carrier_quote_by_reply_message(session, tenant_id, uuid4()),
        lambda: repo.list_carrier_quotes(session, tenant_id),
        lambda: repo.get_quote_line(session, tenant_id, uuid4()),
        lambda: repo.list_quote_lines(session, tenant_id, uuid4()),
        lambda: repo.next_line_no(session, tenant_id, uuid4()),
        lambda: repo.list_sourcing_events(session, tenant_id),
        lambda: repo.find_rfqs_by_reference_codes(session, tenant_id, []),
        lambda: repo.find_rfqs_by_outbound_message_ids(session, tenant_id, []),
        lambda: repo.create_sourcing_event(session, tenant_id, entity_type="TENANT", action="X", channel="CLI",
                                           details={}),
        lambda: repo.create_reply_message(session, tenant_id),
        lambda: repo.create_carrier_quote(session, tenant_id),
        lambda: repo.create_quote_line(session, tenant_id),
    ]
    for call in calls:
        with pytest.raises(ValueError, match="tenant UUID"):
            call()


def test_repository_has_no_event_update_or_delete_helpers():
    assert not [name for name in dir(repo) if "event" in name and name.split("_")[0] in {"update", "delete", "set"}]
    assert SourcingEvent.__table__.c.keys().count("updated_at") == 0
    assert "updated_at" in CarrierQuoteLine.__table__.c and "updated_at" in CarrierQuote.__table__.c


# --- Review fixes: message provenance, append-only events, lookup argument type ---------------------

def test_message_supplier_must_be_the_rfq_supplier(sourcing_world):
    world = sourcing_world
    first, second = _rfqs(world, incoterm="FOB", customer_role="BUYER")
    message = _message(world, world.tenant_id, first)
    world.session.flush()
    def wrong_supplier():
        message.supplier_id = second.supplier_id
        world.session.flush()
    _integrity_error(world, wrong_supplier)
    world.session.expire(message)


def test_matched_message_requires_rfq(sourcing_world):
    world = sourcing_world
    _integrity_error(world, lambda: repo.create_reply_message(world.session, world.tenant_id,
        source_document_id=_document(world, world.tenant_id).id, channel="PASTED_TEXT", checksum="d" * 64,
        received_at=FIXED_NOW, match_status="MATCHED", match_evidence={}, match_warnings=[]))
    assert "ck_carrier_reply_messages_matched_requires_rfq" in {
        c["name"] for c in inspect(world.session.connection()).get_check_constraints("carrier_reply_messages")}


def _event(world):
    event = repo.create_sourcing_event(world.session, world.tenant_id, entity_type="TENANT", action="PURGE_EXECUTED",
                                       channel="CLI", details={"messages": 0})
    world.session.commit()
    return event


def test_sourcing_event_orm_update_rejected(sourcing_world):
    world = sourcing_world
    event = _event(world)
    event.action = "APPROVED"
    with pytest.raises(ValueError, match="append-only"):
        world.session.flush()


def test_sourcing_event_orm_delete_rejected(sourcing_world):
    world = sourcing_world
    world.session.delete(_event(world))
    with pytest.raises(ValueError, match="append-only"):
        world.session.flush()


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_sourcing_event_bulk_changes_rejected(sourcing_world, operation):
    from sqlalchemy import delete, update
    world = sourcing_world
    _event(world)
    statement = update(SourcingEvent).values(action="X") if operation == "update" else delete(SourcingEvent)
    with pytest.raises(ValueError, match="append-only"):
        world.session.execute(statement)
    assert world.session.scalar(select(func.count()).select_from(SourcingEvent)) == 1


def test_new_sourcing_events_still_allowed(sourcing_world):
    world = sourcing_world
    _event(world)
    _event(world)
    assert len(repo.list_sourcing_events(world.session, world.tenant_id)) == 2


@pytest.mark.parametrize("call", ["find_rfqs_by_reference_codes", "find_rfqs_by_outbound_message_ids"])
@pytest.mark.parametrize("value", ["CAI-RFQ-ABCDEFGH", b"CAI-RFQ-ABCDEFGH"])
def test_lookup_rejects_bare_string(sourcing_world, call, value):
    with pytest.raises(TypeError, match="collection"):
        getattr(repo, call)(sourcing_world.session, sourcing_world.tenant_id, value)
