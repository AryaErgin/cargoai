"""Door-to-door customer draft (plan T-B11): TR/EN golden text, leak sentinels, guards."""
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from database.models import CustomerQuotationDraft, Tenant
from sourcing import door_to_door as d2d
from sourcing.customer_drafts import create_d2d_customer_draft
from sourcing.exceptions import InvalidSourcingRequest, InvalidTransition, SourcingConflict, SourcingNotFound
from test_door_to_door_sourcing import _request, _world

pytestmark = pytest.mark.usefixtures("no_network")

SIGNATURE = "Demo Pricing Desk\nDemo Forwarder\npricing@demo-forwarder.example.com\n+00 000 000 0000"
GOLDEN = {
    "tr": ("Kapıdan kapıya teklif | Mersin → Shanghai", """Sayın müşterimiz,

Mersin → Shanghai
Toplam: 4551.46 USD
Ön taşıma: 1008.00 USD
Çıkış masrafları (gümrükleme dahil): 420.00 USD
Navlun: 2688.00 USD
Varış masrafları: 435.46 USD
Dahil: Ön taşıma, Çıkış masrafları (gümrükleme dahil), Navlun, Varış masrafları
Hariç: Teslimat
Hariç: Gümrük vergi ve harçları
İç nakliye ve gümrükleme hizmet ücretlerine KDV dahil değildir (KDV hariç).
Geçerlilik sonu: 2026-11-30

Saygılarımızla,
""" + SIGNATURE),
    "en": ("Door-to-door quotation | Mersin → Shanghai", """Dear customer,

Mersin → Shanghai
Total: 4551.46 USD
Pre-carriage: 1008.00 USD
Origin charges (incl. export customs clearance): 420.00 USD
Ocean freight: 2688.00 USD
Destination charges: 435.46 USD
Included: Pre-carriage, Origin charges (incl. export customs clearance), Ocean freight, Destination charges
Excluded: On-carriage
Excluded: Customs duties and taxes
Inland haulage and customs service fees exclude VAT.
Valid until: 2026-11-30

Kind regards,
""" + SIGNATURE),
}


def _assembled(w):
    _world(w)
    request = _request(w)
    body = {"excluded": ["DELIVERY"]}
    preview = d2d.preview(w.session, w.tenant_id, request.id, body)
    result = d2d.assemble(w.session, w.tenant_id, request.id, {**body, "preview_token": preview["preview_token"],
                                                              "acknowledged_warnings": ["COMPONENT_EXCLUDED"]})
    return request, UUID(result["quote_id"])


@pytest.mark.parametrize("language", ["tr", "en"])
def test_golden_grouped_draft(sourcing_world, language):
    w = sourcing_world
    request, quote_id = _assembled(w)
    draft = create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": str(quote_id), "language": language})
    assert (draft["subject"], draft["body"]) == GOLDEN[language]
    assert draft["excluded_components"] == ["DELIVERY", "DUTIES_AND_TAXES"]
    row = w.session.get(CustomerQuotationDraft, UUID(draft["draft_id"]))
    assert row.draft_kind == "DOOR_TO_DOOR" and row.carrier_quote_id is None and row.quote_id == quote_id
    assert row.template_version == f"customer_quote_d2d_{language}_v1"
    assert row.acknowledged_warnings == ["COMPONENT_EXCLUDED"]
    for secret in ("Trucker A", "900.00", "4063.80", "15000", "2400.00", "gebze"):
        assert secret not in draft["body"].casefold() if secret == "gebze" else secret not in draft["body"]


def test_itemized_and_total_only(sourcing_world):
    w = sourcing_world
    request, quote_id = _assembled(w)
    tenant = w.session.get(Tenant, w.tenant_id)
    tenant.quote_presentation = "ITEMIZED"
    body = create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": str(quote_id), "language": "en"})["body"]
    assert "Inland haulage: 1008.00 USD" in body and "Export customs clearance: 84.00 USD" in body
    tenant.quote_presentation = "TOTAL_ONLY"
    body = create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": str(quote_id), "language": "en"})["body"]
    assert "Pre-carriage:" not in body and "Total: 4551.46 USD" in body


