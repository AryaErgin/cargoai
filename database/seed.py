"""Explicit, synthetic development data. Run after `alembic upgrade head`."""
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from database.models import (Tenant, Location, LocationGroup, LocationGroupMember, EquipmentType,
                             EquipmentAlias, Supplier, ChargeType, SourceDocument)
from auth.llm_consent import DEMO_VERSION, text_sha256
from database.repositories import llm_consent_repository
from database.repositories.tenant_repository import create_tenant, set_rfq_sender
from database.repositories.rate_repository import create_rate_sheet, create_rate, create_rate_charge
from database.repositories.pricing_rule_repository import create_pricing_rule
from database.repositories.exchange_rate_repository import create_exchange_rate
from database.models import ExchangeRate, SupplierLaneCapability
from database.repositories.supplier_repository import (create_lane_capability, create_supplier,
    create_supplier_contact, find_supplier_by_name, find_supplier_contact)
from database.session import session_scope


EQUIPMENT = {
    "20GP": ("20-foot general purpose", "OCEAN"),
    "40GP": ("40-foot general purpose", "OCEAN"),
    "40HC": ("40-foot high cube", "OCEAN"),
    "40OT": ("40-foot open top", "OCEAN"),
    "40FR": ("40-foot flat rack", "OCEAN"),
    "REEFER": ("Refrigerated container", "OCEAN"),
    "FTL": ("Full truck load", "ROAD"),
    "LOW_BED": ("Low bed trailer", "ROAD"),
}
CHARGES = {
    "OCEAN_FREIGHT": "FREIGHT", "ORIGIN_THC": "ORIGIN", "DESTINATION_THC": "DESTINATION",
    "DOCUMENTATION": "DOCUMENTATION", "DELIVERY_ORDER": "DOCUMENTATION", "ISPS": "SECURITY",
    "ENS": "SECURITY", "BAF": "SURCHARGE", "GRI": "SURCHARGE", "INLAND_HAULAGE": "INLAND",
    # Lets EXW-scope carrier replies map the origin export clearance fee (phase 2a).
    "EXPORT_CUSTOMS_CLEARANCE": "CUSTOMS",
}


def seed_charge_types(session):
    """Global charge types; idempotent, so databases seeded before a type was added receive it on re-seed."""
    charge_types = {}
    for code, category in CHARGES.items():
        row = session.scalar(select(ChargeType).where(ChargeType.canonical_code == code))
        if row is None:
            row = ChargeType(canonical_code=code, display_name=code.replace("_", " ").title(), category=category)
            session.add(row)
            session.flush()
        charge_types[code] = row
    return charge_types


