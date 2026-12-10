"""Inland haulage tariff versions: upload, column mapping, diff, approval, rejection and percent adjustment.

Deterministic (no LLM in sourcing/). The optional column mapper is injected; every provider call is charged
to the tenant's LLM budget in its own committed transaction before the call. Every command locks the tenant
row first (`command`), then the tariff family row, then the version: one lock order for all writers.
Audit details hold ids, codes and counts only.
"""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from hashlib import sha256
import json

from pydantic import ValidationError
from sqlalchemy import delete, func, select

from database.base import utcnow
from database.models import EquipmentType, InlandTariffRow, InlandTariffVersion, SourcingEvent
from database.repositories import inland_tariff_repository as repo
from database.repositories.supplier_repository import get_supplier
from sourcing import llm_budget
from sourcing.amount_text import AMBIGUOUS, parse_amount_text
from sourcing.events import record_event
from sourcing.exceptions import (CarrierExtractionError, InvalidSourcingRequest, InvalidTransition, SourcingConflict,
                                 SourcingNotFound)
from sourcing.haulage_mapping import HaulageMapping, checked_mapping, sample_rows
from sourcing.inbound_files import FileRejected, inspect_file
from sourcing.inland_tariff_diff import diff_rows, json_safe
from sourcing.inland_tariff_xlsx import ISO_CURRENCIES, port_resolver, read_inland_tariff
from sourcing.service import command
from sourcing.tariff_xlsx import cell_window, workbook_grid

ENTITY = "INLAND_TARIFF"
LLM_ACK = "MAPPING_BY_LLM_CONFIRM"
CENT = Decimal("0.01")
DIRECTIONS = ("PRE_CARRIAGE", "ON_CARRIAGE", "BOTH")
_ROW_FIELDS = ("row_key", "place_text", "province", "district", "place_key", "port_location_id", "port_text",
               "weight_max_kg", "amount", "amount_text", "currency", "basis", "sheet_name", "cell_ref", "row_issues")


class WarningsNotAcknowledged(InvalidTransition):
    code = "WARNINGS_NOT_ACKNOWLEDGED"


class BlockingIssues(InvalidTransition):
    code = "TARIFF_BLOCKING_ISSUES"


class UnconfirmedAmounts(InvalidTransition):
    code = "TARIFF_AMOUNTS_UNCONFIRMED"


class ContentPurged(InvalidTransition):
    code = "CONTENT_PURGED"


class AdjustmentBaseChanged(SourcingConflict):
    code = "ADJUSTMENT_BASE_CHANGED"


class MappingChanged(SourcingConflict):
    code = "TARIFF_MAPPING_CHANGED"


class FileAlreadyUploaded(SourcingConflict):
    code = "TARIFF_FILE_ALREADY_UPLOADED"


class FamilyMismatch(SourcingConflict):
    code = "FAMILY_ATTRIBUTES_MISMATCH"


def parse_decimal(value, name):
    """Decimal from operator text; anything unparsable is a 422, never a 500."""
    try:
        number = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        raise InvalidSourcingRequest(f"{name} must be a decimal number") from None
    if not number.is_finite():
        raise InvalidSourcingRequest(f"{name} must be a decimal number")
    return number


# --- locking and serialization -------------------------------------------------------------------------------

def _family(session, tenant_id, family_id):
    family = repo.get_family(session, tenant_id, family_id, for_update=True)
    if family is None:
        raise SourcingNotFound()
    return family


def _locked(session, tenant_id, version_id):
    """Family row lock, then the version row (re-read under the lock)."""
    version = repo.get_version(session, tenant_id, version_id)
    if version is None:
        raise SourcingNotFound()
    family = _family(session, tenant_id, version.family_id)
    session.refresh(version, with_for_update=True)
    return family, version


def _draft(version):
    if version.status != "DRAFT":
        raise InvalidTransition("Only a draft tariff version can be changed")
    return version


