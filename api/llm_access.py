"""Early (route) LLM gate for operator routes (plan Q1). UX and defence in depth only: the binding check is
`sourcing.llm_budget.charge_llm_call`, which runs before every provider call even when a factory is overridden.

The provider factories ask `llm_allowed` and return a refusing sentinel (or no mapper) when LLM use is OFF, so
no OpenAI client is ever constructed for an OFF tenant. 409, never 403: the frontend reads 403 as "operator mode
disabled".
"""
from uuid import UUID

from fastapi import Depends, HTTPException

from api.access import internal_operator_access
from database.repositories import llm_consent_repository
from database.session import session_scope
from sourcing.llm_budget import LLM_DISABLED_MESSAGE, LlmDisabled

LLM_DISABLED_DETAIL = {"status": LlmDisabled.code, "error": LLM_DISABLED_MESSAGE, "metadata": {}}


def tenant_llm_enabled(tenant_id: UUID) -> bool:
    """Effective consent of one tenant in its own short transaction; any failure counts as OFF."""
    from api import internal_sourcing  # late: internal_sourcing imports this module
    try:
        with session_scope(internal_sourcing.get_engine(), tenant_id) as session:
            return llm_consent_repository.llm_enabled(session, tenant_id)
    except Exception:
        return False


def llm_allowed(tenant_id: UUID = Depends(internal_operator_access)) -> bool:
    return tenant_llm_enabled(tenant_id)


def require_llm(allowed: bool = Depends(llm_allowed)) -> None:
    if not allowed:
        raise HTTPException(409, LLM_DISABLED_DETAIL)


class DisabledProvider:
    """Stands in for every LLM provider while the tenant's LLM use is OFF; each call refuses."""
    model = "disabled"

    def _refuse(self, *args, **kwargs):
        raise LlmDisabled(LLM_DISABLED_MESSAGE)

    extract = map_columns = transcribe = _refuse
