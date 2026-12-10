"use client";

import { useCallback, useState } from "react";
import { operator, type Rfq } from "../../../lib/internalSourcing";
import { download, human, Notice, Pager, useAction, useResource } from "./state";
import Offers from "./Offers";

export function DraftEditor({rfq,refresh}: {rfq:Rfq;refresh:()=>void}) {
  const [subject,setSubject] = useState(rfq.subject);
  const [body,setBody] = useState(rfq.body);
  const [from,setFrom] = useState("");
  const action = useAction();
  const draft = rfq.status === "DRAFT";
  const approved = rfq.status === "APPROVED";
  const changed = subject !== rfq.subject || body !== rfq.body;
  return <section className="op-card"><h3>{rfq.carrier} · {rfq.reference_code}</h3>
    <p>{rfq.recipient_email} · {human(rfq.status)} · Reply by {rfq.response_due_at}</p><fieldset disabled={action.busy}>
    <label>RFQ subject<input readOnly={!draft} value={subject} maxLength={500} onChange={e => setSubject(e.target.value)}/></label>
    <label>RFQ body<textarea rows={6} readOnly={!draft} value={body} maxLength={20000} onChange={e => setBody(e.target.value)}/></label>
    <div className="op-actions">{draft && <>
      <button disabled={!changed} onClick={() => void action.run(() => operator.rfq(rfq.rfq_id,"update",{subject,body}), refresh)}>Save draft</button>
      <button disabled={changed} onClick={() => void action.run(() => operator.rfq(rfq.rfq_id,"approve"),refresh)}>Approve RFQ</button></>}
    {approved && <button onClick={() => void action.run(() => operator.rfq(rfq.rfq_id,"mark-sent"),refresh)}>Mark manually sent</button>}
    {["DRAFT","APPROVED","SENT"].includes(rfq.status) && <button onClick={() => void action.run(() => operator.rfq(rfq.rfq_id,"cancel"),refresh)}>Cancel RFQ</button>}</div>
    {(approved || rfq.status === "SENT") && <form onSubmit={e => {e.preventDefault(); void action.run(() => operator.eml(rfq.rfq_id,from),
      blob => download(blob,rfq.reference_code+".eml"));}}><label>From address<input type="email" required value={from} onChange={e => setFrom(e.target.value)}/></label>
      <button disabled={!from.trim()}>Download .eml</button></form>}
    </fieldset><Notice error={action.error}/></section>;
}
function RequestDetail({id,changed}: {id:string;changed:()=>void}) {
  const detail = useResource(useCallback(signal => operator.request(id,signal),[id]));
  if (!detail.value) return detail.error ? <Notice error={detail.error}/> : <p role="status">Loading request…</p>;
  return <>{detail.value.rfqs.map(r => <DraftEditor key={r.rfq_id+r.status+r.subject+r.body} rfq={r} refresh={() => {detail.refresh();changed();}}/>)}</>;
}
export default function RfqDrafts({comparison = false}: {comparison?:boolean}) {
  const [offset,setOffset] = useState(0);
  const [id,setId] = useState<string | null>(null);
  const rows = useResource(useCallback(signal => operator.requests(offset,signal),[offset]));
  return <><section className="op-card"><h2>{comparison ? "Requests with carrier offers" : "RFQ drafts"}</h2><Notice error={rows.error}/>
    {rows.value ? <><ul className="op-list">{rows.value.map(r => <li key={r.quote_request_id}><button aria-pressed={id === r.quote_request_id} onClick={() => setId(r.quote_request_id)}>
      <strong>{r.origin} → {r.destination}</strong><span>{r.equipment} · {r.effective_date} · {human(r.sourcing_status)}</span></button></li>)}</ul>
      {!rows.value.length && <p>No sourcing requests.</p>}<Pager offset={offset} size={rows.value.length} change={setOffset}/></> : !rows.error && <p role="status">Loading requests…</p>}
    </section>{id && (comparison ? <Offers key={id} requestId={id}/> : <RequestDetail key={id} id={id} changed={rows.refresh}/>)}</>;
}
