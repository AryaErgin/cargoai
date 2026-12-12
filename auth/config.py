"""Pilot login configuration. Lifetimes and limits are module constants, not environment flags."""
import os


class AuthConfigError(RuntimeError):
    pass


def password_login_enabled() -> bool:
    """`CARGOAI_PASSWORD_LOGIN`: 0/unset (default) or 1; anything else fails closed at startup."""
    value = os.environ.get("CARGOAI_PASSWORD_LOGIN", "0")
    if value not in ("0", "1", ""):
        raise AuthConfigError("CARGOAI_PASSWORD_LOGIN must be 0 or 1")
    return value == "1"
