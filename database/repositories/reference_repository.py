from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased

from database.models import Location, LocationAlias, EquipmentAlias
from database.repositories._scoped import require_tenant


def resolve_location_aliases(session, tenant_id, alias):
    # Return matches rather than guessing if a mapping is ambiguous.
    require_tenant(tenant_id)
    rows = list(session.scalars(select(LocationAlias).where(
        LocationAlias.alias == alias,
        or_(LocationAlias.tenant_id == tenant_id, LocationAlias.tenant_id.is_(None)))))
    private = [row for row in rows if row.tenant_id == tenant_id]
    return private if private else rows


def resolve_equipment_aliases(session, tenant_id, alias):
    require_tenant(tenant_id)
    rows = list(session.scalars(select(EquipmentAlias).where(
        EquipmentAlias.alias == alias,
        or_(EquipmentAlias.tenant_id == tenant_id, EquipmentAlias.tenant_id.is_(None)))))
    private = [row for row in rows if row.tenant_id == tenant_id]
    return private if private else rows


def location_names(session, tenant_id, location_id):
    """Names usable for this port, including aliases visible to this tenant."""
    require_tenant(tenant_id)
    location = session.get(Location, location_id)
    private = aliased(LocationAlias)
    overridden = select(private.id).where(private.tenant_id == tenant_id,
                                            func.lower(private.alias) == func.lower(LocationAlias.alias)).exists()
    visible = (LocationAlias.tenant_id == tenant_id) | (LocationAlias.tenant_id.is_(None) & ~overridden)
    aliases = session.scalars(select(LocationAlias.alias).where(LocationAlias.location_id == location_id, visible))
    return [name for name in (location.un_locode, location.name, *aliases) if name]
