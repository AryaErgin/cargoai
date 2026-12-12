"""Phase 2a (P2-B2/P2-B3) gap tests: every composite tenant FK, provenance FKs, CHECK/unique constraints,
migration 0009 data preservation and PostgreSQL SQL, scope snapshots, legacy scope, bounded repository lookups."""
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError

from conftest import FIXED_NOW
from database.models import ChargeType, RateCharge, SourceDocument
from database.repositories import carrier_reply_repository as repo
from database.repositories import sourcing_repository as sourcing_repo
from database.seed import CHARGES, seed_charge_types
from sourcing import service
from sourcing.exceptions import RFQNotRequired
from sourcing.charge_components import legacy_requested_components, requested_components
from sourcing.rfq_template import TEMPLATE_VERSION, charge_scope

pytestmark = pytest.mark.usefixtures("no_network")
PG_URL = "postgresql+psycopg://localhost/cargoai"


def migration_config(connection):
    config_ = Config("alembic.ini")
    config_.attributes["connection"] = connection
    return config_


def _rfqs(world, tenant_id=None, **request):
    tenant_id = tenant_id or world.tenant_id
    result = service.start_sourcing(world.session, tenant_id, world.request(**request), now=FIXED_NOW)
    return sourcing_repo.list_carrier_rfqs(world.session, tenant_id, quote_request_id=UUID(result["quote_request_id"]))


def _own_rfq(world):
    return _rfqs(world, incoterm="FOB", customer_role="BUYER")[0]


def _other_tenant_rfq(world, slug="other"):
    other = world.new_tenant(slug)
    world.carrier(other, "Other Tenant Carrier", capabilities=[world.lane("TRMER", "CNSHA")])
    return other, _rfqs(world, other, incoterm="FOB", customer_role="BUYER")[0]


def _document(world, tenant_id, checksum="0" * 64):
    row = SourceDocument(tenant_id=tenant_id, source_type="EMAIL", checksum=checksum)
    world.session.add(row)
    world.session.flush()
    return row


def _message(world, tenant_id, rfq=None, *, checksum="a" * 64, message_id="<reply-1@example.com>", **values):
    document = _document(world, tenant_id)
    base = {"source_document_id": document.id, "channel": "EML_UPLOAD", "message_id": message_id,
            "checksum": checksum, "received_at": FIXED_NOW,
            "match_status": "MATCHED" if rfq else "UNMATCHED", "match_method": "REFERENCE_CODE" if rfq else None,
            "carrier_rfq_id": rfq.id if rfq else None, "supplier_id": rfq.supplier_id if rfq else None,
            "match_evidence": {}, "match_warnings": []}
    return repo.create_reply_message(world.session, tenant_id, **{**base, **values})


def _quote(world, tenant_id, rfq, **values):
    values = {"submission_channel": "MANUAL_ENTRY", "supplier_id": rfq.supplier_id, **values}
    return repo.create_carrier_quote(world.session, tenant_id, carrier_rfq_id=rfq.id, **values)


def _line(world, tenant_id, quote, line_no=1, **values):
    values = {"line_source": "EXTRACTED", "raw_label": "Ocean freight", "amount_text": "1250",
              "amount": Decimal("1250"), "currency": "USD", "basis": "PER_CONTAINER", "component": "FREIGHT", **values}
    return repo.create_quote_line(world.session, tenant_id, carrier_quote_id=quote.id, line_no=line_no, **values)


def _rejected(world, action):
    with pytest.raises(IntegrityError):
        with world.session.begin_nested():
            action()


def _update_rejected(world, table, row_id, **values):
    statement = text(f"UPDATE {table} SET " + ", ".join(f"{key} = :{key}" for key in values) + " WHERE id = :id")
    _rejected(world, lambda: world.session.execute(statement, {**values, "id": row_id.hex}))


def _charge_id(world, rate):
    return world.session.scalar(select(RateCharge.id).where(RateCharge.rate_id == rate.id))


# --- Cross-tenant rejection for every new composite FK -----------------------------------------------

