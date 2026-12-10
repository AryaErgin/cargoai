"""Tenant-scoped access to carrier reply messages, carrier quotes, staged quote lines and sourcing events.

Every query is filtered by an explicit tenant UUID (`_scoped`); another tenant's ids behave like unknown ids.
There are no update/delete helpers for `sourcing_events`: the audit trail is append-only (also enforced by the
session guards in `database/session.py`).
"""
from sqlalchemy import func, select

from database.models import CarrierQuote, CarrierQuoteLine, CarrierReplyMessage, CarrierRFQ, SourcingEvent
from database.repositories._scoped import create_owned, require_tenant, scoped_statement

# Lookups by reference code / Message-ID are bounded so a crafted e-mail cannot fan out into huge queries.
MAX_LOOKUP_VALUES = 100


def _page(limit, offset):
    if not 1 <= limit <= 1000 or offset < 0:
        raise ValueError("limit must be 1..1000 and offset nonnegative")


def _values(values):
    # A bare string would be iterated character by character; require a real collection.
    if isinstance(values, (str, bytes)):
        raise TypeError("Lookup values must be a collection of strings, not a single string")
    values = sorted({value for value in values if value})
    if len(values) > MAX_LOOKUP_VALUES:
        raise ValueError(f"At most {MAX_LOOKUP_VALUES} lookup values are allowed")
    return values


def _get(session, model, tenant_id, row_id, for_update):
    query = scoped_statement(model, tenant_id).where(model.id == row_id)
    return session.scalar(query.with_for_update() if for_update else query)


# --- RFQ lookups used by reply matching ----------------------------------------------------------

def find_rfqs_by_reference_codes(session, tenant_id, reference_codes):
    """This tenant's RFQs whose reference code is in `reference_codes` (exact, already upper-cased)."""
    require_tenant(tenant_id)
    codes = _values(reference_codes)
    if not codes:
        return []
    return list(session.scalars(scoped_statement(CarrierRFQ, tenant_id).where(CarrierRFQ.reference_code.in_(codes))
                                .order_by(CarrierRFQ.reference_code)))


def find_rfqs_by_outbound_message_ids(session, tenant_id, message_ids):
    """This tenant's RFQs whose outbound Message-ID is in `message_ids` (In-Reply-To / References)."""
    require_tenant(tenant_id)
    ids = _values(message_ids)
    if not ids:
        return []
    return list(session.scalars(scoped_statement(CarrierRFQ, tenant_id)
                                .where(CarrierRFQ.outbound_message_id.in_(ids))
                                .order_by(CarrierRFQ.reference_code)))


# --- Reply messages --------------------------------------------------------------------------------

def create_reply_message(session, tenant_id, **values):
    return create_owned(session, CarrierReplyMessage, tenant_id, values)


def get_reply_message(session, tenant_id, message_row_id, *, for_update=False):
    return _get(session, CarrierReplyMessage, tenant_id, message_row_id, for_update)


def get_reply_message_by_checksum(session, tenant_id, checksum):
    return session.scalar(scoped_statement(CarrierReplyMessage, tenant_id)
                          .where(CarrierReplyMessage.checksum == checksum))


def get_reply_message_by_message_id(session, tenant_id, message_id):
    """Oldest message of this tenant with that Message-ID (uniqueness is enforced by the service)."""
    if not message_id:
        require_tenant(tenant_id)
        return None
    return session.scalar(scoped_statement(CarrierReplyMessage, tenant_id)
                          .where(CarrierReplyMessage.message_id == message_id)
                          .order_by(CarrierReplyMessage.created_at, CarrierReplyMessage.id).limit(1))