def _text(value, name, limit):
    text = (value or "").strip()
    if not 1 <= len(text) <= limit:
        raise InvalidSourcingRequest(f"{name} must be 1..{limit} characters")
    return text


def _str(value):
    return None if value is None else str(value)


def _row_view(row, codes):
    return {"row_id": str(row.id), "row_key": row.row_key, "place_text": row.place_text, "province": row.province,
            "district": row.district, "port_location_id": str(row.port_location_id), "port_text": row.port_text,
            "equipment": codes.get(row.equipment_type_id), "weight_max_kg": _str(row.weight_max_kg),
            "amount": _str(row.amount), "amount_text": row.amount_text, "currency": row.currency, "basis": row.basis,
            "sheet_name": row.sheet_name, "cell_ref": row.cell_ref, "row_issues": row.row_issues or []}


def _summary(session, tenant_id, version):
    return {"version_id": str(version.id), "family_id": str(version.family_id), "version_no": version.version_no,
            "status": version.status, "valid_from": version.valid_from.isoformat(),
            "valid_to": version.valid_to.isoformat() if version.valid_to else None,
            "created_from": version.created_from, "parent_version_id": _str(version.parent_version_id),
            "adjustment_percent": _str(version.adjustment_percent), "original_filename": version.original_filename,
            "vat_included": version.vat_included, "rows_count": repo.count_rows(session, tenant_id, version.id),
            # Rows whose ambiguous amount still needs operator confirmation (also after a mapping change).
            "amounts_to_confirm": session.scalar(select(func.count()).select_from(InlandTariffRow).where(
                InlandTariffRow.tenant_id == tenant_id, InlandTariffRow.version_id == version.id,
                InlandTariffRow.amount.is_(None))),
            "issues": version.parse_issues or [], "mapping": version.column_mapping,
            "mapping_source": version.mapping_source, "diff_summary": version.diff_summary,
            "acknowledged_warnings": version.acknowledged_warnings or [],
            "activated_at": version.activated_at.isoformat() if version.activated_at else None,
            "content_available": version.content is not None}


def _equipment(session):
    return dict(session.execute(select(EquipmentType.canonical_code, EquipmentType.id)).all())


def _codes(session):
    return {value: key for key, value in _equipment(session).items()}


# --- reading, storing and diffing ----------------------------------------------------------------------------

def _read(session, tenant_id, family, content, mappings=None):
    return read_inland_tariff(content, resolve_port=port_resolver(session, tenant_id),
                              default_currency=family.default_currency, mappings=mappings)


# Per-sheet mapping origin: DETECTED (header synonyms), PREVIOUS_VERSION, MANUAL, LLM (unconfirmed proposal)
# and LLM_CONFIRMED (acknowledged at activation).
def _stored(version):
    """Sheet -> (mapping, origin) of a version's mapped sheets."""
    return {item["sheet"]: (item["mapping"], item.get("origin") or "DETECTED")
            for item in (version.column_mapping or {}).get("sheets", []) if item["mapping"]}


def _mapping_hash(version):
    return sha256(json.dumps(version.column_mapping, sort_keys=True).encode("utf-8")).hexdigest()


def _source(origins):
    """Version-level mapping_source; NULL while any sheet holds an unconfirmed LLM proposal."""
    values = set(origins.values())
    if not values or "LLM" in values:
        return None
    for source in ("MANUAL", "LLM_CONFIRMED", "PREVIOUS_VERSION"):
        if source in values:
            return source
    return "HEADER_SYNONYMS"


def _baseline(session, tenant_id, version):
    """Rows a version is compared with: the ACTIVE version for a draft, otherwise its predecessor."""
    if version.status in ("DRAFT", "REJECTED"):
        base = repo.active_version(session, tenant_id, version.family_id)
    elif version.parent_version_id:
        base = repo.get_version(session, tenant_id, version.parent_version_id)
    else:
        base = session.scalar(select(InlandTariffVersion).where(
            InlandTariffVersion.tenant_id == tenant_id, InlandTariffVersion.family_id == version.family_id,
            InlandTariffVersion.version_no < version.version_no,
            InlandTariffVersion.status.in_(("ACTIVE", "SUPERSEDED"))).order_by(InlandTariffVersion.version_no.desc()))
    if base is None or base.id == version.id:
        return None, []
    return base, repo.list_rows(session, tenant_id, base.id)


