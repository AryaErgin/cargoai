"""Per-tenant LLM consent state (plan Q1). Deterministic; fails closed.

The effective state is ON only when the tenant is active, `tenants.llm_usage_enabled` is true and the latest
consent row (highest `sequence_no`) is enabled with an accepted consent version. The synthetic demo version
(`demo-synthetic-v1`) and the `SEED` channel count only for the demo tenant (slug `demo-forwarder`). Anything
else is OFF, including a missing tenant, a missing row and a database error. Admin names never leave this
module's callers' host CLI.

The runtime role (pilot RLS) may read only `STATE_COLUMNS` of the consent table: the gate and `current_state`
never select the admin name, title, evidence reference or reason.
"""
import logging
import re
from datetime import datetime

from sqlalchemy import func, select

from auth.llm_consent import CONSENT_TEXTS, DEMO_VERSION
from database.base import utcnow
from database.models import Tenant, TenantLlmConsent
from database.models.llm_consent import CONSENT_CHANNELS
from database.repositories._scoped import require_tenant

logger = logging.getLogger(__name__)

ACCEPTED_VERSIONS = frozenset(CONSENT_TEXTS) | {DEMO_VERSION}
DEMO_TENANT_SLUG = "demo-forwarder"
# The only consent columns the runtime role is granted (database.pilot_rls column-level SELECT).
STATE_COLUMNS = ("tenant_id", "sequence_no", "enabled", "channel", "consent_version", "created_at")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _latest(session, tenant_id):
    """Full latest row (admin name included): host CLI / maintenance role only."""
    return session.scalar(select(TenantLlmConsent).where(TenantLlmConsent.tenant_id == require_tenant(tenant_id))
                          .order_by(TenantLlmConsent.sequence_no.desc()).limit(1))


def _latest_state(session, tenant_id):
    """Latest row restricted to `STATE_COLUMNS` (what the runtime role may read)."""
    columns = [getattr(TenantLlmConsent, name) for name in STATE_COLUMNS]
    return session.execute(select(*columns).where(TenantLlmConsent.tenant_id == require_tenant(tenant_id))
                           .order_by(TenantLlmConsent.sequence_no.desc()).limit(1)).first()


def is_demo_tenant(tenant) -> bool:
    return tenant is not None and getattr(tenant, "slug", None) == DEMO_TENANT_SLUG


def _version_counts(tenant, latest) -> bool:
    """Real consent texts count from the CLI (or the demo seed); the demo version only as the demo tenant's SEED."""
    if latest.channel == "SEED" and not is_demo_tenant(tenant):
        return False
    if latest.consent_version == DEMO_VERSION:
        return latest.channel == "SEED"
    return latest.consent_version in CONSENT_TEXTS and latest.channel in CONSENT_CHANNELS


def _effective(tenant, latest):
    return bool(tenant is not None and tenant.is_active is True and tenant.llm_usage_enabled is True
                and latest is not None and latest.enabled is True and _version_counts(tenant, latest))


def _state(session, tenant_id):
    """(enabled, latest state row); raises on database / isolation errors."""
    tenant = session.execute(select(Tenant.is_active, Tenant.llm_usage_enabled, Tenant.slug)
                             .where(Tenant.id == require_tenant(tenant_id))).first()
    latest = _latest_state(session, tenant_id) if tenant is not None else None
    return _effective(tenant, latest), latest


def llm_enabled_or_raise(session, tenant_id) -> bool:
    """Like `llm_enabled` but lets database / isolation errors propagate (routes map them to 503)."""
    return _state(session, tenant_id)[0]


def llm_enabled(session, tenant_id) -> bool:
    """True only for an explicit, accepted, current consent. Never raises: any error counts as OFF."""
    try:
        return llm_enabled_or_raise(session, tenant_id)
    except Exception as error:  # fail closed; no tenant data in the log line
        logger.warning("LLM consent state unavailable (%s); treating as off", type(error).__name__)
        return False


def current_state(session, tenant_id) -> dict:
    """Browser-safe state: never includes the admin name, title, evidence or reason. Raises on database /
    isolation errors so the settings route answers 503 (the browser treats any non-200 as OFF)."""
    enabled, latest = _state(session, tenant_id)
    return {"enabled": enabled, "changed_at": latest.created_at if latest is not None else None,
            "consent_version": latest.consent_version if latest is not None else None}


def latest_consent(session, tenant_id):
    """Host-only (CLI status): the latest row including the admin name."""
    return _latest(session, tenant_id)


def lock_tenant(session, tenant_id):
    """Lock the tenant row; every LLM charge takes the same lock, so a committed OFF stops later calls."""
    return session.scalar(select(Tenant).where(Tenant.id == require_tenant(tenant_id)).with_for_update())


def _text(value, label, max_length, *, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    if any(not ch.isprintable() for ch in value):
        raise ValueError(f"{label} must be a single line without control characters")
    text = " ".join(value.split())
    if required and not text:
        raise ValueError(f"{label} must not be empty")
    if len(text) > max_length:
        raise ValueError(f"{label} must be at most {max_length} characters")
    return text or None


def consent_fields(*, admin_name, admin_title=None, evidence_ref=None, reason=None) -> dict:
    """Validated, whitespace-collapsed accountability fields (raises ValueError)."""
    return {"admin_name": _text(admin_name, "Admin name", 200, required=True),
            "admin_title": _text(admin_title, "Admin title", 100),
            "evidence_ref": _text(evidence_ref, "Evidence reference", 200),
            "reason": _text(reason, "Reason", 500)}


def record_change(session, tenant_id, *, enabled, channel, admin_name, consent_version, consent_text_sha256,
                  admin_title=None, evidence_ref=None, reason=None, now: datetime | None = None):
    """Append one consent row and mirror it on `tenants.llm_usage_enabled`, under the tenant row lock."""
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    if channel not in CONSENT_CHANNELS:
        raise ValueError("Unknown consent channel")
    if consent_version not in ACCEPTED_VERSIONS:
        raise ValueError("Unknown consent version")
    if not isinstance(consent_text_sha256, str) or not _SHA256.fullmatch(consent_text_sha256):
        raise ValueError("Consent text digest must be 64 lowercase hex characters")
    if consent_version == DEMO_VERSION and enabled and channel != "SEED":
        raise ValueError("The synthetic demo consent version can only be enabled by the demo seed")
    values = consent_fields(admin_name=admin_name, admin_title=admin_title, evidence_ref=evidence_ref, reason=reason)
    tenant = lock_tenant(session, tenant_id)
    if tenant is None:
        raise LookupError("Tenant not found")
    if (consent_version == DEMO_VERSION or channel == "SEED") and not is_demo_tenant(tenant):
        raise ValueError("The synthetic demo consent and the SEED channel are only for the demo tenant")
    sequence_no = (session.scalar(select(func.max(TenantLlmConsent.sequence_no))
                                  .where(TenantLlmConsent.tenant_id == tenant.id)) or 0) + 1
    row = TenantLlmConsent(tenant_id=tenant.id, sequence_no=sequence_no, enabled=enabled, channel=channel,
                           consent_version=consent_version, consent_text_sha256=consent_text_sha256,
                           created_at=now or utcnow(), **values)
    tenant.llm_usage_enabled = enabled
    session.add(row)
    session.flush()
    return row
