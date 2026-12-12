"use client";

import { useCallback, useState, type FormEvent } from "react";
import { inland, type Family, type TariffVersion } from "../../../lib/internalSourcing";
import { AccessDisabled, human, Notice, Pager, useAction, useResource } from "../sourcing/state";
import "../sourcing/operator.css";
import MappingEditor from "./MappingEditor";

const today = () => new Date().toISOString().slice(0, 10);
const value = (form: HTMLFormElement, name: string) => String(new FormData(form).get(name) ?? "").trim();

function UploadForm({families, uploaded}: {families: Family[]; uploaded: (version: string) => void}) {
  const [file, setFile] = useState<File | null>(null);
  const [family, setFamily] = useState("");
  const action = useAction();
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    if (!file) return;
    const params = {valid_from: value(form, "valid_from"), valid_to: value(form, "valid_to"), filename: file.name,
      default_currency: value(form, "currency"),
      ...(family ? {family_id: family} : {family_name: value(form, "family_name"), direction: value(form, "direction")})};
    void action.run(() => inland.upload(params, file), version => uploaded(version.version_id));
  };
  return <form className="op-card" aria-label="Upload tariff" onSubmit={submit}><h2>Upload haulage tariff (Excel)</h2>
    <fieldset disabled={action.busy}>
      <label>Tariff family<select value={family} onChange={e => setFamily(e.target.value)}>
        <option value="">New family</option>{families.map(f => <option key={f.family_id} value={f.family_id}>{f.name}</option>)}</select></label>
      {!family && <><label>Family name<input name="family_name" required maxLength={255}/></label>
        <label>Direction<select name="direction" defaultValue="PRE_CARRIAGE"><option value="PRE_CARRIAGE">Pre-carriage</option>
          <option value="ON_CARRIAGE">On-carriage</option><option value="BOTH">Both</option></select></label></>}
      <label>Valid from<input type="date" name="valid_from" required defaultValue={today()}/></label>
      <label>Valid to (optional)<input type="date" name="valid_to"/></label>
      <label>Default currency (optional)<select name="currency" defaultValue=""><option value="">From the sheet</option>
        {["TRY","EUR","USD"].map(c => <option key={c}>{c}</option>)}</select></label>
      <label>Excel file<input type="file" accept=".xlsx" onChange={e => setFile(e.target.files?.[0] ?? null)}/></label>
      <button type="submit" disabled={!file}>Upload tariff</button></fieldset><Notice error={action.error}/></form>;
}

function AdjustForm({family, created}: {family: Family; created: (version: string) => void}) {
  const action = useAction();
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    void action.run(() => inland.adjust(family.family_id, {percent: value(form, "percent"), valid_from: value(form, "valid_from"),
      reason: value(form, "reason")}), version => created(version.version_id));
  };
  return <form aria-label={`Adjust ${family.name}`} onSubmit={submit}><fieldset disabled={action.busy}>
    <label>Change (%)<input name="percent" required pattern="-?[0-9]{1,3}(\.[0-9]{1,4})?" inputMode="decimal"/></label>
    <label>Valid from<input type="date" name="valid_from" required defaultValue={today()}/></label>
    <label>Reason<input name="reason" required maxLength={500} placeholder="e.g. diesel +8%"/></label>
    <button type="submit">Create adjusted draft</button></fieldset><Notice error={action.error}/></form>;
}

function Diff({version, acks}: {version: TariffVersion; acks: (codes: string[]) => void}) {
  const [kind, setKind] = useState("changed");
  const diff = useResource(useCallback(signal => inland.diff(version.version_id, kind, signal).then(result => {
    acks(result.issues.filter(i => i.severity === "ACK").map(i => i.code));
    return result;
  }), [version.version_id, kind, acks]));
  return <section aria-label="Changes against the active version"><h3>Changes against the active version</h3>
    <label>Show<select value={kind} onChange={e => setKind(e.target.value)}>
      <option value="changed">Changed</option><option value="added">Added</option><option value="removed">Removed</option></select></label>
    {!diff.value ? <Notice error={diff.error}/> : <>
      <p>{diff.value.summary.changed} changed · {diff.value.summary.added} added · {diff.value.summary.removed} removed ·
        {" "}{diff.value.summary.unchanged} unchanged{diff.value.summary.pct_max !== null &&
        ` · change min ${diff.value.summary.pct_min}% / median ${diff.value.summary.pct_median}% / max ${diff.value.summary.pct_max}%`}</p>
      {diff.value.items.length ? <div className="op-table"><table><thead><tr><th>Place</th><th>Port</th><th>Old</th><th>New</th><th>%</th></tr></thead>
        <tbody>{diff.value.items.map(item => <tr key={item.row_key}><td>{item.place_text}</td><td>{item.port_text}</td>
          <td>{item.old_amount ? `${item.old_amount} ${item.old_currency}` : "—"}</td>
          <td>{item.new_amount ? `${item.new_amount} ${item.new_currency}` : "—"}</td><td>{item.pct ?? human(item.kind)}</td></tr>)}</tbody>
      </table></div> : <p>No rows in this view.</p>}</>}
  </section>;
}