def _diff(session, tenant_id, version):
    base, previous = _baseline(session, tenant_id, version)
    result = diff_rows(previous, repo.list_rows(session, tenant_id, version.id))
    return base, result, json_safe({"baseline_version_id": _str(base.id) if base else None,
                                    "summary": result["summary"], "issues": result["issues"]})


def _store(session, tenant_id, version, result, origins):
    """Replace the version's rows; `origins` gives the origin of each supplied sheet mapping (others DETECTED)."""
    equipment = _equipment(session)
    session.execute(delete(InlandTariffRow).where(InlandTariffRow.tenant_id == tenant_id,
                                                  InlandTariffRow.version_id == version.id))
    rows = []
    for row in result["rows"]:
        if row["equipment"] not in equipment:
            raise InvalidSourcingRequest("Equipment reference data is missing; run the seed first")
        rows.append({**{key: row[key] for key in _ROW_FIELDS}, "equipment_type_id": equipment[row["equipment"]]})
    repo.add_rows(session, tenant_id, version.id, rows)
    mapped = {name: origins.get(name, "DETECTED") for name in result["column_mapping"]}
    llm = sorted(name for name, origin in mapped.items() if origin == "LLM")
    version.parse_issues = [*result["issues"], *([{"code": LLM_ACK, "severity": "ACK", "params": {"sheets": llm}}]
                                                 if llm else [])]
    version.column_mapping = {"sheets": [{"sheet": name, "mapping": result["column_mapping"].get(name),
                                          "origin": mapped.get(name)} for name in result["sheets"]]}
    version.header_fingerprint = result["header_fingerprint"]
    version.mapping_source = _source(mapped)
    session.flush()
    version.diff_summary = _diff(session, tenant_id, version)[2]


def _reusable(session, tenant_id, family_id, exclude_id, fingerprint):
    """The family's latest non-rejected version, if it has the same layout and an operator-confirmed mapping."""
    previous = session.scalar(select(InlandTariffVersion).where(
        InlandTariffVersion.tenant_id == tenant_id, InlandTariffVersion.family_id == family_id,
        InlandTariffVersion.id != exclude_id, InlandTariffVersion.status != "REJECTED")
        .order_by(InlandTariffVersion.version_no.desc()))
    if (previous and previous.header_fingerprint == fingerprint
            and previous.mapping_source in ("MANUAL", "LLM_CONFIRMED", "PREVIOUS_VERSION")):
        return previous
    return None


# --- upload ----------------------------------------------------------------------------------------------------

def _upload_family(session, tenant_id, family_id, family_name, direction, supplier_id, default_currency):
    if (family_id is None) == (family_name is None):
        raise InvalidSourcingRequest("Give either an existing tariff family or a new family name")
    if family_id is not None:
        family = _family(session, tenant_id, family_id)
    else:
        name = _text(family_name, "Family name", 255)
        existing = repo.find_family_by_name(session, tenant_id, name)
        family = _family(session, tenant_id, existing.id) if existing else None
        if family is None:
            if direction not in DIRECTIONS:
                raise InvalidSourcingRequest("A new tariff family needs a direction")
            if default_currency is not None and default_currency not in ISO_CURRENCIES:
                raise InvalidSourcingRequest("Unsupported default currency")
            if supplier_id is not None and get_supplier(session, tenant_id, supplier_id) is None:
                raise SourcingNotFound()
            family = repo.create_family(session, tenant_id, name=name, direction=direction, supplier_id=supplier_id,
                                        default_currency=default_currency)
            return _family(session, tenant_id, family.id)
    given = {"direction": direction, "supplier_id": supplier_id, "default_currency": default_currency}
    mismatched = sorted(key for key, value in given.items() if value is not None and getattr(family, key) != value)
    if mismatched:
        raise FamilyMismatch("The upload does not match the existing tariff family", metadata={"fields": mismatched})
    if family.archived_at is not None:
        raise InvalidTransition("The tariff family is archived")
    return family


