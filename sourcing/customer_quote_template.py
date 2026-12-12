"""Deterministic bilingual quotation layouts containing only customer-facing prices."""
from decimal import Decimal, localcontext
import re
import unicodedata

from pricing.charge_scope import single_line
from pricing.money import PRECISION, money
from sourcing.exceptions import SourcingConflict

LABELS = {
    "en": {"FREIGHT": "Ocean freight", "ORIGIN": "Origin local charges", "DESTINATION": "Destination local charges",
           "PICKUP": "Pickup / pre-carriage", "DELIVERY": "On-carriage"},
    "tr": {"FREIGHT": "Deniz navlunu", "ORIGIN": "Çıkış lokal masrafları", "DESTINATION": "Varış lokal masrafları",
           "PICKUP": "Ön taşıma", "DELIVERY": "Teslimat"},
}
ORDER = ("FREIGHT", "PICKUP", "ORIGIN", "DESTINATION", "DELIVERY")
ITEMS = {"OCEAN_FREIGHT": ("Ocean freight", "Deniz navlunu"), "BAF": ("Bunker adjustment", "Yakıt farkı"),
         "GRI": ("General rate increase", "Genel navlun artışı"), "ORIGIN_THC": ("Origin terminal handling", "Çıkış terminal hizmeti"),
         "DESTINATION_THC": ("Destination terminal handling", "Varış terminal hizmeti"),
         "DOCUMENTATION": ("Documentation", "Belgelendirme"), "DELIVERY_ORDER": ("Delivery order", "Ordino"),
         "ISPS": ("Port security", "Liman güvenliği"), "ENS": ("Entry summary declaration", "Giriş özet beyanı"),
         "EXPORT_CUSTOMS_CLEARANCE": ("Export customs clearance", "İhracat gümrükleme"),
         "INLAND_HAULAGE": ("Inland haulage", "İç taşıma")}


def _fold(value):
    return unicodedata.normalize("NFKC", value).casefold()


def _money_pattern(value):
    # The same amount may use either decimal mark and any common thousands grouping.
    text = format(Decimal(value).normalize(), "f")
    integer, _, fraction = text.partition(".")
    groups = []
    while integer:
        groups.insert(0, integer[-3:])
        integer = integer[:-3]
    grouped = r"(?:[.,'’\u00a0\u202f ])?".join(groups)
    tail = r"[.,]" + fraction + "0*" if fraction else r"(?:[.,]0+)?"
    return re.compile(r"(?<![\d.,])" + grouped + tail + r"(?!\d|[.,]\d)")


def assert_customer_safe(draft, forbidden):
    """Inspect every untrusted text field and the rendered message before persistence."""
    text = _fold(draft)
    names = [name for name in forbidden.get("names", ()) if name and name.strip()]
    bad_text = "cai-rfq-" in text or any(
        re.search(r"(?<!\w)" + re.escape(_fold(name)) + r"(?!\w)", text) for name in names)
    if bad_text or any(_money_pattern(value).search(text) for value in forbidden.get("amounts", ())):
        error = SourcingConflict("Draft contains information reserved for the operator")
        error.code = "CUSTOMER_DRAFT_LEAK"
        raise error


# Carrier contact details in free text: e-mail, web address, phone numbers in common national and
# international layouts (at least ten digits, optionally separated by spaces, dots, dashes or brackets).
_CONTACT = re.compile(r"[\w.+%-]+@[\w-]+(?:\.[\w-]+)+"
                      r"|\b(?:https?://|www\.)\S+"
                      r"|\+\s*\d(?:[\s().-]*\d){6,}"
                      r"|(?<![\d.,])\(?\d(?:[\s().-]{0,2}\d){9,}(?![\d]|[.,]\d)", re.I)
_DATE = re.compile(r"(?<!\d)(?:\d{4}[./-]\d{1,2}[./-]\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4})(?!\d)")


def assert_no_contact_details(text):
    """Carrier-written text shown to a customer may not carry anyone's e-mail, phone or web address."""
    if text and _CONTACT.search(_DATE.sub(" ", unicodedata.normalize("NFKC", text))):
        error = SourcingConflict("Free time text contains contact details; rewrite it before drafting")
        error.code = "CUSTOMER_DRAFT_CONTACT_DETAILS"
        raise error


def _allocated(parts, sell):
    total = sum((amount for _, amount in parts), Decimal(0))
    if not total:
        return []
    # Round cumulative shares, so individual lines are nonnegative and sum exactly to the sell total.
    allocated, running, rows = Decimal(0), Decimal(0), []
    with localcontext() as context:
        context.prec = PRECISION
        for label, cost in parts:
            running += cost
            cumulative = money(sell * running / total)
            rows.append((label, cumulative - allocated))
            allocated = cumulative
    return rows


