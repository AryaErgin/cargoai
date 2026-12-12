"""Count provider (LLM) calls: a cap per parsed document and a daily budget per tenant.

This module never calls an LLM. Callers charge one unit immediately before each provider call, inside a
`sourcing.service.command` transaction: it locks the tenant row first, then the quote, like every other
sourcing command. The daily count is read from the append-only `sourcing_events` audit, so every charged call
is also auditable.

It is also the single enforcement point of per-tenant LLM consent (plan Q1): after the tenant lock, a tenant
whose effective consent is OFF gets `LlmDisabled` and no call is charged or made.
"""
from datetime import datetime, time, timezone

from sqlalchemy import func, select

from database.models import SourcingEvent, Tenant
from database.repositories import llm_consent_repository
from sourcing.config import _bounded_int
from sourcing.events import record_event
from sourcing.exceptions import InvalidTransition

ENTITY = "LLM_BUDGET"
ACTION = "LLM_CALL"


class LlmLimitReached(InvalidTransition):
    """The per-document call cap is reached; remaining pages or sheets are skipped with an ACK issue."""
    code = "LLM_CALL_LIMIT_REACHED"


class LlmBudgetExhausted(LlmLimitReached):
    """The tenant's daily provider-call budget is used up."""
    code = "LLM_DAILY_BUDGET_EXHAUSTED"


class LlmDisabled(LlmBudgetExhausted):
    """LLM use is turned off for this tenant (no consent). Subclasses LlmBudgetExhausted so multi-page and
    multi-sheet readers propagate it instead of turning it into a per-page ACK issue."""
    code = "LLM_DISABLED"
    http_status = 409


LLM_DISABLED_MESSAGE = "AI extraction is turned off for this company; enter the details manually"


def max_calls_per_document():
    # An image needs two calls (transcription and extraction), so the cap is never below two.
    return _bounded_int("CARGOAI_LLM_MAX_CALLS_PER_DOCUMENT", 10, 2, 50)


def daily_calls_per_tenant():
    return _bounded_int("CARGOAI_LLM_DAILY_CALLS_PER_TENANT", 500, 1, 100_000)


def _day_start(now=None):
    moment = now or datetime.now(timezone.utc)
    return datetime.combine(moment.astimezone(timezone.utc).date(), time(0), tzinfo=timezone.utc)


def calls_today(session, tenant_id, now=None):
    return session.scalar(select(func.count()).select_from(SourcingEvent).where(
        SourcingEvent.tenant_id == tenant_id, SourcingEvent.entity_type == ENTITY,
        SourcingEvent.action == ACTION, SourcingEvent.created_at >= _day_start(now)))


def charge_llm_call(session, tenant_id, purpose, channel, *, reserve_calls=1):
    """Charge one provider call for today or raise LlmDisabled / LlmBudgetExhausted. Returns the calls left today.

    `reserve_calls` > 1 refuses unless that many calls remain, so a two-step job (image transcription then
    extraction) does not spend the first call when the second could not run."""
    # Serialize concurrent charges of one tenant (already held inside a sourcing command).
    session.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
    # Under the same lock the consent CLI takes: no call starts after an OFF commit.
    if not llm_consent_repository.llm_enabled(session, tenant_id):
        raise LlmDisabled(LLM_DISABLED_MESSAGE)
    limit, used = daily_calls_per_tenant(), calls_today(session, tenant_id)
    if used + reserve_calls > limit:
        raise LlmBudgetExhausted("The daily LLM budget for this tenant is used up; try again tomorrow",
                                 metadata={"limit": limit})
    record_event(session, tenant_id, ENTITY, None, ACTION, channel, details={"purpose": purpose})
    return limit - used - 1


def limit_issue(error, **params):
    return {"code": error.code, "severity": "ACK", "line_id": None, "params": params}
