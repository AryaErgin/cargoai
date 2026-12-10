import re

from sqlalchemy import select

from database.models import Tenant
from database.repositories._scoped import require_tenant
from database.repositories.supplier_repository import normalize_email


def create_tenant(session, *, name, slug, default_currency="EUR", timezone=None):
    if not name.strip() or not slug.strip():
        raise ValueError("Tenant name and slug must not be empty")
    row = Tenant(name=name, slug=slug, default_currency=default_currency, timezone=timezone)
    session.add(row)
    session.flush()
    return row


def get_tenant(session, tenant_id):
    return session.scalar(select(Tenant).where(Tenant.id == require_tenant(tenant_id)))


_PHONE = re.compile(r"^\+?[0-9][0-9 ()./-]{4,38}$")


def _sender_text(value, label, max_length, *, strict=False):
    """Single-line text. Strict fields (e-mail, phone) reject control characters instead of collapsing them."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    if strict and any(not ch.isprintable() for ch in value):
        raise ValueError(f"{label} must be a single line without control characters")
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    if len(text) > max_length:
        raise ValueError(f"{label} must be at most {max_length} characters")
    return text or None


def set_rfq_sender(session, tenant_id, *, name=None, email=None, phone=None):
    """Replace the tenant's RFQ signature profile; None/blank clears a field."""
    tenant = get_tenant(session, tenant_id)
    if tenant is None:
        raise LookupError("Tenant not found")
    name = _sender_text(name, "Sender name", 255)
    email = _sender_text(email, "Sender email", 320, strict=True)
    phone = _sender_text(phone, "Sender phone", 40, strict=True)
    if name is not None and "---" in name:
        raise ValueError("Sender name must not contain '---' (reserved for the RFQ reference marker)")
    if email is not None:
        email = normalize_email(email)
    if phone is not None and not _PHONE.fullmatch(phone):
        raise ValueError("Sender phone may contain only digits, spaces, + ( ) . / -")
    tenant.rfq_sender_name, tenant.rfq_sender_email, tenant.rfq_sender_phone = name, email, phone
    session.flush()
    return rfq_sender(tenant)


def rfq_sender(tenant):
    return {"name": tenant.rfq_sender_name, "email": tenant.rfq_sender_email, "phone": tenant.rfq_sender_phone}


CUSTOMER_ROLES = ("BUYER", "SELLER", "UNKNOWN")


def set_default_customer_role(session, tenant_id, role):
    """Tenant-wide default for new sourcing requests (BUYER/SELLER/UNKNOWN)."""
    tenant = get_tenant(session, tenant_id)
    if tenant is None:
        raise LookupError("Tenant not found")
    role = role.strip().upper() if isinstance(role, str) else role
    if role not in CUSTOMER_ROLES:
        raise ValueError(f"Default customer role must be one of {', '.join(CUSTOMER_ROLES)}")
    tenant.default_customer_role = role
    session.flush()
    return tenant_defaults(tenant)


def tenant_defaults(tenant):
    return {"tenant_type": tenant.tenant_type, "default_customer_role": tenant.default_customer_role}
