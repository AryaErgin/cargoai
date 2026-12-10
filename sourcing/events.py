"""Append an operator action to the tenant's sourcing audit trail."""
from database.repositories.carrier_reply_repository import create_sourcing_event
from sourcing.exceptions import InvalidSourcingRequest


def record_event(session, tenant_id, entity_type, entity_id, action, channel, *, details=None):
    """Callers supply only structured identifiers, codes or counts as details."""
    if channel not in ("CLI", "API"):
        raise InvalidSourcingRequest("Unknown operator channel")
    return create_sourcing_event(session, tenant_id, entity_type=entity_type, entity_id=entity_id,
                                 action=action, channel=channel, details=details or {})
