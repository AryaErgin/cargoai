"""Derived RFQ counts shared by the customer-safe status and the internal request summary (plan 18.13).

Counts describe the CURRENT state: an RFQ cancelled after sending is no longer "sent" (its sent_at stays
for audit) and is counted in `rfqs_cancelled` instead. A REPLIED RFQ counts as sent (a reply proves
dispatch). A reply is counted once per RFQ having at least one matched message. Pure function: no I/O.
"""
SENT_STATUSES = frozenset({"SENT", "REPLIED", "CLOSED"})


def rfq_counts(rfqs, replied_rfq_ids):
    rows = list(rfqs)
    return {
        "rfq_drafts": sum(1 for rfq in rows if rfq.status != "CANCELLED"),
        "rfqs_sent": sum(1 for rfq in rows if rfq.status in SENT_STATUSES),
        "rfqs_cancelled": sum(1 for rfq in rows if rfq.status == "CANCELLED"),
        "replies_received": len({rfq.id for rfq in rows}.intersection(replied_rfq_ids)),
    }