@pytest.mark.parametrize("sentinel", ["Trucker A", "Example Anatolia NVOCC", "Paid 900.00 for haulage",
                                      "Buy 4.063,80"])
def test_leak_sentinels_in_signature_are_caught(sourcing_world, sentinel):
    w = sourcing_world
    request, quote_id = _assembled(w)
    w.session.get(Tenant, w.tenant_id).rfq_sender_name = sentinel
    with pytest.raises(SourcingConflict) as error:
        create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": str(quote_id), "language": "tr"})
    assert error.value.code == "CUSTOMER_DRAFT_LEAK"


def test_repeated_d2d_draft_returns_the_existing_draft(sourcing_world):
    w = sourcing_world
    request, quote_id = _assembled(w)
    payload = {"quote_id": str(quote_id), "language": "tr"}
    first = create_d2d_customer_draft(w.session, w.tenant_id, request.id, payload)
    again = create_d2d_customer_draft(w.session, w.tenant_id, request.id, payload)
    assert (first["existing"], again["existing"]) == (False, True) and again["draft_id"] == first["draft_id"]
    english = create_d2d_customer_draft(w.session, w.tenant_id, request.id, {**payload, "language": "en"})
    assert english["existing"] is False
    drafts = w.session.scalars(select(CustomerQuotationDraft).where(CustomerQuotationDraft.quote_request_id == request.id))
    assert len(list(drafts)) == 2


def test_guards(sourcing_world):
    w = sourcing_world
    request, quote_id = _assembled(w)
    other = w.new_tenant("other-draft")
    with pytest.raises(SourcingNotFound):
        create_d2d_customer_draft(w.session, other, request.id, {"quote_id": str(quote_id), "language": "tr"})
    with pytest.raises(SourcingNotFound):
        create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": str(uuid4()), "language": "tr"})
    with pytest.raises(InvalidSourcingRequest):
        create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": str(quote_id), "language": "de"})
    w.session.get(Tenant, w.tenant_id).inland_fees_vat_display = "INCLUDED"
    with pytest.raises(InvalidTransition):
        create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": str(quote_id), "language": "tr"})


def test_port_to_port_quote_is_refused(sourcing_world):
    w = sourcing_world
    request, quote_id = _assembled(w)
    from database.models import Quote
    w.session.get(Quote, quote_id).quote_kind = "PORT_TO_PORT"
    with pytest.raises(InvalidTransition):
        create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": str(quote_id), "language": "tr"})
    assert not w.session.scalars(select(CustomerQuotationDraft)).all()


def test_origin_without_clearance_lists_it_excluded(sourcing_world):
    w = sourcing_world
    _world(w)
    from database.models import ServiceFee
    for fee in w.session.scalars(select(ServiceFee)):
        fee.is_active = False
    request = _request(w)
    body = {"excluded": ["DELIVERY"]}
    preview = d2d.preview(w.session, w.tenant_id, request.id, body)
    result = d2d.assemble(w.session, w.tenant_id, request.id, {**body, "preview_token": preview["preview_token"],
        "acknowledged_warnings": ["COMPONENT_EXCLUDED", "EXPORT_CLEARANCE_NOT_PRICED"]})
    draft = create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": result["quote_id"], "language": "tr"})
    assert "gümrükleme dahil" not in draft["body"]
    assert "Çıkış masrafları: " in draft["body"] and "Hariç: İhracat gümrüklemesi" in draft["body"]


def test_vat_inclusive_tariff_is_refused(sourcing_world):
    w = sourcing_world
    request, quote_id = _assembled(w)
    from database.models import InlandTariffVersion
    for version in w.session.scalars(select(InlandTariffVersion)):
        version.vat_included = True
    with pytest.raises(InvalidTransition):
        create_d2d_customer_draft(w.session, w.tenant_id, request.id, {"quote_id": str(quote_id), "language": "tr"})
