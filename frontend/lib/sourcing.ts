import { pricingApi } from "./pricing";

/**
 * Customer-safe carrier sourcing API (plan 2026-11-09, Section 10.2).
 * Only counts and status are ever read from responses; any other key (carrier names, emails,
 * prices, reference codes, ...) is dropped by the parsers below and never reaches the UI.
 */

export const SOURCING_STATUSES = [
  "NONE", "NO_CARRIER_AVAILABLE", "RFQ_DRAFTED", "AWAITING_REPLIES", "RATE_RECEIVED", "CANCELLED",
] as const;
export type SourcingStatus = (typeof SOURCING_STATUSES)[number];

export const CUSTOMER_ROLES = ["BUYER", "SELLER", "UNKNOWN"] as const;
export type CustomerRole = (typeof CUSTOMER_ROLES)[number];

/** Known role or UNKNOWN for anything else (missing, blank, unexpected backend value). */
export function toCustomerRole(value: unknown): CustomerRole {
  const text = typeof value === "string" ? value.trim().toUpperCase() : "";
  return (CUSTOMER_ROLES as readonly string[]).includes(text) ? text as CustomerRole : "UNKNOWN";
}

// Mirrors sourcing/rfq_template.py incoterm_code(): the single Incoterms code named as a whole word.
// Unicode-aware word boundary like Python's re `\b` on str: "DAPİstanbul" is NOT a DAP code.
const INCOTERM_PATTERN = /(?<![\p{L}\p{N}_])(EXW|FCA|FAS|FOB|CFR|CIF|CPT|CIP|DAP|DPU|DAT|DDP)(?![\p{L}\p{N}_])/gu;

export function incotermCode(value: string | null | undefined): string | null {
  const codes = new Set((value ?? "").toUpperCase().match(INCOTERM_PATTERN) ?? []);
  return codes.size === 1 ? [...codes][0] : null;
}

export type ChargeScopeNotice = { kind: "rfq_not_required" | "freight_paid_by_seller"; message: string };

/**
 * Operator notice derived from incoterm + customer role (Incoterms 2020); mirrors charge_scope() in
 * sourcing/rfq_template.py, which stays the authority (the backend rejects with RFQ_NOT_REQUIRED).
 */
export function chargeScopeNotice(incoterm: string | null | undefined, role: CustomerRole): ChargeScopeNotice | null {
  const code = incotermCode(incoterm);
  if (role === "BUYER" && code && ["DAP", "DPU", "DDP"].includes(code)) {
    return { kind: "rfq_not_required", message: `Under ${code} the seller arranges and pays carriage to the destination. No carrier RFQ is needed for a buyer.` };
  }
  if (role === "SELLER" && code === "EXW") {
    return { kind: "rfq_not_required", message: "Under EXW the buyer collects the goods and arranges all carriage. No carrier RFQ is needed for a seller." };
  }
  if (role === "BUYER" && code && ["CFR", "CIF", "CPT", "CIP"].includes(code)) {
    return { kind: "freight_paid_by_seller", message: `Freight is paid by the seller under ${code}. Carriers will be asked for destination charges only.` };
  }
  return null;
}

/** Reviewed shipment fields; mirrors the backend model (extra="forbid", no tenant id). */
export type SourcingRequestBody = {
  origin_location_id: string;
  destination_location_id: string;
  equipment_type_id: string;
  container_count: number;
  effective_date: string;
  requested_currency: string;
  dangerous_goods: false;
  incoterm?: string;
  customer_id?: string;
  commodity?: string;
  gross_weight_kg?: string;
  customer_role?: CustomerRole;
  pickup_address?: string;
  delivery_address?: string;
};

export type SourcingStartResult = {
  quote_request_id: string;
  sourcing_status: SourcingStatus | null;
  rfq_drafts_created: number;
  already_existed: boolean;
  nothing_sent: boolean;
};

export type SourcingStatusResult = {
  quote_request_id: string;
  sourcing_status: SourcingStatus | null;
  rfq_drafts: number;
  rfqs_sent: number;
  /** RFQs cancelled (also after sending); null when an older backend omits it. */
  rfqs_cancelled: number | null;
  replies_received: number;
  rate_available: boolean;
  rfqs_overdue: number | null;
};

type SourcingInput = {
  origin_location_id: string; destination_location_id: string; equipment_type_id: string;
  container_count: number; effective_date: string; requested_currency: string; dangerous_goods: boolean;
  incoterm?: string | null; customer_id?: string | null; commodity?: string | null; gross_weight_kg?: string | null;
  customer_role?: string | null; pickup_address?: string | null; delivery_address?: string | null;
};

const unexpected = () => new Error("The sourcing API returned an unexpected response.");

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function count(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) throw unexpected();
  return value;
}

function flag(value: unknown): boolean {
  if (typeof value !== "boolean") throw unexpected();
  return value;
}

