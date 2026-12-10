"""Tenant-scoped queries for outstanding carrier replies and offers nearing expiry."""
from sqlalchemy import select

from database.models import CarrierQuote, CarrierRFQ, CarrierReplyMessage, Rate, Supplier
from database.repositories._scoped import require_tenant


def _matched(tenant_id):
    return select(CarrierReplyMessage.id).where(
        CarrierReplyMessage.tenant_id == tenant_id,
        CarrierReplyMessage.carrier_rfq_id == CarrierRFQ.id,
        CarrierReplyMessage.match_status == "MATCHED",
    ).exists()


def overdue_rfqs(session, tenant_id, now):
    require_tenant(tenant_id)
    statement = (select(CarrierRFQ, Supplier.name)
                 .join(Supplier, Supplier.id == CarrierRFQ.supplier_id)
                 .where(CarrierRFQ.tenant_id == tenant_id, Supplier.tenant_id == tenant_id,
                        CarrierRFQ.status == "SENT", CarrierRFQ.response_due_at < now, ~_matched(tenant_id))
                 .order_by(CarrierRFQ.response_due_at, CarrierRFQ.reference_code))
    return session.execute(statement).all()


def has_matched_reply(session, tenant_id, rfq_id):
    statement = select(CarrierReplyMessage.id).where(CarrierReplyMessage.tenant_id == require_tenant(tenant_id),
        CarrierReplyMessage.carrier_rfq_id == rfq_id, CarrierReplyMessage.match_status == "MATCHED").limit(1)
    return session.scalar(statement) is not None


def expiring(session, tenant_id, start, end):
    require_tenant(tenant_id)
    offers = (select(CarrierQuote.id, CarrierRFQ.reference_code, CarrierQuote.valid_to)
              .join(CarrierRFQ, CarrierRFQ.id == CarrierQuote.carrier_rfq_id)
              .where(CarrierQuote.tenant_id == tenant_id, CarrierRFQ.tenant_id == tenant_id,
                     CarrierQuote.status.in_(("NEEDS_REVIEW", "APPROVED")), CarrierQuote.valid_to.between(start, end)))
    rates = select(Rate.id, Rate.source_reference, Rate.valid_to).where(
        Rate.tenant_id == tenant_id, Rate.is_active.is_(True), Rate.status == "ACTIVE", Rate.valid_to.between(start, end))
    rows = [{"id": str(key), "kind": kind, "label": label or str(key), "valid_to": until.isoformat()}
            for kind, query in (("CARRIER_QUOTE", offers), ("RATE", rates))
            for key, label, until in session.execute(query)]
    return sorted(rows, key=lambda r: (r["valid_to"], r["kind"], r["label"], r["id"]))
