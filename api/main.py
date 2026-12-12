from fastapi import FastAPI, HTTPException, Depends
from uuid import UUID
from api.access import local_demo_tenant
from api.llm_access import charge_parse, require_parse_llm
from api.request_logging import RequestLoggingMiddleware
from api.quote_view import customer_quote
from api.lookups import router as lookups_router
from database.models import Tenant
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text as sql_text

from database.session import get_engine, session_scope
from pricing.api_models import SpotQuoteRequest
from pricing.exceptions import PricingError
from pricing.pricing_engine import price_quote
from pydantic import ValidationError

from app.spot_parser import parse_spot_rfq
from app.tender_parser import parse_freight_tender
from api.rates import router as rates_router
from api.emails import router as emails_router
from api.sourcing import router as sourcing_router
from api.internal_sourcing import router as operator_router
from api.operator_inland import router as inland_router
from api.operator_offers import router as offers_router
from api.operator_reminders import router as reminders_router
from api.operator_road import router as road_router
from api.auth_routes import AuthStatusError, auth_status_handler, pilot_mode, router as auth_router
from auth.config import COOKIE_NAME, check_startup
from sourcing.inbound_files import max_eml_bytes, max_file_bytes


from database.pilot_rls import maintenance

# The maintenance login bypasses row security; it is for host tools only and never serves HTTP.
if maintenance():
    raise RuntimeError("CARGOAI_DB_MAINTENANCE=1 is for host maintenance tools; unset it before starting the API")
# Pilot login vs local demo, pilot login vs pilot RLS (open question Q8) and a single exact CORS origin.
frontend_origin = check_startup()

MAX_INPUT_LENGTH = 20_000

app = FastAPI(title="CargoAI Parser API")
app.include_router(rates_router)
app.include_router(lookups_router)
app.include_router(emails_router)
app.include_router(sourcing_router)
app.include_router(operator_router)
app.include_router(offers_router)
app.include_router(reminders_router)
app.include_router(road_router)
app.include_router(inland_router)
app.include_router(auth_router)
app.add_exception_handler(AuthStatusError, auth_status_handler)

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
NO_STORE_PREFIXES = ("/internal/", "/auth/")
# Pilot Origin check, body bound and cookie-less refusal: operator routes, login and the LLM parse routes.
PILOT_PROTECTED_PREFIXES = (*NO_STORE_PREFIXES, "/parse/")
COOKIE_REQUIRED_PREFIXES = ("/internal/", "/parse/")


def pilot_max_body_bytes() -> int:
    # The largest legitimate operator body is a raw .eml upload; JSON and file uploads are smaller.
    return max(max_eml_bytes(), max_file_bytes()) + 64 * 1024


def _pilot_reject(status: int, code: str):
    return JSONResponse(status_code=status, content={"status": code}, headers={"Cache-Control": "no-store"})


@app.middleware("http")
async def pilot_origin_check(request, call_next):
    # Pilot mode only: cookie-authenticated state changes (and login itself) need the exact frontend Origin.
    if request.method in UNSAFE_METHODS and request.url.path.startswith(PILOT_PROTECTED_PREFIXES) and pilot_mode():
        if request.headers.get("origin") != frontend_origin:
            return _pilot_reject(403, "ORIGIN_REJECTED")
        # FastAPI reads a body before any dependency runs, so the login check below would come only after an
        # unbounded upload. In pilot mode the API faces non-loopback clients: bound the body and refuse
        # cookie-less operator writes before anything is read.
        length = request.headers.get("content-length")
        if length is None and "transfer-encoding" in request.headers:
            return _pilot_reject(411, "LENGTH_REQUIRED")
        if length is not None and (not length.isdigit() or int(length) > pilot_max_body_bytes()):
            return _pilot_reject(413, "BODY_TOO_LARGE")
        if request.url.path.startswith(COOKIE_REQUIRED_PREFIXES) and not request.cookies.get(COOKIE_NAME):
            return _pilot_reject(401, "LOGIN_REQUIRED")
    return await call_next(request)


@app.middleware("http")
async def operator_cache_control(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(NO_STORE_PREFIXES):
        response.headers["Cache-Control"] = "no-store"
    return response


# Credentials are allowed in every mode: the frontend sends credentialed /internal and /auth fetches, which a
# browser rejects without Access-Control-Allow-Credentials. The demo sets no cookies, so nothing changes there.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[frontend_origin],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
    allow_credentials=True,
)
app.add_middleware(RequestLoggingMiddleware)


class ParseRequest(BaseModel):
    text: str


def validate_text(text: str) -> str:
    if not text.strip():
        raise HTTPException(status_code=400, detail="text must not be empty")
    if len(text) > MAX_INPUT_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"text must be at most {MAX_INPUT_LENGTH} characters",
        )
    return text


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/db")
def database_health():
    try:
        with get_engine().connect() as connection:
            connection.execute(sql_text("SELECT 1"))
    except Exception:
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "ok", "database": "connected"}


@app.post("/quote/spot", tags=["Internal development"])
def quote_spot(request: SpotQuoteRequest, tenant_id: UUID = Depends(local_demo_tenant)):
    if request.tenant_id is not None and request.tenant_id != tenant_id:
        raise HTTPException(403, "Company access does not match configured demo tenant")
    try:
        with session_scope(get_engine(), tenant_id) as session:
            tenant = session.get(Tenant, tenant_id)
            if tenant is None or not tenant.is_active or tenant.slug != "demo-forwarder":
                raise HTTPException(403, "Configured tenant must be the active synthetic demo-forwarder")
            result = price_quote(session, request.to_pricing_request(session, tenant_id), persist=request.persist)
            if result.status != "PRICED":
                status = 409 if result.status in {"AMBIGUOUS_RATE", "AMBIGUOUS_PRICING_RULE"} else 422
                raise HTTPException(status_code=status, detail={"status": result.status, "error": result.error})
            return customer_quote(session, result)
    except HTTPException:
        raise
    except PricingError as error:
        raise HTTPException(status_code=error.http_status, detail={"status": error.code, "error": str(error)}) from None
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid structured pricing request") from None
    except Exception:
        raise HTTPException(status_code=503, detail="Pricing database/service unavailable") from None


@app.post("/parse/spot")
def parse_spot(request: ParseRequest, tenant_id: UUID = Depends(require_parse_llm)):
    text = validate_text(request.text)
    charge_parse(tenant_id, "SPOT_PARSE")  # after validation: a rejected text costs nothing
    try:
        result = parse_spot_rfq(text)
    except Exception:
        raise HTTPException(status_code=502, detail="RFQ parsing service failed") from None
    return {"type": "spot_rfq", "result": result}


@app.post("/parse/tender")
def parse_tender(request: ParseRequest, tenant_id: UUID = Depends(require_parse_llm)):
    text = validate_text(request.text)
    charge_parse(tenant_id, "TENDER_PARSE")
    try:
        result = parse_freight_tender(text)
    except Exception:
        raise HTTPException(status_code=502, detail="Tender parsing service failed") from None
    return {"type": "freight_tender", "result": result}
