"use client";

import { useCallback, useState } from "react";
import { ApiError } from "../../../lib/pricing";
import { components, operator, quoteStates, severities, type Issue, type Line, type Quote } from "../../../lib/internalSourcing";
import { human, Notice, Pager, useAction, useResource } from "./state";
import Provenance from "./Provenance";

const reasons = ["EXTRACTION_ERROR","CARRIER_CLARIFIED","OPERATOR_CHOICE","MISSED_LINE","OTHER"];
function useCorrection() {
  const [code,setCode] = useState("");
  const [text,setText] = useState("");
  return {code, payload:code ? {reason_code:code, ...(text.trim() ? {reason_text:text.trim()} : {})} : {},
    controls: <><label>Correction reason<select value={code} onChange={e => setCode(e.target.value)}>
      <option value="">Choose a reason</option>{reasons.map(r => <option key={r} value={r}>{human(r)}</option>)}</select></label>
      {code && <label>Correction note (optional)<input maxLength={500} value={text} onChange={e => setText(e.target.value)}/></label>}</>};
}

function LineEditor({line, quote, onSaved}: {line?: Line; quote: Quote; onSaved: () => void}) {
  const initial = {raw_label: line?.raw_label ?? "", charge_code: line?.charge_type_code ?? "",
    component: line?.component ?? "", amount_text: line?.amount_text ?? "", currency: line?.currency ?? "",
    basis: line?.basis ?? "", equipment_code: line?.equipment_code ?? "", quoted_pol_text: line?.quoted_pol_text ?? "",
    quoted_pod_text: line?.quoted_pod_text ?? "", mandatory: line?.mandatory ?? true};
  const [form, setForm] = useState(initial);
  const correction = useCorrection();
  const needsReason = line?.line_source === "EXTRACTED" && !correction.code;
  const [confirmed,setConfirmed] = useState("");
  const action = useAction();
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState(line?.status ?? "EDITED");
  const done = () => {setOpen(false); onSaved();};
  const edit = (key: keyof typeof form, value: string | boolean) => setForm(x => ({...x, [key]:value}));
  const input = (label: string, key: Exclude<keyof typeof form, "mandatory">, maxLength: number) =>
    <label>{label}<input maxLength={maxLength} value={form[key]} onChange={e => edit(key, e.target.value)}/></label>;
  if (!open) return <div className="op-actions"><button onClick={() => setOpen(true)}>{line ? "Edit line" : "Add line"}</button>
    {line && <>{line.line_source === "EXTRACTED" && correction.controls}<button disabled={action.busy || needsReason || line.status === "ACCEPTED"} onClick={() =>
      void action.run(() => operator.saveLine(quote.quote_id, line.line_id, {status:"ACCEPTED",...correction.payload}), done)}>Accept</button>
      <button disabled={action.busy || needsReason || line.status === "DISCARDED"} onClick={() =>
        void action.run(() => operator.saveLine(quote.quote_id, line.line_id, {status:"DISCARDED",...correction.payload}), done)}>Discard</button></>}
    <Notice error={action.error}/></div>;
  function save() {
    const body: Record<string, unknown> = {...correction.payload};
    for (const k of Object.keys(form) as Array<keyof typeof form>) {
      if (!line || form[k] !== initial[k]) body[k] = form[k] === "" ? null : form[k];
    }
    if (line && status !== line.status) body.status = status;
    if (line && confirmed) body.confirmed_amount = confirmed;
    void action.run(() => operator.saveLine(quote.quote_id, line?.line_id ?? null, body), done);
  }
  return <form onSubmit={e => {e.preventDefault(); save();}}><fieldset disabled={action.busy}>
    {input("Line label", "raw_label", 255)}
    <div className="op-grid">{input("Charge code", "charge_code", 100)}{input("Amount as quoted", "amount_text", 50)}
      {input("Currency", "currency", 3)}
      {line?.validation_issues.some(i => i.code === "AMBIGUOUS_NUMBER_FORMAT") && <label>Confirmed amount<input inputMode="decimal" value={confirmed}
        onChange={e => setConfirmed(e.target.value)} placeholder="Exact decimal amount"/></label>}
      <label>Component<select value={form.component} onChange={e => edit("component", e.target.value)}>
        <option value="">Unresolved</option>{components.map(c => <option key={c}>{c}</option>)}</select></label>
      <label>Basis<select value={form.basis} onChange={e => edit("basis",e.target.value)}><option value="">Unresolved</option>
        {["PER_CONTAINER","PER_SHIPMENT","FLAT"].map(c => <option key={c}>{c}</option>)}</select></label>
      {input("Equipment", "equipment_code",20)}{input("Quoted POL", "quoted_pol_text",255)}{input("Quoted POD","quoted_pod_text",255)}
      {line && <label>Line status<select value={status} onChange={e => setStatus(e.target.value as Line["status"])}>
        {["EDITED","ACCEPTED","DISCARDED", ...(status === "PROPOSED" ? ["PROPOSED"] : [])].map(c => <option key={c}>{c}</option>)}</select></label>}</div>
    <label className="op-check"><input type="checkbox" checked={form.mandatory} onChange={e => edit("mandatory", e.target.checked)}/> Mandatory</label>
    {correction.controls}
    <div className="op-actions"><button className="op-primary" disabled={needsReason || !form.raw_label.trim() || !form.amount_text.trim() ||
      (!!line && !confirmed && status === line.status && Object.keys(form).every(k=>form[k as keyof typeof form] === initial[k as keyof typeof form]))}>Save line</button><button type="button" onClick={() => setOpen(false)}>Cancel edit</button></div>
  </fieldset><Notice error={action.error}/></form>;
}

