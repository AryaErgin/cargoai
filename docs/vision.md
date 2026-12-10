# CargoAI – product vision

Status: agreed with the product owner on 2026-12-08. Every plan, design and implementation decision
should be checked against this document. When a decision conflicts with it, raise it instead of
silently diverging.

## 1. What CargoAI is

CargoAI automates freight forwarding brokerage. In logistics, the cargo owner (shipper / customer) and
the party that physically moves the cargo (carrier) are usually connected by an intermediary: the
freight forwarder (logistics company). Forwarders spend most of their staff time on repetitive work:
reading requests, pricing, asking carriers for rates, comparing answers, booking and chasing status.

CargoAI turns that work into an AI-driven, auditable system with a human approving every step that
commits money or reaches an outside party, until the evidence shows a step can be automated safely.

## 2. Business models

### Model B – SaaS for forwarders (first)
CargoAI is sold to logistics companies. It automates quoting, carrier sourcing, booking and tracking
so a forwarder can handle more shipments with fewer people. The forwarder stays the legal contracting
party towards its customers and carriers; CargoAI is its tool.

### Model A – disintermediated platform (later)
Shippers and carriers use CargoAI directly, without a forwarder in between. The same engines (parsing,
pricing, sourcing, booking, tracking) are reused, but the platform itself (or a licensed entity behind
it) takes over parts of the forwarder's role.

**Legal / liability note:** moving to Model A changes who is liable and licensed. Cargo liability and
claims (compensation for loss/damage/delay), customs representation and brokerage, payment flows
(escrow, collecting and paying on behalf of others, credit risk) and the licences/registrations needed
to act as a forwarder, NVOCC or customs broker in each country must be **examined separately before
Model A is launched**. Nothing built for Model B may assume these questions are already answered.

## 3. Roles (organization types)

| Role | Who | In Model B | In Model A |
|------|-----|------------|------------|
| `FORWARDER` | Logistics company / freight forwarder | The tenant (paying customer) using CargoAI | Optional; may still operate on the platform as a service provider |
| `SHIPPER` | Cargo owner: importer (buyer) or exporter (seller) | A `Customer` record inside a forwarder tenant; never logs in | Its own organization on the platform, requesting quotes and booking directly |
| `CARRIER` | Shipping line, airline, trucker, overseas agent, NVOCC | A `Supplier` record inside a forwarder tenant; contacted by e-mail | Its own organization on the platform, answering RFQs and publishing rates directly |

Related concept – **customer role in the trade (`customer_role`)**: a shipper is either the `BUYER`
(importer) or the `SELLER` (exporter) under the sales contract's Incoterm. Together with the Incoterm
this decides which legs and charges the shipper pays and therefore which charges are requested from
carriers. In Model B it is the forwarder's customer's role; in Model A it is the platform user's own role.

## 4. Roadmap (phases)

Each phase keeps the architecture rules in `CLAUDE.md` (deterministic pricing, tenant isolation, fail
closed, human approval for outbound actions) and ships with tests and a review.

1. **Quote** (done, iterating): parse e-mail/text requests (spot, tender) with LLM parsers; deterministic
   Decimal quote engine on the forwarder's rate sheets; editable quotation drafts.
2. **Carrier sourcing** (phase 1 done: RFQ drafts; phase 2 next): when no rate exists, draft RFQs to
   suitable carriers, ingest their replies, extract prices with an LLM, validate deterministically and
   let an operator approve them into rates.
3. **Price comparison**: compare carrier offers and stored rates on total landed cost, transit time,
   free time, validity and reliability; recommend, never auto-commit.
4. **Booking**: turn an accepted quote into a booking request to the carrier; track confirmations and
   documents (booking confirmation, SI, B/L draft).
5. **Shipment tracking – 4PL control tower**: milestones from carriers/APIs/e-mails, ETA changes,
   exceptions and proactive customer updates across all shipments of a tenant.
6. **Security and anomaly detection**: detect fraudulent or abnormal carrier replies, rate outliers,
   suspicious bank-detail changes, document inconsistencies, unusual routing or delays.
7. **Multi-customer / multi-carrier network – 5PL**: organizations of all roles on one network
   (Model A), shared carrier performance data (with consent), capacity and demand matching.
8. **Maximum safe automation**: progressively remove human approval for steps whose measured error rate
   is acceptable, per tenant and per step, always with audit trails and a kill switch.

## 5. Market feedback and positioning (2026-12-10)

Source: an operator at PSA BDP Türkiye who uses cargo.one daily.

- **What cargo.one already does well:** port-to-port ocean. Freight, charges, sailings and transit times
  arrive through carrier API/EDI connections.
- **Gaps that remain:**
  - Door-to-door is weak. Inland haulage tariffs arrive as Excel files and are updated by hand whenever
    the fuel price changes.
  - For shipping lines without an API, charges are typed in by hand or copied from screenshots.
  - Tender/lot-based special or target freight is negotiated with carrier sales reps entirely by e-mail.
  - Forwarders that do not use cargo.one run everything over WhatsApp and e-mail.
- **Positioning:** for large forwarders CargoAI **complements** cargo.one (door-to-door assembly,
  non-API carriers, tender negotiation by e-mail, Excel inland tariffs). For small and mid-size
  forwarders it is the **main tool**. Do not compete on port-to-port API rates; win on everything that
  still happens in e-mail, Excel, PDF, screenshots and WhatsApp.
- **Roadmap consequence:** two phases follow: (a) tender/lot → per-lane special-rate RFQs and
  (b) door-to-door quote assembly with versioned inland haulage tariffs. The plan is
  `docs/plans/2026-12-10-tender-lot-rfq-and-door-to-door.md`.

## 6. Principles that follow from the vision

- **Model B first, Model A ready**: do not hard-code "the tenant is always a forwarder" deeper than
  needed. New organization-level concepts go on the tenant/organization, not on global constants.
- **Customer-safe by default**: buy prices, carrier identities and supplier data never reach a
  customer-facing surface. In Model A this extends to "a shipper never sees another shipper's data and
  a carrier never sees competing bids".
- **Human in the loop, then measured automation**: an LLM may read and propose; deterministic code
  validates; a human approves anything that commits money or leaves the system – until a phase-8
  decision automates that specific step.
- **Auditability**: every price, RFQ and approval is traceable to its source (e-mail, rate, user action).
- **Privacy**: personal data (contact names, e-mails, message bodies) has a retention period and a
  purge path (KVKK/GDPR).
