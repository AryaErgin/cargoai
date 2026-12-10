"""Environment configuration for carrier sourcing; invalid values fail closed."""
import os
import re

from sourcing.exceptions import SourcingConfigurationError

DEFAULT_MAX_CARRIERS = 5
DEFAULT_RESPONSE_HOURS = 48
DEFAULT_MESSAGE_DOMAIN = "cargoai.invalid"
_DOMAIN = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def _bounded_int(name, default, minimum, maximum):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not raw.isdigit() or not minimum <= int(raw) <= maximum:
        raise SourcingConfigurationError(f"{name} must be a whole number between {minimum} and {maximum}")
    return int(raw)


def max_carriers():
    return _bounded_int("CARGOAI_RFQ_MAX_CARRIERS", DEFAULT_MAX_CARRIERS, 1, DEFAULT_MAX_CARRIERS)


def response_hours():
    return _bounded_int("CARGOAI_RFQ_RESPONSE_HOURS", DEFAULT_RESPONSE_HOURS, 1, 720)


def reminder_expiry_days():
    return _bounded_int("CARGOAI_REMINDER_EXPIRY_DAYS", 7, 1, 60)


def carrier_reply_model():
    value = os.getenv("CARGOAI_CARRIER_REPLY_MODEL", "gpt-6-luna").strip()
    if not value or len(value) > 100:
        raise SourcingConfigurationError("CARGOAI_CARRIER_REPLY_MODEL must be a nonempty model ID of at most 100 characters")
    return value


def carrier_reply_timeout():
    return _bounded_int("CARGOAI_CARRIER_REPLY_TIMEOUT_SECONDS", 30, 5, 120)


def max_extractions():
    return _bounded_int("CARGOAI_CARRIER_REPLY_MAX_EXTRACTIONS", 3, 1, 10)


def message_domain():
    domain = os.environ.get("CARGOAI_RFQ_MESSAGE_DOMAIN", "").strip().lower() or DEFAULT_MESSAGE_DOMAIN
    if not _DOMAIN.match(domain):
        raise SourcingConfigurationError("CARGOAI_RFQ_MESSAGE_DOMAIN must be a plain DNS domain")
    return domain


def tariff_change_ack_pct():
    """Inland tariff rows changing by more than this percentage need an operator ACK (plan 4.1 #5)."""
    return _bounded_int("CARGOAI_TARIFF_CHANGE_ACK_PCT", 15, 1, 100)


def inland_tariff_max_rows():
    return _bounded_int("CARGOAI_INLAND_TARIFF_MAX_ROWS", 20000, 1, 100000)