def seed_demo(session):
    existing = session.scalar(select(Tenant).where(Tenant.slug == "demo-forwarder"))
    if existing is not None:
        seed_charge_types(session)
        seed_demo_fx(session, existing.id)
        sourcing = seed_demo_sourcing(session, existing.id)
        seed_demo_llm_consent(session, existing.id)
        return {"tenant_id": str(existing.id), "created": False, "demo_only": True, "sourcing": sourcing}
    tenant = create_tenant(session, name="Demo Forwarder", slug="demo-forwarder", timezone="UTC")
    equipment = {}
    for code, (display, mode) in EQUIPMENT.items():
        row = session.scalar(select(EquipmentType).where(EquipmentType.canonical_code == code))
        if row is None:
            row = EquipmentType(canonical_code=code, display_name=display, transport_mode=mode)
            session.add(row)
            session.flush()
        equipment[code] = row
    for alias in ("40HQ", "40'HC", "40 HIGH CUBE"):
        if session.scalar(select(EquipmentAlias).where(EquipmentAlias.tenant_id.is_(None), EquipmentAlias.alias == alias)) is None:
            session.add(EquipmentAlias(equipment_type_id=equipment["40HC"].id, alias=alias))
    charge_types = seed_charge_types(session)
    locations = {}
    for name, locode, country in (("Shanghai", "CNSHA", "CN"), ("Ningbo", "CNNGB", "CN"),
                                 ("Ambarli", "TRAMR", "TR"), ("Mersin", "TRMER", "TR")):
        row = session.scalar(select(Location).where(Location.un_locode == locode))
        if row is None:
            row = Location(name=name, city=name, country_code=country, location_type="PORT", un_locode=locode)
            session.add(row)
            session.flush()
        locations[name] = row
    group = LocationGroup(tenant_id=tenant.id, name="CHINA_MAIN_PORTS", description="DEMO membership only")
    supplier = Supplier(tenant_id=tenant.id, name="Demo Ocean Carrier", supplier_type="OCEAN_CARRIER")
    session.add_all([group, supplier])
    session.flush()
    session.add_all([LocationGroupMember(tenant_id=tenant.id, location_group_id=group.id, location_id=locations[name].id)
                     for name in ("Shanghai", "Ningbo")])
    source = SourceDocument(tenant_id=tenant.id, supplier_id=supplier.id, source_type="MANUAL",
                            original_filename="DEMO synthetic seed")
    session.add(source)
    session.flush()
    sheet = create_rate_sheet(session, tenant.id, name="DEMO October 2026 ocean rates", supplier_id=supplier.id,
                              mode="OCEAN_FCL", source_type="MANUAL", status="ACTIVE", currency="USD",
                              valid_from=date(2026, 10, 1), valid_to=date(2026, 10, 31))
    rate = create_rate(session, tenant.id, rate_sheet_id=sheet.id, supplier_id=supplier.id, mode="OCEAN_FCL",
                       origin_group_id=group.id, destination_location_id=locations["Ambarli"].id,
                       equipment_type_id=equipment["40HC"].id, valid_from=date(2026, 10, 1), valid_to=date(2026, 10, 31),
                       source_document_id=source.id, source_reference="DEMO seed / rate 1", notes="SYNTHETIC DEMO VALUES ONLY")
    for code, amount, basis in (("OCEAN_FREIGHT", "1450", "PER_CONTAINER"),
                                 ("DESTINATION_THC", "110", "PER_CONTAINER"),
                                 ("DOCUMENTATION", "45", "PER_SHIPMENT")):
        create_rate_charge(session, tenant.id, rate_id=rate.id, charge_type_id=charge_types[code].id,
                           amount=Decimal(amount), currency="USD", basis=basis)
    create_pricing_rule(session, tenant.id, name="DEMO Default ocean markup 12%", mode="OCEAN_FCL",
                        rule_type="PERCENT_MARKUP", value=Decimal("12"))
    seed_demo_fx(session, tenant.id)
    sourcing = seed_demo_sourcing(session, tenant.id)
    seed_demo_llm_consent(session, tenant.id)
    return {"tenant_id": str(tenant.id), "created": True, "demo_only": True,
            "locations": 4, "equipment_types": 8, "charge_types": len(CHARGES), "rates": 1, "rate_charges": 3, "exchange_rates": 2,
            "sourcing": sourcing}


def seed_demo_llm_consent(session, tenant_id):
    """The synthetic demo tenant runs with LLM use ON through a recorded SEED consent (plan Q1). Idempotent:
    a rerun adds no row while the demo is already ON. A host CLI decision (latest row channel `CLI`, on or off)
    is never overridden: after `llm-disable` the demo stays OFF until the CLI turns it on again."""
    latest = llm_consent_repository.latest_consent(session, tenant_id)
    if latest is not None and latest.channel == "CLI":
        return False
    if llm_consent_repository.llm_enabled(session, tenant_id):
        return False
    llm_consent_repository.record_change(session, tenant_id, enabled=True, channel="SEED",
                                         admin_name="CargoAI demo seed (synthetic data)",
                                         consent_version=DEMO_VERSION, consent_text_sha256=text_sha256(DEMO_VERSION))
    return True


def seed_demo_fx(session, tenant_id):
    for base, quote, value in (("USD", "EUR", "0.90000000"), ("EUR", "USD", "1.11111111")):
        exists = session.scalar(select(ExchangeRate).where(ExchangeRate.tenant_id == tenant_id,
            ExchangeRate.base_currency == base, ExchangeRate.quote_currency == quote,
            ExchangeRate.effective_from == date(2026, 10, 1)))
        if exists is None:
            create_exchange_rate(session, tenant_id, base_currency=base, quote_currency=quote,
                rate=Decimal(value), effective_from=date(2026, 10, 1), effective_to=date(2026, 10, 31),
                source="SYNTHETIC DEMO FX ONLY - not market data")


# Synthetic carriers only (example.com addresses). Lanes TR->CN and Shanghai->Mersin have no rate,
# so the demo can trigger "Request carrier rates"; CN ports->Ambarli has an (October-only) rate.
DEMO_RFQ_SENDER = {"name": "Demo Pricing Desk", "email": "pricing@demo-forwarder.example.com",
                   "phone": "+00 000 000 0000"}  # synthetic, not a real number

