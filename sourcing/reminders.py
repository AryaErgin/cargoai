"""Manual follow-up drafts and deterministic deadline/expiry reminders."""
from datetime import timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime

from database.repositories import reminder_repository as repo
from database.repositories.supplier_repository import normalize_email
from database.repositories.tenant_repository import get_tenant
from sourcing import config
from sourcing.deadlines import is_overdue
from sourcing.events import record_event
from sourcing.exceptions import InvalidSourcingRequest, InvalidTransition
from sourcing.service import _locked_rfq, _now, command

FOLLOWUP_TEMPLATE = "rfq_followup_en_v1"


def _unavailable(rfq):
    if rfq.purged_at or not rfq.recipient_email or rfq.recipient_email.lower().endswith("@purged.invalid"):
        return "CONTACT_PURGED"
    return None


@command
def list_reminders(session, tenant_id, *, days=None, now=None):
    when = _now(now)
    window = config.reminder_expiry_days() if days is None else days
    if type(window) is not int or not 1 <= window <= 60:
        raise InvalidSourcingRequest("Expiry days must be between 1 and 60")
    overdue = []
    for rfq, carrier in repo.overdue_rfqs(session, tenant_id, when):
        reason = _unavailable(rfq)
        overdue.append({"rfq_id": str(rfq.id), "reference_code": rfq.reference_code, "carrier": carrier,
                        "response_due_at": rfq.response_due_at.isoformat(), "followup_count": rfq.followup_count,
                        "can_follow_up": reason is None, "skip_reason": reason})
    today = when.date()
    return {"overdue": overdue, "expiring": repo.expiring(session, tenant_id, today, today + timedelta(days=window))}


def _available_rfq(session, tenant_id, rfq_id, when):
    rfq = _locked_rfq(session, tenant_id, rfq_id)
    if rfq.status != "SENT" or not is_overdue(rfq, when) or repo.has_matched_reply(session, tenant_id, rfq.id):
        raise InvalidTransition("Only an overdue sent RFQ awaiting a reply can be followed up")
    if reason := _unavailable(rfq):
        raise InvalidTransition("The RFQ recipient was erased or purged", metadata={"reason": reason})
    return rfq


@command
def followup_eml(session, tenant_id, rfq_id, *, now=None):
    when = _now(now)
    rfq = _available_rfq(session, tenant_id, rfq_id, when)
    tenant = get_tenant(session, tenant_id)
    domain = config.message_domain()
    msg = EmailMessage()
    msg["From"] = normalize_email(tenant.rfq_sender_email or f"rfq@{domain}")
    msg["To"] = normalize_email(rfq.recipient_email)
    msg["Subject"] = f"Follow-up: {rfq.reference_code}"
    msg["In-Reply-To"] = rfq.outbound_message_id
    msg["References"] = rfq.outbound_message_id
    msg["Message-ID"] = f"<followup-{rfq.id}-{rfq.followup_count + 1}@{domain}>"
    msg["X-CargoAI-Reference"] = rfq.reference_code
    msg["X-CargoAI-Template"] = FOLLOWUP_TEMPLATE
    msg["Date"] = format_datetime(when)
    msg.set_content(f"Dear carrier,\n\nCould you confirm availability and rates for RFQ {rfq.reference_code}?\n\n"
                    f"Kind regards,\n{tenant.rfq_sender_name or tenant.name}\n", charset="utf-8")
    return msg.as_bytes(policy=SMTP)


@command
def mark_followup_sent(session, tenant_id, rfq_id, *, now=None, channel="CLI"):
    when = _now(now)
    rfq = _available_rfq(session, tenant_id, rfq_id, when)
    rfq.followup_count += 1
    rfq.last_followup_at = when
    record_event(session, tenant_id, "CARRIER_RFQ", rfq.id, "FOLLOWUP_SENT", channel,
                 details={"count": rfq.followup_count, "template": FOLLOWUP_TEMPLATE})
    session.flush()
    return {"rfq_id": str(rfq.id), "followup_count": rfq.followup_count, "last_followup_at": when.isoformat()}