def list_reply_messages(session, tenant_id, *, match_statuses=None, carrier_rfq_id=None, limit=50, offset=0):
    """Newest first; `match_statuses=("UNMATCHED", "AMBIGUOUS")` gives the manual queue."""
    _page(limit, offset)
    query = scoped_statement(CarrierReplyMessage, tenant_id)
    if match_statuses is not None:
        query = query.where(CarrierReplyMessage.match_status.in_(tuple(match_statuses)))
    if carrier_rfq_id is not None:
        query = query.where(CarrierReplyMessage.carrier_rfq_id == carrier_rfq_id)
    return list(session.scalars(query.order_by(CarrierReplyMessage.received_at.desc(), CarrierReplyMessage.id)
                                .limit(limit).offset(offset)))


def count_reply_messages(session, tenant_id, *, match_statuses=None, carrier_rfq_ids=None):
    require_tenant(tenant_id)
    query = select(func.count()).select_from(CarrierReplyMessage).where(CarrierReplyMessage.tenant_id == tenant_id)
    if match_statuses is not None:
        query = query.where(CarrierReplyMessage.match_status.in_(tuple(match_statuses)))
    if carrier_rfq_ids is not None:
        query = query.where(CarrierReplyMessage.carrier_rfq_id.in_(tuple(carrier_rfq_ids)))
    return session.scalar(query)


# --- Carrier quotes --------------------------------------------------------------------------------

def create_carrier_quote(session, tenant_id, **values):
    return create_owned(session, CarrierQuote, tenant_id, values)


def get_carrier_quote(session, tenant_id, quote_id, *, for_update=False):
    return _get(session, CarrierQuote, tenant_id, quote_id, for_update)


def get_carrier_quote_by_reply_message(session, tenant_id, reply_message_id, *, for_update=False):
    query = scoped_statement(CarrierQuote, tenant_id).where(CarrierQuote.reply_message_id == reply_message_id)
    return session.scalar(query.with_for_update() if for_update else query)


def list_carrier_quotes(session, tenant_id, *, statuses=None, carrier_rfq_id=None, limit=50, offset=0):
    _page(limit, offset)
    query = scoped_statement(CarrierQuote, tenant_id)
    if statuses is not None:
        query = query.where(CarrierQuote.status.in_(tuple(statuses)))
    if carrier_rfq_id is not None:
        query = query.where(CarrierQuote.carrier_rfq_id == carrier_rfq_id)
    return list(session.scalars(query.order_by(CarrierQuote.created_at.desc(), CarrierQuote.id)
                                .limit(limit).offset(offset)))


# --- Staged quote lines ----------------------------------------------------------------------------

def create_quote_line(session, tenant_id, **values):
    return create_owned(session, CarrierQuoteLine, tenant_id, values)


def get_quote_line(session, tenant_id, line_id, *, for_update=False):
    return _get(session, CarrierQuoteLine, tenant_id, line_id, for_update)


def list_quote_lines(session, tenant_id, carrier_quote_id):
    return list(session.scalars(scoped_statement(CarrierQuoteLine, tenant_id)
                                .where(CarrierQuoteLine.carrier_quote_id == carrier_quote_id)
                                .order_by(CarrierQuoteLine.line_no)))


def next_line_no(session, tenant_id, carrier_quote_id):
    require_tenant(tenant_id)
    current = session.scalar(select(func.max(CarrierQuoteLine.line_no)).where(
        CarrierQuoteLine.tenant_id == tenant_id, CarrierQuoteLine.carrier_quote_id == carrier_quote_id))
    return (current or 0) + 1


# --- Sourcing events (append-only) -----------------------------------------------------------------

def create_sourcing_event(session, tenant_id, **values):
    return create_owned(session, SourcingEvent, tenant_id, values)


def list_sourcing_events(session, tenant_id, *, entity_type=None, entity_id=None, limit=100, offset=0):
    """Oldest first, so the audit reads in order."""
    _page(limit, offset)
    query = scoped_statement(SourcingEvent, tenant_id)
    if entity_type is not None:
        query = query.where(SourcingEvent.entity_type == entity_type)
    if entity_id is not None:
        query = query.where(SourcingEvent.entity_id == entity_id)
    return list(session.scalars(query.order_by(SourcingEvent.created_at, SourcingEvent.id).limit(limit).offset(offset)))