function QuoteFields({quote,onSaved}: {quote: Quote; onSaved: () => void}) {
  const correction = useCorrection();
  const [draft, setDraft] = useState({valid_from: quote.valid_from ?? "", valid_to: quote.valid_to ?? "",
    transit_days_min: String(quote.transit_days_min ?? ""), transit_days_max: String(quote.transit_days_max ?? ""),
    free_time_text: quote.free_time_text ?? "", notes: quote.notes ?? ""});
  const action = useAction();
  return <details><summary>Edit validity and terms</summary><form onSubmit={e => {e.preventDefault();
    void action.run(() => operator.editQuote(quote.quote_id, {...draft,...correction.payload, valid_from:draft.valid_from || null, valid_to:draft.valid_to || null,
      transit_days_min: draft.transit_days_min ? Number(draft.transit_days_min) : null,
      transit_days_max: draft.transit_days_max ? Number(draft.transit_days_max) : null}), onSaved);}}>
    <fieldset className="op-grid" disabled={action.busy}>{(Object.keys(draft) as (keyof typeof draft)[]).map(k =>
      <label key={k}>{human(k)}<input type={k.startsWith("valid") ? "date" : k.startsWith("transit") ? "number" : "text"}
        min={k.startsWith("transit") ? 0 : undefined} value={draft[k]} maxLength={k === "free_time_text" ? 255 : 2000}
        onChange={e => setDraft({...draft,[k]:e.target.value})}/></label>)}{correction.controls}<button>Save terms</button></fieldset>
    <Notice error={action.error}/></form></details>;
}

