"""Build an isolated monthly sales demo with fictional correspondence and approved offers."""
import argparse
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from email.message import EmailMessage
from email.policy import SMTP
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from alembic import command
from alembic.config import Config
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from database.models import EquipmentType, Location, Supplier
from database.repositories.exchange_rate_repository import create_exchange_rate
from database.repositories.inland_tariff_repository import create_service_fee
from database.repositories import carrier_reply_repository as replies, sourcing_repository as sourcing
from database.repositories.supplier_repository import create_lane_capability, create_supplier, create_supplier_contact
from database.seed import seed_demo
from database.session import build_engine
from sourcing import documents, inland_tariffs, quote_review, service
from sourcing.customer_drafts import create_customer_draft, export_customer_eml
from sourcing.document_extraction import parse_document
from sourcing.extraction import run_extraction
from sourcing.extraction_validation import validate_quote
from sourcing.offer_comparison import compare_offers, select_offer
from sourcing.replies import ingest_chat, ingest_eml, ingest_pasted

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / ".sales-demo"
EXTRAS = ("Demo Kıyı Atlası", "Demo Pusula Lojistik", "Demo Kobalt Deniz")
SCENE_VERSION = 2
# Door-to-door scene: a Gebze exporter sells CFR Shanghai, so pickup, origin and freight are on the forwarder.
D2D_PICKUP = "Gebze OSB, Kocaeli"
D2D_CARRIER = "Demo Kıyı Atlası"
TRUCKERS = (("Demo Körfez Nakliyat", "korfez-nakliyat.xlsx", 42000, 44500),
            ("Demo Marmara Kara", "marmara-kara.xlsx", 40500, 43000))
TRY_USD = "0.025"  # synthetic demo FX only, not market data
CLEARANCE_TRY = 3500


def _tariff(start, end):
    book = Workbook()
    sheet = book.active
    sheet.title = "Mersin tarifesi"
    sheet.append(["POL", "POD", "40HQ", "Destination THC", "Currency", "Valid from", "Valid until"])
    sheet.append(["Mersin", "Shanghai", 1150, 90, "USD", start, end])
    sheet.append(["Mersin", "Ningbo", 1050, 75, "USD", start, end])
    buf = BytesIO()
    book.save(buf)
    return buf.getvalue()


def _message(rfq, subject, text, attachment=None):
    msg = EmailMessage(policy=SMTP)
    msg["From"], msg["To"] = rfq.recipient_email, "desk@forwarder.example.com"
    msg["Subject"] = f"{subject} · {rfq.reference_code}"
    msg["In-Reply-To"] = rfq.outbound_message_id
    msg.set_content(text)
    if attachment:
        msg.add_attachment(attachment, maintype="application", subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           filename="mersin-shanghai.xlsx")
    return msg.as_bytes()


def _inland_tariff(gebze, dilovasi):
    book = Workbook()
    sheet = book.active
    sheet.title = "Kocaeli - Mersin"
    sheet.append(["İL", "İLÇE", "LİMAN", "20'", "40'", "40HC", "DÖVİZ"])
    sheet.append(["Kocaeli", "Gebze", "Mersin", None, None, gebze, "TRY"])
    sheet.append(["Kocaeli", "Dilovası", "Mersin", None, None, dilovasi, "TRY"])
    buf = BytesIO()
    book.save(buf)
    return buf.getvalue()


def _text_offer(freight, destination, start, end, transit, *, second=("DESTINATION_THC", "DESTINATION", "Destination THC")):
    lines = []
    for code, part, label, amount in [("OCEAN_FREIGHT", "FREIGHT", "Ocean freight", freight), (*second, destination)]:
        lines.append({"raw_label": label, "charge_code": code, "component": part, "amount_text": str(amount),
            "currency": "USD", "basis": "PER_CONTAINER", "equipment_code": "40HC", "quoted_pol_text": "Mersin",
            "quoted_pod_text": "Shanghai", "all_in": False, "evidence": f"{label} USD {amount} per 40HC."})
    body = "\n".join(["Mersin → Shanghai", *(line["evidence"] for line in lines),
        f"Validity: {start.isoformat()} to {end.isoformat()}. Transit: {transit} days."])
    raw = dict(declined=False, decline_reason=None, valid_from=start.isoformat(), valid_to=end.isoformat(),
               transit_days_min=transit, transit_days_max=transit, notes=None, free_time_text=None, lines=lines)
    return body, raw


class RecordedOffer:
    name = "synthetic"
    model = "sales-demo-recorded"

    def __init__(self, raw):
        self.raw = raw

    def extract(self, item):
        if not all(line["evidence"] in item.reply_text for line in self.raw["lines"]):
            raise ValueError("Recorded output does not match the fixture")
        return self.raw


