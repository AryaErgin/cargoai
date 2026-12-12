/** Operator-only client. Keep imports of this module inside the internal workspace. */
import { LoginRequired, redirectToLogin } from "./session";
import { ApiError, apiBaseUrl, errorFromResponse } from "./pricing";

type Parser<T> = (input: unknown) => T;
const invalid = (): never => { throw new Error("The operator API returned an unexpected response."); };
const str: Parser<string> = value => typeof value === "string" ? value : invalid();
const id: Parser<string> = value => typeof value === "string" && value.trim() ? value : invalid();
const bool: Parser<boolean> = value => typeof value === "boolean" ? value : invalid();
const count: Parser<number> = value => typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : invalid();
const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : invalid();
const list = <T>(parse: Parser<T>): Parser<T[]> => value => Array.isArray(value) ? value.map(parse) : invalid();
const nullable = <T>(parse: Parser<T>): Parser<T | null> => value => value === null ? null : parse(value);
const optional = <T>(parse: Parser<T>): Parser<T | null> => value => value == null ? null : parse(value);
function choice<const T extends readonly string[]>(allowed: T): Parser<T[number]> {
  return value => typeof value === "string" && allowed.includes(value) ? value : invalid();
}
function shape<S extends Record<string, Parser<unknown>>>(fields: S): Parser<{[K in keyof S]: ReturnType<S[K]>}> {
  return input => {
    const data = record(input);
    const result = Object.fromEntries(Object.entries(fields).map(([key, parse]) => [key, parse(data[key])]));
    return result as {[K in keyof S]: ReturnType<S[K]>};
  };
}

export const matchStates = ["UNMATCHED", "AMBIGUOUS", "MATCHED", "IGNORED"] as const;
export const quoteStates = ["PENDING_EXTRACTION", "EXTRACTION_FAILED", "NEEDS_REVIEW", "APPROVED", "REJECTED", "DECLINED"] as const;
export const components = ["PICKUP", "ORIGIN", "FREIGHT", "DESTINATION", "DELIVERY"] as const;
export const severities = ["BLOCKING", "ACK", "INFO"] as const;
const rfqState = choice(["DRAFT", "APPROVED", "SENT", "REPLIED", "CLOSED", "CANCELLED"]);
const method = nullable(choice(["REFERENCE_CODE", "IN_REPLY_TO", "MANUAL"]));
const amount = nullable(str);
const textOrNull = nullable(str);
const documentShape = shape({document_id: id, kind: choice(["XLSX","PDF","IMAGE","UNSUPPORTED"]),
  original_filename: textOrNull, parse_status: choice(["PENDING","PARSED","NO_TEXT_LAYER","REJECTED","FAILED"]),
  parse_error_code: textOrNull});
const coordinate: Parser<number> = v => typeof v === "number" && Number.isFinite(v) ? v : invalid();
const box: Parser<number[]> = v => Array.isArray(v) && v.length === 4 ? v.map(coordinate) : invalid();
export const parseSource = shape({kind: choice(["MESSAGE_TEXT","SHEET_CELL","PDF_TEXT","IMAGE_REGION","MANUAL"]),
  locator: choice(["EXACT","LLM_HINT","NOT_FOUND"]), text_window: optional(str), char_start: optional(count),
  char_end: optional(count), document_id: optional(id), purged: bool, page_no: optional(count),
  sheet_name: optional(str), cell_ref: optional(str), cells: optional(list(shape({cell_ref: id, value: str}))), bbox: optional(box)});
const integer: Parser<number> = value => typeof value === "number" && Number.isSafeInteger(value) ? value : invalid();
const issueCounts = shape({BLOCKING: count, ACK: count, INFO: count});
const offer = shape({quote_id: id, carrier: str, status: choice(["APPROVED","NEEDS_REVIEW"]), total: nullable(str),
  total_basis: choice(["APPROVED_LINES","DRAFT_LINES"]), valid_to: textOrNull, days_left: nullable(integer),
  transit_days_min: nullable(count), transit_days_max: nullable(count), free_time_text: textOrNull,
  missing_components: list(choice(components)), issue_counts: issueCounts, issue_codes: list(str)});
