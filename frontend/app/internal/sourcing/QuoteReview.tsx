"use client";

import { useCallback, useId, useState } from "react";
import { ApiError } from "../../../lib/pricing";
import { components, operator, quoteStates, severities, type Issue, type Line, type Quote } from "../../../lib/internalSourcing";
import { Notice, Pager, useAction, useResource } from "./state";
import Provenance from "./Provenance";
import { useT, type Message } from "../../../lib/i18n";
import { useLlm } from "../LlmState";

const reasons = ["EXTRACTION_ERROR","CARRIER_CLARIFIED","OPERATOR_CHOICE","MISSED_LINE","OTHER"];
function useCorrection() {
  const {t, h} = useT();
  const [code,setCode] = useState("");
  const [text,setText] = useState("");
  return {code, payload:code ? {reason_code:code, ...(text.trim() ? {reason_text:text.trim()} : {})} : {},
    controls: <><label>{t("Correction reason")}<select value={code} onChange={e => setCode(e.target.value)}>
      <option value="">{t("Choose a reason")}</option>{reasons.map(r => <option key={r} value={r}>{h(r)}</option>)}</select></label>
      {code && <label>{t("Correction note (optional)")}<input maxLength={500} value={text} onChange={e => setText(e.target.value)}/></label>}</>};
}

function LineEditor({line, quote, onSaved}: {line?: Line; quote: Quote; onSaved: () => void}) {
  const {t, h} = useT();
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
  const input = (label: Message, key: Exclude<keyof typeof form, "mandatory">, maxLength: number) =>
    <label>{t(label)}<input maxLength={maxLength} value={form[key]} onChange={e => edit(key, e.target.value)}/></label>;
  if (!open) return <div className="op-actions"><button onClick={() => setOpen(true)}>{line ? t("Edit line") : t("Add line")}</button>
    {line && <>{line.line_source === "EXTRACTED" && correction.controls}<button disabled={action.busy || needsReason || line.status === "ACCEPTED"} onClick={() =>
      void action.run(() => operator.saveLine(quote.quote_id, line.line_id, {status:"ACCEPTED",...correction.payload}), done)}>{t("Accept")}</button>
      <button disabled={action.busy || needsReason || line.status === "DISCARDED"} onClick={() =>
        void action.run(() => operator.saveLine(quote.quote_id, line.line_id, {status:"DISCARDED",...correction.payload}), done)}>{t("Discard")}</button></>}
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
      {line?.validation_issues.some(i => i.code === "AMBIGUOUS_NUMBER_FORMAT") && <label>{t("Confirmed amount")}<input inputMode="decimal" value={confirmed}
        onChange={e => setConfirmed(e.target.value)} placeholder={t("Exact decimal amount")}/></label>}
      <label>{t("Component")}<select value={form.component} onChange={e => edit("component", e.target.value)}>
        <option value="">{t("Unresolved")}</option>{components.map(c => <option key={c}>{c}</option>)}</select></label>
      <label>{t("Basis")}<select value={form.basis} onChange={e => edit("basis",e.target.value)}><option value="">{t("Unresolved")}</option>
        {["PER_CONTAINER","PER_SHIPMENT","FLAT"].map(c => <option key={c}>{c}</option>)}</select></label>
      {input("Equipment", "equipment_code",20)}{input("Quoted POL", "quoted_pol_text",255)}{input("Quoted POD","quoted_pod_text",255)}
      {line && <label>{t("Line status")}<select value={status} onChange={e => setStatus(e.target.value as Line["status"])}>
        {["EDITED","ACCEPTED","DISCARDED", ...(status === "PROPOSED" ? ["PROPOSED"] : [])].map(c => <option key={c}>{c}</option>)}</select></label>}</div>
    <label className="op-check"><input type="checkbox" checked={form.mandatory} onChange={e => edit("mandatory", e.target.checked)}/> {t("Mandatory")}</label>
    {correction.controls}
    <div className="op-actions"><button className="op-primary" disabled={needsReason || !form.raw_label.trim() || !form.amount_text.trim() ||
      (!!line && !confirmed && status === line.status && Object.keys(form).every(k=>form[k as keyof typeof form] === initial[k as keyof typeof form]))}>{t("Save line")}</button><button type="button" onClick={() => setOpen(false)}>{t("Cancel edit")}</button></div>
  </fieldset><Notice error={action.error}/></form>;
}

