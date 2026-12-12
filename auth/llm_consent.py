"""Tenant LLM consent texts (plan Q1). Texts are never edited: a wording change means a new version.

`demo-synthetic-v1` is accepted only for the seeded synthetic demo tenant and is never offered by the CLI.
"""
import hashlib

CONSENT_TEXTS = {
    "llm-consent-v1": (
        "AI extraction consent. When this setting is on, carrier replies, pasted text, PDF text, screenshots and "
        "spreadsheet headers of this company are sent to OpenAI (USA) only to extract fields such as charges, "
        "currencies, validity and transit times. The AI never calculates prices: pricing stays deterministic. "
        "An operator reviews every extracted value before it is used. The setting can be turned off at any time "
        "and takes effect immediately for every new request."
        "\n\n"
        "Yapay zekâ ile veri çıkarma onayı. Bu ayar açıkken bu şirketin taşıyıcı yanıtları, yapıştırılan metinleri, "
        "PDF metinleri, ekran görüntüleri ve tablo başlıkları yalnızca masraf, para birimi, geçerlilik ve transit "
        "süresi gibi alanları çıkarmak için OpenAI'ye (ABD) gönderilir. Yapay zekâ hiçbir zaman fiyat hesaplamaz: "
        "fiyatlama deterministik kalır. Çıkarılan her değer kullanılmadan önce bir operatör tarafından kontrol "
        "edilir. Bu ayar her an kapatılabilir ve kapatma her yeni istek için hemen geçerli olur."),
}
CURRENT_VERSION = "llm-consent-v1"

DEMO_VERSION = "demo-synthetic-v1"
DEMO_TEXT = ("Synthetic demo tenant: only fabricated example data is processed, so LLM use is enabled by the seed. "
             "No real company data may be entered into the demo tenant.")


def text_sha256(version: str) -> str:
    """Hex SHA-256 of the exact consent text of `version` (UTF-8)."""
    text = DEMO_TEXT if version == DEMO_VERSION else CONSENT_TEXTS[version]
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- host CLI operations (python -m auth.cli llm-status / llm-enable / llm-disable) ---------------------------
# Imported late: the repository imports the texts above.

class ConsentRefused(Exception):
    """The requested change would not change anything (already enabled with this version)."""


def status(session, tenant_id) -> dict:
    """Host-only view, including the admin name; never sent to the browser or a log line."""
    from database.repositories import llm_consent_repository as repo
    latest = repo.latest_consent(session, tenant_id)
    keys = ("channel", "consent_version", "created_at", "admin_name", "admin_title", "evidence_ref", "reason")
    return {"enabled": repo.llm_enabled(session, tenant_id),
            **{key: getattr(latest, key) if latest is not None else None for key in keys}}


def enable(session, tenant_id, *, admin_name, admin_title=None, evidence_ref=None, version=CURRENT_VERSION,
           now=None):
    """Record the tenant admin's consent to `version` (the text shown) under the tenant row lock."""
    from database.repositories import llm_consent_repository as repo
    if version not in CONSENT_TEXTS:
        raise ValueError("Unknown consent version")
    if repo.lock_tenant(session, tenant_id) is None:
        raise LookupError("Tenant not found")
    latest = repo.latest_consent(session, tenant_id)
    if repo.llm_enabled(session, tenant_id) and latest.consent_version == version:
        raise ConsentRefused("LLM use is already enabled for this tenant with this consent version")
    return repo.record_change(session, tenant_id, enabled=True, channel="CLI", admin_name=admin_name,
                              admin_title=admin_title, evidence_ref=evidence_ref, consent_version=version,
                              consent_text_sha256=text_sha256(version), now=now)


def disable(session, tenant_id, *, admin_name, reason=None, now=None):
    """Turn LLM use off at once. Returns None (no row) when it is already off."""
    from database.repositories import llm_consent_repository as repo
    tenant = repo.lock_tenant(session, tenant_id)
    if tenant is None:
        raise LookupError("Tenant not found")
    latest = repo.latest_consent(session, tenant_id)
    if not tenant.llm_usage_enabled and (latest is None or not latest.enabled):
        return None
    # OFF rows record the version in force; the demo version only on the demo tenant (record_change refuses it
    # elsewhere, and turning LLM use off must never fail).
    in_force = latest.consent_version if latest is not None else None
    version = in_force if in_force in CONSENT_TEXTS or (in_force == DEMO_VERSION and repo.is_demo_tenant(tenant)) \
        else CURRENT_VERSION
    return repo.record_change(session, tenant_id, enabled=False, channel="CLI", admin_name=admin_name,
                              reason=reason, consent_version=version, consent_text_sha256=text_sha256(version),
                              now=now)