export const parseComparison = shape({selected_carrier_quote_id: nullable(id), requested_currency: str, rows: list(offer)});
const parseCustomerDraft = shape({draft_id:id, subject:str, body:str, sell_total:str, currency:str, existing: optional(bool),
  excluded_components:list(choice(components))});
const reminders = shape({
  overdue: list(shape({rfq_id: id, reference_code:str, carrier:str, response_due_at:str, followup_count:count, can_follow_up:bool, skip_reason:optional(str)})),
  expiring: list(shape({id, kind:str, label:str, valid_to:str}))});
export const parseIssue = shape({code: id, severity: choice(severities), line_id: optional(id),
  message: optional(str), params: optional(shape({component: optional(str)}))});
export type Issue = ReturnType<typeof parseIssue>;
const issueList: Parser<Issue[]> = value => value === null ? [] : list(parseIssue)(value);
const replyFields = {message_id: id, subject: textOrNull, from_address: textOrNull,
  received_at: str, match_status: choice(matchStates), match_method: method, warnings: list(str)};
export const parseReply = shape(replyFields);
const suggestion = shape({rfq_id: id, reference_code: id, carrier: str});
export const parseReplyDetail = shape({...replyFields, body_text: textOrNull, reply_text: textOrNull,
  carrier_quote_id: nullable(id), suggestions: list(suggestion), documents: optional(list(documentShape))});
export const parseReceipt = shape({message_id: id, match_status: choice(matchStates), match_method: method,
  carrier_rfq_id: nullable(id), carrier_quote_id: nullable(id), warnings: list(str), duplicate: bool});
const summaryFields = {quote_id: id, status: choice(quoteStates), carrier: str, reference_code: str,
  origin: str, destination: str, issue_counts: issueCounts};
export const parseQuoteSummary = shape(summaryFields);
export const parseLine = shape({line_id: id, line_source: choice(["EXTRACTED","MANUAL","SUBMITTED"]), raw_label: str, charge_type_code: textOrNull, component: textOrNull,
  amount_text: str, amount, currency: textOrNull, basis: textOrNull, equipment_code: textOrNull, mandatory: bool,
  status: choice(["PROPOSED", "EDITED", "ACCEPTED", "DISCARDED"]), evidence: textOrNull,
  quoted_pol_text: textOrNull, quoted_pod_text: textOrNull, validation_issues: issueList, created_rate_charge_id: optional(id)});
export const parseQuote = shape({...summaryFields, reply_text: textOrNull, requested_components: list(choice(components)),
  extraction_attempts: count, attempts_left: count, valid_from: textOrNull, valid_to: textOrNull,
  transit_days_min: nullable(count), transit_days_max: nullable(count), free_time_text: textOrNull, notes: textOrNull,
  validation_issues: issueList, lines: list(parseLine)});
const parseQuoteMutation = shape({quote_id: id, status: choice(quoteStates), line_id: optional(id)});
const parseApproval = shape({quote_id: id, status: choice(["APPROVED"]), rate_sheet_id: id,
  rate_ids: list(id), quote_request_priceable: bool, rate_warnings: list(shape({code:id, rate_id:id}))});
const requestFields = {quote_request_id: id, origin: textOrNull, destination: textOrNull, equipment: textOrNull,
  effective_date: str, sourcing_status: str, rfq_drafts: count, rfqs_sent: count,
  rfqs_cancelled: count, replies_received: count};
export const parseRequest = shape(requestFields);
export const parseRfq = shape({rfq_id: id, reference_code: str, carrier: str, recipient_email: str,
  status: rfqState, subject: str, body: str, response_due_at: str});
