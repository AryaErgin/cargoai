"""Operator workflow for the synthetic demo tenant."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from api.access import internal_operator_access
from api.llm_access import DisabledProvider, llm_allowed, require_llm
from auth.config import password_login_enabled
from database.models import Tenant
from database.repositories import llm_consent_repository
from database.session import get_engine, session_scope, tenant_session_factory
from sourcing import config, operator_views, replies, service
from sourcing.exceptions import SourcingError
from sourcing.models import RFQDraftUpdate, MarkSent

router = APIRouter(prefix="/internal/sourcing", tags=["Local operator"], dependencies=[Depends(internal_operator_access)])
operator = Depends(internal_operator_access)
page_size = Query(50, ge=1, le=1000)
page_offset = Query(0, ge=0)


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextReply(Payload):
    text: str = Field(min_length=1, max_length=20_000)
    subject: str | None = Field(None, max_length=500)
    from_address: str | None = Field(None, max_length=320)


class Assignment(Payload):
    carrier_rfq_id: UUID


class Reason(Payload):
    reason: str = Field(min_length=1, max_length=1000)


class Decline(Payload):
    reason: str | None = Field(None, max_length=1000)


class Extract(Payload):
    replace_reviewed: bool = False


def _http_error(error):
    return HTTPException(error.http_status, {"status": error.code, "error": str(error), "metadata": error.metadata})


def execute(function, tenant_id, *args, **kwargs):
    try:
        with session_scope(get_engine(), tenant_id) as session:
            tenant = session.get(Tenant, tenant_id)
            # Session-authenticated pilot tenants lift the demo-only lock (decision 6.C.4); the demo keeps it.
            if tenant is None or not tenant.is_active or not (password_login_enabled() or tenant.slug == "demo-forwarder"):
                raise HTTPException(403, "Configured tenant must be the active synthetic demo-forwarder")
            return function(session, tenant_id, *args, **kwargs)
    except HTTPException:
        raise
    except SourcingError as error:
        raise _http_error(error) from None
    except Exception:
        raise HTTPException(503, "Sourcing database/service unavailable") from None


@router.get("/requests")
def requests(status: str | None = None, limit: int = page_size, offset: int = page_offset, tenant_id: UUID = operator):
    return execute(service.list_requests, tenant_id, status=status, limit=limit, offset=offset)


@router.get("/requests/{request_id}")
def request_details(request_id: UUID, tenant_id: UUID = operator):
    return execute(service.get_request_detail, tenant_id, request_id)


@router.post("/rfqs/{rfq_id}/update")
def update_rfq(rfq_id: UUID, body: RFQDraftUpdate, tenant_id: UUID = operator):
    return execute(service.update_rfq_draft, tenant_id, rfq_id, body)


@router.post("/rfqs/{rfq_id}/approve")
def approve_rfq(rfq_id: UUID, tenant_id: UUID = operator):
    return execute(service.approve_rfq, tenant_id, rfq_id)


@router.post("/rfqs/{rfq_id}/cancel")
def cancel_rfq(rfq_id: UUID, tenant_id: UUID = operator):
    return execute(service.cancel_rfq, tenant_id, rfq_id)


@router.post("/rfqs/{rfq_id}/mark-sent")
def sent_rfq(rfq_id: UUID, body: MarkSent = MarkSent(), tenant_id: UUID = operator):
    return execute(service.mark_rfq_sent, tenant_id, rfq_id, body)


@router.get("/rfqs/{rfq_id}/eml")
def rfq_eml(rfq_id: UUID, from_address: str | None = None, tenant_id: UUID = operator):
    content = execute(service.export_rfq_eml, tenant_id, rfq_id, from_address=from_address or f"rfq@{config.message_domain()}")
    return Response(content, media_type="message/rfc822", headers={"Content-Disposition": 'attachment; filename="rfq.eml"'})


@router.post("/replies/eml")
async def ingest_email(request: Request, tenant_id: UUID = operator):
    from sourcing.inbound_files import max_eml_bytes
    raw = await bounded_body(request, max_eml_bytes())
    return execute(replies.ingest_eml, tenant_id, raw, channel="API")


async def bounded_body(request: Request, limit: int):
    length = request.headers.get("content-length")
    if length and length.isdecimal() and int(length) > limit:
        raise HTTPException(413, "Upload exceeds the configured byte limit")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise HTTPException(413, "Upload exceeds the configured byte limit")
        raw.extend(chunk)
    return bytes(raw)


@router.post("/replies/text")
def ingest_text(body: TextReply, tenant_id: UUID = operator):
    return execute(replies.ingest_pasted, tenant_id, **body.model_dump(), channel="API")


@router.get("/replies")
def messages(match_status: str | None = None, limit: int = page_size, offset: int = page_offset, tenant_id: UUID = operator):
    return execute(operator_views.list_replies, tenant_id, match_status=match_status, limit=limit, offset=offset)


@router.get("/replies/{message_id}")
def message(message_id: UUID, tenant_id: UUID = operator):
    return execute(operator_views.reply_detail, tenant_id, message_id)


@router.post("/replies/{message_id}/assign")
def assign(message_id: UUID, body: Assignment, tenant_id: UUID = operator):
    return execute(replies.assign_reply, tenant_id, message_id, body.carrier_rfq_id, channel="API")


@router.post("/replies/{message_id}/reassign")
def reassign(message_id: UUID, body: Assignment, tenant_id: UUID = operator):
    return execute(replies.reassign_reply, tenant_id, message_id, body.carrier_rfq_id, channel="API")


@router.post("/replies/{message_id}/ignore")
def ignore(message_id: UUID, body: Reason, tenant_id: UUID = operator):
    return execute(replies.ignore_reply, tenant_id, message_id, body.reason, channel="API")


@router.get("/quotes")
def quotes(status: str | None = None, limit: int = page_size, offset: int = page_offset, tenant_id: UUID = operator):
    return execute(operator_views.list_quotes, tenant_id, status=status, limit=limit, offset=offset)


@router.get("/quotes/{quote_id}")
def quote(quote_id: UUID, tenant_id: UUID = operator):
    return execute(operator_views.quote_detail, tenant_id, quote_id)


def get_extractor(allowed: bool = Depends(llm_allowed)):
    if not allowed:
        return DisabledProvider()
    from app.carrier_reply_parser import OpenAICarrierReplyExtractor
    return OpenAICarrierReplyExtractor()


def _llm_settings(session, tenant_id):
    state = llm_consent_repository.current_state(session, tenant_id)
    changed = state["changed_at"]
    return {"enabled": state["enabled"], "changed_at": changed.isoformat() if changed else None,
            "consent_version": state["consent_version"]}


@router.get("/settings/llm")
def llm_settings(tenant_id: UUID = operator):
    """Read-only LLM state for the browser; never the admin name, title, evidence or reason."""
    return execute(_llm_settings, tenant_id)


@router.post("/quotes/{quote_id}/extract", dependencies=[Depends(require_llm)])
def extract(quote_id: UUID, body: Extract = Extract(), tenant_id: UUID = operator, extractor=Depends(get_extractor)):
    from sourcing.extraction import run_extraction
    execute(operator_views.quote_detail, tenant_id, quote_id)
    try:
        run_extraction(tenant_session_factory(get_engine(), tenant_id), tenant_id, quote_id, extractor,
                       replace_reviewed=body.replace_reviewed, channel="API")
    except SourcingError as error:
        raise _http_error(error) from None
    return execute(operator_views.quote_detail, tenant_id, quote_id)


@router.post("/quotes/{quote_id}/update")
def update_quote_route(quote_id: UUID, body: dict, tenant_id: UUID = operator):
    from sourcing.quote_review import update_quote
    return execute(update_quote, tenant_id, quote_id, body, channel="API")


@router.post("/quotes/{quote_id}/lines")
def add_quote_line_route(quote_id: UUID, body: dict, tenant_id: UUID = operator):
    from sourcing.quote_review import add_quote_line
    return execute(add_quote_line, tenant_id, quote_id, body, channel="API")


@router.post("/quotes/{quote_id}/lines/{line_id}/update")
def update_quote_line_route(quote_id: UUID, line_id: UUID, body: dict, tenant_id: UUID = operator):
    from sourcing.quote_review import update_quote_line
    return execute(update_quote_line, tenant_id, quote_id, line_id, body, channel="API")


@router.post("/quotes/{quote_id}/approve")
def approve_quote_route(quote_id: UUID, body: dict, tenant_id: UUID = operator):
    from sourcing.quote_review import approve_quote
    return execute(approve_quote, tenant_id, quote_id, body, channel="API")


@router.post("/quotes/{quote_id}/reject")
def reject_quote_route(quote_id: UUID, body: Reason, tenant_id: UUID = operator):
    from sourcing.quote_review import reject_quote
    return execute(reject_quote, tenant_id, quote_id, body.reason, channel="API")


@router.post("/quotes/{quote_id}/decline")
def mark_declined_route(quote_id: UUID, body: Decline = Decline(), tenant_id: UUID = operator):
    from sourcing.quote_review import mark_declined
    return execute(mark_declined, tenant_id, quote_id, body.reason, channel="API")
