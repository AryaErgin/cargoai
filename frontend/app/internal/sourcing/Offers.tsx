"use client";
import { useCallback, useState } from "react";
import { operator, type Offer, type CustomerDraft } from "../../../lib/internalSourcing";
import { download, Notice, useAction, useResource } from "./state";
import DoorToDoor from "./DoorToDoor";
import { useT } from "../../../lib/i18n";

export function CustomerDraftPanel({requestId, offer}: {requestId:string;offer:Offer}) {
  const {t, h} = useT();
  const [language,setLanguage] = useState("tr");
  const [ack,setAck] = useState(false);
  const [freeTime,setFreeTime] = useState(false);
  const [draft,setDraft] = useState<CustomerDraft | null>(null);
  const [copied,setCopied] = useState(false);
  const action = useAction();
  const partial = offer.missing_components.length > 0;
  return <section className="op-card" aria-label={t("Customer quotation draft")}><h3>{t("Customer quotation draft")}</h3>
    <fieldset disabled={action.busy}><label>{t("Draft language")}<select value={language} onChange={e => {setLanguage(e.target.value);setDraft(null);setCopied(false);}}>
      <option value="tr">Türkçe</option><option value="en">English</option></select></label>
    {partial && <label className="op-check"><input type="checkbox" checked={ack}
      onChange={e => {setAck(e.target.checked);setDraft(null);setCopied(false);}}/>{t("I acknowledge the missing components: {list}.", {list: offer.missing_components.map(h).join(", ")})}</label>}
    {offer.free_time_text && <label className="op-check"><input type="checkbox" checked={freeTime}
      onChange={e => {setFreeTime(e.target.checked);setDraft(null);setCopied(false);}}/>{t("Include confirmed free time: {text}", {text: offer.free_time_text})}</label>}
    <button disabled={partial && !ack} onClick={() => void action.run(() => operator.customerDraft(requestId,language,partial && ack,freeTime),
      result => {setDraft(result);setCopied(false);})}>{t("Create customer draft")}</button>
    {draft && <>{draft.existing && <p role="status">{t("This draft already exists with the same content; no new record was saved.")}</p>}<p>{t("Sell total:")} {draft.sell_total} {draft.currency}</p><label>{t("Customer email subject")}<input readOnly value={draft.subject}/></label>
      <label>{t("Customer email body")}<textarea readOnly rows={12} value={draft.body}/></label>
      <div className="op-actions"><button onClick={() => void action.run(() => navigator.clipboard.writeText("Subject: "+draft.subject+"\n\n"+draft.body),()=>setCopied(true))}>
        {t("Copy customer draft")}</button>
        <button onClick={() => void action.run(() => operator.customerEml(draft.draft_id), file => download(file,"customer-quotation.eml"))}>{t("Download customer .eml")}</button></div>
      {copied && <p role="status">{t("Customer draft copied.")}</p>}</>}
    </fieldset><Notice error={action.error}/></section>;
}
export default function Offers({requestId}: {requestId:string}) {
  const {t, h} = useT();
  const data = useResource(useCallback(signal => operator.comparison(requestId,signal),[requestId]));
  const action = useAction();
  if (!data.value) return data.error ? <Notice error={data.error}/> : <p role="status">{t("Loading offers…")}</p>;
  const {rows,selected_carrier_quote_id:selectedId,requested_currency:currency} = data.value;
  const selected = rows.find(r => r.quote_id === selectedId);
  return <section aria-label={t("Offer comparison")} className="op-card"><h2>{t("Offer comparison")}</h2><p>{t("Sorted by total, not a recommendation.")}</p>
    {!rows.length ? <p>{t("No offers available for comparison.")}</p> : <div className="op-table"><table>
    <thead><tr><th>{t("Carrier")}</th><th>{t("Buy total ({currency})", {currency})}</th><th>{t("Validity")}</th><th>{t("Transit and free time")}</th><th>{t("Coverage and issues")}</th><th>{t("Selection")}</th></tr></thead>
    <tbody>{rows.map(o => <tr key={o.quote_id}><td>{o.carrier}<small>{h(o.status)}</small></td>
      <td>{o.total ?? t("Unavailable")}<small>{h(o.total_basis)}</small></td>
      <td>{o.valid_to ?? t("Open")}<small>{o.days_left != null && (o.days_left < 0 ? t("Expired") : t("{days} days left", {days: o.days_left}))}</small></td>
      <td>{[o.transit_days_min,o.transit_days_max].filter(n => n !== null).join("–") || "—"}<small>{o.free_time_text}</small></td>
      <td>{o.missing_components.length ? t("Missing: {list}", {list: o.missing_components.map(h).join(", ")}) : t("Requested scope covered")}
        <small>{t("{blocking} blocking · {ack} to acknowledge · {info} informational", {blocking: o.issue_counts.BLOCKING, ack: o.issue_counts.ACK, info: o.issue_counts.INFO})}</small>
        <small>{o.issue_codes.map(h).join(" · ")}</small></td>
      <td>{o.quote_id === selectedId ? <strong>{t("Selected")}</strong> : <button disabled={action.busy || o.status !== "APPROVED"}
        onClick={() => void action.run(() => operator.selectOffer(requestId,o.quote_id),data.refresh)}>{t("Select offer")}</button>}</td></tr>)}</tbody>
    </table></div>}<Notice error={action.error}/>{selected && <CustomerDraftPanel key={selected.quote_id+selected.missing_components.join(",")} requestId={requestId} offer={selected}/>}
    <DoorToDoor key={selectedId ?? "none"} requestId={requestId}/></section>;
}