function requestId(value: unknown): string {
  if (typeof value !== "string" || !value.trim()) throw unexpected();
  return value;
}

function status(value: unknown): SourcingStatus | null {
  return typeof value === "string" && (SOURCING_STATUSES as readonly string[]).includes(value) ? value as SourcingStatus : null;
}

// Mirrors the backend rule in sourcing/models.py (_WEIGHT): up to 15 integer digits, up to 3 decimals.
const GROSS_WEIGHT_PATTERN = /^\d{1,15}(\.\d{1,3})?$/;

/**
 * Validates an optional gross weight in kg typed by the user. Returns an error message, or null when
 * the value is empty or valid. Valid: plain decimal, greater than zero, at most 3 decimals, dot as the
 * decimal separator. Rejected: zero, negatives, exponent notation, separators, other text.
 */
export function grossWeightError(value: string | null | undefined): string | null {
  const text = (value ?? "").trim();
  if (!text) return null;
  if (!GROSS_WEIGHT_PATTERN.test(text) || !/[1-9]/.test(text)) {
    return "Gross weight must be a positive number in kg with at most 3 decimals (for example 12500 or 12500.5).";
  }
  return null;
}

/** Today's date in the browser's local time zone as YYYY-MM-DD. */
export function localIsoDate(now: Date = new Date()): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

/**
 * Warning (never a blocker) when the cargo-ready / pricing date lies before today: carriers receive
 * this date in RFQs. Returns null for empty, malformed, today or future dates.
 */
export function pastCargoReadyWarning(value: string | null | undefined, today: string = localIsoDate()): string | null {
  const text = (value ?? "").trim();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(text) || text >= today) return null;
  return `Cargo ready date ${text} is in the past. Check it before requesting carrier rates; carriers will see this date.`;
}

/**
 * Builds the POST body from an explicit allowlist. Unknown keys (e.g. a tenant id) are never copied.
 * Empty optional values are omitted. Throws if the shipment is not sourceable (DG must be false).
 */
export function buildSourcingRequest(input: SourcingInput): SourcingRequestBody {
  if (input.dangerous_goods !== false) throw new Error("Dangerous-goods shipments cannot be sourced.");
  if (!Number.isSafeInteger(input.container_count) || input.container_count <= 0) {
    throw new Error("Container quantity must be a positive whole number.");
  }
  const weightError = grossWeightError(input.gross_weight_kg);
  if (weightError) throw new Error(weightError);
  const body: SourcingRequestBody = {
    origin_location_id: input.origin_location_id,
    destination_location_id: input.destination_location_id,
    equipment_type_id: input.equipment_type_id,
    container_count: input.container_count,
    effective_date: input.effective_date,
    requested_currency: input.requested_currency,
    dangerous_goods: false,
  };
  for (const key of ["incoterm", "customer_id", "commodity", "gross_weight_kg", "pickup_address", "delivery_address"] as const) {
    const value = input[key];
    if (typeof value === "string" && value.trim()) body[key] = value.trim();
  }
  if (input.customer_role != null && input.customer_role !== "") body.customer_role = toCustomerRole(input.customer_role);
  return body;
}

export function parseStartResult(data: unknown): SourcingStartResult {
  if (!isRecord(data)) throw unexpected();
  return {
    quote_request_id: requestId(data.quote_request_id),
    sourcing_status: status(data.sourcing_status),
    rfq_drafts_created: count(data.rfq_drafts_created),
    already_existed: flag(data.already_existed),
    nothing_sent: flag(data.nothing_sent),
  };
}

export function parseStatusResult(data: unknown): SourcingStatusResult {
  if (!isRecord(data)) throw unexpected();
  return {
    quote_request_id: requestId(data.quote_request_id),
    sourcing_status: status(data.sourcing_status),
    rfq_drafts: count(data.rfq_drafts),
    rfqs_sent: count(data.rfqs_sent),
    rfqs_cancelled: data.rfqs_cancelled === undefined || data.rfqs_cancelled === null ? null : count(data.rfqs_cancelled),
    replies_received: count(data.replies_received),
    rate_available: flag(data.rate_available),
    rfqs_overdue: data.rfqs_overdue === undefined || data.rfqs_overdue === null ? null : count(data.rfqs_overdue),
  };
}

export async function startSourcing(body: SourcingRequestBody): Promise<SourcingStartResult> {
  return parseStartResult(await pricingApi<unknown>("/sourcing/requests", buildSourcingRequest(body)));
}

export async function getSourcingStatus(quoteRequestId: string): Promise<SourcingStatusResult> {
  if (!quoteRequestId.trim()) throw new Error("Missing sourcing request id.");
  return parseStatusResult(await pricingApi<unknown>(`/sourcing/requests/${encodeURIComponent(quoteRequestId)}`));
}