def _approve(session, tenant, quote_id, priority, now):
    quote = replies.get_carrier_quote(session, tenant, quote_id)
    for line in replies.list_quote_lines(session, tenant, quote_id):
        quote_review.update_quote_line(session, tenant, quote_id, line.id,
                                      {"status": "ACCEPTED", "reason_code": "OPERATOR_CHOICE"}, now=now)
    issues = validate_quote(session, tenant, quote, now=now)
    warnings = sorted({issue["code"] for issue in issues if issue["severity"] == "ACK"})
    quote_review.approve_quote(session, tenant, quote_id, {"priority": priority, "acknowledged_warnings": warnings}, now=now)


def _populate(directory, engine, today):
    start = today.replace(day=1)
    shipment = (start + timedelta(days=32)).replace(day=7)
    end = shipment + timedelta(days=20)
    now = datetime.combine(today, time(9), tzinfo=timezone.utc)
    factory = sessionmaker(engine, expire_on_commit=False)
    xlsx = _tariff(start, end)
    mail_body, mail_raw = _text_offer(1180, 100, start, end, 30)
    chat_body, chat_raw = _text_offer(1210, 100, start, end, 27)
    with factory.begin() as session:
        tenant = UUID(seed_demo(session)["tenant_id"])
        ports = {p.un_locode: p.id for p in session.scalars(select(Location))}
        for i, name in enumerate(EXTRAS, 1):
            carrier = create_supplier(session, tenant, name=name, supplier_type="NVOCC")
            create_supplier_contact(session, tenant, supplier_id=carrier.id, email=f"demo{i}@carrier{i}.example.com")
            create_lane_capability(session, tenant, supplier_id=carrier.id, mode="OCEAN_FCL", priority=5,
                                   origin_country_code="TR", destination_country_code="CN")
        base = {"destination_location_id": ports["CNSHA"], "equipment_type_id": session.scalar(
                    select(EquipmentType.id).where(EquipmentType.canonical_code == "40HC")),
                "container_count": 2, "effective_date": shipment, "requested_currency": "USD", "dangerous_goods": False,
                "customer_role": "BUYER", "incoterm": "FOB", "commodity": "Synthetic ceramic tableware"}
        service.start_sourcing(session, tenant, dict(base, origin_location_id=ports["TRAMR"]), now=now)
        request = service.start_sourcing(session, tenant, dict(base, origin_location_id=ports["TRMER"]), now=now)
        request_id = UUID(request["quote_request_id"])
        rfqs = sourcing.list_carrier_rfqs(session, tenant, quote_request_id=request_id)
        named = {session.get(Supplier, rfq.supplier_id).name: rfq for rfq in rfqs}
        chosen = [named[name] for name in EXTRAS]
        for rfq in chosen:
            service.approve_rfq(session, tenant, rfq.id, now=now)
            service.mark_rfq_sent(session, tenant, rfq.id, now=now)
        mail = _message(chosen[0], "Mersin–Shanghai navlun teklifi", mail_body)
        tariff = _message(chosen[1], "Mersin–Shanghai Excel tarifesi", "Merhaba, güncel konteyner tarifemiz ektedir.", xlsx)
        chat = "\n".join(f"[{today:%d.%m.%y} 09:14] Demo Kobalt: {line}" for line in chat_body.splitlines())
        receipts = [ingest_eml(session, tenant, mail, filename="deniz-teklifi.eml", now=now),
                    ingest_eml(session, tenant, tariff, filename="excel-teklifi.eml", now=now),
                    ingest_chat(session, tenant, chat, carrier_rfq_id=chosen[2].id, now=now)]
        ingest_pasted(session, tenant, "Merhaba, ikinci parti için yükleme haftasını teyit eder misiniz?",
                      subject="Yükleme haftası teyidi", now=now)
        mail_id, sheet_id, chat_id = (UUID(r["carrier_quote_id"]) for r in receipts)
        document = documents.documents_for(session, tenant, UUID(receipts[1]["message_id"]))[0]
    run_extraction(factory, tenant, mail_id, RecordedOffer(mail_raw), now=now)
    run_extraction(factory, tenant, chat_id, RecordedOffer(chat_raw), now=now)
    parse_document(factory, tenant, document.id, extractor=None, now=now, channel="CLI")
    with factory.begin() as session:
        _approve(session, tenant, mail_id, 10, now)
        _approve(session, tenant, sheet_id, 20, now)
        select_offer(session, tenant, request_id, sheet_id, now=now)
        draft = create_customer_draft(session, tenant, request_id, {"language": "tr"}, now=now)
        eml = export_customer_eml(session, tenant, UUID(draft["draft_id"]))
        comparison = compare_offers(session, tenant, request_id, now=now)
    inputs = directory / "inputs"
    inputs.mkdir()
    for name, raw in [("deniz-teklifi.eml", mail), ("excel-teklifi.eml", tariff), ("mersin-shanghai.xlsx", xlsx),
                      ("whatsapp.txt", chat.encode("utf-8")), ("musteri-satis-teklifi.eml", eml)]:
        (inputs / name).write_bytes(raw)
    door = _door_to_door(factory, tenant, base, ports, start, end, now)
    for name, raw in door.pop("files").items():
        (inputs / name).write_bytes(raw)
    return {"scene_version": SCENE_VERSION, "tenant_id": str(tenant), "request_id": str(request_id), "carriers": 6,
            "lane": "Mersin → Shanghai", "shipment_date": shipment.isoformat(), "prepared_offers": len(comparison["rows"]),
            "sell_total": draft["sell_total"], "currency": draft["currency"], "door_to_door": door}


