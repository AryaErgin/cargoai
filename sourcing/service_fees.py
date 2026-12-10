"""Forwarder service fees (export customs clearance). A change closes the active fee and creates a new row,
so history is kept. Deterministic; audit details hold ids, codes and counts only."""
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from database.models import Location, ServiceFee
from database.repositories import inland_tariff_repository as repo
from database.repositories._scoped import scoped_statement
from sourcing.events import record_event
from sourcing.exceptions import InvalidSourcingRequest, InvalidTransition, SourcingConflict, SourcingNotFound
from sourcing.inland_tariff_xlsx import ISO_CURRENCIES
from sourcing.inland_tariffs import parse_decimal
from sourcing.service import command

ENTITY = "SERVICE_FEE"
CODES = ("EXPORT_CUSTOMS_CLEARANCE",)


def fee_view(fee, port_name=None):
    return {"fee_id": str(fee.id), "code": fee.code, "port_location_id": str(fee.port_location_id) if fee.port_location_id else None,
            "port_name": port_name, "amount": str(fee.amount), "currency": fee.currency, "basis": fee.basis,
            "valid_from": fee.valid_from.isoformat(), "valid_to": fee.valid_to.isoformat() if fee.valid_to else None,
            "is_active": fee.is_active}


def _port_name(session, location_id):
    return session.scalar(select(Location.name).where(Location.id == location_id)) if location_id else None


def list_fees(session, tenant_id, *, code=None, active_only=False, limit=100, offset=0):
    if code is not None and code not in CODES:
        raise InvalidSourcingRequest("Unknown service fee code")
    fees = repo.list_service_fees(session, tenant_id, code=code, active_only=active_only, limit=limit, offset=offset)
    return [fee_view(fee, _port_name(session, fee.port_location_id)) for fee in fees]


def _overlaps(a_from, a_to, b_from, b_to):
    return (a_to is None or b_from <= a_to) and (b_to is None or a_from <= b_to)


@command
def create_fee(session, tenant_id, *, code, amount, currency, valid_from, valid_to=None, port_location_id=None,
               channel="API"):
    """Reject a fee of the same code and port (NULL = all ports) whose validity overlaps, active or closed.

    Closed fees always carry an end date, so a replacement must start after the closed fee ended. A
    port-specific fee may coexist with an all-ports fee (the specific one wins when fees are resolved)."""
    if code not in CODES:
        raise InvalidSourcingRequest("Unknown service fee code")
    amount = parse_decimal(amount, "amount")
    if amount <= 0 or amount.as_tuple().exponent < -6 or amount >= Decimal("1e12"):
        raise InvalidSourcingRequest("amount must be positive with at most 6 decimals")
    if currency not in ISO_CURRENCIES:
        raise InvalidSourcingRequest("Unsupported currency")
    if not isinstance(valid_from, date) or (valid_to is not None and valid_to < valid_from):
        raise InvalidSourcingRequest("valid_to must not be before valid_from")
    if port_location_id is not None and session.scalar(select(Location.id).where(
            Location.id == port_location_id, Location.location_type == "PORT")) is None:
        raise SourcingNotFound("Port not found")
    port = ServiceFee.port_location_id.is_(None) if port_location_id is None else ServiceFee.port_location_id == port_location_id
    # The tenant row lock taken by `command` serializes concurrent fee changes of one tenant.
    for other in session.scalars(scoped_statement(ServiceFee, tenant_id).where(
            ServiceFee.code == code, port)):
        if _overlaps(valid_from, valid_to, other.valid_from, other.valid_to):
            raise SourcingConflict("A fee for this code and port overlaps this validity; close it or start later",
                                   metadata={"fee_id": str(other.id)})
    fee = repo.create_service_fee(session, tenant_id, code=code, amount=amount, currency=currency, basis="PER_SHIPMENT",
                                  valid_from=valid_from, valid_to=valid_to, port_location_id=port_location_id)
    record_event(session, tenant_id, ENTITY, fee.id, "FEE_CREATED", channel, details={"code": code})
    return fee_view(fee, _port_name(session, port_location_id))


@command
def close_fee(session, tenant_id, fee_id, *, valid_to=None, channel="API", today=None):
    """Deactivate a fee; the row stays for history with an end date (default: today, UTC), so history never
    shows two open validities. The end date is never before valid_from nor after an existing end date."""
    fee = repo.get_service_fee(session, tenant_id, fee_id, for_update=True)
    if fee is None:
        raise SourcingNotFound()
    if not fee.is_active:
        raise InvalidTransition("The fee is already closed")
    end = valid_to or today or datetime.now(timezone.utc).date()
    if end < fee.valid_from:
        raise InvalidSourcingRequest("This fee starts later: give valid_to on or after its valid_from")
    if fee.valid_to is not None and end > fee.valid_to:
        raise InvalidSourcingRequest("Closing must not extend the fee's validity")
    fee.valid_to, fee.is_active = end, False
    session.flush()
    record_event(session, tenant_id, ENTITY, fee.id, "FEE_CLOSED", channel, details={"code": fee.code})
    return fee_view(fee, _port_name(session, fee.port_location_id))