@command
def upload_version(session, tenant_id, content, *, valid_from, valid_to=None, family_id=None, family_name=None,
                   direction=None, supplier_id=None, default_currency=None, vat_included=None, original_filename=None,
                   channel="API"):
    """Store an uploaded workbook as a DRAFT version.

    Per family and file checksum: a DRAFT or ACTIVE version with the same file is returned (`created: false`);
    a REJECTED or SUPERSEDED one gives 409 TARIFF_FILE_ALREADY_UPLOADED with its id and status."""
    inspected = inspect_file(content)
    if inspected.parse_status == "REJECTED":
        raise FileRejected(inspected.parse_error_code)
    if inspected.kind != "XLSX":
        raise FileRejected("UNSUPPORTED_FILE_TYPE")
    if valid_to is not None and valid_to < valid_from:
        raise InvalidSourcingRequest("valid_to must not be before valid_from")
    family = _upload_family(session, tenant_id, family_id, family_name, direction, supplier_id, default_currency)
    checksum = sha256(content).hexdigest()
    existing = repo.find_version_by_checksum(session, tenant_id, family.id, checksum)
    if existing and existing.status in ("REJECTED", "SUPERSEDED"):
        raise FileAlreadyUploaded("This file was already uploaded to the family",
                                  metadata={"version_id": str(existing.id), "status": existing.status})
    if existing:
        return {**_summary(session, tenant_id, existing), "created": False}
    filename = (original_filename or "").replace("\\", "/").rsplit("/", 1)[-1][:255] or None
    version = repo.create_version(session, tenant_id, family_id=family.id, status="DRAFT", created_from="UPLOAD",
                                  version_no=repo.next_version_no(session, tenant_id, family.id), valid_from=valid_from,
                                  valid_to=valid_to, content=content, checksum=checksum, original_filename=filename,
                                  vat_included=vat_included)
    result, origins = _read(session, tenant_id, family, content), {}
    previous = _reusable(session, tenant_id, family.id, version.id, result["header_fingerprint"])
    if previous:
        stored = previous.column_mapping.get("sheets", [])
        if len(stored) == len(result["sheets"]):
            # Never reuse an unconfirmed LLM proposal.
            mappings = {name: item["mapping"] for name, item in zip(result["sheets"], stored)
                        if item["mapping"] and item.get("origin") != "LLM"}
            origins = dict.fromkeys(mappings, "PREVIOUS_VERSION")
            result = _read(session, tenant_id, family, content, mappings)
    _store(session, tenant_id, version, result, origins)
    source = version.mapping_source
    record_event(session, tenant_id, ENTITY, version.id, "VERSION_UPLOADED", channel, details={
        "family_id": str(family.id), "version_no": version.version_no, "rows": len(result["rows"]),
        "issues": len(version.parse_issues), "mapping_source": source or "NONE",
        "mapping_from_version_id": str(previous.id) if origins else None})
    return {**_summary(session, tenant_id, version), "created": True}


# --- column mapping ------------------------------------------------------------------------------------------

