"""P2-B4: decode carrier mail and pasted text without sending mail or invoking a parser."""
from datetime import datetime, timezone
from email.message import EmailMessage
from hashlib import sha256

import pytest

from app.email_intake import decode_email, decode_email_envelope
from sourcing.inbound import normalize_pasted
from sourcing.reply_text import strip_quoted

pytestmark = pytest.mark.usefixtures("no_network")


def test_envelope_preserves_public_decoder_and_adds_private_headers():
    mail = EmailMessage()
    mail["From"] = "Taşıyıcı <RATES@example.com>"
    mail["Subject"] = "Carrier offer"
    mail["Message-ID"] = "<reply@example.com>"
    mail["In-Reply-To"] = "<rfq@cargoai.invalid>"
    mail["References"] = "<first@x.test> <rfq@cargoai.invalid>"
    mail["Date"] = "Thu, 10 Dec 2026 13:00:00 +0300"
    mail.set_content("Our ocean rate is USD 900 per container.")
    mail.add_attachment(b"attachment data", maintype="application", subtype="pdf", filename="prices.pdf")
    raw = mail.as_bytes()
    envelope = decode_email_envelope(raw)
    public = decode_email(raw)
    assert public.keys() == {"subject", "sender", "text", "attachments_ignored"}
    assert {k: envelope[k] for k in public} == public
    assert envelope["body"] == "Our ocean rate is USD 900 per container."
    assert envelope["from_address"] == "rates@example.com" and envelope["from_display_name"] == "Taşıyıcı"
    assert envelope["message_id"] == "<reply@example.com>" and envelope["in_reply_to"] == "<rfq@cargoai.invalid>"
    assert envelope["references"] == ["<first@x.test>", "<rfq@cargoai.invalid>"]
    assert envelope["date_header"] == datetime(2026, 12, 10, 10, tzinfo=timezone.utc)
    assert envelope["checksum"] == sha256(raw).hexdigest() and envelope["attachments_ignored"] == 1


@pytest.mark.parametrize("sender", ["", "broken", "one@a.test, two@b.test", "name <bad>",
                                    "one@a.test\nFrom: two@b.test", "Team: one@a.test;"])
def test_unusable_sender_is_absent(sender):
    envelope = decode_email_envelope(f"From: {sender}\nSubject: Rate\nDate: invalid\n\nbody".encode())
    assert envelope["from_address"] is None and envelope["from_display_name"] is None
    assert envelope["date_header"] is None and envelope["message_id"] is None


def test_message_id_and_references_bounds():
    raw = ("Subject: Rates\nMessage-ID: <" + "a" * 995 + "@host>\nReferences: "
           + " ".join(f"<{i}@host>" for i in range(60)) + "\n\nbody").encode()
    decoded = decode_email_envelope(raw)
    assert decoded["message_id"] is None
    assert decoded["references"] == [f"<{i}@host>" for i in range(10, 60)]
    with pytest.raises(ValueError):
        decode_email_envelope(b"x" * 1_000_001)


def test_pasted_checksum_uses_normalized_content_subject_and_sender():
    result = normalize_pasted("Cafe\u0301  \r\nEUR 900\t\r\n", " Offer ", " RATE@Example.com ")
    assert result["body"] == "Café\nEUR 900"
    assert result["checksum"] == sha256("pasted-v1\0Offer\0rate@example.com\0Café\nEUR 900".encode()).hexdigest()
    assert result == normalize_pasted("Café\nEUR 900", "Offer", "rate@example.com")
    assert result["checksum"] != normalize_pasted(result["body"], "Other", result["from_address"])["checksum"]
    assert result["checksum"] != normalize_pasted(result["body"], result["subject"])["checksum"]
    assert not result["references"] and result["in_reply_to"] is None
    assert len(normalize_pasted("x" * 20_000)["body"]) == 20_000


@pytest.mark.parametrize("changes", [
    {"text": ""}, {"text": "\r\n\t"}, {"text": "x" * 20_001}, {"text": "a\0b"},
    {"subject": "sub\nject"}, {"from_address": "not-an-address"},
    {"from_address": "a@b.test, c@d.test"}, {"from_address": "Someone <person@example.com>"},
])
def test_invalid_paste(changes):
    with pytest.raises(ValueError):
        normalize_pasted(**{"text": "our offer", **changes})


@pytest.mark.parametrize("boundary", [
    "> Ocean freight", "On Tue, Dec 8, CargoAI wrote:", "8 Aralık tarihinde Operatör şunu yazdı:",
    "From: Agent\nSent: Monday\nTo: Partner\nSubject: RFQ",
    "Gönderen: Acente\nTarih: Salı\nKime: Operatör\nKonu: Navlun",
    "-----Original Message-----", "--- CargoAI reference: CAI-RFQ-12345678 (please keep in reply) ---",
])
def test_quote_boundaries_preserve_only_the_new_offer(boundary):
    answer = "We offer USD 920 per forty foot container."
    body = answer + "\n\n" + boundary + "\nUSD 500"
    assert strip_quoted(body) == (answer, [])


def test_quote_fallback_threshold_and_unquoted_text():
    for text in ("OK\n> copied", "a " * 19 + "\n> copied"):
        assert strip_quoted(text) == (text, ["QUOTED_TEXT_NOT_STRIPPED"])
    assert strip_quoted("x" * 20 + "\n> old") == ("x" * 20, [])
    for plain in ("OK", "From: Mersin\nTo: Shanghai\nOur price is USD 900."):
        assert strip_quoted(plain) == (plain, [])
