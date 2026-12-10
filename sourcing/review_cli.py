"""Argparse commands shared by the offline operator CLI and the extraction entry point."""
import json
from pathlib import Path
from uuid import UUID

from sourcing import operator_views, replies, retention


def add_commands(commands):
    commands.add_parser("extraction-accuracy").add_argument("--since")
    commands.add_parser("export-benchmark-candidate").add_argument("--quote-id", type=UUID, required=True)
    commands.add_parser("reminders").add_argument("--days", type=int)
    for name in ("replies", "quotes"):
        parser = commands.add_parser(name)
        parser.add_argument("--status")
        parser.add_argument("--limit", type=int, default=50)
        parser.add_argument("--offset", type=int, default=0)
    parser = commands.add_parser("ingest-reply")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--eml", type=Path)
    source.add_argument("--text", type=Path)
    parser.add_argument("--subject")
    parser.add_argument("--from", dest="from_address")
    for name in ("reply-show", "assign", "reassign", "ignore"):
        parser = commands.add_parser(name)
        parser.add_argument("message_id", type=UUID)
        if name in ("assign", "reassign"):
            parser.add_argument("carrier_rfq_id", type=UUID)
        if name == "ignore":
            parser.add_argument("--reason", required=True)
    for name in ("quote-show", "extract", "quote-edit", "line-add", "line-edit", "approve-quote",
                 "reject-quote", "decline-quote"):
        parser = commands.add_parser(name)
        parser.add_argument("quote_id", type=UUID)
        if name == "line-edit":
            parser.add_argument("line_id", type=UUID)
        if name in ("quote-edit", "line-edit", "line-add"):
            parser.add_argument("--json", required=True, help="JSON object with reviewed fields")
        if name == "extract":
            parser.add_argument("--replace-reviewed", action="store_true")
        if name == "approve-quote":
            parser.add_argument("--ack", nargs="*", default=[])
            parser.add_argument("--priority", type=int)
        if name in ("reject-quote", "decline-quote"):
            parser.add_argument("--reason", required=name == "reject-quote")
    parser = commands.add_parser("purge")
    parser.add_argument("--months", type=int)
    parser.add_argument("--execute", action="store_true")
    parser = commands.add_parser("erase-contact")
    parser.add_argument("--contact-id", type=UUID, required=True)
    parser.add_argument("--execute", action="store_true")


def run(session, tenant, args):
    if args.command == "extraction-accuracy":
        from sourcing.extraction_metrics import extraction_accuracy
        return extraction_accuracy(session, tenant, since=args.since)
    if args.command == "export-benchmark-candidate":
        from sourcing.benchmark_candidates import export_candidate
        return export_candidate(session, tenant, args.quote_id)
    name = args.command
    if name == "reminders":
        from sourcing.reminders import list_reminders
        return list_reminders(session, tenant, days=args.days)
    if name == "replies":
        return operator_views.list_replies(session, tenant, match_status=args.status, limit=args.limit, offset=args.offset)
    if name == "quotes":
        return operator_views.list_quotes(session, tenant, status=args.status, limit=args.limit, offset=args.offset)
    if name == "reply-show":
        return operator_views.reply_detail(session, tenant, args.message_id)
    if name == "quote-show":
        return operator_views.quote_detail(session, tenant, args.quote_id)
    if name == "ingest-reply":
        if args.eml:
            return replies.ingest_eml(session, tenant, args.eml.read_bytes(), filename=args.eml.name)
        return replies.ingest_pasted(session, tenant, args.text.read_text(encoding="utf-8"), subject=args.subject,
                                    from_address=args.from_address)
    if name in ("assign", "reassign"):
        command = replies.assign_reply if name == "assign" else replies.reassign_reply
        return command(session, tenant, args.message_id, args.carrier_rfq_id)
    if name == "ignore":
        return replies.ignore_reply(session, tenant, args.message_id, args.reason)
    if name == "purge":
        command = retention.execute_purge if args.execute else retention.plan_purge
        return vars(command(session, tenant, months=args.months))
    if name == "erase-contact":
        return retention.erase_contact(session, tenant, args.contact_id, execute=args.execute)

    from sourcing import quote_review
    if name in ("quote-edit", "line-add", "line-edit"):
        payload = json.loads(args.json)
        if not isinstance(payload, dict):
            raise ValueError("--json expects a JSON object")
        if name == "line-edit":
            return quote_review.update_quote_line(session, tenant, args.quote_id, args.line_id, payload)
        command = quote_review.update_quote if name == "quote-edit" else quote_review.add_quote_line
        return command(session, tenant, args.quote_id, payload)
    if name == "approve-quote":
        payload = {"acknowledged_warnings": args.ack}
        if args.priority is not None:
            payload["priority"] = args.priority
        return quote_review.approve_quote(session, tenant, args.quote_id, payload)
    if name == "reject-quote":
        return quote_review.reject_quote(session, tenant, args.quote_id, args.reason)
    if name == "decline-quote":
        return quote_review.mark_declined(session, tenant, args.quote_id, args.reason)
    raise ValueError(f"Unknown command {name}")