const parseRequestDetail = shape({...requestFields, rfqs: list(parseRfq)});
export type ReplyDetail = ReturnType<typeof parseReplyDetail>;
export type Quote = ReturnType<typeof parseQuote>;
export type Line = ReturnType<typeof parseLine>;
export type Rfq = ReturnType<typeof parseRfq>;
export type Receipt = ReturnType<typeof parseReceipt>;
export type Source = ReturnType<typeof parseSource>;
export type Offer = ReturnType<typeof offer>;
export type CustomerDraft = ReturnType<typeof parseCustomerDraft>;
export type ReplyDocument = ReturnType<typeof documentShape>;
/** Read-only tenant LLM state. Only these three fields are kept; anything else in the response is dropped. */
export const parseLlmSettings = shape({enabled: bool, changed_at: textOrNull, consent_version: textOrNull});
export type LlmSettings = ReturnType<typeof parseLlmSettings>;

const d2dStatus = choice(["PRICED","MISSING","EXCLUDED","OUT_OF_SCOPE"]);
const d2dCandidate = shape({row_id: id, family: str, version_no: integer, place_text: str, weight_max_kg: nullable(str),
  amount: str, currency: str, basis: str, shipment_cost: optional(str), cheapest: optional(bool)});
const d2dComponent = shape({component: choice(components), status: d2dStatus,
  source_kind: nullable(choice(["TARIFF","CARRIER_OFFER","STORED_RATE"])), buy_amount: amount, sell_amount: amount,
  source_label: optional(str), override: optional(bool), candidates: optional(list(d2dCandidate))});
export const parseD2DPreview = shape({status: choice(["PRICED","BLOCKED"]), currency: str, components: list(d2dComponent),
  buy_total: amount, sell_total: amount, excluded: list(str), issues: list(parseIssue), preview_token: id,
  valid_until: textOrNull});
const parseD2DQuote = shape({quote_id: id, sell_total: str, currency: str, valid_until: textOrNull});
const parseD2DDraft = shape({draft_id: id, subject: str, body: str, sell_total: str, currency: str, existing: optional(bool)});
export type D2DPreview = ReturnType<typeof parseD2DPreview>;
export type D2DComponent = ReturnType<typeof d2dComponent>;
export type D2DChoice = {overrides: Record<string, {kind: "TARIFF_ROW"; id: string}>; excluded: string[]};
export type D2DDraft = ReturnType<typeof parseD2DDraft>;