function VersionActions({version, diffAcks}: {version: TariffVersion; diffAcks: string[]}) {
  const [acks, setAcks] = useState<string[]>([]);
  const [reason, setReason] = useState("");
  const [done, setDone] = useState<string | null>(null);
  const action = useAction();
  if (version.status !== "DRAFT") return null;
  const required = [...new Set([...version.issues.filter(i => i.severity === "ACK").map(i => i.code), ...diffAcks])];
  const blocking = version.issues.some(i => i.severity === "BLOCKING") || version.amounts_to_confirm > 0;
  return <fieldset disabled={action.busy || done !== null} aria-label="Review this draft">
    {required.map(code => <label key={code} className="op-check"><input type="checkbox" checked={acks.includes(code)}
      onChange={e => setAcks(e.target.checked ? [...acks, code] : acks.filter(c => c !== code))}/>I acknowledge: {human(code)}</label>)}
    <button disabled={blocking || !required.every(code => acks.includes(code))}
      onClick={() => void action.run(() => inland.activate(version.version_id, acks), () => setDone("Version activated."))}>Activate version</button>
    <label>Rejection reason<input value={reason} maxLength={500} onChange={e => setReason(e.target.value)}/></label>
    <button disabled={!reason.trim()} onClick={() => void action.run(() => inland.reject(version.version_id, reason.trim()),
      () => setDone("Version rejected."))}>Reject version</button>
    {done && <p role="status">{done}</p>}<Notice error={action.error}/></fieldset>;
}

function AmountConfirm({version, row, changed}: {version: string; row: {row_id: string; amount_text: string | null}; changed: () => void}) {
  const [amount, setAmount] = useState("");
  const action = useAction();
  return <span><input aria-label={`Confirmed amount for ${row.amount_text ?? "this row"}`} value={amount} inputMode="decimal"
    onChange={e => setAmount(e.target.value)}/><button disabled={action.busy || !/^[0-9]{1,12}(\.[0-9]{1,6})?$/.test(amount)}
    onClick={() => void action.run(() => inland.confirmAmount(version, row.row_id, amount), changed)}>Confirm amount</button>
    <Notice error={action.error}/></span>;
}

function VersionView({id}: {id: string}) {
  const [offset, setOffset] = useState(0);
  const data = useResource(useCallback(signal => inland.version(id, offset, signal), [id, offset]));
  const [diffAcks, setDiffAcks] = useState<string[]>([]);
  const action = useAction();
  if (!data.value) return data.error ? <Notice error={data.error}/> : <p role="status">Loading version…</p>;
  const v = data.value;
  return <section className="op-card" aria-label="Tariff version"><h2>Version {v.version_no} · {human(v.status)}</h2>
    <p>Valid from {v.valid_from}{v.valid_to ? ` to ${v.valid_to}` : ""} · {v.rows_count} rows · {human(v.created_from)}
      {v.adjustment_percent && ` ${v.adjustment_percent}%`}{v.original_filename && ` · ${v.original_filename}`}
      {v.mapping_source && ` · columns: ${human(v.mapping_source)}`}</p>
    {v.issues.length > 0 && <ul aria-label="Tariff issues">{v.issues.map((i, n) => <li key={n}
      className={i.severity === "BLOCKING" ? "field-error" : undefined}>{human(i.severity)}: {human(i.code)}</li>)}</ul>}
    {v.status === "DRAFT" && v.rows_count === 0 && <button disabled={action.busy} onClick={() => void action.run(
      () => inland.mapColumns(v.version_id), data.refresh)}>Propose column mapping (AI, needs acknowledgement)</button>}
    <MappingEditor version={v} saved={data.refresh}/>
    {v.amounts_to_confirm > 0 && <p className="field-warning">{v.amounts_to_confirm} ambiguous amounts need confirmation before activation.</p>}
    <div className="op-table"><table><thead><tr><th>Place</th><th>Port</th><th>Equipment</th><th>Weight band</th><th>Amount</th></tr></thead>
      <tbody>{v.rows.map(row => <tr key={row.row_id}><td>{row.place_text}</td><td>{row.port_text}</td><td>{row.equipment}</td>
        <td>{row.weight_max_kg ? `≤ ${row.weight_max_kg} kg` : "—"}</td>
        <td>{row.amount ? `${row.amount} ${row.currency} ${human(row.basis)}` : <AmountConfirm version={v.version_id} row={row}
          changed={data.refresh}/>}</td></tr>)}</tbody></table></div>
    <Pager offset={offset} size={v.rows.length} change={setOffset}/>
    <Diff key={v.version_id + v.amounts_to_confirm} version={v} acks={setDiffAcks}/>
    <VersionActions key={diffAcks.join(",")} version={v} diffAcks={diffAcks}/><Notice error={action.error}/></section>;
}