@command
def confirm_mapping(session, tenant_id, version_id, mappings, *, channel="API"):
    """Operator-entered or edited mapping per sheet; the version is re-read with it.

    Sheets not given keep their origin (an unconfirmed LLM sheet keeps its ACK). Re-reading replaces the rows,
    so ambiguous amounts confirmed earlier must be confirmed again (`amounts_to_confirm`)."""
    family, version = _locked(session, tenant_id, version_id)
    _draft(version)
    if version.content is None:
        raise ContentPurged("The uploaded file was purged; upload it again")
    grid = workbook_grid(version.content)
    if not mappings or set(mappings) - {name for name, cells in grid.items() if cells}:
        raise InvalidSourcingRequest("Map existing, non-empty sheets only")
    checked = {name: checked_mapping(mapping.model_dump() if isinstance(mapping, HaulageMapping) else mapping, grid[name])
               for name, mapping in mappings.items()}
    stored = _stored(version)
    origins = {**{name: origin for name, (_, origin) in stored.items()}, **dict.fromkeys(checked, "MANUAL")}
    result = _read(session, tenant_id, family, version.content,
                   {**{name: mapping for name, (mapping, _) in stored.items()}, **checked})
    _store(session, tenant_id, version, result, origins)
    record_event(session, tenant_id, ENTITY, version.id, "MAPPING_CONFIRMED", channel,
                 details={"sheets": len(checked), "rows": len(result["rows"])})
    return _summary(session, tenant_id, version)


@command
def _mapping_job(session, tenant_id, version_id):
    _, version = _locked(session, tenant_id, version_id)
    _draft(version)
    if version.content is None:
        raise ContentPurged("The uploaded file was purged; upload it again")
    mapped = _stored(version)
    grids = {name: grid for name, grid in workbook_grid(version.content).items() if grid and name not in mapped}
    if not grids:
        raise InvalidTransition("Every sheet already has a column mapping")
    left = llm_budget.max_calls_per_document() - _calls(session, tenant_id, version.id)
    if len(grids) > left:  # refuse before charging anything
        raise llm_budget.LlmLimitReached("Not enough LLM calls left for this tariff version",
                                         metadata={"limit": llm_budget.max_calls_per_document(), "sheets": len(grids)})
    return (version.checksum, _mapping_hash(version)), grids


def _calls(session, tenant_id, version_id):
    return session.scalar(select(func.count()).select_from(SourcingEvent).where(
        SourcingEvent.tenant_id == tenant_id, SourcingEvent.entity_type == ENTITY,
        SourcingEvent.entity_id == version_id, SourcingEvent.action == "LLM_MAPPING_CALL"))


def _same_job(version, job):
    _draft(version)
    if (version.checksum, _mapping_hash(version)) != job:
        raise MappingChanged("The tariff version or its mapping changed during column mapping; map again")


@command
def _charge(session, tenant_id, version_id, job, channel):
    _, version = _locked(session, tenant_id, version_id)
    _same_job(version, job)
    calls = _calls(session, tenant_id, version.id)
    limit = llm_budget.max_calls_per_document()
    if calls >= limit:
        raise llm_budget.LlmLimitReached("This tariff version reached its LLM call limit", metadata={"limit": limit})
    llm_budget.charge_llm_call(session, tenant_id, "HAULAGE_COLUMN_MAPPING", channel)
    record_event(session, tenant_id, ENTITY, version.id, "LLM_MAPPING_CALL", channel, details={"call_no": calls + 1})


@command
def _record_failure(session, tenant_id, version_id, code, channel):
    record_event(session, tenant_id, ENTITY, version_id, "LLM_MAPPING_FAILED", channel, details={"code": code})


@command
def _apply_proposal(session, tenant_id, version_id, job, proposals, model, channel):
    family, version = _locked(session, tenant_id, version_id)
    _same_job(version, job)
    stored = _stored(version)
    # Not trusted until the operator acknowledges it at activation (LLM_CONFIRMED) or replaces it (MANUAL).
    origins = {**{name: origin for name, (_, origin) in stored.items()}, **dict.fromkeys(proposals, "LLM")}
    result = _read(session, tenant_id, family, version.content,
                   {**{name: mapping for name, (mapping, _) in stored.items()}, **proposals})
    _store(session, tenant_id, version, result, origins)
    record_event(session, tenant_id, ENTITY, version.id, "LLM_MAPPING_PROPOSED", channel,
                 details={"sheets": len(proposals), "rows": len(result["rows"]), "model": model[:100]})
    return _summary(session, tenant_id, version)


