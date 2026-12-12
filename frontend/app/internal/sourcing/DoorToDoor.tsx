"use client";
import { useCallback, useState } from "react";
import { operator, type D2DChoice, type D2DComponent, type D2DDraft } from "../../../lib/internalSourcing";
import { Notice, useAction, useResource } from "./state";
import { useT, type Message } from "../../../lib/i18n";

const SOURCE: Record<string, Message> = {TARIFF: "Tariff", CARRIER_OFFER: "Carrier offer", STORED_RATE: "Stored rate"};
const STATUS: Record<string, Message> = {MISSING: "Missing", EXCLUDED: "Excluded", OUT_OF_SCOPE: "Out of scope"};
export const badge = (c: D2DComponent): Message => c.status === "PRICED" ? SOURCE[c.source_kind ?? ""] ?? "Priced" : STATUS[c.status];

function Candidates({c, currency, pick}: {c: D2DComponent; currency: string; pick: (row: string) => void}) {
  const {t, h} = useT();
  if (!c.candidates?.length) return null;
  return <ul aria-label={t("Tariff rows for {component}", {component: h(c.component)})}>{c.candidates.map(row => <li key={row.row_id}>
    {row.family} v{row.version_no} · {row.place_text}{row.weight_max_kg ? ` · ≤ ${row.weight_max_kg} kg` : ""} · {row.amount} {row.currency} {h(row.basis)}
    {row.shipment_cost ? " · " + t("{amount} {currency} for this shipment", {amount: row.shipment_cost, currency}) : ""}
    {row.cheapest && <>{" "}<span className="op-badge op-badge-ok">{t("Cheapest")}</span></>}
    {" "}<button aria-label={`${t("Pick tariff row")} ${row.family} v${row.version_no} ${row.place_text}`}
      onClick={() => pick(row.row_id)}>{t("Pick tariff row")}</button></li>)}</ul>;
}

/** Operator-only door-to-door breakdown: buy amounts and sources are internal and never shown to customers. */
export default function DoorToDoor({requestId}: {requestId: string}) {
  const {t, h} = useT();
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
  if (!preview.value) return <section className="op-card" aria-label={t("Door-to-door quote")}><h3>{t("Door-to-door quote")}</h3>
    {preview.error ? <><Notice error={preview.error}/>{(choice.excluded.length > 0 || Object.keys(choice.overrides).length > 0) &&
      <button onClick={() => change({overrides: {}, excluded: []})}>{t("Reset choices")}</button>}</>
      : <p role="status">{t("Loading door-to-door breakdown…")}</p>}</section>;
  const data = preview.value;
  const required = [...new Set(data.issues.filter(i => i.severity === "ACK").map(i => i.code))];
  const blocking = data.issues.filter(i => i.severity === "BLOCKING");
  const ready = data.status === "PRICED" && required.every(code => acks.includes(code));
  return <section className="op-card" aria-label={t("Door-to-door quote")}><h3>{t("Door-to-door quote")}</h3>
    <div className="op-table"><table><thead><tr><th>{t("Component")}</th><th>{t("Source")}</th><th>{t("Buy ({currency})", {currency: data.currency})}</th>
      <th>{t("Sell ({currency})", {currency: data.currency})}</th><th>{t("Actions")}</th></tr></thead>
      <tbody>{data.components.map(c => <tr key={c.component}><td>{h(c.component)}</td>
        <td><span className={"op-badge op-badge-" + c.status.toLowerCase()}>{t(badge(c))}</span>
          {c.source_label && <small>{t(c.source_label as Message)}</small>}<Candidates c={c} currency={data.currency} pick={row => pick(c.component, row)}/></td>
        <td>{c.buy_amount ?? "—"}</td><td>{c.sell_amount ?? "—"}</td>
        <td>{c.status !== "OUT_OF_SCOPE" && <label className="op-check"><input type="checkbox"
          checked={choice.excluded.includes(c.component)} onChange={e => exclude(c.component, e.target.checked)}/>{t("Mark excluded")}</label>}
          {c.status === "MISSING" && <small>{t("Request it from carriers in RFQ drafts, or mark it excluded.")}</small>}</td></tr>)}</tbody>
    </table></div>
    <p>{t("Buy total:")} {data.buy_total ?? "—"} · {t("Sell total:")} {data.sell_total ?? "—"} {data.currency}
      {data.valid_until && <> · {t("Valid until")} {data.valid_until}</>}</p>
    <p>{t("Excluded for the customer:")} {data.excluded.map(h).join(", ")}</p>
    {blocking.length > 0 && <ul aria-label={t("Blocking issues")}>{blocking.map((i, n) => <li key={n} className="field-error">
      {h(i.code)}{i.params?.component ? ` (${h(i.params.component)})` : ""}</li>)}</ul>}
    {required.map(code => <label key={code} className="op-check"><input type="checkbox" checked={acks.includes(code)}
      onChange={e => setAcks(e.target.checked ? [...acks, code] : acks.filter(item => item !== code))}/>{t("I acknowledge:")} {h(code)}</label>)}
    <fieldset disabled={action.busy}><button onClick={() => {setAcks([]); setQuote(null); setDraft(null); preview.refresh();}}>{t("Refresh breakdown")}</button>
      <button disabled={!ready} onClick={() => void action.run(
      () => operator.d2dAssemble(requestId, choice, data.preview_token, acks.filter(code => required.includes(code))), result => setQuote(result.quote_id))}>{t("Assemble quote")}</button>
      {quote && <><p role="status">{t("Door-to-door quote saved as draft.")}</p>
        <label>{t("Draft language")}<select value={language} onChange={e => {setLanguage(e.target.value); setDraft(null);}}>
          <option value="tr">Türkçe</option><option value="en">English</option></select></label>
        <button onClick={() => void action.run(() => operator.d2dDraft(requestId, quote, language), setDraft)}>{t("Create customer draft")}</button></>}
      {draft && <>{draft.existing && <p role="status">{t("This draft already exists with the same content; no new record was saved.")}</p>}<label>{t("Customer email subject")}<input readOnly value={draft.subject}/></label>
        <label>{t("Customer email body")}<textarea readOnly rows={14} value={draft.body}/></label></>}
    </fieldset><Notice error={action.error}/></section>;
}