def test_reply_message_rejects_foreign_supplier_alone(sourcing_world):
    world = sourcing_world
    other, foreign = _other_tenant_rfq(world)
    _rejected(world, lambda: _message(world, world.tenant_id, supplier_id=foreign.supplier_id))
    # Same supplier under its own tenant is fine.
    assert _message(world, other, foreign).supplier_id == foreign.supplier_id


def test_quote_rejects_foreign_source_document(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    other = world.new_tenant("other")
    foreign_document = _document(world, other)
    _rejected(world, lambda: _quote(world, world.tenant_id, rfq, source_document_id=foreign_document.id))
    own_document = _document(world, world.tenant_id, "1" * 64)
    assert _quote(world, world.tenant_id, rfq, source_document_id=own_document.id).source_document_id == own_document.id


def test_quote_rejects_foreign_created_rate_sheet(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    other = world.new_tenant("other")
    foreign_rate = world.rate(other, None, "TRMER", "CNSHA")
    _rejected(world, lambda: _quote(world, world.tenant_id, rfq, created_rate_sheet_id=foreign_rate.rate_sheet_id))
    _rejected(world, lambda: _quote(world, world.tenant_id, rfq, created_rate_sheet_id=uuid4()))


def test_quote_rejects_foreign_supplier_with_own_rfq(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    _, foreign = _other_tenant_rfq(world)
    _rejected(world, lambda: _quote(world, world.tenant_id, rfq, supplier_id=foreign.supplier_id))


def test_quote_rejects_unknown_rfq(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    _rejected(world, lambda: repo.create_carrier_quote(world.session, world.tenant_id, carrier_rfq_id=uuid4(),
                                                       supplier_id=rfq.supplier_id, submission_channel="MANUAL_ENTRY"))


def test_quote_line_rejects_foreign_quote_in_both_directions(sourcing_world):
    world = sourcing_world
    own_quote = _quote(world, world.tenant_id, _own_rfq(world))
    other, foreign = _other_tenant_rfq(world)
    foreign_quote = _quote(world, other, foreign)
    _rejected(world, lambda: _line(world, world.tenant_id, foreign_quote))
    _rejected(world, lambda: _line(world, other, own_quote))
    assert _line(world, other, foreign_quote).tenant_id == other


def test_quote_line_rejects_foreign_rate_and_foreign_rate_charge(sourcing_world):
    world = sourcing_world
    quote = _quote(world, world.tenant_id, _own_rfq(world))
    other = world.new_tenant("other")
    foreign_rate = world.rate(other, None, "TRMER", "CNSHA")
    foreign_charge = _charge_id(world, foreign_rate)
    _rejected(world, lambda: _line(world, world.tenant_id, quote, created_rate_id=foreign_rate.id))
    _rejected(world, lambda: _line(world, world.tenant_id, quote, created_rate_id=foreign_rate.id,
                                   created_rate_charge_id=foreign_charge))
    # Own rate + a foreign charge id is rejected too (provenance triple must exist in this tenant).
    own_rate = world.rate(world.tenant_id, None, "TRMER", "CNSHA")
    _rejected(world, lambda: _line(world, world.tenant_id, quote, created_rate_id=own_rate.id,
                                   created_rate_charge_id=foreign_charge))
    assert _line(world, world.tenant_id, quote, created_rate_id=own_rate.id).created_rate_charge_id is None


def test_quote_line_unknown_equipment_type_rejected(sourcing_world):
    world = sourcing_world
    quote = _quote(world, world.tenant_id, _own_rfq(world))
    _rejected(world, lambda: _line(world, world.tenant_id, quote, equipment_type_id=uuid4()))
    assert _line(world, world.tenant_id, quote, equipment_type_id=world.equipment["40HC"]).equipment_type_id


def test_sourcing_event_requires_existing_tenant(sourcing_world):
    world = sourcing_world
    _rejected(world, lambda: repo.create_sourcing_event(world.session, uuid4(), entity_type="TENANT",
                                                        action="PURGE_EXECUTED", channel="CLI", details={}))


def test_repointing_a_quote_to_a_foreign_rfq_by_update_is_rejected(sourcing_world):
    world = sourcing_world
    quote = _quote(world, world.tenant_id, _own_rfq(world))
    world.session.flush()
    _, foreign = _other_tenant_rfq(world)
    _update_rejected(world, "carrier_quotes", quote.id, carrier_rfq_id=foreign.id.hex,
                     supplier_id=foreign.supplier_id.hex)


# --- Provenance ------------------------------------------------------------------------------------

def test_line_charge_must_belong_to_the_created_rate_on_update(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    quote = _quote(world, world.tenant_id, rfq)
    rate = world.rate(world.tenant_id, rfq.supplier_id, "TRMER", "CNSHA")
    other_rate = world.rate(world.tenant_id, rfq.supplier_id, "TRMER", "CNSHA")
    line = _line(world, world.tenant_id, quote, created_rate_id=rate.id, created_rate_charge_id=_charge_id(world, rate))
    _update_rejected(world, "carrier_quote_lines", line.id, created_rate_id=other_rate.id.hex)
    # Clearing the rate while keeping the charge violates charge_requires_rate.
    _update_rejected(world, "carrier_quote_lines", line.id, created_rate_id=None)


def test_quote_supplier_change_away_from_rfq_supplier_rejected_on_update(sourcing_world):
    world = sourcing_world
    first, second = _rfqs(world, incoterm="FOB", customer_role="BUYER")
    quote = _quote(world, world.tenant_id, first)
    world.session.flush()
    _update_rejected(world, "carrier_quotes", quote.id, supplier_id=second.supplier_id.hex)


# --- CHECK constraints ------------------------------------------------------------------------------

@pytest.mark.parametrize("values", [
    {"channel": "FAX"}, {"match_status": "PENDING"}, {"match_method": "GUESS"},
    {"raw_size_bytes": -1}, {"attachments_ignored": -1},
])
def test_reply_message_checks(sourcing_world, values):
    world = sourcing_world
    message = _message(world, world.tenant_id)
    _update_rejected(world, "carrier_reply_messages", message.id, **values)


@pytest.mark.parametrize("values", [
    {"line_source": "LLM"}, {"component": "CUSTOMS"}, {"basis": "PER_DAY"}, {"status": "APPROVED"},
    {"line_no": -1},
])
def test_quote_line_checks(sourcing_world, values):
    world = sourcing_world
    line = _line(world, world.tenant_id, _quote(world, world.tenant_id, _own_rfq(world)))
    _update_rejected(world, "carrier_quote_lines", line.id, **values)


def test_quote_transit_max_nonnegative_and_email_check_on_update(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    manual = _quote(world, world.tenant_id, rfq)
    world.session.flush()
    _update_rejected(world, "carrier_quotes", manual.id, transit_days_max=-1)
    _update_rejected(world, "carrier_quotes", manual.id, submission_channel="EMAIL")
    message = _message(world, world.tenant_id, rfq)
    email = _quote(world, world.tenant_id, rfq, submission_channel="EMAIL", reply_message_id=message.id)
    world.session.flush()
    _update_rejected(world, "carrier_quotes", email.id, reply_message_id=None)


def test_quote_check_boundaries_are_accepted(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    quote = _quote(world, world.tenant_id, rfq, valid_from=date(2026, 12, 1), valid_to=date(2026, 12, 1),
                   transit_days_min=0, transit_days_max=0)
    assert quote.transit_days_min == quote.transit_days_max == 0
    # Reserved Model A channels need no reply message.
    for channel in ("PORTAL", "API"):
        assert _quote(world, world.tenant_id, rfq, submission_channel=channel).reply_message_id is None


def test_db_accepts_every_charge_basis_service_restricts(sourcing_world):
    """The column uses CHARGE_BASIS; the PER_CONTAINER/PER_SHIPMENT/FLAT restriction is a service rule."""
    world = sourcing_world
    quote = _quote(world, world.tenant_id, _own_rfq(world))
    assert _line(world, world.tenant_id, quote, basis="PER_KG").basis == "PER_KG"


# --- Uniqueness per tenant ---------------------------------------------------------------------------

def test_line_no_unique_per_quote_only(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    first = _quote(world, world.tenant_id, rfq)
    second = _quote(world, world.tenant_id, rfq)
    _line(world, world.tenant_id, first, 1)
    assert _line(world, world.tenant_id, second, 1).line_no == 1
    other, foreign = _other_tenant_rfq(world)
    assert _line(world, other, _quote(world, other, foreign), 1).line_no == 1


def test_nullable_unique_columns_allow_many_nulls(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    quotes = [_quote(world, world.tenant_id, rfq) for _ in range(3)]
    assert all(q.reply_message_id is None and q.created_rate_sheet_id is None for q in quotes)


def test_created_rate_sheet_unique_per_tenant(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    sheet_id = world.rate(world.tenant_id, rfq.supplier_id, "TRMER", "CNSHA").rate_sheet_id
    _quote(world, world.tenant_id, rfq, created_rate_sheet_id=sheet_id)
    _rejected(world, lambda: _quote(world, world.tenant_id, rfq, created_rate_sheet_id=sheet_id))


def test_message_id_not_unique_in_db_and_lookup_returns_oldest(sourcing_world):
    """Plan 18.4.2: Message-ID uniqueness is a service rule (index only); the repository returns the oldest."""
    world = sourcing_world
    newer = _message(world, world.tenant_id, checksum="b" * 64,
                     created_at=datetime(2026, 11, 9, 13, 0, tzinfo=timezone.utc))
    older = _message(world, world.tenant_id, checksum="c" * 64,
                     created_at=datetime(2026, 11, 9, 11, 0, tzinfo=timezone.utc))
    assert newer.id != older.id
    assert repo.get_reply_message_by_message_id(world.session, world.tenant_id, "<reply-1@example.com>") is older
    assert repo.get_reply_message_by_message_id(world.session, world.tenant_id, "") is None


# --- Migration 0009 ---------------------------------------------------------------------------------

def _rfq_snapshot(connection):
    rows = connection.execute(text("SELECT id, tenant_id, supplier_id, reference_code, outbound_message_id, subject, "
                                   "status, template_version, selection_metadata FROM carrier_rfqs ORDER BY id"))
    return [tuple(row) for row in rows]


def _fk_names(connection, table):
    return {fk["name"] for fk in inspect(connection).get_foreign_keys(table)}


def test_upgrade_0008_to_0009_keeps_rfq_rows_fks_and_enforces_provenance(sourcing_world, sourcing_engine):
    world = sourcing_world
    rfqs = _rfqs(world, incoterm="FOB", customer_role="BUYER")
    world.session.commit()
    world.session.close()
    with sourcing_engine.begin() as connection:
        config_ = migration_config(connection)
        before_rows = _rfq_snapshot(connection)
        before_fks = _fk_names(connection, "carrier_rfqs")
        before_indexes = {i["name"] for i in inspect(connection).get_indexes("carrier_rfqs")}
        before_uniques = {u["name"] for u in inspect(connection).get_unique_constraints("carrier_rfqs")}
        before_checks = {c["name"] for c in inspect(connection).get_check_constraints("carrier_rfqs")}
        command.downgrade(config_, "0008_pickup_address")
        assert _rfq_snapshot(connection) == before_rows
        assert _fk_names(connection, "carrier_rfqs") == before_fks
        command.upgrade(config_, "0009_replies")
        assert _rfq_snapshot(connection) == before_rows and len(before_rows) == len(rfqs) == 2
        assert _fk_names(connection, "carrier_rfqs") == before_fks
        assert {i["name"] for i in inspect(connection).get_indexes("carrier_rfqs")} == before_indexes
        assert {u["name"] for u in inspect(connection).get_unique_constraints("carrier_rfqs")} == before_uniques
        assert {c["name"] for c in inspect(connection).get_check_constraints("carrier_rfqs")} == before_checks
        assert connection.execute(text("PRAGMA foreign_key_check")).fetchall() == []
    # The rebuilt table still enforces its own FKs and is a valid provenance target.
    with sourcing_engine.connect() as connection:
        first, second = rfqs
        with pytest.raises(IntegrityError):
            connection.execute(text("UPDATE carrier_rfqs SET supplier_id = :s WHERE id = :id"),
                               {"s": uuid4().hex, "id": first.id.hex})
        connection.rollback()
        insert = text("INSERT INTO carrier_quotes (id, tenant_id, carrier_rfq_id, supplier_id, submission_channel, "
                      "status, declined, extraction_attempts) VALUES (:id, :t, :r, :s, 'MANUAL_ENTRY', "
                      "'PENDING_EXTRACTION', 0, 0)")
        with pytest.raises(IntegrityError):
            connection.execute(insert, {"id": uuid4().hex, "t": first.tenant_id.hex, "r": first.id.hex,
                                        "s": second.supplier_id.hex})
        connection.rollback()
        connection.execute(insert, {"id": uuid4().hex, "t": first.tenant_id.hex, "r": first.id.hex,
                                    "s": first.supplier_id.hex})
        connection.rollback()


def test_downgrade_with_unapproved_reply_data_and_no_events_succeeds(sourcing_world, sourcing_engine):
    """Only audit events and quotes approved into rates block the downgrade (plan 18.4)."""
    world = sourcing_world
    rfq = _own_rfq(world)
    message = _message(world, world.tenant_id, rfq)
    quote = _quote(world, world.tenant_id, rfq, submission_channel="EMAIL", reply_message_id=message.id)
    _line(world, world.tenant_id, quote)
    world.session.commit()
    world.session.close()
    with sourcing_engine.begin() as connection:
        command.downgrade(migration_config(connection), "0008_pickup_address")
        assert "carrier_quotes" not in inspect(connection).get_table_names()
        assert connection.execute(text("SELECT count(*) FROM carrier_rfqs")).scalar() == 2


def test_failed_downgrade_guard_leaves_schema_and_audit_intact(sourcing_world, sourcing_engine):
    world = sourcing_world
    repo.create_sourcing_event(world.session, world.tenant_id, entity_type="TENANT", action="PURGE_EXECUTED",
                               channel="CLI", details={"messages": 0})
    world.session.commit()
    world.session.close()
    with pytest.raises(RuntimeError, match="sourcing audit history"):
        with sourcing_engine.begin() as connection:
            command.downgrade(migration_config(connection), "0008_pickup_address")
    with sourcing_engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0014_auth"
        assert connection.execute(text("SELECT count(*) FROM sourcing_events")).scalar() == 1
        assert "requested_components" in {c["name"] for c in inspect(connection).get_columns("carrier_rfqs")}


def _pg_sql(*args, downgrade=False):
    output = StringIO()
    config_ = Config("alembic.ini", output_buffer=output)
    config_.attributes["database_url"] = PG_URL
    (command.downgrade if downgrade else command.upgrade)(config_, *args, sql=True)
    return " ".join(output.getvalue().split())


def test_postgresql_offline_0009_constraints_and_order():
    sql = _pg_sql("0008_pickup_address:0009_replies")
    for name in ("fk_source_document_id_source_documents_tenant", "fk_carrier_rfq_id_carrier_rfqs_tenant",
                 "fk_supplier_id_suppliers_tenant", "fk_reply_message_id_carrier_reply_messages_tenant",
                 "fk_created_rate_sheet_id_rate_sheets_tenant", "fk_carrier_quote_id_carrier_quotes_tenant",
                 "fk_created_rate_id_rates_tenant", "fk_carrier_quote_rfq_provenance",
                 "fk_carrier_quote_line_rate_charge_provenance", "uq_carrier_reply_messages_checksum",
                 "uq_carrier_quotes_reply_message", "uq_carrier_quotes_created_rate_sheet",
                 "uq_carrier_quote_lines_line_no", "ck_carrier_quote_lines_positive_line_no",
                 "ck_carrier_quote_lines_charge_requires_rate", "ck_carrier_reply_messages_nonnegative_sizes",
                 "ck_carrier_quotes_nonnegative_extraction_attempts", "ck_carrier_quotes_nonnegative_transit_max"):
        assert f"CONSTRAINT {name} " in sql, name
    assert ("FOREIGN KEY(tenant_id, created_rate_id, created_rate_charge_id) REFERENCES rate_charges "
            "(tenant_id, rate_id, id)") in sql
    # The provenance target must exist before carrier_quotes references it.
    assert sql.index("uq_carrier_rfqs_supplier_provenance") < sql.index("CREATE TABLE carrier_quotes ")
    assert sql.index("CREATE TABLE carrier_reply_messages ") < sql.index("CREATE TABLE carrier_quotes ") \
        < sql.index("CREATE TABLE carrier_quote_lines ")
    assert "CREATE TYPE" not in sql  # non-native enums, checks only
    assert "INSERT INTO charge_types" not in sql  # reference data stays in the seed (18.4.6)


def test_postgresql_offline_0009_downgrade_skips_guards_and_drops_children_first():
    sql = _pg_sql("0009_replies:0008_pickup_address", downgrade=True)
    assert "SELECT COUNT" not in sql.upper().replace("COUNT(*) FROM ALEMBIC", "")
    order = [sql.index(f"DROP TABLE {table}") for table in
             ("sourcing_events", "carrier_quote_lines", "carrier_quotes", "carrier_reply_messages")]
    assert order == sorted(order)
    assert sql.index("DROP TABLE carrier_quotes") < sql.index("DROP CONSTRAINT uq_carrier_rfqs_supplier_provenance")


def test_postgresql_full_schema_has_unique_index_backed_names():
    """PostgreSQL index/unique/PK names share one namespace per schema (cf. commit 41edb41)."""
    sql = _pg_sql("head")
    names = re.findall(r"CREATE (?:UNIQUE )?INDEX (\w+)", sql)
    names += re.findall(r"CONSTRAINT (\w+) (?:UNIQUE|PRIMARY KEY)", sql)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


# --- Scope snapshot on new drafts --------------------------------------------------------------------

@pytest.mark.parametrize("request_values, expected", [
    ({"incoterm": "FOB", "customer_role": "SELLER", "pickup_address": "Street 1, Mersin"}, ["ORIGIN", "PICKUP"]),
    ({"incoterm": "FCA", "customer_role": "SELLER"}, ["ORIGIN"]),
    ({"incoterm": "FOB", "customer_role": "BUYER", "pickup_address": "Street 1, Mersin"}, ["DESTINATION", "FREIGHT"]),
    ({"incoterm": "EXW", "customer_role": "BUYER", "pickup_address": "Street 1, Mersin"},
     ["DESTINATION", "FREIGHT", "ORIGIN", "PICKUP"]),
    ({"incoterm": "CIF", "customer_role": "SELLER", "pickup_address": "Street 1, Mersin"}, ["FREIGHT", "ORIGIN", "PICKUP"]),
    ({"incoterm": "FOB", "customer_role": "UNKNOWN"}, ["DESTINATION", "FREIGHT", "ORIGIN"]),
    ({"incoterm": "DAP", "customer_role": "SELLER"}, None),
])
def test_more_draft_snapshots(sourcing_world, request_values, expected):
    world = sourcing_world
    if expected is None:
        expected = sorted(charge_scope(request_values["incoterm"], request_values["customer_role"]).components)
    rfqs = _rfqs(world, **request_values)
    assert rfqs and {tuple(rfq.requested_components) for rfq in rfqs} == {tuple(expected)}
    world.session.commit()
    world.session.expire_all()
    assert world.session.get(type(rfqs[0]), rfqs[0].id).requested_components == expected


def test_no_rfq_scopes_create_no_drafts(sourcing_world):
    world = sourcing_world
    for incoterm, role in (("EXW", "SELLER"), ("DDP", "BUYER")):
        assert charge_scope(incoterm, role).components == ()
        with pytest.raises(RFQNotRequired):
            service.start_sourcing(world.session, world.tenant_id,
                                   world.request(incoterm=incoterm, customer_role=role), now=FIXED_NOW)


# --- Legacy derivation ------------------------------------------------------------------------------

ROLES = ("BUYER", "SELLER", "UNKNOWN", None)
INCOTERMS = ("EXW", "FCA", "FOB", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP", None, "FOB Shanghai")


@pytest.mark.parametrize("delivery", [False, True])
@pytest.mark.parametrize("pickup", [False, True])
def test_current_template_legacy_equals_snapshot(pickup, delivery):
    """A NULL snapshot on a current-template RFQ derives exactly what a new draft would store."""
    assert TEMPLATE_VERSION == "rfq_ocean_fcl_en_v7"
    for incoterm in INCOTERMS:
        for role in ROLES:
            assert legacy_requested_components(TEMPLATE_VERSION, incoterm, role, has_pickup_address=pickup,
                                               has_delivery_address=delivery) == \
                requested_components(incoterm, role, has_pickup_address=pickup,
                                     has_delivery_address=delivery), (incoterm, role)


def test_v1_v2_v3_ignore_role_and_pickup():
    for version in ("rfq_ocean_fcl_en_v1", "rfq_ocean_fcl_en_v2", "rfq_ocean_fcl_en_v3"):
        for incoterm in INCOTERMS:
            results = {tuple(legacy_requested_components(version, incoterm, role, has_pickup_address=pickup))
                       for role in ROLES for pickup in (False, True)}
            assert len(results) == 1, (version, incoterm)
            assert "FREIGHT" in next(iter(results))


def test_v4_ignores_pickup_address():
    for incoterm in INCOTERMS:
        for role in ROLES:
            assert legacy_requested_components("rfq_ocean_fcl_en_v4", incoterm, role, has_pickup_address=True) == \
                legacy_requested_components("rfq_ocean_fcl_en_v4", incoterm, role, has_pickup_address=False)


def test_legacy_results_are_sorted_known_components():
    for version in (f"rfq_ocean_fcl_en_v{n}" for n in range(1, 7)):
        for incoterm in INCOTERMS:
            for role in ROLES:
                result = legacy_requested_components(version, incoterm, role, has_pickup_address=False)
                assert result == sorted(set(result)) and set(result) <= {"PICKUP", "ORIGIN", "FREIGHT", "DESTINATION"}


@pytest.mark.parametrize("version", ["rfq_ocean_fcl_en_v8", "rfq_ocean_fcl_en_v99", "RFQ_OCEAN_FCL_EN_V3",
                                     "rfq_ocean_fcl_en_v3 ", " rfq_ocean_fcl_en_v3", "rfq_ocean_fcl_en_v",
                                     "rfq_ocean_fcl_en_vX", "rfq_ocean_lcl_en_v3"])
def test_more_unknown_versions_fail_closed(version):
    with pytest.raises(ValueError, match="template version"):
        legacy_requested_components(version, "FOB", "BUYER", has_pickup_address=False)


# --- Repository: bounded lookups and isolation --------------------------------------------------------

def test_outbound_message_id_lookup_is_bounded(sourcing_world):
    world = sourcing_world
    with pytest.raises(ValueError, match="lookup values"):
        repo.find_rfqs_by_outbound_message_ids(world.session, world.tenant_id, [f"<{i}@x>" for i in range(101)])
    assert repo.find_rfqs_by_outbound_message_ids(world.session, world.tenant_id, [f"<{i}@x>" for i in range(100)]) == []


def test_reference_code_lookup_boundary_and_dedup(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    hundred = [rfq.reference_code] + [f"CAI-RFQ-{i:08d}" for i in range(99)]
    assert repo.find_rfqs_by_reference_codes(world.session, world.tenant_id, hundred) == [rfq]
    # Duplicates and empty values do not count against the bound.
    assert repo.find_rfqs_by_reference_codes(world.session, world.tenant_id,
                                             [rfq.reference_code] * 500 + ["", None] * 50) == [rfq]
    assert repo.find_rfqs_by_reference_codes(world.session, world.tenant_id, []) == []


def test_lookups_mixing_own_and_foreign_values_return_only_own(sourcing_world):
    world = sourcing_world
    rfq = _own_rfq(world)
    _, foreign = _other_tenant_rfq(world)
    session = world.session
    assert repo.find_rfqs_by_reference_codes(session, world.tenant_id,
                                             [rfq.reference_code, foreign.reference_code]) == [rfq]
    assert repo.find_rfqs_by_outbound_message_ids(session, world.tenant_id,
                                                  [rfq.outbound_message_id, foreign.outbound_message_id]) == [rfq]


def test_filters_with_foreign_ids_return_nothing(sourcing_world):
    world = sourcing_world
    other, foreign = _other_tenant_rfq(world)
    _message(world, other, foreign)
    foreign_quote = _quote(world, other, foreign)
    _line(world, other, foreign_quote)
    repo.create_sourcing_event(world.session, other, entity_type="CARRIER_QUOTE", entity_id=foreign_quote.id,
                               action="INGESTED", channel="CLI", details={})
    session, tenant = world.session, world.tenant_id
    assert repo.list_reply_messages(session, tenant, carrier_rfq_id=foreign.id) == []
    assert repo.count_reply_messages(session, tenant, carrier_rfq_ids=[foreign.id]) == 0
    assert repo.count_reply_messages(session, other, carrier_rfq_ids=[foreign.id]) == 1
    assert repo.list_carrier_quotes(session, tenant, carrier_rfq_id=foreign.id) == []
    assert repo.list_quote_lines(session, tenant, foreign_quote.id) == []
    assert repo.next_line_no(session, other, foreign_quote.id) == 2
    assert repo.list_sourcing_events(session, tenant, entity_id=foreign_quote.id) == []
    assert repo.get_carrier_quote(session, tenant, foreign_quote.id, for_update=True) is None
    assert repo.get_reply_message(session, tenant, uuid4()) is None


@pytest.mark.parametrize("call", ["list_reply_messages", "list_carrier_quotes", "list_sourcing_events"])
@pytest.mark.parametrize("page", [{"limit": 1001}, {"limit": 0}, {"offset": -1}])
def test_list_pagination_bounds(sourcing_world, call, page):
    with pytest.raises(ValueError, match="limit"):
        getattr(repo, call)(sourcing_world.session, sourcing_world.tenant_id, **page)


def test_lists_order_and_paginate(sourcing_world):
    world = sourcing_world
    quote = _quote(world, world.tenant_id, _own_rfq(world))
    for line_no in (3, 1, 2):
        _line(world, world.tenant_id, quote, line_no)
    assert [line.line_no for line in repo.list_quote_lines(world.session, world.tenant_id, quote.id)] == [1, 2, 3]
    assert repo.next_line_no(world.session, world.tenant_id, quote.id) == 4
    base = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
    events = [repo.create_sourcing_event(world.session, world.tenant_id, entity_type="CARRIER_QUOTE",
                                         entity_id=quote.id, action=action, channel="CLI", details={},
                                         created_at=base + timedelta(minutes=minutes))
              for action, minutes in (("EXTRACTED", 2), ("INGESTED", 0), ("EXTRACTION_STARTED", 1))]
    listed = repo.list_sourcing_events(world.session, world.tenant_id, entity_type="CARRIER_QUOTE")
    assert [event.action for event in listed] == ["INGESTED", "EXTRACTION_STARTED", "EXTRACTED"]
    page = repo.list_sourcing_events(world.session, world.tenant_id, limit=1, offset=1)
    assert [event.action for event in page] == ["EXTRACTION_STARTED"]
    assert len(events) == 3


# --- Seed ---------------------------------------------------------------------------------------------

def test_seed_charge_types_is_idempotent_and_returns_same_rows(sourcing_world):
    session = sourcing_world.session
    first = seed_charge_types(session)
    second = seed_charge_types(session)
    assert set(first) == set(CHARGES) and {k: v.id for k, v in first.items()} == {k: v.id for k, v in second.items()}
    row = first["EXPORT_CUSTOMS_CLEARANCE"]
    assert (row.category, row.display_name) == ("CUSTOMS", "Export Customs Clearance")
    assert session.scalar(select(ChargeType).where(ChargeType.canonical_code == "EXPORT_CUSTOMS_CLEARANCE")) is row
