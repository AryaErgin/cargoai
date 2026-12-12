"""Inland haulage tariffs and service fees in local operator mode (synthetic demo tenant only).

Responses never contain the uploaded file; amounts are strings."""
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import Field

from api import internal_sourcing as internal
from api.access import internal_operator_access
from api.llm_access import DisabledProvider, llm_allowed, require_llm
from api.internal_sourcing import Payload, Reason, bounded_body, execute, operator, page_offset, page_size
from database.session import tenant_session_factory
from sourcing import inland_tariffs, service_fees
from sourcing.exceptions import SourcingError
from sourcing.haulage_mapping import HaulageMapping
from sourcing.inbound_files import max_file_bytes

router = APIRouter(tags=["Local operator"], dependencies=[Depends(internal_operator_access)])
TARIFFS = "/internal/inland-tariffs"
AMOUNT = r"^[0-9]{1,12}(\.[0-9]{1,6})?$"
Currency = Literal["TRY", "USD", "EUR", "GBP", "CHF", "CNY", "JPY", "AED", "SAR", "RUB"]


class UploadParams(Payload):
    family_id: UUID | None = None
    family_name: str | None = Field(None, min_length=1, max_length=255)
    direction: Literal["PRE_CARRIAGE", "ON_CARRIAGE", "BOTH"] | None = None
    supplier_id: UUID | None = None
    default_currency: Currency | None = None
    valid_from: date
    valid_to: date | None = None
    vat_included: bool | None = None
    filename: str | None = Field(None, max_length=255)


class MappingBody(Payload):
    mappings: dict[Annotated[str, Field(min_length=1, max_length=100)], HaulageMapping] = Field(min_length=1, max_length=20)


class Activation(Payload):
    acknowledged_warnings: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(default_factory=list,
                                                                                         max_length=50)


class AmountBody(Payload):
    amount: str = Field(pattern=AMOUNT)


class Adjustment(Payload):
    percent: str = Field(pattern=r"^-?[0-9]{1,3}(\.[0-9]{1,4})?$")
    valid_from: date
    valid_to: date | None = None
    reason: str = Field(min_length=1, max_length=500)


class FeeBody(Payload):
    code: Literal["EXPORT_CUSTOMS_CLEARANCE"]
    port_location_id: UUID | None = None
    amount: str = Field(pattern=AMOUNT)
    currency: Currency
    valid_from: date
    valid_to: date | None = None


class CloseFee(Payload):
    valid_to: date | None = None


@router.post(TARIFFS + "/upload")
async def upload(request: Request, params: Annotated[UploadParams, Query()], tenant_id: UUID = operator):
    """Raw XLSX body (5 MB cap while streaming, 413); metadata as typed query parameters."""
    raw = await bounded_body(request, max_file_bytes())
    values = params.model_dump()
    filename = values.pop("filename")
    return await run_in_threadpool(execute, inland_tariffs.upload_version, tenant_id, raw, original_filename=filename,
                                   channel="API", **values)


@router.get(TARIFFS)
def families(tenant_id: UUID = operator):
    return execute(inland_tariffs.list_families, tenant_id)


@router.get(TARIFFS + "/versions/{version_id}")
def version(version_id: UUID, limit: int = page_size, offset: int = page_offset, tenant_id: UUID = operator):
    return execute(inland_tariffs.version_detail, tenant_id, version_id, offset=offset, limit=limit)


@router.get(TARIFFS + "/versions/{version_id}/diff")
def diff(version_id: UUID, kind: Literal["changed", "added", "removed"] = "changed", limit: int = page_size,
         offset: int = page_offset, tenant_id: UUID = operator):
    return execute(inland_tariffs.version_diff, tenant_id, version_id, kind=kind, offset=offset, limit=limit)


def get_haulage_mapper(allowed: bool = Depends(llm_allowed)):
    if not allowed:
        return DisabledProvider()
    from app.haulage_column_mapper import OpenAIHaulageColumnMapper
    return OpenAIHaulageColumnMapper()


@router.post(TARIFFS + "/versions/{version_id}/map-columns", dependencies=[Depends(require_llm)])
def map_columns(version_id: UUID, tenant_id: UUID = operator, mapper=Depends(get_haulage_mapper)):
    execute(inland_tariffs.version_detail, tenant_id, version_id, limit=1)  # demo-tenant gate and 404 first
    try:
        return inland_tariffs.map_columns(tenant_session_factory(internal.get_engine(), tenant_id), tenant_id,
                                          version_id, mapper=mapper, channel="API")
    except SourcingError as error:
        raise internal._http_error(error) from None
    except Exception:
        raise HTTPException(503, "Sourcing database/service unavailable") from None


@router.post(TARIFFS + "/versions/{version_id}/mapping")
def mapping(version_id: UUID, body: MappingBody, tenant_id: UUID = operator):
    return execute(inland_tariffs.confirm_mapping, tenant_id, version_id, body.mappings, channel="API")


@router.post(TARIFFS + "/versions/{version_id}/activate")
def activate(version_id: UUID, body: Activation, tenant_id: UUID = operator):
    return execute(inland_tariffs.activate_version, tenant_id, version_id, body.acknowledged_warnings, channel="API")


@router.post(TARIFFS + "/versions/{version_id}/reject")
def reject(version_id: UUID, body: Reason, tenant_id: UUID = operator):
    return execute(inland_tariffs.reject_version, tenant_id, version_id, body.reason, channel="API")


@router.post(TARIFFS + "/versions/{version_id}/rows/{row_id}/confirm-amount")
def confirm_amount(version_id: UUID, row_id: UUID, body: AmountBody, tenant_id: UUID = operator):
    return execute(inland_tariffs.confirm_amount, tenant_id, version_id, row_id, body.amount, channel="API")


@router.post(TARIFFS + "/families/{family_id}/adjust")
def adjust(family_id: UUID, body: Adjustment, tenant_id: UUID = operator):
    return execute(inland_tariffs.create_adjusted_version, tenant_id, family_id, body.percent, body.valid_from,
                   body.reason, valid_to=body.valid_to, channel="API")


@router.get(TARIFFS + "/rows/{row_id}/source")
def row_source(row_id: UUID, tenant_id: UUID = operator):
    return execute(inland_tariffs.row_source, tenant_id, row_id)


@router.get("/internal/service-fees")
def fees(code: Literal["EXPORT_CUSTOMS_CLEARANCE"] | None = None, active_only: bool = False, limit: int = page_size,
         offset: int = page_offset, tenant_id: UUID = operator):
    return execute(service_fees.list_fees, tenant_id, code=code, active_only=active_only, limit=limit, offset=offset)


@router.post("/internal/service-fees")
def create_fee(body: FeeBody, tenant_id: UUID = operator):
    return execute(service_fees.create_fee, tenant_id, **body.model_dump(), channel="API")


@router.post("/internal/service-fees/{fee_id}/close")
def close_fee(fee_id: UUID, body: CloseFee, tenant_id: UUID = operator):
    return execute(service_fees.close_fee, tenant_id, fee_id, valid_to=body.valid_to, channel="API")
