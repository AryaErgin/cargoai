"""Install Turkish port references and import a dated local TCMB bulletin for an explicit tenant."""
import argparse
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
from hashlib import sha256
from itertools import permutations
import unicodedata
from pathlib import Path
from uuid import UUID, NAMESPACE_URL, uuid5

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from sqlalchemy import select

from database.models import Location, LocationAlias
from database.repositories.exchange_rate_repository import create_exchange_rate, find_exchange_rates
from database.session import session_scope
from pricing.money import PRECISION
from sourcing.exceptions import InvalidSourcingRequest, SourcingError
from sourcing.service import command

UNECE = "https://service.unece.org/trade/locode/tr.htm"
MIP = "https://www.mersinport.com.tr/"
MARPORT = "https://www.marport.com.tr/"
ASYAPORT = "https://www.asyaport.com/en-US/aboutus/1255865"
# Terminal-specific UN/LOCODEs take precedence over a nearby city or port-complex code.
PORTS = {
    "TRAMR": ("Ambarlı", ("Ambarlı Limanı", "Ambarli Port", "Ambarlı"), UNECE),
    "TRMPT": ("Marport", ("Marport Ambarlı", "Marport Terminal", "Marport Limanı"), MARPORT),
    "TRMER": ("Mersin", ("Mersin International Port", "Mersin Uluslararası Limanı", "Mersin Limanı"), MIP),
    "TRTEK": ("Tekirdağ", ("Tekirdag", "Tekirdağ Limanı", "Asyaport", "Asyaport Barbaros"), ASYAPORT),
    "TRALI": ("Aliağa", ("Aliaga", "Aliağa Limanı"), UNECE),
    "TRIZM": ("İzmir", ("Izmir", "İzmir Limanı"), UNECE),
    "TRGEM": ("Gemlik", ("Gemlik Limanı", "Gemlik Port"), UNECE),
}
MAX_XML_BYTES = 512 * 1024


def _uuid(kind, key):
    return uuid5(NAMESPACE_URL, f"https://service.unece.org/trade/locode/tr.htm#{kind}/{key}")


def _fold(label):
    plain = unicodedata.normalize("NFKD", label.casefold().replace("ı", "i"))
    return "".join(char for char in plain if not unicodedata.combining(char))


@command
def install_ports(session, tenant_id):
    counts = {"ports_added": 0, "aliases_added": 0}
    alias_targets = {}
    for alias, target in session.execute(select(LocationAlias.alias, LocationAlias.location_id).where(
            (LocationAlias.tenant_id == tenant_id) | LocationAlias.tenant_id.is_(None))):
        alias_targets.setdefault(_fold(alias), set()).add(target)
    for locode, (name, aliases, source) in PORTS.items():
        matches = list(session.scalars(select(Location).where(Location.un_locode == locode)))
        if len(matches) > 1 or (matches and (matches[0].country_code != "TR" or matches[0].location_type != "PORT")):
            raise InvalidSourcingRequest(f"Existing reference conflicts with port {locode}")
        if matches:
            row = matches[0]
        else:
            row = Location(id=_uuid("port", locode), name=name, un_locode=locode, city=name,
                           country_code="TR", location_type="PORT")
            session.add(row)
            session.flush()
            counts["ports_added"] += 1
        # Uppercase aliases resolve consistently with SQLite and PostgreSQL, including non-ASCII input.
        for label in sorted({name.upper(), *(a.upper() for a in aliases)}):
            targets = alias_targets.get(_fold(label), set())
            if targets - {row.id}:
                raise InvalidSourcingRequest(f"An existing tenant alias conflicts with {locode}")
            exact = session.scalar(select(LocationAlias.id).where(LocationAlias.tenant_id == tenant_id,
                                                                 LocationAlias.alias == label))
            if exact is None:
                session.add(LocationAlias(id=_uuid(str(tenant_id), label), tenant_id=tenant_id, location_id=row.id,
                                          alias=label, source=source))
                alias_targets.setdefault(_fold(label), set()).add(row.id)
                counts["aliases_added"] += 1
    return counts


def bulletin_rates(raw):
    """Six Decimal conversion factors, using TRY per currency unit from one ForexBuying bulletin."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_XML_BYTES:
        raise ValueError("Invalid or oversized TCMB bulletin")
    try:
        root = ElementTree.fromstring(raw, forbid_dtd=True)
        if root.tag != "Tarih_Date":
            raise ValueError("Expected a TCMB Tarih_Date bulletin")
        when = datetime.strptime(root.attrib["Tarih"], "%d.%m.%Y").date()
        if "Date" in root.attrib and datetime.strptime(root.attrib["Date"], "%m/%d/%Y").date() != when:
            raise ValueError("Conflicting bulletin dates")
        per_unit = {"TRY": Decimal(1)}
        with localcontext() as ctx:
            ctx.prec = PRECISION
            for code in ("USD", "EUR"):
                entries = root.findall(f"./Currency[@CurrencyCode='{code}']")
                if len(entries) != 1:
                    raise ValueError(f"Expected one {code} entry")
                unit = entries[0].findtext("Unit", "").strip()
                number = entries[0].findtext("ForexBuying", "").strip()
                if not unit.isascii() or not unit.isdigit() or not 1 <= int(unit) <= 1000:
                    raise ValueError("Invalid TCMB unit")
                if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,8})?", number) or Decimal(number) <= 0:
                    raise ValueError("Invalid TCMB ForexBuying value")
                per_unit[code] = Decimal(number) / Decimal(unit)
            rates = {(base, quote): (per_unit[base] / per_unit[quote]).quantize(Decimal(".00000001"))
                     for base, quote in permutations(per_unit, 2)}
            if any(not Decimal(0) < value < Decimal("10000000000") for value in rates.values()):
                raise ValueError("FX conversion factor is outside storage precision")
    except (KeyError, ElementTree.ParseError, DefusedXmlException, InvalidOperation) as exc:
        raise ValueError("Invalid TCMB bulletin") from exc
    return when, rates


@command
def import_bulletin(session, tenant_id, raw):
    when, rates = bulletin_rates(raw)
    digest = sha256(raw).hexdigest()
    source = f"TCMB ForexBuying {when.isoformat()} local XML SHA256 {digest}"
    inserted = 0
    for (base, quote), factor in rates.items():
        existing = find_exchange_rates(session, tenant_id, base, quote, when)
        if existing:
            if (len(existing) == 1 and existing[0].effective_from == existing[0].effective_to == when
                    and existing[0].rate == factor and existing[0].source == source):
                continue
            raise InvalidSourcingRequest(f"An existing {base}/{quote} rate covers {when}; no rates were imported")
        create_exchange_rate(session, tenant_id, base_currency=base, quote_currency=quote, rate=factor,
                             effective_from=when, effective_to=when, source=source)
        inserted += 1
    return {"bulletin_date": str(when), "rates_added": inserted, "sha256": digest}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True, type=UUID)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--ports", action="store_true")
    action.add_argument("--tcmb-xml", type=Path)
    args = parser.parse_args()
    try:
        with session_scope(tenant_id=args.tenant_id) as session:
            if args.ports:
                result = install_ports(session, args.tenant_id)
            else:
                with args.tcmb_xml.open("rb") as stream:
                    result = import_bulletin(session, args.tenant_id, stream.read(MAX_XML_BYTES + 1))
        print(result)
    except (ValueError, OSError, SourcingError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
