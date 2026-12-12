"""Document intake, source previews, comparison and quotation drafts in local operator mode."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field

from api import internal_sourcing as internal
from api.internal_sourcing import Payload, bounded_body, execute, get_extractor, operator
from api.access import internal_operator_access
from api.llm_access import DisabledProvider, llm_allowed
from database.session import tenant_session_factory
from sourcing import documents, provenance, replies
from sourcing.exceptions import SourcingError

router = APIRouter(prefix="/internal/sourcing", tags=["Local operator"], dependencies=[Depends(internal_operator_access)])


class Chat(Payload):
    text: str = Field(min_length=1, max_length=20_000)
    carrier_rfq_id: UUID | None = None


class Parse(Payload):
    pii_confirmed: bool = Field(default=False, strict=True)


class Selection(Payload):
    carrier_quote_id: UUID


@router.post("/replies/chat")
def chat(body: Chat, tenant_id: UUID = operator):
    return execute(replies.ingest_chat, tenant_id, body.text, carrier_rfq_id=body.carrier_rfq_id, channel="API")


@router.post("/replies/image")
async def image_upload(request: Request, carrier_rfq_id: UUID | None = None, tenant_id: UUID = operator):
    from sourcing.inbound_files import max_file_bytes
    raw = await bounded_body(request, max_file_bytes())
    return execute(replies.ingest_image, tenant_id, raw, carrier_rfq_id=carrier_rfq_id, channel="API")


def get_mapper(allowed: bool = Depends(llm_allowed)):
    if not allowed:
        return None  # XLSX stays deterministic: known headers or saved mappings only
    from app.tariff_column_mapper import OpenAITariffColumnMapper
    return OpenAITariffColumnMapper()


def get_transcriber(allowed: bool = Depends(llm_allowed)):
    if not allowed:
        return DisabledProvider()
    from app.image_transcriber import OpenAIImageTranscriber
    return OpenAIImageTranscriber()


@router.post("/documents/{document_id}/parse")
def parse(document_id: UUID, body: Parse, tenant_id: UUID = operator, extractor=Depends(get_extractor),
          mapper=Depends(get_mapper), transcriber=Depends(get_transcriber)):
    from sourcing.document_extraction import parse_document
    execute(documents.get_document, tenant_id, document_id)
    try:
        return parse_document(tenant_session_factory(internal.get_engine(), tenant_id), tenant_id, document_id, extractor=extractor,
                              mapper=mapper, transcriber=transcriber, pii_confirmed=body.pii_confirmed, channel="API")
    except SourcingError as error:
        raise internal._http_error(error) from None


@router.get("/documents/{document_id}/content")
def content(document_id: UUID, tenant_id: UUID = operator):
    data, mime, kind = execute(documents.file_content, tenant_id, document_id)
    return Response(data, media_type="image/png" if kind == "IMAGE" else mime,
                    headers={"X-Content-Type-Options": "nosniff", "Content-Disposition": "inline" if kind == "IMAGE" else "attachment"})


@router.get("/quote-lines/{line_id}/source")
def quote_line_source(line_id: UUID, tenant_id: UUID = operator):
    return execute(provenance.source_view, tenant_id, line_id)


@router.get("/rate-charges/{charge_id}/source")
def charge_source(charge_id: UUID, tenant_id: UUID = operator):
    return execute(provenance.rate_charge_source, tenant_id, charge_id)


@router.get("/quote-requests/{request_id}/comparison")
def comparison(request_id: UUID, tenant_id: UUID = operator):
    from sourcing.offer_comparison import compare_offers
    return execute(compare_offers, tenant_id, request_id)


@router.post("/quote-requests/{request_id}/select-offer")
def select_offer(request_id: UUID, body: Selection, tenant_id: UUID = operator):
    from sourcing.offer_comparison import select_offer
    return execute(select_offer, tenant_id, request_id, body.carrier_quote_id, channel="API")


@router.post("/quote-requests/{request_id}/customer-draft")
def customer_draft(request_id: UUID, body: dict, tenant_id: UUID = operator):
    from sourcing.customer_drafts import create_customer_draft
    return execute(create_customer_draft, tenant_id, request_id, body, channel="API")


@router.post("/quote-requests/{request_id}/door-to-door/preview")
def door_to_door_preview(request_id: UUID, body: dict, tenant_id: UUID = operator):
    """Operator-only door-to-door breakdown with buy amounts and sources (never on customer routes)."""
    from sourcing.door_to_door import preview
    return execute(preview, tenant_id, request_id, body)


@router.post("/quote-requests/{request_id}/door-to-door/assemble")
def door_to_door_assemble(request_id: UUID, body: dict, tenant_id: UUID = operator):
    from sourcing.door_to_door import assemble
    return execute(assemble, tenant_id, request_id, body, channel="API")


@router.post("/quote-requests/{request_id}/door-to-door/customer-draft")
def door_to_door_customer_draft(request_id: UUID, body: dict, tenant_id: UUID = operator):
    from sourcing.customer_drafts import create_d2d_customer_draft
    return execute(create_d2d_customer_draft, tenant_id, request_id, body, channel="API")


@router.get("/customer-drafts/{draft_id}/eml")
def customer_eml(draft_id: UUID, tenant_id: UUID = operator):
    from sourcing.customer_drafts import export_customer_eml
    data = execute(export_customer_eml, tenant_id, draft_id)
    return Response(data, media_type="message/rfc822", headers={"Content-Disposition": 'attachment; filename="quotation.eml"'})
