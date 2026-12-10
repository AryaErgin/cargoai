"""Operator CLI entry point with explicit opt-in to the carrier reply model."""
from app.carrier_reply_parser import OpenAICarrierReplyExtractor
from sourcing.cli import main


if __name__ == "__main__":
    raise SystemExit(main(extractor=OpenAICarrierReplyExtractor()))
