"""Pilot email + password login routes (`CARGOAI_PASSWORD_LOGIN=1`). Fails closed in every other mode.

Response bodies never contain the token, its hash or the reason for a failed login.
"""
from datetime import datetime, timezone
import json

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from api import internal_sourcing as internal
from auth import config, service
from auth.passwords import MAX_EMAIL_LENGTH, MAX_PASSWORD_LENGTH

router = APIRouter(prefix="/auth", tags=["Pilot login"])
MAX_LOGIN_BODY_BYTES = 4096
INVALID_LOGIN = "Invalid email or password"
THROTTLED = "Too many attempts. Try again later."


class AuthStatusError(Exception):
    """Rendered as `{"status": ...}` (not FastAPI's `{"detail": ...}`) by the handler in `api.main`."""

    def __init__(self, status_code: int, status: str):
        super().__init__(status)
        self.status_code = status_code
        self.status = status


async def auth_status_handler(_request, error: AuthStatusError):
    return JSONResponse(status_code=error.status_code, content={"status": error.status})


def login_required():
    return AuthStatusError(401, "LOGIN_REQUIRED")


def pilot_mode() -> bool:
    """Password login is live only with its flag and without demo flags (startup also enforces this)."""
    return config.password_login_enabled() and not config.demo_flags_set()


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=1, max_length=MAX_EMAIL_LENGTH)
    password: SecretStr = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


def _user(email, role, tenant_name):
    return {"email": email, "role": role, "tenant_name": tenant_name}


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _set_cookie(response: Response, token: str, expires_at: datetime):
    max_age = max(0, int((expires_at - datetime.now(timezone.utc)).total_seconds()))
    # __Host- prefix: Secure, Path=/ and no Domain are mandatory for the browser to accept it.
    response.set_cookie(config.COOKIE_NAME, token, max_age=max_age, path="/", secure=True, httponly=True,
                        samesite="strict")


def _clear_cookie(response: Response):
    response.delete_cookie(config.COOKIE_NAME, path="/", secure=True, httponly=True, samesite="strict")


@router.post("/login")
async def login(request: Request):
    if not pilot_mode():
        raise AuthStatusError(403, "PASSWORD_LOGIN_DISABLED")
    # Parsed by hand so a 422 never echoes the submitted password (FastAPI's default includes `input`).
    raw = await internal.bounded_body(request, MAX_LOGIN_BODY_BYTES)
    try:
        body = LoginBody.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        raise HTTPException(422, "Invalid login request") from None
    client_ip = request.client.host if request.client else "unknown"
    try:
        result = await run_in_threadpool(service.login, internal.get_engine(), body.email,
                                         body.password.get_secret_value(), client_ip=client_ip,
                                         old_token=request.cookies.get(config.COOKIE_NAME))
    except service.InvalidCredentials:
        raise HTTPException(401, INVALID_LOGIN) from None
    except service.LoginThrottled:
        raise HTTPException(429, THROTTLED) from None
    except Exception:
        raise HTTPException(503, "Login service unavailable") from None
    response = JSONResponse({"user": _user(result.email, result.role, result.tenant_name),
                             "expires_at": _iso(result.expires_at)})
    _set_cookie(response, result.token, result.expires_at)
    return response


@router.post("/logout", status_code=204)
def logout(request: Request):
    token = request.cookies.get(config.COOKIE_NAME)
    if token and pilot_mode():
        try:
            service.logout(internal.get_engine(), token)
        except Exception:
            raise HTTPException(503, "Login service unavailable") from None
    response = Response(status_code=204)
    _clear_cookie(response)
    return response


@router.get("/session")
def session(request: Request):
    if not pilot_mode():
        return {"mode": "local", "user": None}
    try:
        info = service.resolve_session(internal.get_engine(), request.cookies.get(config.COOKIE_NAME), touch=False)
    except service.SessionRejected:
        raise login_required() from None
    except Exception:
        raise HTTPException(503, "Login service unavailable") from None
    if not info.tenant_active:
        raise login_required()
    return {"mode": "password", "user": _user(info.email, info.role, info.tenant_name),
            "idle_expires_at": _iso(info.idle_expires_at), "expires_at": _iso(info.expires_at)}