function QuoteFields({quote,onSaved}: {quote: Quote; onSaved: () => void}) {
  const {t, h} = useT();
  const correction = useCorrection();
  const [draft, setDraft] = useState({valid_from: quote.valid_from ?? "", valid_to: quote.valid_to ?? "",
    transit_days_min: String(quote.transit_days_min ?? ""), transit_days_max: String(quote.transit_days_max ?? ""),
    free_time_text: quote.free_time_text ?? "", notes: quote.notes ?? ""});
  const action = useAction();
  return <details><summary>{t("Edit validity and terms")}</summary><form onSubmit={e => {e.preventDefault();
    void action.run(() => operator.editQuote(quote.quote_id, {...draft,...correction.payload, valid_from:draft.valid_from || null, valid_to:draft.valid_to || null,
      transit_days_min: draft.transit_days_min ? Number(draft.transit_days_min) : null,
      transit_days_max: draft.transit_days_max ? Number(draft.transit_days_max) : null}), onSaved);}}>
    <fieldset className="op-grid" disabled={action.busy}>{(Object.keys(draft) as (keyof typeof draft)[]).map(k =>
      <label key={k}>{h(k)}<input type={k.startsWith("valid") ? "date" : k.startsWith("transit") ? "number" : "text"}
        min={k.startsWith("transit") ? 0 : undefined} value={draft[k]} maxLength={k === "free_time_text" ? 255 : 2000}
        onChange={e => setDraft({...draft,[k]:e.target.value})}/></label>)}{correction.controls}<button>{t("Save terms")}</button></fieldset>
    <Notice error={action.error}/></form></details>;
}

export function QuotePanel({quote, refresh}: {quote: Quote; refresh: () => void}) {
  const {t, h, language} = useT();
  const [checked, setChecked] = useState<string[]>([]);
  const [priority, setPriority] = useState("0");
  const [replace, setReplace] = useState(false);
  const [reason, setReason] = useState("");
  const [result, setResult] = useState("");
  const action = useAction();
  const llmOn = useLlm().state === "on";
  const extractHint = useId();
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
  const issueText = (i: Issue) => [language === "tr" ? h(i.code) : i.message || h(i.code), i.params?.component, i.line_id ? quote.lines.find(l => l.line_id === i.line_id)?.raw_label : null].filter(Boolean).join(" · ");
  return <section aria-label={t("Quote review")} className="op-card"><header className="op-heading"><div><h2>{quote.carrier}</h2>
    <span>{quote.reference_code} · {quote.origin} → {quote.destination}</span></div><strong>{h(quote.status)}</strong></header>
    <p>{t("Requested:")} {quote.requested_components.join(", ") || t("None")}<br/>{t("Found:")} {found.join(", ") || t("None")}</p>
    <div className="op-split"><div><h3>{t("Reply text")}</h3><pre className="op-source">{quote.reply_text ?? t("Source unavailable")}</pre></div>
      <div><h3>{t("Line evidence")}</h3>{quote.lines.map(l => <div key={l.line_id}><strong>{l.raw_label}</strong><br/>{l.evidence || t("No evidence recorded")}
        <Provenance id={l.line_id}/>{l.created_rate_charge_id && <Provenance kind="rate-charges" id={l.created_rate_charge_id}/>}</div>)}</div></div>
    {active && <fieldset disabled={action.busy || !quote.attempts_left}>
      {quote.status === "NEEDS_REVIEW" && <label className="op-check"><input type="checkbox" checked={replace} onChange={e => setReplace(e.target.checked)}/>{t("Replace reviewed lines")}</label>}
      <button disabled={!llmOn || (quote.status === "NEEDS_REVIEW" && !replace)} aria-describedby={llmOn ? undefined : extractHint}
        onClick={() => void action.run(() => operator.extract(quote.quote_id, replace), refreshReview)}>
        {quote.extraction_attempts ? t("Re-extract") : t("Extract")} {t("({n} attempts left)", {n: quote.attempts_left})}</button>
      {!llmOn && <p id={extractHint} className="field-warning">{t("AI extraction is off. Add charge lines manually below.")}</p>}</fieldset>}
    {editable && <QuoteFields quote={quote} onSaved={refreshReview}/>}
    <h3>{t("Charge lines")}</h3><div className="op-table"><table><thead><tr><th>{t("Charge")}</th><th>{t("Amount")}</th><th>{t("Scope")}</th><th>{t("Review")}</th></tr></thead>
    <tbody>{quote.lines.map(l => <tr key={l.line_id}><td>{l.raw_label}<small>{l.charge_type_code}</small></td>
      <td>{l.amount_text} {l.currency}<small>{l.basis && h(l.basis)}</small></td>
      <td>{l.component || t("Unresolved")}<small>{l.mandatory ? t("Mandatory") : t("Optional")}</small></td>
      <td>{h(l.status)}{editable && <LineEditor key={JSON.stringify(l)} line={l} quote={quote} onSaved={refreshReview}/>}</td></tr>)}</tbody></table></div>
    {editable && <LineEditor quote={quote} onSaved={refreshReview}/>}
    {unique.length > 0 && <section aria-label={t("Validation issues")}><h3>{t("Validation")}</h3>{severities.map(s => {
      const issues = unique.filter(i => i.severity === s);
      return issues.length > 0 && <div key={s}><h4>{h(s)}</h4><ul>{issues.map((i,n) => <li key={n}>{issueText(i)}</li>)}</ul></div>;
    })}</section>}
    {active && <fieldset disabled={action.busy}><h3>{t("Review decision")}</h3>
      {acks.map(code => <label className="op-check" key={code}><input type="checkbox" checked={checked.includes(code)}
        onChange={e => setChecked(e.target.checked ? [...checked,code] : checked.filter(c => c !== code))}/>{t("Acknowledge")} {code}</label>)}
      <label>{t("Rate priority")}<input type="number" min="0" max="100" step="1" value={priority} onChange={e => setPriority(e.target.value)}/></label>
      <button className="op-primary" disabled={!canApprove} onClick={() => void action.run(() => operator.approve(quote.quote_id, acknowledged, Number(priority)),
        approval => {setResult(approval.quote_request_priceable ? t("Rate approved. The request can now be priced.") : t("Rate approved.")); refreshReview();})}>{t("Approve quote")}</button>
      <label>{t("Decision reason")}<input value={reason} maxLength={500} onChange={e => setReason(e.target.value)}/></label>
      <div className="op-actions"><button disabled={!reason.trim()} onClick={() => void action.run(() => operator.close(quote.quote_id, "reject", reason.trim()), refreshReview)}>{t("Reject")}</button>
      <button onClick={() => void action.run(() => operator.close(quote.quote_id, "decline", reason.trim()), refreshReview)}>{t("Mark declined")}</button></div>
    </fieldset>}<Notice error={action.error}/>
    {action.error instanceof ApiError && action.error.status === 409 && action.error.code === "AMBIGUOUS_RATE" &&
      <p role="status">{t("A competing rate has the same rank. Choose a different priority and approve again.")}</p>}
    {result && <p role="status">{result}</p>}
  </section>;
}

