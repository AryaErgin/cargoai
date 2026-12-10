"""Pure unit tests for the derived RFQ counts (plan 18.13)."""
from types import SimpleNamespace

import pytest

from conftest import FIXED_NOW
from sourcing.status_counts import SENT_STATUSES, rfq_counts


def rfq(status, sent_at=None):
    return SimpleNamespace(status=status, sent_at=sent_at)


ZERO = {"rfq_drafts": 0, "rfqs_sent": 0, "rfqs_cancelled": 0, "replies_received": 0}


@pytest.mark.parametrize("rfqs,expected", [
    ([], ZERO),
    ([rfq("DRAFT")], {**ZERO, "rfq_drafts": 1}),
    ([rfq("APPROVED")], {**ZERO, "rfq_drafts": 1}),
    ([rfq("SENT", FIXED_NOW)], {**ZERO, "rfq_drafts": 1, "rfqs_sent": 1}),
    ([rfq("REPLIED", FIXED_NOW)], {"rfq_drafts": 1, "rfqs_sent": 1, "rfqs_cancelled": 0, "replies_received": 1}),
    # A reply proves dispatch even when sent_at was never recorded.
    ([rfq("REPLIED", None)], {"rfq_drafts": 1, "rfqs_sent": 1, "rfqs_cancelled": 0, "replies_received": 1}),
    ([rfq("CLOSED", FIXED_NOW)], {**ZERO, "rfq_drafts": 1, "rfqs_sent": 1}),
    ([rfq("CANCELLED")], {**ZERO, "rfqs_cancelled": 1}),
    # Cancelled after sending: sent_at stays for audit but it is no longer counted as sent.
    ([rfq("CANCELLED", FIXED_NOW)], {**ZERO, "rfqs_cancelled": 1}),
    # An APPROVED row with a stray sent_at is not sent: status is the only source of truth.
    ([rfq("APPROVED", FIXED_NOW)], {**ZERO, "rfq_drafts": 1}),
    ([rfq("DRAFT"), rfq("APPROVED"), rfq("SENT", FIXED_NOW), rfq("REPLIED"), rfq("CLOSED"),
      rfq("CANCELLED", FIXED_NOW), rfq("CANCELLED")],
     {"rfq_drafts": 5, "rfqs_sent": 3, "rfqs_cancelled": 2, "replies_received": 1}),
])
def test_rfq_counts_table(rfqs, expected):
    assert rfq_counts(rfqs) == expected


def test_rfq_counts_accepts_any_iterable_once():
    assert rfq_counts(iter([rfq("SENT"), rfq("CANCELLED")])) == {**ZERO, "rfq_drafts": 1, "rfqs_sent": 1,
                                                                 "rfqs_cancelled": 1}


def test_sent_statuses_are_exactly_the_post_dispatch_states():
    assert SENT_STATUSES == {"SENT", "REPLIED", "CLOSED"}


def test_drafts_plus_cancelled_equals_total():
    rows = [rfq(status) for status in ("DRAFT", "APPROVED", "SENT", "REPLIED", "CANCELLED", "CLOSED")]
    counts = rfq_counts(rows)
    assert counts["rfq_drafts"] + counts["rfqs_cancelled"] == len(rows)
