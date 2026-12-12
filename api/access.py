"""Fail-closed operator access: the local demo (loopback + env tenant) or, with CARGOAI_PASSWORD_LOGIN=1,
the pilot session cookie. Only one path is ever live; pilot mode never falls back to the env tenant."""
import os
from uuid import UUID

from fastapi import HTTPException, Request


class AuthStatusError(Exception):
    """Rendered as `{"status": ...}` (not FastAPI's `{"detail": ...}`) by the handler in `api.main`."""

    def __init__(self, status_code: int, status: str):
        super().__init__(status)
        self.status_code = status_code
        self.status = status


def _require_loopback(request: Request, *, purpose: str):
    # Reject public hosts and reverse proxies, even when their peer is loopback.
    if (request.client is None or request.client.host not in {"127.0.0.1", "::1"}
            or request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or any(key.lower().startswith("x-forwarded-") or key.lower() == "forwarded"
                   for key in request.headers)):
        raise HTTPException(403, f"{purpose} is available only on loopback without a proxy")
    origin = request.headers.get("origin")
    if origin and origin not in {"http://localhost:3000", "http://127.0.0.1:3000"}:
        raise HTTPException(403, f"{purpose} requires a local frontend")


def _configured_tenant():
    try:
        return UUID(os.environ["CARGOAI_DEMO_TENANT_ID"])
    except (KeyError, ValueError):
        raise HTTPException(503, "Configure CARGOAI_DEMO_TENANT_ID from database.seed") from None


def local_demo_tenant(request: Request) -> UUID:
    if os.environ.get("CARGOAI_LOCAL_DEMO") != "1":
        raise HTTPException(403, "Pricing disabled: authenticated company access is not implemented")
    _require_loopback(request, purpose="Demo pricing")
    return _configured_tenant()


def internal_access():
    # No internal identity/role exists yet. Supplier economics must remain private.
    raise HTTPException(403, "Rate administration requires authenticated internal company access")


def session_tenant(request: Request) -> UUID:
    """Pilot session cookie -> tenant id (401 LOGIN_REQUIRED, 403 inactive company, 503 unavailable)."""
    from api import internal_sourcing
    from auth import config, service
    if config.demo_flags_set():  # startup forbids this combination; fail closed if it happens anyway
        raise HTTPException(403, "Carrier sourcing review requires internal operator access")
    try:
        info = service.resolve_session(internal_sourcing.get_engine(), request.cookies.get(config.COOKIE_NAME))
    except service.SessionRejected:
        raise AuthStatusError(401, "LOGIN_REQUIRED") from None
    except Exception:
        raise HTTPException(503, "Login service unavailable") from None
    if not info.tenant_active:
        raise HTTPException(403, "Company access is disabled")
    request.state.cargoai_user_id = info.user_id
    return info.tenant_id


def internal_operator_access(request: Request = None) -> UUID:
    from auth.config import password_login_enabled
    if password_login_enabled():
        if request is None:
            raise HTTPException(403, "Carrier sourcing review requires internal operator access")
        return session_tenant(request)
    if os.environ.get("CARGOAI_LOCAL_INTERNAL_OPERATOR") != "1" or request is None:
        raise HTTPException(403, "Carrier sourcing review requires internal operator access")
    _require_loopback(request, purpose="Carrier sourcing review")
    return _configured_tenant()
