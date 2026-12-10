"""Tenant-scoped inland haulage tariff families, versions, rows and service fees."""
from sqlalchemy import func

from database.models import InlandTariffFamily, InlandTariffRow, InlandTariffVersion, ServiceFee
from database.repositories._scoped import create_owned, get_owned, list_owned, require_tenant, scoped_statement

_VERSION_UPDATES = {"status", "valid_to", "column_mapping", "mapping_source", "vat_included", "parse_issues",
                    "diff_summary", "acknowledged_warnings", "activated_at", "review_channel", "rejection_reason",
                    "content", "purged_at"}


def create_family(session, tenant_id, **values):
    return create_owned(session, InlandTariffFamily, tenant_id, values)


def get_family(session, tenant_id, family_id, *, for_update=False):
    statement = scoped_statement(InlandTariffFamily, tenant_id).where(InlandTariffFamily.id == family_id)
    return session.scalar(statement.with_for_update() if for_update else statement)


def find_family_by_name(session, tenant_id, name):
    return session.scalar(scoped_statement(InlandTariffFamily, tenant_id).where(InlandTariffFamily.name == name))


def list_families(session, tenant_id, *, include_archived=False):
    statement = scoped_statement(InlandTariffFamily, tenant_id)
    if not include_archived:
        statement = statement.where(InlandTariffFamily.archived_at.is_(None))
    return list(session.scalars(statement.order_by(InlandTariffFamily.name, InlandTariffFamily.id)))


def create_version(session, tenant_id, **values):
    return create_owned(session, InlandTariffVersion, tenant_id, values)


def get_version(session, tenant_id, version_id):
    return get_owned(session, InlandTariffVersion, tenant_id, version_id)


def update_version(session, tenant_id, version_id, **values):
    """Change review state of the tenant's own version; returns None for another tenant's id."""
    unknown = set(values) - _VERSION_UPDATES
    if unknown:
        raise ValueError(f"Version fields cannot be changed: {sorted(unknown)}")
    version = get_version(session, tenant_id, version_id)
    if version is not None:
        for key, value in values.items():
            setattr(version, key, value)
        session.flush()
    return version


def list_versions(session, tenant_id, family_id):
    return list(session.scalars(scoped_statement(InlandTariffVersion, tenant_id).where(
        InlandTariffVersion.family_id == family_id).order_by(InlandTariffVersion.version_no.desc())))


def active_version(session, tenant_id, family_id):
    return session.scalar(scoped_statement(InlandTariffVersion, tenant_id).where(
        InlandTariffVersion.family_id == family_id, InlandTariffVersion.status == "ACTIVE"))


def find_version_by_checksum(session, tenant_id, family_id, checksum):
    return session.scalar(scoped_statement(InlandTariffVersion, tenant_id).where(
        InlandTariffVersion.family_id == family_id, InlandTariffVersion.checksum == checksum))


def next_version_no(session, tenant_id, family_id):
    require_tenant(tenant_id)
    current = session.scalar(func.max(InlandTariffVersion.version_no).select().where(
        InlandTariffVersion.tenant_id == tenant_id, InlandTariffVersion.family_id == family_id))
    return (current or 0) + 1


def add_rows(session, tenant_id, version_id, rows):
    require_tenant(tenant_id)
    created = [InlandTariffRow(tenant_id=tenant_id, version_id=version_id, **row) for row in rows]
    session.add_all(created)
    session.flush()
    return created


def list_rows(session, tenant_id, version_id, *, limit=None, offset=0):
    if offset < 0 or (limit is not None and not 1 <= limit <= 1000):
        raise ValueError("limit must be 1..1000 and offset nonnegative")
    statement = scoped_statement(InlandTariffRow, tenant_id).where(InlandTariffRow.version_id == version_id).order_by(
        InlandTariffRow.place_key, InlandTariffRow.row_key)
    if limit is not None:
        statement = statement.limit(limit).offset(offset)
    return list(session.scalars(statement))


def get_row(session, tenant_id, row_id):
    return get_owned(session, InlandTariffRow, tenant_id, row_id)


def count_rows(session, tenant_id, version_id):
    require_tenant(tenant_id)
    return session.scalar(func.count(InlandTariffRow.id).select().where(
        InlandTariffRow.tenant_id == tenant_id, InlandTariffRow.version_id == version_id))


def create_service_fee(session, tenant_id, **values):
    return create_owned(session, ServiceFee, tenant_id, values)


def get_service_fee(session, tenant_id, fee_id, *, for_update=False):
    statement = scoped_statement(ServiceFee, tenant_id).where(ServiceFee.id == fee_id)
    return session.scalar(statement.with_for_update() if for_update else statement)


def list_service_fees(session, tenant_id, *, code=None, active_only=False, limit=100, offset=0):
    if code is None and not active_only:
        return list_owned(session, ServiceFee, tenant_id, limit=limit, offset=offset)
    statement = scoped_statement(ServiceFee, tenant_id)
    if code is not None:
        statement = statement.where(ServiceFee.code == code)
    if active_only:
        statement = statement.where(ServiceFee.is_active.is_(True))
    return list(session.scalars(statement.order_by(ServiceFee.valid_from, ServiceFee.id).limit(limit).offset(offset)))