def map_columns(session_factory, tenant_id, version_id, *, mapper, channel="API"):
    """Explicit operator request: ask the injected mapper for the columns of every unmapped sheet.

    Provider calls run between committed transactions; each is charged first (`llm_budget`). The mapper sees
    only the first rows of one sheet (header area + 2 rows, cleaned text). It refuses up front when the unmapped
    sheets exceed the version's remaining calls, and a mapping saved meanwhile makes the proposal stale."""
    with session_factory() as session:
        job, grids = _mapping_job(session, tenant_id, version_id)
        session.commit()
    proposals = {}
    for name, grid in grids.items():
        with session_factory() as session:
            _charge(session, tenant_id, version_id, job, channel)
            session.commit()
        try:
            try:
                raw = mapper.map_columns(sample_rows(grid))
            except CarrierExtractionError:
                raise
            except Exception:
                raise CarrierExtractionError("LLM_ERROR") from None
            try:
                proposals[name] = checked_mapping(raw, grid)
            except (ValidationError, FileRejected):
                raise FileRejected("INVALID_COLUMN_MAPPING") from None
        except (CarrierExtractionError, FileRejected) as error:
            with session_factory() as session:
                _record_failure(session, tenant_id, version_id, error.code, channel)
                session.commit()
            raise
    with session_factory() as session:
        result = _apply_proposal(session, tenant_id, version_id, job, proposals,
                                 getattr(mapper, "model", "unknown"), channel)
        session.commit()
    return result


# --- review: ambiguous amounts, activation, rejection -----------------------------------------------------------

@command
def confirm_amount(session, tenant_id, version_id, row_id, amount, *, channel="API"):
    """The operator states the value of an ambiguous cell (`1.250`) of a draft version."""
    _, version = _locked(session, tenant_id, version_id)
    _draft(version)
    row = repo.get_row(session, tenant_id, row_id)
    if row is None or row.version_id != version.id:
        raise SourcingNotFound()
    amount = parse_decimal(amount, "amount")
    if row.amount is not None or parse_amount_text(row.amount_text or "") != AMBIGUOUS:
        raise InvalidTransition("Only an unconfirmed ambiguous amount can be confirmed")
    if amount <= 0 or amount.as_tuple().exponent < -6 or amount >= Decimal("1e12"):
        raise InvalidSourcingRequest("The confirmed amount must be positive with at most 6 decimals")
    row.amount = amount

    def resolved(issue):
        params = issue.get("params", {})
        return issue["code"] == AMBIGUOUS and params.get("cell") == row.cell_ref and params.get("sheet") == row.sheet_name
    row.row_issues = [issue for issue in row.row_issues or [] if not resolved(issue)]
    version.parse_issues = [issue for issue in version.parse_issues or [] if not resolved(issue)]
    session.flush()
    version.diff_summary = _diff(session, tenant_id, version)[2]
    record_event(session, tenant_id, ENTITY, version.id, "AMOUNT_CONFIRMED", channel, details={"row_id": str(row.id)})
    return _summary(session, tenant_id, version)


