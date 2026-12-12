"""Pilot login audit events: one compact JSON line each, same style as `api/request_logging.py`.

Only allow-listed fields with ids and fixed codes are written. Never logged: password, token, token hash,
cookie, raw email, IP address, user agent. Not persisted in the database (open question Q12).
`llm_enabled` / `llm_disabled` (plan Q1) carry only the tenant id: never the consenting admin's name or title.
"""
import json
import logging
from uuid import UUID

logger = logging.getLogger("uvicorn.error.cargoai.auth")

EVENTS = frozenset({"login_succeeded", "login_failed", "login_throttled", "logout", "session_rejected",
                    "user_created", "user_disabled", "user_enabled", "password_reset", "sessions_revoked",
                    "user_unlocked", "llm_enabled", "llm_disabled"})
REASONS = frozenset({"BAD_CREDENTIALS", "USER_INACTIVE", "TENANT_INACTIVE", "EMAIL", "IP", "EXPIRED_IDLE",
                     "EXPIRED_ABSOLUTE", "REVOKED", "UNKNOWN"})


def _id(value):
    if value is None:
        return None
    if not isinstance(value, UUID):
        raise TypeError("audit ids must be UUIDs")
    return str(value)


def emit(event: str, *, user_id: UUID | None = None, tenant_id: UUID | None = None, reason: str | None = None,
         session_id: UUID | None = None) -> None:
    if event not in EVENTS:
        raise ValueError("unknown audit event")
    if reason is not None and reason not in REASONS:
        raise ValueError("unknown audit reason")
    logger.info(json.dumps({"event": event, "user_id": _id(user_id), "tenant_id": _id(tenant_id), "reason": reason,
                            "session_id": _id(session_id)}, separators=(",", ":")))