export class OperatorModeDisabled extends Error {
  constructor() { super("Operator mode is disabled. Enable local internal operator access on the backend."); }
}
const root = () => apiBaseUrl() + "/internal/sourcing";
async function request(path: string, init: RequestInit = {}, base = root()) {
  let response: Response;
  // Cookies are sent so a pilot login session reaches the operator API; the local demo sets no cookie.
  try { response = await fetch(base + path, {...init, cache: "no-store", credentials: "include"}); }
  catch (error) {
    if (init.signal?.aborted) throw error;
    throw new ApiError("Could not reach the operator API.", 0);
  }
  if (response.status === 401) { redirectToLogin(); throw new LoginRequired(); }
  if (response.status === 403) throw new OperatorModeDisabled();
  if (!response.ok) throw errorFromResponse(response.status, await response.json().catch(() => null));
  return response;
}
async function get<T>(path: string, parse: Parser<T>, signal?: AbortSignal) {
  return parse(await (await request(path, {signal})).json());
}
async function post<T>(path: string, body: unknown, parse: Parser<T>) {
  const response = await request(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  return parse(await response.json());
}
export const pageSize = 25;
const page = (offset: number, key: string, status: string) => {
  const params = new URLSearchParams({limit: String(pageSize), offset: String(offset)});
  if (status) params.set(key, status);
  return "?" + params.toString();
};
const part = encodeURIComponent;
async function fileBlob(path: string, contentType: string, signal?: AbortSignal) {
  const response = await request(path, {signal});
  if (response.headers.get("content-type")?.split(";")[0].trim().toLowerCase() !== contentType) return invalid();
  return response.blob();
}
export const operator = {
  llmSettings: (signal?: AbortSignal) => get("/settings/llm", parseLlmSettings, signal),
  chat: (text: string, rfq: string) => post("/replies/chat", {text, ...(rfq ? {carrier_rfq_id:rfq} : {})}, parseReceipt),
  image: async (file: File, rfq: string) => {
    const response = await request("/replies/image" + (rfq ? "?" + new URLSearchParams({carrier_rfq_id:rfq}) : ""),
      {method:"POST",headers:{"Content-Type":file.type},body:file});
    return parseReceipt(await response.json());
  },
  parseDocument: (key: string, confirmed: boolean) => post("/documents/" + part(key) + "/parse", {pii_confirmed:confirmed}, shape({})),
  source: (kind: "quote-lines" | "rate-charges", key: string, signal?: AbortSignal) =>
    get("/"+kind+"/"+part(key)+"/source", parseSource, signal),
  imageContent: (key: string, signal?: AbortSignal) => fileBlob("/documents/"+part(key)+"/content","image/png",signal),
  comparison: (key: string, signal?: AbortSignal) => get("/quote-requests/"+part(key)+"/comparison",parseComparison,signal),
  selectOffer: (key: string, quote: string) => post("/quote-requests/"+part(key)+"/select-offer",
    {carrier_quote_id:quote}, shape({selected_carrier_quote_id:id})),
  customerDraft: (key: string, language: string, ack: boolean, confirmFreeTime: boolean) => post("/quote-requests/"+part(key)+"/customer-draft",
    {language, acknowledged_warnings:ack ? ["RATE_SCOPE_INCOMPLETE"] : [], ...(confirmFreeTime ? {confirm_free_time:true} : {})}, parseCustomerDraft),
  d2dPreview: (key: string, body: D2DChoice) => post("/quote-requests/"+part(key)+"/door-to-door/preview", body, parseD2DPreview),
  d2dAssemble: (key: string, body: D2DChoice, token: string, acks: string[]) => post("/quote-requests/"+part(key)+"/door-to-door/assemble",
    {...body, preview_token: token, acknowledged_warnings: acks}, parseD2DQuote),
  d2dDraft: (key: string, quote: string, language: string) => post("/quote-requests/"+part(key)+"/door-to-door/customer-draft",
    {quote_id: quote, language}, parseD2DDraft),
  customerEml: (key: string) => fileBlob("/customer-drafts/"+part(key)+"/eml","message/rfc822"),
  reminders: (days: string, signal?: AbortSignal) => get("/reminders" + (days ? "?"+new URLSearchParams({days}) : ""), reminders,signal),
  followupEml: (key: string) => fileBlob("/rfqs/"+part(key)+"/followup-eml","message/rfc822"),
  followupSent: (key: string) => post("/rfqs/"+part(key)+"/followup-sent",{},shape({})),
  replies: (status: string, offset: number, signal?: AbortSignal) =>
    get("/replies" + page(offset, "match_status", status), list(parseReply), signal),
  reply: (key: string, signal?: AbortSignal) => get("/replies/" + part(key), parseReplyDetail, signal),
  upload: async (file: File) => {
    const response = await request("/replies/eml", {method: "POST", headers: {"Content-Type": "message/rfc822"}, body: file});
    return parseReceipt(await response.json());
  },
  paste: (body: {text: string; subject?: string; from_address?: string}) => post("/replies/text", body, parseReceipt),
  assign: (key: string, rfq: string, reassign = false) =>
    post("/replies/" + part(key) + (reassign ? "/reassign" : "/assign"), {carrier_rfq_id: rfq}, parseReceipt),
  ignore: (key: string, reason: string) => post("/replies/" + part(key) + "/ignore", {reason}, parseReceipt),
  quotes: (status: string, offset: number, signal?: AbortSignal) =>
    get("/quotes" + page(offset, "status", status), list(parseQuoteSummary), signal),
  quote: (key: string, signal?: AbortSignal) => get("/quotes/" + part(key), parseQuote, signal),
  extract: (key: string, replace: boolean) => post("/quotes/" + part(key) + "/extract", {replace_reviewed: replace}, parseQuote),
  editQuote: (key: string, body: Record<string, unknown>) => post("/quotes/" + part(key) + "/update", body, parseQuoteMutation),
  saveLine: (key: string, line: string | null, body: Record<string, unknown>) =>
    post("/quotes/" + part(key) + "/lines" + (line ? "/" + part(line) + "/update" : ""), body, parseQuoteMutation),
  approve: (key: string, codes: string[], priority: number) =>
    post("/quotes/" + part(key) + "/approve", {acknowledged_warnings: codes, priority}, parseApproval),
  close: (key: string, action: "reject" | "decline", reason: string) =>
    post("/quotes/" + part(key) + "/" + action, reason ? {reason} : {}, parseQuoteMutation),
  requests: (offset: number, signal?: AbortSignal) => get("/requests" + page(offset, "status", ""), list(parseRequest), signal),
  request: (key: string, signal?: AbortSignal) => get("/requests/" + part(key), parseRequestDetail, signal),
  rfq: (key: string, action: "update" | "approve" | "mark-sent" | "cancel", body = {}) =>
    post("/rfqs/" + part(key) + "/" + action, body, parseRfq),
  eml: (key: string, from: string) => fileBlob("/rfqs/" + part(key) + "/eml?" + new URLSearchParams({from_address: from}),"message/rfc822"),
};


// --- Inland haulage tariffs and service fees (operator only) ---------------------------------------------------
const internalRoot = () => apiBaseUrl() + "/internal";
const tariffIssue = shape({code: id, severity: choice(severities), params: optional(record)});
const haulageMapping = shape({header_row: integer, place_col: textOrNull, province_col: textOrNull,
  district_col: textOrNull, port_col: textOrNull, currency_col: textOrNull, weight_col: textOrNull, weight_unit: textOrNull,
  equipment_columns: list(shape({equipment: str, column: str, currency: textOrNull}))});
export type HaulageMapping = ReturnType<typeof haulageMapping>;
const versionSummary = shape({version_id: id, family_id: id, version_no: integer, status: choice(["DRAFT","ACTIVE","SUPERSEDED","REJECTED"]),
  valid_from: str, valid_to: textOrNull, created_from: str, adjustment_percent: textOrNull, original_filename: textOrNull,
  rows_count: count, amounts_to_confirm: count, issues: list(tariffIssue), mapping_source: textOrNull,
  mapping: optional(shape({sheets: list(shape({sheet: str, mapping: optional(haulageMapping), origin: textOrNull}))})),
  content_available: optional(bool)});
const tariffRow = shape({row_id: id, place_text: str, port_text: str, equipment: textOrNull, weight_max_kg: textOrNull,
  amount: textOrNull, amount_text: textOrNull, currency: str, basis: str, cell_ref: textOrNull});
export const parseFamily = shape({family_id: id, name: str, direction: choice(["PRE_CARRIAGE","ON_CARRIAGE","BOTH"]),
  supplier_name: textOrNull, default_currency: textOrNull, active_version: nullable(versionSummary), draft_version_ids: list(id)});
const parseVersion = (input: unknown) => ({...versionSummary(input), rows: list(tariffRow)(record(input).rows)});
const diffItem = shape({row_key: id, kind: str, place_text: textOrNull, port_text: textOrNull, old_amount: textOrNull,
  new_amount: textOrNull, old_currency: textOrNull, new_currency: textOrNull, pct: textOrNull});
const parseDiff = (input: unknown) => {
  const data = record(input);
  const summary = shape({added: count, removed: count, changed: count, unchanged: count, pct_min: textOrNull,
    pct_median: textOrNull, pct_max: textOrNull})(data.summary);
  const kind = str(data.kind);
  const items = kind === "changed" ? list(diffItem)(data.items) : list(tariffRow)(data.items).map(row => ({row_key: row.row_id,
    kind, place_text: row.place_text, port_text: row.port_text, old_amount: kind === "removed" ? row.amount : null,
    new_amount: kind === "added" ? row.amount : null, old_currency: row.currency, new_currency: row.currency, pct: null}));
  return {kind, total: count(data.total), items, summary, issues: list(tariffIssue)(data.issues)};
};
export const parseFee = shape({fee_id: id, code: str, port_name: textOrNull, amount: str, currency: str, valid_from: str,
  valid_to: textOrNull, is_active: bool});
export type Family = ReturnType<typeof parseFamily>;
export type TariffVersion = ReturnType<typeof parseVersion>;
export type TariffDiff = ReturnType<typeof parseDiff>;
export type Fee = ReturnType<typeof parseFee>;
export type UploadParams = {family_id?: string; family_name?: string; direction?: string; valid_from: string;
  valid_to?: string; default_currency?: string; filename?: string};
const iget = async <T>(path: string, parse: Parser<T>, signal?: AbortSignal) =>
  parse(await (await request(path, {signal}, internalRoot())).json());
const ipost = async <T>(path: string, body: unknown, parse: Parser<T>) => parse(await (await request(path,
  {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}, internalRoot())).json());
const T = "/inland-tariffs";
export const inland = {
  families: (signal?: AbortSignal) => iget(T, list(parseFamily), signal),
  version: (key: string, offset: number, signal?: AbortSignal) =>
    iget(T + "/versions/" + part(key) + "?" + new URLSearchParams({limit: String(pageSize), offset: String(offset)}), parseVersion, signal),
  diff: (key: string, kind: string, signal?: AbortSignal) =>
    iget(T + "/versions/" + part(key) + "/diff?" + new URLSearchParams({kind, limit: "100"}), parseDiff, signal),
  upload: async (params: UploadParams, file: File) => {
    const query = new URLSearchParams(Object.entries(params).filter(([, v]) => v) as [string, string][]);
    const response = await request(T + "/upload?" + query, {method: "POST",
      headers: {"Content-Type": "application/octet-stream"}, body: file}, internalRoot());
    return versionSummary(await response.json());
  },
  confirmMapping: (key: string, mappings: Record<string, HaulageMapping>) =>
    ipost(T + "/versions/" + part(key) + "/mapping", {mappings}, versionSummary),
  mapColumns: (key: string) => ipost(T + "/versions/" + part(key) + "/map-columns", {}, versionSummary),
  confirmAmount: (key: string, row: string, value: string) =>
    ipost(T + "/versions/" + part(key) + "/rows/" + part(row) + "/confirm-amount", {amount: value}, versionSummary),
  activate: (key: string, acks: string[]) => ipost(T + "/versions/" + part(key) + "/activate", {acknowledged_warnings: acks}, versionSummary),
  reject: (key: string, reason: string) => ipost(T + "/versions/" + part(key) + "/reject", {reason}, versionSummary),
  adjust: (family: string, body: {percent: string; valid_from: string; reason: string}) =>
    ipost(T + "/families/" + part(family) + "/adjust", body, versionSummary),
  fees: (signal?: AbortSignal) => iget("/service-fees", list(parseFee), signal),
  createFee: (body: {code: string; amount: string; currency: string; valid_from: string}) => ipost("/service-fees", body, parseFee),
  closeFee: (key: string, validTo: string) => ipost("/service-fees/" + part(key) + "/close", validTo ? {valid_to: validTo} : {}, parseFee),
};