def _door_to_door(factory, tenant, base, ports, start, end, now):
    """Gebze → Mersin → Shanghai: two trucker tariffs, a clearance fee and one approved, selected ocean offer.

    The quote itself is left for the operator: pick the trucker, assemble, create the customer draft."""
    # The next sailing after the stored Mersin tariff expires, so the request really needs a carrier offer.
    shipment = end + timedelta(days=7)
    offer_start, offer_end = end + timedelta(days=1), shipment + timedelta(days=20)
    body, raw = _text_offer(1150, 165, offer_start, offer_end, 30, second=("ORIGIN_THC", "ORIGIN", "Origin THC"))
    files = {}
    with factory.begin() as session:
        create_exchange_rate(session, tenant, base_currency="TRY", quote_currency="USD", rate=Decimal(TRY_USD),
                             effective_from=start, effective_to=offer_end,
                             source="SYNTHETIC DEMO FX ONLY - not market data")
        create_service_fee(session, tenant, code="EXPORT_CUSTOMS_CLEARANCE", port_location_id=ports["TRMER"],
                           amount=Decimal(CLEARANCE_TRY), currency="TRY", basis="PER_SHIPMENT", valid_from=start,
                           is_active=True)
        for name, filename, gebze, dilovasi in TRUCKERS:
            content = _inland_tariff(gebze, dilovasi)
            files[filename] = content
            version = inland_tariffs.upload_version(session, tenant, content, valid_from=start,
                                                    family_name=name, direction="PRE_CARRIAGE",
                                                    default_currency="TRY", vat_included=False,
                                                    original_filename=filename, channel="CLI")
            inland_tariffs.activate_version(session, tenant, UUID(version["version_id"]), channel="CLI", now=now)
        request = service.start_sourcing(session, tenant, dict(base, origin_location_id=ports["TRMER"],
                                                               effective_date=shipment, incoterm="CFR", customer_role="SELLER",
                                                               pickup_address=D2D_PICKUP), now=now)
        request_id = UUID(request["quote_request_id"])
        rfqs = sourcing.list_carrier_rfqs(session, tenant, quote_request_id=request_id)
        rfq = next(r for r in rfqs if session.get(Supplier, r.supplier_id).name == D2D_CARRIER)
        service.approve_rfq(session, tenant, rfq.id, now=now)
        service.mark_rfq_sent(session, tenant, rfq.id, now=now)
        mail = _message(rfq, "Mersin–Shanghai CFR navlun ve liman teklifi", body)
        quote_id = UUID(ingest_eml(session, tenant, mail, filename="kapidan-kapiya-navlun.eml", now=now)["carrier_quote_id"])
    run_extraction(factory, tenant, quote_id, RecordedOffer(raw), now=now)
    with factory.begin() as session:
        _approve(session, tenant, quote_id, 10, now)
        select_offer(session, tenant, request_id, quote_id, now=now)
    files["kapidan-kapiya-navlun.eml"] = mail
    return {"request_id": str(request_id), "lane": "Gebze → Mersin → Shanghai", "pickup_address": D2D_PICKUP,
            "shipment_date": shipment.isoformat(), "carrier_quote_id": str(quote_id), "files": files}


def prepare(*, output=DEFAULT_OUTPUT, today=None):
    today = today or date.today()
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{today:%Y-%m}-v{SCENE_VERSION}"
    if not target.exists():
        with TemporaryDirectory(dir=root, prefix=".building-") as temp:
            stage = Path(temp) / "scene"
            stage.mkdir()
            engine = build_engine("sqlite:///" + (stage / "sales-demo.db").as_posix())
            try:
                cfg = Config(str(ROOT / "alembic.ini"))
                cfg.set_main_option("script_location", str(ROOT / "migrations"))
                with engine.begin() as connection:
                    cfg.attributes["connection"] = connection
                    command.upgrade(cfg, "head")
                result = _populate(stage, engine, today)
                (stage / "scene.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            finally:
                engine.dispose()
            try:
                stage.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
    if not (target / "scene.json").is_file() or not (target / "sales-demo.db").is_file():
        raise RuntimeError("The demo directory already exists without a complete scene")
    result = json.loads((target / "scene.json").read_text(encoding="utf-8"))
    if result.get("scene_version") != SCENE_VERSION:
        raise RuntimeError("Unrecognized demo scene")
    return {**result, "database_url": "sqlite:///" + (target / "sales-demo.db").as_posix(), "inputs": str(target / "inputs")}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Parent directory for dedicated synthetic scenes")
    print(json.dumps(prepare(output=cli.parse_args().output)))
