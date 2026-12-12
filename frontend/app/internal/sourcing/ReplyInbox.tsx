"use client";

import { useCallback, useEffect, useState } from "react";
import { matchStates, operator, type ReplyDetail, type Receipt } from "../../../lib/internalSourcing";
import { useT } from "../../../lib/i18n";
import ReplyUpload from "./ReplyUpload";
import Attachment from "./Attachments";
import { Notice, Pager, useAction, useResource } from "./state";

function Message({id, onChange, openQuote}: {id: string; onChange: () => void; openQuote: (id: string) => void}) {
  const {t, h} = useT();
  const data = useResource(useCallback(signal => operator.reply(id, signal), [id]));
  if (!data.value) return data.error ? <Notice error={data.error}/> : <p role="status">{t("Loading reply…")}</p>;
  return <MessageDetail message={data.value} onChange={() => {data.refresh(); onChange();}} openQuote={openQuote}/>;
}
function MessageDetail({message, onChange, openQuote}: {message: ReplyDetail; onChange: () => void; openQuote: (id: string) => void}) {
  const {t, h} = useT();
  const [target, setTarget] = useState("");
  const [reason, setReason] = useState("");
  const action = useAction();
  const change = (r: Receipt) => {if (r.carrier_quote_id && r.match_status === "MATCHED") openQuote(r.carrier_quote_id); else onChange();};
  return <section aria-label={t("Reply detail")} className="op-card">
    <h2>{message.subject || t("Carrier reply")}</h2>
    <p>{message.from_address || t("Sender not provided")} · {h(message.match_status)}</p>
    <pre className="op-source">{message.reply_text ?? t("Source text unavailable")}</pre>
    {message.body_text !== message.reply_text && <details><summary>{t("Full message")}</summary><pre className="op-source">{message.body_text}</pre></details>}
    {message.warnings.length > 0 && <p>{message.warnings.map(h).join(" · ")}</p>}
    {!!message.documents?.length && <section><h3>{t("Attachments")}</h3><ul>{message.documents.map(doc =>
      <Attachment doc={doc} key={doc.document_id} refresh={onChange}/>)}</ul></section>}
    {message.carrier_quote_id && <button onClick={() => openQuote(message.carrier_quote_id!)}>{t("Open carrier quote")}</button>}
    {message.match_status !== "IGNORED" && <fieldset disabled={action.busy}>
      {message.suggestions.length > 0 && <label>{t("Suggested RFQ")}<select value={message.suggestions.some(s => s.rfq_id === target) ? target : ""}
        onChange={e => setTarget(e.target.value)}><option value="">{t("Choose an RFQ")}</option>
        {message.suggestions.map(s => <option key={s.rfq_id} value={s.rfq_id}>{s.reference_code} · {s.carrier}</option>)}</select></label>}
      <label>{t("RFQ ID")}<input value={target} onChange={e => setTarget(e.target.value)}/></label>
      <button disabled={!target.trim()} onClick={() => void action.run(() => operator.assign(message.message_id, target.trim(), message.match_status === "MATCHED"), change)}>
        {message.match_status === "MATCHED" ? t("Reassign reply") : t("Assign reply")}</button>
      <label>{t("Reason for ignoring")}<input maxLength={500} value={reason} onChange={e => setReason(e.target.value)}/></label>
      <button disabled={!reason.trim()} onClick={() => void action.run(() => operator.ignore(message.message_id, reason.trim()), change)}>{t("Ignore reply")}</button>
    </fieldset>}
    <Notice error={action.error}/>
  </section>;
}

export default function ReplyInbox({openQuote,ready}: {openQuote: (id: string) => void; ready: () => void}) {
  const {t, h} = useT();
  const [status, setStatus] = useState("UNMATCHED");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string | null>(null);
  const rows = useResource(useCallback(signal => operator.replies(status, offset, signal), [status, offset]));
  useEffect(() => {if (rows.value) ready();},[ready, rows.value]);
  // This request is also the access probe. Mount private controls only after success.
  if (!rows.value) return rows.error ? <><Notice error={rows.error}/><button onClick={rows.refresh}>{t("Retry inbox")}</button></> : <p role="status">{t("Loading reply inbox…")}</p>;
  return <><ReplyUpload onReceipt={r => {rows.refresh(); setSelected(r.message_id);}}/>
    <div className="op-split"><section className="op-card"><h2>{t("Reply inbox")}</h2>
      <label>{t("Match status")}<select value={status} onChange={e => {setOffset(0); setSelected(null); setStatus(e.target.value);}}>
        <option value="">{t("All replies")}</option>{matchStates.map(value => <option key={value} value={value}>{h(value)}</option>)}</select></label>
      {!rows.value.length && <p>{t("No replies in this view.")}</p>}<ul className="op-list">{rows.value.map(r =>
        <li key={r.message_id}><button aria-pressed={selected === r.message_id} onClick={() => setSelected(r.message_id)}>
          <strong>{r.subject || t("Carrier reply")}</strong><span>{r.from_address || t("Sender not provided")} · {h(r.match_status)}</span>
          <small>{r.received_at}</small></button></li>)}</ul>
      <Pager size={rows.value.length} offset={offset} change={setOffset}/></section>
      {selected && <Message key={selected} id={selected} onChange={rows.refresh} openQuote={openQuote}/>}</div></>;
}
