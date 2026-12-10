"""Internal reminder reads and explicit manual follow-up recording."""
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from api.access import internal_operator_access
from api.internal_sourcing import execute
from sourcing import reminders

router = APIRouter(prefix="/internal/sourcing", tags=["Local operator"])
operator = Depends(internal_operator_access)


@router.get("/reminders")
def reminder_list(days: int | None = Query(None, ge=1, le=60), tenant_id: UUID = operator):
    return execute(reminders.list_reminders, tenant_id, days=days)


@router.get("/rfqs/{rfq_id}/followup-eml")
def followup_eml(rfq_id: UUID, tenant_id: UUID = operator):
    content = execute(reminders.followup_eml, tenant_id, rfq_id)
    return Response(content, media_type="message/rfc822", headers={"Cache-Control": "no-store",
                    "Content-Disposition": 'attachment; filename="rfq-followup.eml"'})


@router.post("/rfqs/{rfq_id}/followup-sent")
def followup_sent(rfq_id: UUID, tenant_id: UUID = operator):
    return execute(reminders.mark_followup_sent, tenant_id, rfq_id, channel="API")
