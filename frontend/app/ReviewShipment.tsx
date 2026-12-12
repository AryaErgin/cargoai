"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, pricingApi, scopeExclusions, type Lookups, type CustomerQuote, type Option } from "../lib/pricing";
import {
  buildSourcingRequest, chargeScopeNotice, grossWeightError, pastCargoReadyWarning, toCustomerRole, type SourcingRequestBody,
} from "../lib/sourcing";
import QuotationDraft from "./QuotationDraft";
import SourcingRequest from "./SourcingRequest";

type Shipment = {
  origin_location_id: string; destination_location_id: string; equipment_type_id: string;
  container_count: string; effective_date: string; requested_currency: string;
  dangerous_goods: string; customer_id: string; incoterm: string;
  // Sourcing-only fields: shared with carriers in RFQs, never sent to /quote/spot (extra="forbid").
  commodity: string; gross_weight_kg: string;
  // BUYER/SELLER/UNKNOWN; with the incoterm it decides which charges carriers are asked for.
  customer_role: string;
  // Sourcing-only: shared with carriers when pre-carriage is requested (e.g. SELLER + FCA/FOB).
  pickup_address: string;
  // Sourcing-only: door delivery address, shared with carriers when on-carriage is requested. Not sent to
  // /quote/spot (door-to-door pricing is a later group).
  delivery_address: string;
};

function initialWeight(value: unknown): string {
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return typeof value === "string" ? value.trim() : "";
}

