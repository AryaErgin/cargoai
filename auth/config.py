"""Pilot login configuration. Lifetimes and limits are module constants, not environment flags."""
from datetime import timedelta
import os


class AuthConfigError(RuntimeError):
    pass


def password_login_enabled() -> bool:
    """`CARGOAI_PASSWORD_LOGIN`: 0/unset (default) or 1; anything else fails closed at startup."""
    value = os.environ.get("CARGOAI_PASSWORD_LOGIN", "0")
    if value not in ("0", "1", ""):
        raise AuthConfigError("CARGOAI_PASSWORD_LOGIN must be 0 or 1")
    return value == "1"


# Sessions (plan section 5; Q9 open: confirm or set other values).
IDLE_LIFETIME = timedelta(hours=2)
ABSOLUTE_LIFETIME = timedelta(hours=12)
LAST_SEEN_RESOLUTION = timedelta(seconds=60)
SESSION_PURGE_AFTER = timedelta(days=7)
COOKIE_NAME = "__Host-cargoai_session"

# Attempt limiting (Q7 open). Email failures are stored (hashed); IP failures live only in process memory.
ATTEMPT_WINDOW = timedelta(minutes=15)
EMAIL_FAILURE_LIMIT = 5
IP_FAILURE_LIMIT = 30
ATTEMPT_RETENTION = timedelta(hours=24)