function Detail({id,onChange}: {id:string; onChange:()=>void}) {
  const {t, h} = useT();
  const data = useResource(useCallback(signal => operator.quote(id,signal),[id]));
  if (!data.value) return data.error ? <Notice error={data.error}/> : <p role="status">{t("Loading quote…")}</p>;
  return <QuotePanel quote={data.value} refresh={() => {data.refresh(); onChange();}}/>;
}
export default function QuoteReview({initialId}: {initialId: string | null}) {
  const {t, h} = useT();
  const [selected,setSelected] = useState(initialId);
  const [status,setStatus] = useState("");
  const [offset,setOffset] = useState(0);
  const rows = useResource(useCallback(signal => operator.quotes(status,offset,signal),[status,offset]));
  return <><section className="op-card"><h2>{t("Carrier quotes")}</h2>
    <label>{t("Quote status")}<select value={status} onChange={e => {setSelected(null);setStatus(e.target.value);setOffset(0);}}>
      <option value="">{t("All statuses")}</option>{quoteStates.map(s => <option key={s} value={s}>{h(s)}</option>)}</select></label>
    <Notice error={rows.error}/>{!rows.value && !rows.error && <p role="status">{t("Loading quotes…")}</p>}
    {rows.value && <><ul className="op-list">{rows.value.map(q => <li key={q.quote_id}>
      <button aria-pressed={selected === q.quote_id} onClick={() => setSelected(q.quote_id)}><strong>{q.carrier} · {q.reference_code}</strong>
        <span>{q.origin} → {q.destination} · {h(q.status)} · {t("{n} blocking", {n: q.issue_counts.BLOCKING})}</span></button></li>)}</ul>
      {!rows.value.length && <p>{t("No quotes in this view.")}</p>}<Pager size={rows.value.length} offset={offset} change={setOffset}/></>}
    </section>{selected && <Detail key={selected} id={selected} onChange={rows.refresh}/>}</>;
}