@command
def activate_version(session, tenant_id, version_id, acknowledged_warnings=(), *, channel="API", now=None):
    """Atomic: the family's ACTIVE version becomes SUPERSEDED and this draft becomes ACTIVE."""
    family, version = _locked(session, tenant_id, version_id)
    _draft(version)
    if family.archived_at is not None:
        raise InvalidTransition("The tariff family is archived")
    issues = version.parse_issues or []
    blocking = sorted({issue["code"] for issue in issues if issue["severity"] == "BLOCKING"})
    if blocking:
        raise BlockingIssues("Resolve the blocking tariff issues first", metadata={"codes": blocking})
    if session.scalar(select(func.count()).select_from(InlandTariffRow).where(
            InlandTariffRow.tenant_id == tenant_id, InlandTariffRow.version_id == version.id,
            InlandTariffRow.amount.is_(None))):
        raise UnconfirmedAmounts("Confirm every ambiguous amount first")
    if not repo.count_rows(session, tenant_id, version.id):
        raise BlockingIssues("The tariff version has no rows", metadata={"codes": ["TARIFF_NO_ROWS"]})
    # The ACTIVE version may have changed since upload: compare again and require the current ACKs.
    base, diff, summary = _diff(session, tenant_id, version)
    if version.created_from == "PERCENT_ADJUSTMENT" and (base is None or base.id != version.parent_version_id):
        raise AdjustmentBaseChanged("The adjusted version's base is no longer ACTIVE; recreate the adjustment",
                                    metadata={"parent_version_id": _str(version.parent_version_id),
                                              "active_version_id": _str(base.id) if base else None})
    required = {issue["code"] for issue in [*issues, *diff["issues"]] if issue["severity"] == "ACK"}
    acknowledged = set(acknowledged_warnings or ())
    missing = sorted(required - acknowledged)
    if missing:
        raise WarningsNotAcknowledged("Acknowledge every tariff warning first", metadata={"missing": missing})
    if base is not None:
        base.status = "SUPERSEDED"
        session.flush()  # free the one-ACTIVE-per-family index before activating
    version.status, version.activated_at, version.review_channel = "ACTIVE", now or utcnow(), channel
    version.acknowledged_warnings, version.diff_summary = sorted(required), summary
    if LLM_ACK in required:
        version.column_mapping = {"sheets": [{**item, "origin": "LLM_CONFIRMED" if item.get("origin") == "LLM"
                                              else item.get("origin")} for item in version.column_mapping["sheets"]]}
        version.mapping_source = _source({item["sheet"]: item["origin"] for item in version.column_mapping["sheets"]
                                          if item["mapping"]})
    session.flush()
    record_event(session, tenant_id, ENTITY, version.id, "VERSION_ACTIVATED", channel, details={
        "version_no": version.version_no, "superseded_version_id": _str(base.id) if base else None,
        "acknowledged": sorted(required)})
    return _summary(session, tenant_id, version)


@command
def reject_version(session, tenant_id, version_id, reason, *, channel="API"):
    _, version = _locked(session, tenant_id, version_id)
    _draft(version)
    version.status, version.rejection_reason, version.review_channel = "REJECTED", _text(reason, "Reason", 500), channel
    session.flush()
    record_event(session, tenant_id, ENTITY, version.id, "VERSION_REJECTED", channel,
                 details={"version_no": version.version_no})
    return _summary(session, tenant_id, version)


# --- percent adjustment ----------------------------------------------------------------------------------------

@command
def create_adjusted_version(session, tenant_id, family_id, percent, valid_from, reason, *, valid_to=None,
                            channel="API"):
    """New DRAFT = ACTIVE rows x (1 + percent/100), rounded to 2 dp HALF_UP (e.g. a fuel e-mail without Excel).

    It goes through the same diff and activation (changes above the threshold need TARIFF_LARGE_CHANGE)."""
    family = _family(session, tenant_id, family_id)
    if family.archived_at is not None:
        raise InvalidTransition("The tariff family is archived")
    percent = parse_decimal(percent, "percent")
    if percent == 0 or not Decimal(-50) <= percent <= Decimal(100) \
            or percent.as_tuple().exponent < -4:
        raise InvalidSourcingRequest("percent must be -50..100, not zero, with at most 4 decimals")
    percent = percent.quantize(Decimal("0.0001"))  # Numeric(9, 4): same value before and after a reload
    if valid_to is not None and valid_to < valid_from:
        raise InvalidSourcingRequest("valid_to must not be before valid_from")
    reason = _text(reason, "Reason", 500)
    parent = repo.active_version(session, tenant_id, family.id)
    if parent is None:
        raise InvalidTransition("The family has no active tariff version to adjust")
    factor = 1 + percent / 100
    version = repo.create_version(session, tenant_id, family_id=family.id, status="DRAFT",
                                  created_from="PERCENT_ADJUSTMENT", parent_version_id=parent.id,
                                  version_no=repo.next_version_no(session, tenant_id, family.id),
                                  adjustment_percent=percent, adjustment_reason=reason, valid_from=valid_from,
                                  valid_to=valid_to, column_mapping=parent.column_mapping,
                                  mapping_source=parent.mapping_source, header_fingerprint=parent.header_fingerprint,
                                  vat_included=parent.vat_included, parse_issues=[])
    copies = [{key: getattr(row, key) for key in _ROW_FIELDS if key not in ("amount", "amount_text", "row_issues")}
              | {"equipment_type_id": row.equipment_type_id, "amount": (row.amount * factor).quantize(CENT, ROUND_HALF_UP)}
              for row in repo.list_rows(session, tenant_id, parent.id)]
    repo.add_rows(session, tenant_id, version.id, copies)
    version.diff_summary = _diff(session, tenant_id, version)[2]
    record_event(session, tenant_id, ENTITY, version.id, "ADJUSTED_VERSION_CREATED", channel, details={
        "parent_version_id": str(parent.id), "percent": str(percent), "rows": len(copies)})
    return _summary(session, tenant_id, version)