function Fees() {
  const fees = useResource(useCallback((signal: AbortSignal) => inland.fees(signal), []));
  const action = useAction();
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    void action.run(() => inland.createFee({code: "EXPORT_CUSTOMS_CLEARANCE", amount: value(form, "amount"),
      currency: value(form, "currency"), valid_from: value(form, "valid_from")}), fees.refresh);
  };
  return <section className="op-card" aria-label="Service fees"><h2>Export customs clearance fee</h2>
    {fees.value?.length ? <ul>{fees.value.map(fee => <li key={fee.fee_id}>{fee.amount} {fee.currency} · {fee.port_name ?? "all ports"} ·
      from {fee.valid_from}{fee.valid_to ? ` to ${fee.valid_to}` : ""}{fee.is_active ? <> <button disabled={action.busy}
        onClick={() => void action.run(() => inland.closeFee(fee.fee_id, ""), fees.refresh)}>Close fee</button></> : " · closed"}</li>)}</ul>
      : fees.error ? <Notice error={fees.error}/> : <p>No fee recorded.</p>}
    <form aria-label="New service fee" onSubmit={submit}><fieldset disabled={action.busy}>
      <label>Amount<input name="amount" required pattern="[0-9]{1,12}(\.[0-9]{1,6})?" inputMode="decimal"/></label>
      <label>Currency<select name="currency" defaultValue="TRY">{["TRY","EUR","USD"].map(c => <option key={c}>{c}</option>)}</select></label>
      <label>Valid from<input type="date" name="valid_from" required defaultValue={today()}/></label>
      <button type="submit">Add fee</button></fieldset></form><Notice error={action.error}/></section>;
}

function Workspace() {
  const [version, setVersion] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  // `revision` reloads the family list whenever a version is opened (after upload, adjustment or review).
  const families = useResource(useCallback((signal: AbortSignal) => inland.families(signal), [revision]));
  const open = (id: string) => { setVersion(id); setRevision(n => n + 1); };
  return <>
    <section className="op-card" aria-label="Tariff families"><h2>Tariff families</h2>
      {!families.value ? <Notice error={families.error}/> : !families.value.length ? <p>No tariffs uploaded yet.</p> :
        <div className="op-table"><table><thead><tr><th>Family</th><th>Direction</th><th>Active version</th><th>Drafts</th><th>Fuel / % change</th></tr></thead>
          <tbody>{families.value.map(f => <tr key={f.family_id}><td>{f.name}<small>{f.supplier_name ?? "Own fleet"}</small></td>
            <td>{human(f.direction)}</td>
            <td>{f.active_version ? <button onClick={() => open(f.active_version!.version_id)}>
              v{f.active_version.version_no} · {f.active_version.rows_count} rows · from {f.active_version.valid_from}</button> : "None"}</td>
            <td>{f.draft_version_ids.map((d, n) => <button key={d} onClick={() => open(d)}>Draft {n + 1}</button>)}</td>
            <td>{f.active_version && <AdjustForm family={f} created={open}/>}</td></tr>)}</tbody></table></div>}
    </section>
    <UploadForm families={families.value ?? []} uploaded={open}/>
    {version && <VersionView key={version + revision} id={version}/>}
    <Fees/>
  </>;
}

export default function TariffsPage() {
  const [disabled, setDisabled] = useState(false);
  const deny = useCallback(() => setDisabled(true), []);
  return <main className="op-workspace"><header className="site-header">
    <a href="/" className="brand"><span className="brand-mark" aria-hidden="true">C</span>CargoAI</a></header>
    <div className="op-column"><h1>Inland haulage tariffs</h1>
      <aside className="verification-notice" role="note">Internal operator mode - shows trucker tariffs and buy prices</aside>
      {disabled ? <section className="op-card"><h2>Operator mode is disabled</h2>
        <p>Enable local internal operator access for the demo tenant to open this workspace.</p></section>
        : <AccessDisabled.Provider value={deny}><nav className="op-nav"><a href="/internal/sourcing">Carrier sourcing</a></nav>
          <Workspace/></AccessDisabled.Provider>}</div></main>;
}