def render_customer_draft(language, presentation, result, included, excluded, items, valid_to, transit, free_time, signature):
    en = language == "en"
    labels = LABELS[language]
    lane = f"{single_line(result.origin)} → {single_line(result.destination)}"
    subject = ("Freight quotation" if en else "Navlun teklifi") + " | " + lane
    body = ["Dear customer," if en else "Sayın müşterimiz,", "", lane, f"{result.equipment} × {result.container_count}",
            ("Total" if en else "Toplam") + f": {result.sell_total:.2f} {result.currency}"]
    if presentation == "GROUPED":
        groups = [(labels[leg], sum((cost for _, component, cost in items if component == leg), Decimal(0)))
                  for leg in ORDER if leg in included]
        body.extend(f"{label}: {amount:.2f} {result.currency}" for label, amount in _allocated(groups, result.sell_total))
    elif presentation == "ITEMIZED":
        parts = [(ITEMS[code][0 if en else 1], cost) for code, _, cost in items]
        body.extend(f"{label}: {amount:.2f} {result.currency}" for label, amount in _allocated(parts, result.sell_total))
    body.append(("Included: " if en else "Dahil: ") + ", ".join(labels[leg].lower() for leg in ORDER if leg in included))
    body.extend(("Excluded: " if en else "Hariç: ") + labels[leg].lower() for leg in ORDER if leg in excluded)
    body.append(("Valid until: " if en else "Geçerlilik sonu: ") + valid_to.isoformat())
    low, high = transit
    if low is not None or high is not None:
        if low == high:
            duration = str(low)
        elif low is None:
            duration = ("up to " if en else "en fazla ") + str(high)
        elif high is None:
            duration = ("at least " if en else "en az ") + str(low)
        else:
            duration = f"{low}–{high}"
        body.append(("Transit: " if en else "Transit süresi: ") + duration + (" days" if en else " gün"))
    if free_time:
        body.append(("Free time: " if en else "Serbest süre: ") + single_line(free_time))
    body.extend(["", "Kind regards," if en else "Saygılarımızla,", *filter(None, map(single_line, signature))])
    return subject, "\n".join(body)


# Door-to-door layout (plan B.4/T-B11): groups in transport order; customs duties and taxes are always excluded.
D2D_ORDER = ("PICKUP", "ORIGIN", "FREIGHT", "DESTINATION", "DELIVERY")
D2D_LABELS = {
    "en": {"PICKUP": "Pre-carriage", "ORIGIN": "Origin charges", "ORIGIN_CLEARANCE": "Origin charges (incl. export customs clearance)",
           "EXPORT_CUSTOMS_CLEARANCE": "Export customs clearance",
           "FREIGHT": "Ocean freight", "DESTINATION": "Destination charges", "DELIVERY": "On-carriage",
           "DUTIES_AND_TAXES": "Customs duties and taxes"},
    "tr": {"PICKUP": "Ön taşıma", "ORIGIN": "Çıkış masrafları", "ORIGIN_CLEARANCE": "Çıkış masrafları (gümrükleme dahil)",
           "EXPORT_CUSTOMS_CLEARANCE": "İhracat gümrüklemesi", "FREIGHT": "Navlun",
           "DESTINATION": "Varış masrafları", "DELIVERY": "Teslimat", "DUTIES_AND_TAXES": "Gümrük vergi ve harçları"},
}
VAT_NOTE = {"en": "Inland haulage and customs service fees exclude VAT.",
            "tr": "İç nakliye ve gümrükleme hizmet ücretlerine KDV dahil değildir (KDV hariç)."}


def render_d2d_draft(language, presentation, lane, total, currency, sell_by_group, item_parts, excluded, valid_to,
                     vat_note, signature, *, clearance_included):
    """`sell_by_group` is the stored per-group sell split; `item_parts` are (charge code, buy cost) for ITEMIZED.

    Origin charges claim "incl. export customs clearance" only when a clearance line is priced; otherwise the
    clearance is listed as excluded so the customer is never promised a service that is not in the price."""
    en = language == "en"
    labels = dict(D2D_LABELS[language])
    if "ORIGIN" in sell_by_group:
        if clearance_included:
            labels["ORIGIN"] = labels["ORIGIN_CLEARANCE"]
        else:
            excluded = [*excluded, "EXPORT_CUSTOMS_CLEARANCE"]
    subject = ("Door-to-door quotation" if en else "Kapıdan kapıya teklif") + " | " + lane
    body = ["Dear customer," if en else "Sayın müşterimiz,", "", lane,
            ("Total" if en else "Toplam") + f": {total:.2f} {currency}"]
    if presentation == "GROUPED":
        body.extend(f"{labels[leg]}: {sell_by_group[leg]:.2f} {currency}" for leg in D2D_ORDER if leg in sell_by_group)
    elif presentation == "ITEMIZED":
        parts = [(ITEMS[code][0 if en else 1] if code in ITEMS else ("Other charges" if en else "Diğer masraflar"), cost)
                 for code, cost in item_parts]
        body.extend(f"{label}: {amount:.2f} {currency}" for label, amount in _allocated(parts, total))
    body.append(("Included: " if en else "Dahil: ") + ", ".join(labels[leg] for leg in D2D_ORDER if leg in sell_by_group))
    body.extend(("Excluded: " if en else "Hariç: ") + labels[item]
                for item in (*D2D_ORDER, "EXPORT_CUSTOMS_CLEARANCE", "DUTIES_AND_TAXES") if item in excluded)
    if vat_note:
        body.append(VAT_NOTE[language])
    if valid_to is not None:
        body.append(("Valid until: " if en else "Geçerlilik sonu: ") + valid_to.isoformat())
    body.extend(["", "Kind regards," if en else "Saygılarımızla,", *filter(None, map(single_line, signature))])
    return subject, "\n".join(body)
