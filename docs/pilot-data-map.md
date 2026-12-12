# Pilot data inventory and retention

This inventory describes the forwarder's CargoAI workflow. Complete the pilot-specific entries with the controller before collecting personal data. The local demonstration uses synthetic records.

| Data | Source and purpose | Storage and access | Retention or removal |
| --- | --- | --- | --- |
| Customer identity, shipment locations and pickup address | A customer submits a request. The forwarder reviews shipment details, obtains prices and prepares a quotation. | Tenant customer and quote-request records. The carrier draft includes pickup details only when the carrier is asked to cover pre-carriage. | The sourcing purge excludes customer and quote-request records. The controller must set their separate contractual and statutory schedule. |
| Carrier contacts and RFQ signatures | The forwarder selects recipients and prepares carrier RFQs. | Tenant supplier contacts, RFQs and sender profile. Operator access covers recipient, signature and draft content. | The sourcing purge anonymizes expired inactive contacts and redacts eligible RFQs. A specific contact can be erased with the CLI. The tenant administrator maintains the current staff signature. |
| E-mail envelopes, chat, spreadsheets, PDFs and screenshots | A carrier or operator supplies an offer. The operator matches the RFQ and reviews amounts against the source. | Tenant reply and document tables contain message text, sender, inspected bytes, transcripts, and provenance. | Operator CLI defaults to a dry run. The default configured interval is 24 months. Open reviews are skipped. Purged previews retain coordinates, and approved business records retain amounts. |
| Model inputs | Only for a tenant whose LLM usage is ON after its administrator's recorded consent (see below); otherwise nothing is sent and the operator enters the values by hand. An operator requests extraction or transcription. Text extraction uses reply text and selected shipment fields. An unfamiliar spreadsheet can send a bounded header/row sample. Image transcription requires operator confirmation. | Requests go to the configured model service. Local results and corrections appear in operator review. | Record the actual provider, destination, contract, retention settings and transfer mechanism for each pilot. A local purge cannot erase provider-held copies. |
| Customer quotations | The operator selects an approved offer and creates a sell-price draft in Turkish or English. | Tenant quotation drafts and their linked pricing records. Human-controlled copy or mail download. | Set the customer quotation and correspondence retention schedule before pilot use. |
| Audit and corrections | Staff decisions create action codes, timestamps, record IDs, and reviewed economic changes. | Tenant sourcing events and extraction corrections. Free-text reasons are operator data. | Purge or contact erasure clears linked correction text. Business audit events and identifiers have their own schedule. |
| Benchmarks, exports and backups | An operator may export an anonymized local candidate or download a draft. Infrastructure staff may create database backups. | Human-controlled local files or the approved backup destination. | Review candidate text before sharing. Set expiry and access controls at the destination. After any restore, reapply recorded erasures and purges before serving users. |

## Pilot owner record

Record the controller's registered legal name, address and application channel. Identify the actual processors, recipients, hosting and model regions, the legal basis for each processing purpose, and any international transfer safeguards. Record each retention period and its trigger, the staff member who executes it, backup expiry and restore-test evidence. Keep the signed pilot record outside this public repository.

For an identified erasure request, resolve the data subject and tenant through the controller's verified process. Run `python -m sourcing.cli --tenant-id UUID erase-contact --contact-id UUID` and review the counts, including open offers. Repeat with `--execute` only after authorization. Record the event ID and follow through on exported files, backups and external recipients under the pilot's policy.

The source obligations are described by the [KVKK Authority's notice guidance](https://www.kvkk.gov.tr/Icerik/2033/Aydinlatma-Yukumlulugu-), [deletion and anonymization regulation](https://www.kvkk.gov.tr/Icerik/5441/KISISEL-VERILERIN-SILINMESI-YOK-EDILMESI-VEYA-ANONIM-HALE-GETIRILMESI-HAKKINDA-YONETMELIK) and [international transfers guidance](https://www.kvkk.gov.tr/Icerik/8143/Kisisel-Verilerin-Yurt-Disina-Aktarilmasi-Rehberi).

## Tenant LLM consent (`tenants.llm_usage_enabled`, `tenant_llm_consents`)

LLM usage is OFF for every tenant by default. Tenant content (carrier replies, pasted text, PDF text, screenshots,
spreadsheet headers and samples, `/parse/*` text) is transferred to the model provider (OpenAI, USA) **only after**
the tenant administrator's consent has been recorded and while the setting is ON. The server checks the recorded
consent before every provider call; a missing or unknown record, an inactive tenant or a database error counts as
OFF. Only the host CLI (`python -m auth.cli llm-enable / llm-disable`) changes the setting; the API login cannot.

- Purpose: accountability evidence that the tenant administrator explicitly consented to (or withdrew) LLM use,
  and the exact text version consented to.
- Fields per change (append-only, never updated or deleted by the application): tenant id, sequence number,
  enabled flag, channel (`CLI` or `SEED` for the synthetic demo tenant), administrator name (personal data),
  optional administrator title (personal data), optional evidence reference (for example "signed form
  2026-12-15"), consent version, SHA-256 of the consent text shown, optional reason (mainly for OFF), timestamp.
- Access: shown only by `python -m auth.cli llm-status` on the admin host. Never returned to the browser (the
  browser only receives ON/OFF) and never written to log lines (audit lines carry only the event name and tenant id).
- Retention: kept for the tenant's lifetime as accountability evidence. A migration downgrade refuses to drop the
  table while `CLI` rows exist. Record the controller's deletion trigger for the end of the tenant relationship in
  the pilot owner record.
- Turning the setting OFF stops new provider calls immediately. It cannot recall a call already sent or erase
  copies held by the provider (see the "Model inputs" row).

## Pilot login data (`auth_users`, `auth_sessions`, `auth_login_attempts`)

- `auth_users`: normalized work email, argon2id password hash, role, active flag, timestamps. No name or phone.
  Kept until the operator account is removed by the controller.
- `auth_sessions`: SHA-256 of the session token (never the token), user and tenant ids, created / last seen /
  expiry / revocation times. Sessions end after 2 hours idle or 12 hours absolute (owner decision Q9). Rows
  expired, idle or revoked for more than 7 days are deleted by the daily `python -m auth.cli purge` task; each
  login also deletes its own user's old rows (without pilot RLS, the API purges all of them at login).
- `auth_login_attempts`: SHA-256 of the normalized email and the failure time only; deleted after 24 hours (daily
  purge task, and at each login for that email key). 5 failures per email or 30 per client IP within 15 minutes
  lock login for that key for the rest of the window (owner decision Q7).
- Client IP addresses are not stored or logged; the per-IP failure counter lives in process memory only.
- Under pilot PostgreSQL RLS the auth tables have their own policies: the API login sees a user row only for the
  email being logged in or the resolved session's user, a session row only by its token hash or for its own tenant
  and user, and attempt rows only for the email key being checked. Business transactions see no auth rows.
- Audit log lines carry only event names, reasons and UUIDs. Whether hashed attempt data and a persistent audit
  trail are acceptable is open (plan questions Q5 and Q12).
