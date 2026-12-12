"use client";
import { useCallback, useState } from "react";
import { operator, type D2DChoice, type D2DComponent, type D2DDraft } from "../../../lib/internalSourcing";
import { human, Notice, useAction, useResource } from "./state";

const SOURCE: Record<string, string> = {TARIFF: "Tariff", CARRIER_OFFER: "Carrier offer", STORED_RATE: "Stored rate"};
const STATUS: Record<string, string> = {MISSING: "Missing", EXCLUDED: "Excluded", OUT_OF_SCOPE: "Out of scope"};
export const badge = (c: D2DComponent) => c.status === "PRICED" ? SOURCE[c.source_kind ?? ""] ?? "Priced" : STATUS[c.status];

function Candidates({c, currency, pick}: {c: D2DComponent; currency: string; pick: (row: string) => void}) {
  if (!c.candidates?.length) return null;
  return <ul aria-label={`Tariff rows for ${human(c.component)}`}>{c.candidates.map(row => <li key={row.row_id}>
    {row.family} v{row.version_no} · {row.place_text}{row.weight_max_kg ? ` · ≤ ${row.weight_max_kg} kg` : ""} · {row.amount} {row.currency} {human(row.basis)}
    {row.shipment_cost ? ` · ${row.shipment_cost} ${currency} for this shipment` : ""}
    {row.cheapest && <>{" "}<span className="op-badge op-badge-ok">Cheapest</span></>}
    {" "}<button aria-label={`Pick tariff row ${row.family} v${row.version_no} ${row.place_text}`}
      onClick={() => pick(row.row_id)}>Pick tariff row</button></li>)}</ul>;
}

/** Operator-only door-to-door breakdown: buy amounts and sources are internal and never shown to customers. */
export default function DoorToDoor({requestId}: {requestId: string}) {
  const [choice, setChoice] = useState<D2DChoice>({overrides: {}, excluded: []});
  const [acks, setAcks] = useState<string[]>([]);
  const [quote, setQuote] = useState<string | null>(null);
  const [language, setLanguage] = useState("tr");
  const [draft, setDraft] = useState<D2DDraft | null>(null);
  const preview = useResource(useCallback(() => operator.d2dPreview(requestId, choice), [requestId, choice]));
  const action = useAction();
  const change = (next: D2DChoice) => { setChoice(next); setAcks([]); setQuote(null); setDraft(null); };
  const pick = (component: string, row: string) =>
    change({...choice, overrides: {...choice.overrides, [component]: {kind: "TARIFF_ROW", id: row}}});
  const exclude = (component: string, on: boolean) => change({overrides: Object.fromEntries(
    Object.entries(choice.overrides).filter(([key]) => key !== component)),
    excluded: on ? [...choice.excluded, component] : choice.excluded.filter(item => item !== component)});
  if (!preview.value) return <section className="op-card" aria-label="Door-to-door quote"><h3>Door-to-door quote</h3>
    {preview.error ? <><Notice error={preview.error}/>{(choice.excluded.length > 0 || Object.keys(choice.overrides).length > 0) &&
      <button onClick={() => change({overrides: {}, excluded: []})}>Reset choices</button>}</>
      : <p role="status">Loading door-to-door breakdown…</p>}</section>;
  const data = preview.value;
  const required = [...new Set(data.issues.filter(i => i.severity === "ACK").map(i => i.code))];
  const blocking = data.issues.filter(i => i.severity === "BLOCKING");
  const ready = data.status === "PRICED" && required.every(code => acks.includes(code));
  return <section className="op-card" aria-label="Door-to-door quote"><h3>Door-to-door quote</h3>
    <div className="op-table"><table><thead><tr><th>Component</th><th>Source</th><th>Buy ({data.currency})</th>
      <th>Sell ({data.currency})</th><th>Actions</th></tr></thead>
      <tbody>{data.components.map(c => <tr key={c.component}><td>{human(c.component)}</td>
        <td><span className={"op-badge op-badge-" + c.status.toLowerCase()}>{badge(c)}</span>
          {c.source_label && <small>{c.source_label}</small>}<Candidates c={c} currency={data.currency} pick={row => pick(c.component, row)}/></td>
        <td>{c.buy_amount ?? "—"}</td><td>{c.sell_amount ?? "—"}</td>
        <td>{c.status !== "OUT_OF_SCOPE" && <label className="op-check"><input type="checkbox"
          checked={choice.excluded.includes(c.component)} onChange={e => exclude(c.component, e.target.checked)}/>Mark excluded</label>}
          {c.status === "MISSING" && <small>Request it from carriers in RFQ drafts, or mark it excluded.</small>}</td></tr>)}</tbody>
    </table></div>
    <p>Buy total: {data.buy_total ?? "—"} · Sell total: {data.sell_total ?? "—"} {data.currency}
      {data.valid_until && <> · Valid until {data.valid_until}</>}</p>
    <p>Excluded for the customer: {data.excluded.map(human).join(", ")}</p>
    {blocking.length > 0 && <ul aria-label="Blocking issues">{blocking.map((i, n) => <li key={n} className="field-error">
      {human(i.code)}{i.params?.component ? ` (${human(i.params.component)})` : ""}</li>)}</ul>}
    {required.map(code => <label key={code} className="op-check"><input type="checkbox" checked={acks.includes(code)}
      onChange={e => setAcks(e.target.checked ? [...acks, code] : acks.filter(item => item !== code))}/>I acknowledge: {human(code)}</label>)}
    <fieldset disabled={action.busy}><button onClick={() => {setAcks([]); setQuote(null); setDraft(null); preview.refresh();}}>Refresh breakdown</button>
      <button disabled={!ready} onClick={() => void action.run(
      () => operator.d2dAssemble(requestId, choice, data.preview_token, acks.filter(code => required.includes(code))), result => setQuote(result.quote_id))}>Assemble quote</button>
      {quote && <><p role="status">Door-to-door quote saved as draft.</p>
        <label>Draft language<select value={language} onChange={e => {setLanguage(e.target.value); setDraft(null);}}>
          <option value="tr">Türkçe</option><option value="en">English</option></select></label>
        <button onClick={() => void action.run(() => operator.d2dDraft(requestId, quote, language), setDraft)}>Create customer draft</button></>}
      {draft && <>{draft.existing && <p role="status">This draft already exists with the same content; no new record was saved.</p>}<label>Customer email subject<input readOnly value={draft.subject}/></label>
        <label>Customer email body<textarea readOnly rows={14} value={draft.body}/></label></>}
    </fieldset><Notice error={action.error}/></section>;
}
