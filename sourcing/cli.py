"""Internal RFQ draft review CLI (backend host only; shows carrier names and recipient emails).

    python -m sourcing.cli [--tenant-id UUID] list [--status S] [--limit N] [--offset N]
    python -m sourcing.cli show REQUEST_ID
    python -m sourcing.cli edit RFQ_ID [--subject TEXT] [--body-file PATH]
    python -m sourcing.cli approve RFQ_ID
    python -m sourcing.cli cancel RFQ_ID
    python -m sourcing.cli mark-sent RFQ_ID [--sent-at ISO8601]
    python -m sourcing.cli export-eml RFQ_ID --output PATH [--from-address ADDRESS]
    python -m sourcing.cli sender [--name TEXT] [--email ADDRESS] [--phone TEXT] [--clear]
    python -m sourcing.cli defaults [--customer-role BUYER|SELLER|UNKNOWN]

Tenant defaults to CARGOAI_DEMO_TENANT_ID. Nothing is ever sent from this tool.
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from uuid import UUID

from database.session import get_engine, session_scope, tenant_session_factory
from database.repositories import tenant_repository
from sourcing import config, review_cli, service
from sourcing.exceptions import SourcingError

SOURCING_STATUSES = ["NO_CARRIER_AVAILABLE", "RFQ_DRAFTED", "AWAITING_REPLIES", "RATE_RECEIVED", "CANCELLED"]


def _parser():
    parser = argparse.ArgumentParser(prog="python -m sourcing.cli", description="Review carrier RFQ drafts (nothing is sent).")
    parser.add_argument("--tenant-id", type=UUID, default=None, help="defaults to CARGOAI_DEMO_TENANT_ID")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="list sourcing requests")
    listing.add_argument("--status", choices=SOURCING_STATUSES)
    listing.add_argument("--limit", type=int, default=50)
    listing.add_argument("--offset", type=int, default=0)
    commands.add_parser("show", help="show a request with its RFQ drafts").add_argument("request_id", type=UUID)
    edit = commands.add_parser("edit", help="edit a DRAFT subject/body (reference code must remain)")
    edit.add_argument("rfq_id", type=UUID)
    edit.add_argument("--subject")
    edit.add_argument("--body-file", type=Path)
    commands.add_parser("approve", help="approve a DRAFT").add_argument("rfq_id", type=UUID)
    commands.add_parser("cancel", help="cancel a DRAFT/APPROVED/SENT RFQ").add_argument("rfq_id", type=UUID)
    sent = commands.add_parser("mark-sent", help="record a manual send of an APPROVED RFQ")
    sent.add_argument("rfq_id", type=UUID)
    sent.add_argument("--sent-at", type=datetime.fromisoformat)
    export = commands.add_parser("export-eml", help="write an APPROVED/SENT RFQ as .eml for manual sending")
    export.add_argument("rfq_id", type=UUID)
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--from-address", default=None, help="defaults to rfq@<CARGOAI_RFQ_MESSAGE_DOMAIN>")
    sender = commands.add_parser("sender", help="show or set the RFQ signature (name/email/phone); "
                                 "given fields change, an empty value clears one, others are kept. "
                                 "Note: re-running the demo seed refills an empty demo profile")
    sender.add_argument("--name")
    sender.add_argument("--email")
    sender.add_argument("--phone")
    sender.add_argument("--clear", action="store_true", help="remove the whole sender profile")
    defaults = commands.add_parser("defaults", help="show or set tenant defaults (default customer role for "
                                   "new sourcing requests; decides requested charges with the incoterm)")
    defaults.add_argument("--customer-role", choices=["BUYER", "SELLER", "UNKNOWN"], type=str.upper)
    review_cli.add_commands(commands)
    return parser


def _sender(session, tenant_id, args):
    tenant = tenant_repository.get_tenant(session, tenant_id)
    if tenant is None:
        raise LookupError("Tenant not found")
    current = tenant_repository.rfq_sender(tenant)
    if args.clear:
        return tenant_repository.set_rfq_sender(session, tenant_id)
    changes = {key: value for key, value in (("name", args.name), ("email", args.email), ("phone", args.phone))
               if value is not None}
    if not changes:
        return current
    return tenant_repository.set_rfq_sender(session, tenant_id, **{**current, **changes})


def _tenant(args):
    if args.tenant_id is not None:
        return args.tenant_id
    try:
        return UUID(os.environ["CARGOAI_DEMO_TENANT_ID"])
    except (KeyError, ValueError):
        raise SourcingError("Pass --tenant-id or set CARGOAI_DEMO_TENANT_ID") from None


def _run(session, tenant_id, args):
    if args.command == "list":
        return service.list_requests(session, tenant_id, status=args.status, limit=args.limit, offset=args.offset)
    if args.command == "show":
        return service.get_request_detail(session, tenant_id, args.request_id)
    if args.command == "edit":
        current = service.get_rfq(session, tenant_id, args.rfq_id)
        body = args.body_file.read_text(encoding="utf-8") if args.body_file else current["body"]
        return service.update_rfq_draft(session, tenant_id, args.rfq_id,
                                        {"subject": args.subject or current["subject"], "body": body})
    if args.command == "approve":
        return service.approve_rfq(session, tenant_id, args.rfq_id)
    if args.command == "cancel":
        return service.cancel_rfq(session, tenant_id, args.rfq_id)
    if args.command == "mark-sent":
        return service.mark_rfq_sent(session, tenant_id, args.rfq_id, {"sent_at": args.sent_at})
    if args.command == "export-eml":
        from_address = args.from_address or f"rfq@{config.message_domain()}"
        eml = service.export_rfq_eml(session, tenant_id, args.rfq_id, from_address=from_address)
        args.output.write_bytes(eml)
        return {"rfq_id": str(args.rfq_id), "written": str(args.output), "bytes": len(eml), "sent": False}
    if args.command == "sender":
        return _sender(session, tenant_id, args)
    if args.command == "defaults":
        if args.customer_role is not None:
            return tenant_repository.set_default_customer_role(session, tenant_id, args.customer_role)
        tenant = tenant_repository.get_tenant(session, tenant_id)
        if tenant is None:
            raise LookupError("Tenant not found")
        return tenant_repository.tenant_defaults(tenant)
    return review_cli.run(session, tenant_id, args)


def main(argv=None, *, engine=None, stdout=None, stderr=None, extractor=None):
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr
    args = _parser().parse_args(argv)
    try:
        if args.command == "extract" and extractor is None:
            raise SourcingError("use python -m app.carrier_reply_cli extract")
        tenant_id = _tenant(args)
        engine = engine if engine is not None else get_engine()
        if args.command == "extract":
            from sourcing.extraction import run_extraction
            result = run_extraction(tenant_session_factory(engine, tenant_id), tenant_id, args.quote_id, extractor,
                                    replace_reviewed=args.replace_reviewed)
        else:
            with session_scope(engine, tenant_id) as session:
                result = _run(session, tenant_id, args)
    except SourcingError as error:
        print(f"error: {error.code}: {error}", file=stderr)
        return 2
    except (OSError, ValueError, LookupError) as error:
        print(f"error: {type(error).__name__}: {error}", file=stderr)
        return 2
    try:
        print(json.dumps(result, indent=2, ensure_ascii=False), file=stdout)
    except UnicodeEncodeError:  # legacy console code pages
        print(json.dumps(result, indent=2), file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