export function QuotePanel({quote, refresh}: {quote: Quote; refresh: () => void}) {
  const [checked, setChecked] = useState<string[]>([]);
  const [priority, setPriority] = useState("0");
  const [replace, setReplace] = useState(false);
  const [reason, setReason] = useState("");
  const [result, setResult] = useState("");
  const action = useAction();
  const active = ["PENDING_EXTRACTION","EXTRACTION_FAILED","NEEDS_REVIEW"].includes(quote.status);
  const editable = ["EXTRACTION_FAILED","NEEDS_REVIEW"].includes(quote.status);
  const allIssues = [...quote.validation_issues, ...quote.lines.flatMap(l => l.validation_issues)];
  const unique = Array.from(new Map(allIssues.map(i => [JSON.stringify([i.code,i.line_id,i.params]),i])).values());
  const effective = unique.filter(i => !i.line_id || quote.lines.some(l => l.line_id === i.line_id && l.status === "ACCEPTED"));
  const acks = [...new Set(effective.filter(i => i.severity === "ACK").map(i => i.code))];
  const acknowledged = acks.filter(code => checked.includes(code));
  const blocked = effective.some(i => i.severity === "BLOCKING");
  const canApprove = quote.status === "NEEDS_REVIEW" && !blocked && acknowledged.length === acks.length
    && quote.lines.some(l => l.status === "ACCEPTED") && /^\d{1,3}$/.test(priority) && Number(priority)<=100;
  const refreshReview = () => {setChecked([]); refresh();};
  const found = [...new Set(quote.lines.filter(l => l.status !== "DISCARDED" && l.component).map(l => l.component))];
  const issueText = (i: Issue) => [i.message || human(i.code), i.params?.component, i.line_id ? quote.lines.find(l => l.line_id === i.line_id)?.raw_label : null].filter(Boolean).join(" · ");
  return <section aria-label="Quote review" className="op-card"><header className="op-heading"><div><h2>{quote.carrier}</h2>
    <span>{quote.reference_code} · {quote.origin} → {quote.destination}</span></div><strong>{human(quote.status)}</strong></header>
    <p>Requested: {quote.requested_components.join(", ") || "None"}<br/>Found: {found.join(", ") || "None"}</p>
    <div className="op-split"><div><h3>Reply text</h3><pre className="op-source">{quote.reply_text ?? "Source unavailable"}</pre></div>
      <div><h3>Line evidence</h3>{quote.lines.map(l => <div key={l.line_id}><strong>{l.raw_label}</strong><br/>{l.evidence || "No evidence recorded"}
        <Provenance id={l.line_id}/>{l.created_rate_charge_id && <Provenance kind="rate-charges" id={l.created_rate_charge_id}/>}</div>)}</div></div>
    {active && <fieldset disabled={action.busy || !quote.attempts_left}>
      {quote.status === "NEEDS_REVIEW" && <label className="op-check"><input type="checkbox" checked={replace} onChange={e => setReplace(e.target.checked)}/>Replace reviewed lines</label>}
      <button disabled={quote.status === "NEEDS_REVIEW" && !replace} onClick={() => void action.run(() => operator.extract(quote.quote_id, replace), refreshReview)}>
        {quote.extraction_attempts ? "Re-extract" : "Extract"} ({quote.attempts_left} attempts left)</button></fieldset>}
    {editable && <QuoteFields quote={quote} onSaved={refreshReview}/>}
    <h3>Charge lines</h3><div className="op-table"><table><thead><tr><th>Charge</th><th>Amount</th><th>Scope</th><th>Review</th></tr></thead>
    <tbody>{quote.lines.map(l => <tr key={l.line_id}><td>{l.raw_label}<small>{l.charge_type_code}</small></td>
      <td>{l.amount_text} {l.currency}<small>{l.basis && human(l.basis)}</small></td>
      <td>{l.component || "Unresolved"}<small>{l.mandatory ? "Mandatory" : "Optional"}</small></td>
      <td>{human(l.status)}{editable && <LineEditor key={JSON.stringify(l)} line={l} quote={quote} onSaved={refreshReview}/>}</td></tr>)}</tbody></table></div>
    {editable && <LineEditor quote={quote} onSaved={refreshReview}/>}
    {unique.length > 0 && <section aria-label="Validation issues"><h3>Validation</h3>{severities.map(s => {
      const issues = unique.filter(i => i.severity === s);
      return issues.length > 0 && <div key={s}><h4>{human(s)}</h4><ul>{issues.map((i,n) => <li key={n}>{issueText(i)}</li>)}</ul></div>;
    })}</section>}
    {active && <fieldset disabled={action.busy}><h3>Review decision</h3>
      {acks.map(code => <label className="op-check" key={code}><input type="checkbox" checked={checked.includes(code)}
        onChange={e => setChecked(e.target.checked ? [...checked,code] : checked.filter(c => c !== code))}/>Acknowledge {code}</label>)}
      <label>Rate priority<input type="number" min="0" max="100" step="1" value={priority} onChange={e => setPriority(e.target.value)}/></label>
      <button className="op-primary" disabled={!canApprove} onClick={() => void action.run(() => operator.approve(quote.quote_id, acknowledged, Number(priority)),
        approval => {setResult(approval.quote_request_priceable ? "Rate approved. The request can now be priced." : "Rate approved."); refreshReview();})}>Approve quote</button>
      <label>Decision reason<input value={reason} maxLength={500} onChange={e => setReason(e.target.value)}/></label>
      <div className="op-actions"><button disabled={!reason.trim()} onClick={() => void action.run(() => operator.close(quote.quote_id, "reject", reason.trim()), refreshReview)}>Reject</button>
      <button onClick={() => void action.run(() => operator.close(quote.quote_id, "decline", reason.trim()), refreshReview)}>Mark declined</button></div>
    </fieldset>}<Notice error={action.error}/>
    {action.error instanceof ApiError && action.error.status === 409 && action.error.code === "AMBIGUOUS_RATE" &&
      <p role="status">A competing rate has the same rank. Choose a different priority and approve again.</p>}
    {result && <p role="status">{result}</p>}
  </section>;
}

function Detail({id,onChange}: {id:string; onChange:()=>void}) {
  const data = useResource(useCallback(signal => operator.quote(id,signal),[id]));
  if (!data.value) return data.error ? <Notice error={data.error}/> : <p role="status">Loading quote…</p>;
  return <QuotePanel quote={data.value} refresh={() => {data.refresh(); onChange();}}/>;
}
export default function QuoteReview({initialId}: {initialId: string | null}) {
  const [selected,setSelected] = useState(initialId);
  const [status,setStatus] = useState("");
  const [offset,setOffset] = useState(0);
  const rows = useResource(useCallback(signal => operator.quotes(status,offset,signal),[status,offset]));
  return <><section className="op-card"><h2>Carrier quotes</h2>
    <label>Quote status<select value={status} onChange={e => {setSelected(null);setStatus(e.target.value);setOffset(0);}}>
      <option value="">All statuses</option>{quoteStates.map(s => <option key={s} value={s}>{human(s)}</option>)}</select></label>
    <Notice error={rows.error}/>{!rows.value && !rows.error && <p role="status">Loading quotes…</p>}
    {rows.value && <><ul className="op-list">{rows.value.map(q => <li key={q.quote_id}>
      <button aria-pressed={selected === q.quote_id} onClick={() => setSelected(q.quote_id)}><strong>{q.carrier} · {q.reference_code}</strong>
        <span>{q.origin} → {q.destination} · {human(q.status)} · {q.issue_counts.BLOCKING} blocking</span></button></li>)}</ul>
      {!rows.value.length && <p>No quotes in this view.</p>}<Pager size={rows.value.length} offset={offset} change={setOffset}/></>}
    </section>{selected && <Detail key={selected} id={selected} onChange={rows.refresh}/>}</>;
}
