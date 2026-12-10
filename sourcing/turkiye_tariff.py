"""Explicit Turkish workbook headers with the same semantics as the supported fixed FCL charges."""
import re
import unicodedata

FIELDS = {
    "YUKLEMELIMANI": "pol_col", "CIKISLIMANI": "pol_col",
    "BOSALTMALIMANI": "pod_col", "VARISLIMANI": "pod_col",
    "DOVIZ": "currency_col", "PARABIRIMI": "currency_col",
    "GECERLILIKBASLANGICI": "valid_from_col", "GECERLILIKBITISI": "valid_to_col",
}
CHARGES = {
    "OTHC": "ORIGIN_THC", "CIKISTHC": "ORIGIN_THC", "CIKISTERMINALELLECLEME": "ORIGIN_THC",
    "IHRACATTHC": "ORIGIN_THC", "DTHC": "DESTINATION_THC", "VARISTHC": "DESTINATION_THC",
    "VARISTERMINALELLECLEME": "DESTINATION_THC", "ITHALATTHC": "DESTINATION_THC",
    "KONSIMENTO": "DOCUMENTATION", "KONSIMENTOUCRETI": "DOCUMENTATION", "ORDINO": "DELIVERY_ORDER",
    "ARDIYE": "OTHER", "KONTEYNERARDIYE": "OTHER", "DBATARTIM": "OTHER",
    "ORDINOUCRETI": "DELIVERY_ORDER", "IHRACATGUMRUKLEME": "EXPORT_CUSTOMS_CLEARANCE",
}


def header_token(value):
    plain = unicodedata.normalize("NFKD", value.upper())
    return re.sub(r"[^A-Z0-9]", "", plain)


def currency_code(text):
    return {"TL": "TRY", "₺": "TRY", "€": "EUR"}.get(text, text)


_TR_BASIS = {"KONTEYNERBASI": "PER_CONTAINER", "PERCONTAINER": "PER_CONTAINER",
             "KONTEYNER": "PER_CONTAINER", "SEVKIYATBASI": "PER_SHIPMENT", "PERSHIPMENT": "PER_SHIPMENT",
             "SEVKIYAT": "PER_SHIPMENT"}


def local_charge(header):
    token = header_token(header)
    if token in CHARGES:
        return CHARGES[token], None
    for suffix, basis in _TR_BASIS.items():
        if token.endswith(suffix) and token[:-len(suffix)] in CHARGES:
            return CHARGES[token[:-len(suffix)]], basis
    return None