DEMO_CARRIERS = (
    ("Demo Ocean Carrier", "OCEAN_CARRIER", "rates.demo-ocean@example.com", (
        {"origin": ("group", "CHINA_MAIN_PORTS"), "destination": ("country", "TR")},)),
    ("Example Blue Line", "OCEAN_CARRIER", "rfq.blueline@example.com", (
        {"origin": ("country", "CN"), "destination": ("country", "TR")},
        {"origin": ("country", "TR"), "destination": ("country", "CN")})),
    ("Example Anatolia NVOCC", "NVOCC", "quotes.anatolia@example.com", (
        {"origin": ("location", "TRMER"), "destination": ("group", "CHINA_MAIN_PORTS"), "equipment": "40HC",
         "priority": 5},)),
)


def _capability_target(session, tenant_id, side, target):
    kind, value = target
    keys = {f"{side}_location_id": None, f"{side}_group_id": None, f"{side}_country_code": None}
    if kind == "location":
        keys[f"{side}_location_id"] = session.scalar(select(Location.id).where(Location.un_locode == value))
    elif kind == "group":
        keys[f"{side}_group_id"] = session.scalar(select(LocationGroup.id).where(
            LocationGroup.tenant_id == tenant_id, LocationGroup.name == value))
    else:
        keys[f"{side}_country_code"] = value
    return keys if any(item is not None for item in keys.values()) else None


def seed_demo_sourcing(session, tenant_id):
    """Idempotent synthetic carriers, RFQ contacts, lane capabilities and RFQ sender for the demo tenant."""
    created = {"carriers": 0, "contacts": 0, "capabilities": 0}
    tenant = session.get(Tenant, tenant_id)
    if not (tenant.rfq_sender_name or tenant.rfq_sender_email or tenant.rfq_sender_phone):
        set_rfq_sender(session, tenant_id, **DEMO_RFQ_SENDER)  # never overwrites a configured profile
    for name, supplier_type, email, capabilities in DEMO_CARRIERS:
        supplier = find_supplier_by_name(session, tenant_id, name)
        if supplier is None:
            supplier = create_supplier(session, tenant_id, name=name, supplier_type=supplier_type)
            created["carriers"] += 1
        if find_supplier_contact(session, tenant_id, supplier.id, email) is None:
            create_supplier_contact(session, tenant_id, supplier_id=supplier.id, email=email,
                                    name="Synthetic pricing desk")
            created["contacts"] += 1
        # An alternate desk on a second synthetic domain may reply without receiving extra RFQs.
        if name == "Example Blue Line":
            alternate = "operations@blue.example.com"
            if find_supplier_contact(session, tenant_id, supplier.id, alternate) is None:
                create_supplier_contact(session, tenant_id, supplier_id=supplier.id, email=alternate,
                                        name="Synthetic operations desk", is_rfq_recipient=False)
                created["contacts"] += 1
        for spec in capabilities:
            origin = _capability_target(session, tenant_id, "origin", spec["origin"])
            destination = _capability_target(session, tenant_id, "destination", spec["destination"])
            if origin is None or destination is None:
                continue
            equipment_id = None
            if spec.get("equipment"):
                equipment_id = session.scalar(select(EquipmentType.id).where(
                    EquipmentType.canonical_code == spec["equipment"]))
            values = {**origin, **destination, "equipment_type_id": equipment_id}
            exists = session.scalar(select(SupplierLaneCapability.id).where(
                SupplierLaneCapability.tenant_id == tenant_id, SupplierLaneCapability.supplier_id == supplier.id,
                SupplierLaneCapability.mode == "OCEAN_FCL",
                *[getattr(SupplierLaneCapability, key).is_(None) if value is None
                  else getattr(SupplierLaneCapability, key) == value for key, value in values.items()]))
            if exists is None:
                create_lane_capability(session, tenant_id, supplier_id=supplier.id, mode="OCEAN_FCL",
                                       priority=spec.get("priority", 0), notes="SYNTHETIC DEMO CAPABILITY", **values)
                created["capabilities"] += 1
    return created


def main():
    with session_scope() as session:
        result = seed_demo(session)
    print(result)


if __name__ == "__main__":
    main()
