"""Pilot login configuration. Lifetimes and limits are module constants, not environment flags."""
from datetime import timedelta
import os
import re


class AuthConfigError(RuntimeError):
    pass


def password_login_enabled() -> bool:
    """`CARGOAI_PASSWORD_LOGIN`: 0/unset (default) or 1; anything else fails closed at startup."""
    value = os.environ.get("CARGOAI_PASSWORD_LOGIN", "0")
    if value not in ("0", "1", ""):
        raise AuthConfigError("CARGOAI_PASSWORD_LOGIN must be 0 or 1")
    return value == "1"


# Sessions (plan section 5; Q9 decided 2026-12-12: these values accepted).
IDLE_LIFETIME = timedelta(hours=2)
ABSOLUTE_LIFETIME = timedelta(hours=12)
LAST_SEEN_RESOLUTION = timedelta(seconds=60)
SESSION_PURGE_AFTER = timedelta(days=7)
COOKIE_NAME = "__Host-cargoai_session"

# Attempt limiting (Q7 decided 2026-12-12: these values accepted). Email failures are stored (hashed); IP failures
# live only in process memory.
ATTEMPT_WINDOW = timedelta(minutes=15)
EMAIL_FAILURE_LIMIT = 5
IP_FAILURE_LIMIT = 30
ATTEMPT_RETENTION = timedelta(hours=24)

DEMO_FLAGS = ("CARGOAI_LOCAL_DEMO", "CARGOAI_LOCAL_INTERNAL_OPERATOR")
LOCAL_HTTP_ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000")
_ORIGIN = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$")


def demo_flags_set() -> list[str]:
    return [name for name in DEMO_FLAGS if os.environ.get(name) == "1"]


def frontend_origin() -> str:
    return os.environ.get("CARGOAI_FRONTEND_ORIGIN", "http://localhost:3000")


def validate_frontend_origin(origin: str, *, pilot: bool) -> str:
    """Exactly one origin (scheme://host[:port]); never `*`. Pilot mode needs https except local dev."""
    if origin == "*" or "," in origin or any(ch.isspace() for ch in origin) or not _ORIGIN.match(origin):
        raise AuthConfigError("CARGOAI_FRONTEND_ORIGIN must be exactly one origin such as https://pilot.example")
    if origin != origin.lower():
        # Browsers send lowercase origins; an uppercase setting would reject every login with ORIGIN_REJECTED.
        raise AuthConfigError("CARGOAI_FRONTEND_ORIGIN must be lowercase, e.g. https://pilot.example")
    if pilot and not origin.startswith("https://") and origin not in LOCAL_HTTP_ORIGINS:
        raise AuthConfigError("Password login requires an https CARGOAI_FRONTEND_ORIGIN "
                              "(http only for localhost:3000 / 127.0.0.1:3000)")
    return origin


def check_startup() -> str:
    """API startup guards; returns the validated frontend origin. Raises AuthConfigError on misconfiguration."""
    pilot = password_login_enabled()
    if pilot and demo_flags_set():
        raise AuthConfigError("CARGOAI_PASSWORD_LOGIN=1 cannot be combined with " + " / ".join(demo_flags_set())
                              + "; pilot login and the local demo are mutually exclusive")
    # Password login runs together with pilot RLS (Q8 decided 2026-12-12: the auth tables have their own RLS
    # category). Startup opens no database connection: a pilot database whose policy set or grants are stale
    # (e.g. `alembic upgrade head` without rerunning `python -m database.pilot_rls ... --apply`) makes EVERY
    # transaction fail closed ("incomplete" / unsafe role), so the whole API answers 503, not only login, until
    # provisioning is rerun. `database.pilot_rls` logs the re-provision step on each refused transaction.
    return validate_frontend_origin(frontend_origin(), pilot=pilot)
