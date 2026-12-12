"""Review corrections divided by distinct field opportunities, grouped by source and extractor.

Explicit confirmations (unchanged value re-sent) and component inputs that validation rejected are reported
separately (`confirmed_fields`, `rejected_inputs`) and are not counted as corrections.
"""
from collections import defaultdict
from datetime import date, datetime, time, timezone
from decimal import Decimal

from sqlalchemy import select

from database.models import CarrierQuote, CarrierQuoteLine, ExtractionCorrection
from database.models.reply_documents import QuoteLineSource
from database.repositories._scoped import require_tenant
from sourcing.charge_components import CHARGE_COMPONENTS
from sourcing.corrections import LINE_FIELDS, QUOTE_FIELDS


def extraction_accuracy(session, tenant_id, *, since=None):
    require_tenant(tenant_id)
    if isinstance(since, str):
        since = date.fromisoformat(since)
    if isinstance(since, date) and not isinstance(since, datetime):
        since = datetime.combine(since, time.min, tzinfo=timezone.utc)
    elif isinstance(since, datetime) and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    quotes = select(CarrierQuote).where(CarrierQuote.tenant_id == tenant_id)
    corrections = select(ExtractionCorrection).where(ExtractionCorrection.tenant_id == tenant_id)
    if since:
        # Include older originals corrected during this window in both numerator and denominator.
        quotes = quotes.where(CarrierQuote.extracted_at >= since)
        corrections = corrections.where(ExtractionCorrection.created_at >= since)
    seen, changed = defaultdict(set), defaultdict(set)
    for q in session.scalars(quotes):
        if not q.extraction_model and not q.extracted_at:
            continue
        for field in QUOTE_FIELDS:
            seen[(field, "MESSAGE_TEXT", q.extraction_model)].add(("quote", q.id))
        lines = session.execute(select(CarrierQuoteLine, QuoteLineSource.source_kind).outerjoin(QuoteLineSource,
            (QuoteLineSource.quote_line_id == CarrierQuoteLine.id) & (QuoteLineSource.tenant_id == tenant_id)).where(
            CarrierQuoteLine.tenant_id == tenant_id, CarrierQuoteLine.carrier_quote_id == q.id, CarrierQuoteLine.line_source == "EXTRACTED"))
        for line, kind in lines:
            document = (q.extraction_raw or {}).get("document_lines", {}).get(str(line.id), {})
            model = document.get("model") or q.extraction_model
            for field in LINE_FIELDS:
                seen[(field, kind or "MESSAGE_TEXT", model)].add(("line", line.id))
    corrections = list(session.scalars(corrections))
    line_ids = {c.quote_line_id for c in corrections if c.field == "component" and c.quote_line_id}
    charge_codes = dict(session.execute(select(CarrierQuoteLine.id, CarrierQuoteLine.charge_type_code).where(
        CarrierQuoteLine.tenant_id == tenant_id, CarrierQuoteLine.id.in_(line_ids))).all()) if line_ids else {}
    confirmed, rejected = defaultdict(set), defaultdict(set)
    for c in corrections:
        key = (c.field, c.source_kind, c.extraction_model)
        if c.quote_line_id and c.before_value == c.after_value:
            # An explicit confirmation of the extracted value, not a correction.
            seen[key].add(("line", c.quote_line_id))
            confirmed[key].add(("line", c.quote_line_id))
            continue
        if (c.field == "component" and c.quote_line_id in charge_codes and c.after_value is not None
                and c.after_value not in CHARGE_COMPONENTS.get(charge_codes[c.quote_line_id], ())):
            # The operator entered a component the charge cannot have; validation replaced it with a default.
            seen[key].add(("line", c.quote_line_id))
            rejected[key].add(("line", c.quote_line_id))
            continue
        if c.quote_line_id:
            identity = ("line", c.quote_line_id)
        elif c.field in QUOTE_FIELDS:
            identity = ("quote", c.carrier_quote_id)
        else:
            identity = ("detached", c.id)
        seen[key].add(identity)
        changed[key].add(identity)
    groups = []
    for key in sorted(seen, key=lambda item: (item[0], item[1], item[2] or "")):
        total, corrections_count = len(seen[key]), len(changed[key])
        groups.append({"field": key[0], "source_kind": key[1], "extraction_model": key[2],
                       "total_fields": total, "corrected_fields": corrections_count,
                       "corrected_field_rate": str(Decimal(corrections_count) / Decimal(total)),
                       "confirmed_fields": len(confirmed[key]), "rejected_inputs": len(rejected[key])})
    return {"groups": groups}
