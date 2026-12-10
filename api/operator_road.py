"""Loopback operator endpoints for reviewing a carrier road inquiry."""
from uuid import UUID

from fastapi import APIRouter, Depends

from api.access import internal_operator_access
from api.internal_sourcing import execute
from sourcing.road import ROAD_COUNTRIES, RoadRFQ, road_inquiry

router = APIRouter(prefix="/internal/road", tags=["Local operator"])
operator = Depends(internal_operator_access)


@router.get("/options")
def road_options(tenant_id: UUID = operator):
    return execute(lambda _session, _tenant: {"countries": ROAD_COUNTRIES}, tenant_id)


@router.post("/rfq-preview")
def preview_road_rfq(body: RoadRFQ, tenant_id: UUID = operator):
    return execute(lambda _session, _tenant: road_inquiry(body), tenant_id)
