"""Derived RFQ counts shared by the customer-safe status and the internal request summary (plan 18.13).

Counts describe the CURRENT state: an RFQ cancelled after sending is no longer "sent" (its sent_at stays
for audit) and is counted in `rfqs_cancelled` instead. A REPLIED RFQ counts as sent (a reply proves
dispatch). Pure function: no I/O.

P2-B6 (reply ingestion) changes the signature to rfq_counts(rfqs, replied_rfq_ids) per plan 18.13 and
counts replies_received from matched reply messages instead of the REPLIED status.
"""
SENT_STATUSES = frozenset({"SENT", "REPLIED", "CLOSED"})


def rfq_counts(rfqs):
    statuses = [rfq.status for rfq in rfqs]
    return {
        "rfq_drafts": sum(1 for status in statuses if status != "CANCELLED"),
        "rfqs_sent": sum(1 for status in statuses if status in SENT_STATUSES),
        "rfqs_cancelled": sum(1 for status in statuses if status == "CANCELLED"),
        # Until reply ingestion (P2-B6) lands, a reply is recorded by the REPLIED status.
        "replies_received": sum(1 for status in statuses if status == "REPLIED"),
    }
