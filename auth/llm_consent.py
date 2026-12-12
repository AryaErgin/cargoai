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