export default function ReviewShipment({ extracted }: { extracted: Record<string, unknown> }) {
  const [shipment, setShipment] = useState<Shipment>({
    origin_location_id: "", destination_location_id: "", equipment_type_id: "",
    container_count: extracted.container_count == null ? "" : String(extracted.container_count),
    effective_date: typeof extracted.cargo_ready_date === "string" ? extracted.cargo_ready_date : "",
    requested_currency: "USD", dangerous_goods: typeof extracted.dangerous_goods === "boolean" ? String(extracted.dangerous_goods) : "",
    customer_id: "", incoterm: typeof extracted.incoterm === "string" ? extracted.incoterm : "",
    commodity: typeof extracted.commodity === "string" ? extracted.commodity.trim() : "",
    gross_weight_kg: initialWeight(extracted.gross_weight_kg),
    customer_role: "UNKNOWN",
    // Never prefilled from parser output: an LLM-extracted place could silently add pre-carriage to the
    // carrier RFQ and share unreviewed text with carriers. The operator types it deliberately.
    pickup_address: "",
    delivery_address: "",
  });
  const [lookups, setLookups] = useState<Lookups | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [quote, setQuote] = useState<CustomerQuote | null>(null);
  const [scopeAcknowledged, setScopeAcknowledged] = useState(false);
  const exclusions = quote ? scopeExclusions(quote) : [];
  const [loading, setLoading] = useState(false);
  const [initializing, setInitializing] = useState(true);
  // Set only when the last calculation failed with NO_RATE_FOUND; keyed by the pricing revision.
  const [sourcing, setSourcing] = useState<{ revision: number; request: SourcingRequestBody; blockedReason: string | null } | null>(null);
  const weightError = grossWeightError(shipment.gross_weight_kg);
  const pastDateWarning = pastCargoReadyWarning(shipment.effective_date);
  const scopeNotice = chargeScopeNotice(shipment.incoterm, toCustomerRole(shipment.customer_role));
  const revision = useRef(0);
  const alive = useRef(true);

  useEffect(() => {
    alive.current = true;
    let cancelled = false;
    const initialRevision = revision.current;
    async function initialize() {
      try {
        const choices = await pricingApi<Lookups>("/quote/lookups");
        if (cancelled) return;
        setLookups(choices);
        const fields = [
          ["origin_location_id", "location", extracted.origin, choices.locations],
          ["destination_location_id", "location", extracted.destination, choices.locations],
          ["equipment_type_id", "equipment", extracted.unsupported_equipment ? null : extracted.container_type, choices.equipment],
        ] as const;
        const messages: string[] = [];
        const matches = await Promise.all(fields.map(async ([field, kind, value, options]) => {
          if (typeof value !== "string" || !value.trim()) {
            messages.push(`${field.replaceAll("_", " ")}: not resolved; select a value.`);
            return [field, ""];
          }
          try {
            const match = await pricingApi<{ id: string }>(`/quote/lookups/resolve?kind=${kind}&value=${encodeURIComponent(value)}`);
            if (!options.some(option => option.id === match.id)) throw new Error("Unsupported equipment");
            return [field, match.id];
          } catch (failure) {
            messages.push(`${value}: ${failure instanceof Error ? failure.message : "unresolved"} Select explicitly.`);
            return [field, ""];
          }
        }));
        if (cancelled) return;
        setWarnings(messages);
        if (revision.current === initialRevision) setShipment(current => ({
          ...current, ...Object.fromEntries(matches), customer_role: toCustomerRole(choices.default_customer_role),
        }));
      } catch (failure) {
        if (!cancelled) setError(failure instanceof Error ? failure.message : "Lookups unavailable");
      } finally { if (!cancelled) setInitializing(false); }
    }
    void initialize();
    return () => { cancelled = true; alive.current = false; revision.current++; };
  }, [extracted]);

  function edit(field: keyof Shipment, value: string) {
    revision.current++;
    setShipment(current => ({ ...current, [field]: value }));
    setQuote(null); setError(null); setLoading(false); setSourcing(null);
  }

  function calculate(event: FormEvent) {
    event.preventDefault();
    void runCalculation();
  }

  async function runCalculation() {
    setScopeAcknowledged(false);
    setQuote(null); setError(null); setSourcing(null);
    if (!shipment.origin_location_id || !shipment.destination_location_id || !shipment.equipment_type_id ||
        !shipment.effective_date || !/^[A-Z]{3}$/.test(shipment.requested_currency) || shipment.dangerous_goods === "" ||
        !/^[1-9]\d*$/.test(shipment.container_count) || !Number.isSafeInteger(Number(shipment.container_count))) {
      setError("Select locations and supported equipment, enter a positive whole-number quantity, pricing date, three-letter currency, and confirm dangerous-goods status.");
      return;
    }
    const submittedRevision = ++revision.current;
    setLoading(true);
    const { commodity, gross_weight_kg: grossWeight, customer_role: customerRole,
      pickup_address: pickupAddress, delivery_address: deliveryAddress, ...pricingFields } = shipment;
    const payload = {
      ...pricingFields, container_count: Number(shipment.container_count), dangerous_goods: shipment.dangerous_goods === "true",
      customer_id: shipment.customer_id || null, incoterm: shipment.incoterm || null,
      customer_role: toCustomerRole(customerRole), has_pickup_address: Boolean(pickupAddress.trim()),
    };
    try {
      const result = await pricingApi<CustomerQuote>("/quote/spot", payload);
      if (alive.current && revision.current === submittedRevision) setQuote(result);
    } catch (failure) {
      if (!alive.current || revision.current !== submittedRevision) return;
      setError(failure instanceof Error ? failure.message : "Pricing failed");
      if (failure instanceof ApiError && failure.code === "NO_RATE_FOUND" && !payload.dangerous_goods) {
        // Weight is irrelevant to pricing, so an invalid weight does not block Calculate; it only blocks
        // the carrier request (the panel is cleared and rebuilt when the weight is edited).
        const invalidWeight = grossWeightError(grossWeight);
        const role = toCustomerRole(customerRole);
        const notice = chargeScopeNotice(payload.incoterm, role);
        setSourcing({
          revision: submittedRevision,
          request: buildSourcingRequest({ ...payload, commodity, gross_weight_kg: invalidWeight ? null : grossWeight, customer_role: role,
            pickup_address: pickupAddress, delivery_address: deliveryAddress }),
          blockedReason: invalidWeight ? "Correct the gross weight before requesting carrier rates."
            : notice?.kind === "rfq_not_required" ? notice.message : null,
        });
      }
    } finally { if (alive.current && revision.current === submittedRevision) setLoading(false); }
  }

  function selector(label: string, field: keyof Shipment, options: Option[], optional = false) {
    return <label>{label}<select value={shipment[field]} onChange={event => edit(field, event.target.value)}>
      <option value="">{optional ? "Default customer pricing" : "Unresolved — select"}</option>
      {options.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
    </select></label>;
  }

  return <section className="result-card" aria-label="Review shipment">
    <h3>Review shipment</h3>
    <p>Confirm extracted values before calculating. Unknown dangerous-goods status requires an explicit choice.</p>
    <p>Extracted route: {String(extracted.origin ?? "Not provided")} → {String(extracted.destination ?? "Not provided")}; equipment: {String(extracted.raw_equipment ?? extracted.container_type ?? "Not provided")}</p>
    {warnings.map(message => <p key={message} className="input-hint">{message}</p>)}
    {initializing && <p role="status">Resolving shipment references...</p>}
    <form onSubmit={calculate}>
      <fieldset disabled={initializing || !lookups} className="review-grid">
        {selector("Origin", "origin_location_id", lookups?.locations || [])}
        {selector("Destination", "destination_location_id", lookups?.locations || [])}
        {selector("Equipment", "equipment_type_id", lookups?.equipment || [])}
        <label>Container quantity<input type="number" min="1" step="1" value={shipment.container_count} onChange={event => edit("container_count", event.target.value)} /></label>
        <div className="review-field">
          <label>Pricing date<input type="date" value={shipment.effective_date}
            aria-describedby={pastDateWarning ? "past-date-warning" : undefined}
            onChange={event => edit("effective_date", event.target.value)} /></label>
          {pastDateWarning && <span id="past-date-warning" className="field-warning" role="status">{pastDateWarning}</span>}
        </div>
        <label>Quote currency<input maxLength={3} value={shipment.requested_currency} onChange={event => edit("requested_currency", event.target.value.toUpperCase())} /></label>
        <label>Dangerous goods<select value={shipment.dangerous_goods} onChange={event => edit("dangerous_goods", event.target.value)}>
          <option value="">Unknown — confirm</option><option value="false">No</option><option value="true">Yes — unsupported</option>
        </select></label>
        {selector("Customer", "customer_id", lookups?.customers || [], true)}
        <label>Incoterm<input value={shipment.incoterm} onChange={event => edit("incoterm", event.target.value)} /></label>
        <div className="review-field">
          <label>Customer role<select value={shipment.customer_role} aria-describedby={scopeNotice ? "charge-scope-notice" : undefined}
            onChange={event => edit("customer_role", event.target.value)}>
            <option value="UNKNOWN">Unknown — ask both sides</option>
            <option value="BUYER">Buyer (importer)</option>
            <option value="SELLER">Seller (exporter)</option>
          </select></label>
          {scopeNotice && <span id="charge-scope-notice" className="field-warning" role="status">{scopeNotice.message}</span>}
        </div>
        <div className="review-field">
          <label>Commodity (optional)<input maxLength={255} value={shipment.commodity} aria-describedby="commodity-hint"
            onChange={event => edit("commodity", event.target.value)} /></label>
          <span id="commodity-hint" className="input-hint">Shared with carriers in RFQs. Do not include customer names.</span>
        </div>
        <div className="review-field">
          <label>Pickup address (optional)<input maxLength={500} value={shipment.pickup_address} aria-describedby="pickup-hint"
            onChange={event => edit("pickup_address", event.target.value)} /></label>
          <span id="pickup-hint" className="input-hint">Shared with carriers when pickup / pre-carriage is requested. Do not include customer names.</span>
        </div>
        <div className="review-field">
          <label>Delivery address (door, optional)<input maxLength={500} value={shipment.delivery_address} aria-describedby="delivery-hint"
            onChange={event => edit("delivery_address", event.target.value)} /></label>
          <span id="delivery-hint" className="input-hint">Shared with carriers when on-carriage is requested. Address only, no company names. A port-to-port quote below does not include delivery.</span>
        </div>
        <div className="review-field">
          <label>Gross weight (kg, optional)<input inputMode="decimal" value={shipment.gross_weight_kg}
            aria-invalid={weightError ? true : undefined} aria-describedby={weightError ? "gross-weight-error" : undefined}
            onChange={event => edit("gross_weight_kg", event.target.value)} /></label>
          {weightError && <span id="gross-weight-error" className="field-error" aria-live="polite">{weightError}</span>}
        </div>
      </fieldset>
      <button className="primary-button" type="submit" disabled={initializing || !lookups || loading}>{loading ? "Calculating..." : "Calculate quote"}</button>
    </form>
    {error && <p role="alert" className="api-error">{error}</p>}
    {sourcing && <SourcingRequest key={sourcing.revision} request={sourcing.request} blockedReason={sourcing.blockedReason} onRecalculate={() => void runCalculation()} />}
    {quote && <section aria-label="Calculated quote" aria-live="polite">
      <h3>Shipment quote</h3>
      {quote.demo_data && <p className="verification-notice">Synthetic demo rates — local testing only</p>}
      <p>{quote.shipment.origin} → {quote.shipment.destination} · {quote.shipment.container_count} × {quote.shipment.equipment} · Pricing date {quote.shipment.effective_date}</p>
      <p>Dangerous goods: {shipment.dangerous_goods === "true" ? "Yes" : "No"} · Incoterm: {shipment.incoterm || "Not provided"} · Customer: {lookups?.customers.find(row => row.id === shipment.customer_id)?.label || "Default pricing"}</p>
      <table><thead><tr><th>Charge</th><th>Basis</th><th>Quantity</th><th>Sell ({quote.currency})</th></tr></thead>
        <tbody>{quote.charges.map((charge, index) => <tr key={index}><td>{charge.description.replaceAll("_", " ")}</td><td>{charge.basis}</td><td>{charge.quantity}</td><td>{charge.sell_amount}</td></tr>)}</tbody>
      </table>
      <p><strong>Sell total: {quote.sell_total} {quote.currency}</strong></p>
      <p>{quote.charge_presentation}</p>
      <p>Rate: {quote.rate_reference} ({quote.selected_rate_id}) · Valid {quote.valid_from || "open"} to {quote.valid_to || "open"}</p>
      {exclusions.length > 0 && <section className="verification-notice" aria-label="Partial rate coverage">
        <strong>This rate covers only part of the requested shipment.</strong>
        <ul>{exclusions.map(label => <li key={label}>Excluded: {label}</li>)}</ul>
        <label><input type="checkbox" checked={scopeAcknowledged} onChange={e => setScopeAcknowledged(e.target.checked)}/>
          I acknowledge the exclusions for this quotation.</label>
      </section>}
      {(!exclusions.length || scopeAcknowledged) && <QuotationDraft quote={quote} incoterm={shipment.incoterm} />}
    </section>}
  </section>;
}
