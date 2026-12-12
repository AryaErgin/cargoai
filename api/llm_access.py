"""Early (route) LLM gate for operator routes (plan Q1). UX and defence in depth only: the binding check is
`sourcing.llm_budget.charge_llm_call`, which runs before every provider call even when a factory is overridden.

The provider factories ask `llm_allowed` and return a refusing sentinel (or no mapper) when LLM use is OFF, so
no OpenAI client is ever constructed for an OFF tenant. 409, never 403: the frontend reads 403 as "operator mode
disabled".
"""
from uuid import UUID

from fastapi import Depends, HTTPException, Request

from api.access import internal_operator_access, local_demo_tenant, session_tenant
from database.repositories import llm_consent_repository
from database.session import session_scope
from sourcing.llm_budget import LLM_DISABLED_MESSAGE, LlmDisabled

LLM_DISABLED_DETAIL = {"status": LlmDisabled.code, "error": LLM_DISABLED_MESSAGE, "metadata": {}}


CONSENT_UNAVAILABLE = "Sourcing database/service unavailable"


def tenant_llm_enabled(tenant_id: UUID) -> bool:
    """Effective consent of one tenant in its own short transaction. Fails closed: a database or pilot isolation
    error never allows an LLM call; it answers 503 (like other routes) instead of a misleading 409 LLM_DISABLED."""
    from api import internal_sourcing  # late: internal_sourcing imports this module
    try:
        with session_scope(internal_sourcing.get_engine(), tenant_id) as session:
            return llm_consent_repository.llm_enabled_or_raise(session, tenant_id)
    except Exception:
        raise HTTPException(503, CONSENT_UNAVAILABLE) from None


def llm_allowed(tenant_id: UUID = Depends(internal_operator_access)) -> bool:
    return tenant_llm_enabled(tenant_id)


def require_llm(allowed: bool = Depends(llm_allowed)) -> None:
    if not allowed:
        raise HTTPException(409, LLM_DISABLED_DETAIL)


def parse_tenant(request: Request) -> UUID:
    """Tenant of a `/parse/*` call: the pilot session in pilot mode (never the env tenant), otherwise the
    local demo (loopback + CARGOAI_LOCAL_DEMO=1)."""
    from auth.config import password_login_enabled
    if password_login_enabled():
        return session_tenant(request)
    return local_demo_tenant(request)


def require_parse_llm(tenant_id: UUID = Depends(parse_tenant)) -> UUID:
    """`require_llm` for `/parse/*`, keyed on `parse_tenant`. Returns the tenant for the budget charge."""
    if not tenant_llm_enabled(tenant_id):
        raise HTTPException(409, LLM_DISABLED_DETAIL)
    return tenant_id


def charge_parse(tenant_id: UUID, purpose: str) -> None:
    """One metered call for a `/parse/*` request, in its own transaction under the tenant lock (central gate)."""
    from api import internal_sourcing
    from sourcing.exceptions import SourcingError
    from sourcing.llm_budget import charge_llm_call
    try:
        with session_scope(internal_sourcing.get_engine(), tenant_id) as session:
            charge_llm_call(session, tenant_id, purpose, "API")
    except SourcingError as error:
        raise HTTPException(error.http_status, {"status": error.code, "error": str(error),
                                                "metadata": error.metadata}) from None
    except Exception:
        raise HTTPException(503, "LLM budget service unavailable") from None


class DisabledProvider:
    """Stands in for every LLM provider while the tenant's LLM use is OFF; each call refuses."""
    model = "disabled"

    def _refuse(self, *args, **kwargs):
        raise LlmDisabled(LLM_DISABLED_MESSAGE)

    extract = map_columns = transcribe = _refuse