# --- operator views ------------------------------------------------------------------------------------------

def _page(offset, limit):
    if offset < 0 or not 1 <= limit <= 1000:
        raise InvalidSourcingRequest("limit must be 1..1000 and offset nonnegative")


def _version(session, tenant_id, version_id):
    version = repo.get_version(session, tenant_id, version_id)
    if version is None:
        raise SourcingNotFound()
    return version


def list_families(session, tenant_id):
    result = []
    for family in repo.list_families(session, tenant_id):
        active = repo.active_version(session, tenant_id, family.id)
        supplier = get_supplier(session, tenant_id, family.supplier_id) if family.supplier_id else None
        drafts = [v.id for v in repo.list_versions(session, tenant_id, family.id) if v.status == "DRAFT"]
        result.append({"family_id": str(family.id), "name": family.name, "direction": family.direction,
                       "supplier_id": _str(family.supplier_id), "supplier_name": supplier.name if supplier else None,
                       "country_code": family.country_code, "default_currency": family.default_currency,
                       "active_version": _summary(session, tenant_id, active) if active else None,
                       "draft_version_ids": [str(v) for v in drafts]})
    return result


def version_detail(session, tenant_id, version_id, *, offset=0, limit=100):
    _page(offset, limit)
    version = _version(session, tenant_id, version_id)
    codes = _codes(session)
    rows = repo.list_rows(session, tenant_id, version.id, limit=limit, offset=offset)
    return {**_summary(session, tenant_id, version), "offset": offset, "limit": limit,
            "rows": [_row_view(row, codes) for row in rows]}


def version_diff(session, tenant_id, version_id, *, kind="changed", offset=0, limit=100):
    if kind not in ("changed", "added", "removed"):
        raise InvalidSourcingRequest("kind must be changed, added or removed")
    _page(offset, limit)
    version = _version(session, tenant_id, version_id)
    base, diff, _ = _diff(session, tenant_id, version)
    codes = _codes(session)
    items = diff[kind]
    page = items[offset:offset + limit]
    views = json_safe(page) if kind == "changed" else [_row_view(row, codes) for row in page]
    return {"version_id": str(version.id), "baseline_version_id": _str(base.id) if base else None, "kind": kind,
            "total": len(items), "offset": offset, "limit": limit, "items": views,
            "summary": json_safe(diff["summary"]), "issues": diff["issues"]}


def row_source(session, tenant_id, row_id):
    row = repo.get_row(session, tenant_id, row_id)
    if row is None:
        raise SourcingNotFound()
    version = _version(session, tenant_id, row.version_id)
    base = {"row_id": str(row.id), "version_id": str(version.id), "sheet_name": row.sheet_name, "cell_ref": row.cell_ref}
    if version.content is None or not row.cell_ref:
        return {**base, "purged": version.content is None, "cells": []}
    return {**base, "purged": False, "cells": cell_window(version.content, row.sheet_name, row.cell_ref)}
