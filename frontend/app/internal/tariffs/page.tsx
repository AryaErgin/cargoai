"use client";

import { useCallback, useId, useState, type FormEvent } from "react";
import { inland, type Family, type TariffVersion } from "../../../lib/internalSourcing";
import { AccessDisabled, Notice, Pager, useAction, useResource } from "../sourcing/state";
import { LanguageProvider, LanguageSwitch, useT } from "../../../lib/i18n";
import "../sourcing/operator.css";
import SessionBar from "../SessionBar";
import { LlmOffNotice, LlmStateProvider, useLlm } from "../LlmState";
import MappingEditor from "./MappingEditor";

const today = () => new Date().toISOString().slice(0, 10);
const value = (form: HTMLFormElement, name: string) => String(new FormData(form).get(name) ?? "").trim();

function UploadForm({families, uploaded}: {families: Family[]; uploaded: (version: string) => void}) {
  const {t, h} = useT();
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
  return <form className="op-card" aria-label={t("Upload tariff")} onSubmit={submit}><h2>{t("Upload haulage tariff (Excel)")}</h2>
    <fieldset disabled={action.busy}>
      <label>{t("Tariff family")}<select value={family} onChange={e => setFamily(e.target.value)}>
        <option value="">{t("New family")}</option>{families.map(f => <option key={f.family_id} value={f.family_id}>{f.name}</option>)}</select></label>
      {!family && <><label>{t("Family name")}<input name="family_name" required maxLength={255}/></label>
        <label>{t("Direction")}<select name="direction" defaultValue="PRE_CARRIAGE"><option value="PRE_CARRIAGE">{t("Pre-carriage")}</option>
          <option value="ON_CARRIAGE">{t("On-carriage")}</option><option value="BOTH">{t("Both")}</option></select></label></>}
      <label>{t("Valid from")}<input type="date" name="valid_from" required defaultValue={today()}/></label>
      <label>{t("Valid to (optional)")}<input type="date" name="valid_to"/></label>
      <label>{t("Default currency (optional)")}<select name="currency" defaultValue=""><option value="">{t("From the sheet")}</option>
        {["TRY","EUR","USD"].map(c => <option key={c}>{c}</option>)}</select></label>
      <label>{t("Excel file")}<input type="file" accept=".xlsx" onChange={e => setFile(e.target.files?.[0] ?? null)}/></label>
      <button type="submit" disabled={!file}>{t("Upload tariff")}</button></fieldset><Notice error={action.error}/></form>;
}

function AdjustForm({family, created}: {family: Family; created: (version: string) => void}) {
  const {t, h} = useT();
  const action = useAction();
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    void action.run(() => inland.adjust(family.family_id, {percent: value(form, "percent"), valid_from: value(form, "valid_from"),
      reason: value(form, "reason")}), version => created(version.version_id));
  };
  return <form aria-label={`${t("Adjust")} ${family.name}`} onSubmit={submit}><fieldset disabled={action.busy}>
    <label>{t("Change (%)")}<input name="percent" required pattern="-?[0-9]{1,3}(\.[0-9]{1,4})?" inputMode="decimal"/></label>
    <label>{t("Valid from")}<input type="date" name="valid_from" required defaultValue={today()}/></label>
    <label>{t("Reason")}<input name="reason" required maxLength={500} placeholder={t("e.g. diesel +8%")}/></label>
    <button type="submit">{t("Create adjusted draft")}</button></fieldset><Notice error={action.error}/></form>;
}

function Diff({version, acks}: {version: TariffVersion; acks: (codes: string[]) => void}) {
  const {t, h} = useT();
  const [kind, setKind] = useState("changed");
  const diff = useResource(useCallback(signal => inland.diff(version.version_id, kind, signal).then(result => {
    acks(result.issues.filter(i => i.severity === "ACK").map(i => i.code));
    return result;
  }), [version.version_id, kind, acks]));
  return <section aria-label={t("Changes against the active version")}><h3>{t("Changes against the active version")}</h3>
    <label>{t("Show")}<select value={kind} onChange={e => setKind(e.target.value)}>
      <option value="changed">{t("Changed")}</option><option value="added">{t("Added")}</option><option value="removed">{t("Removed")}</option></select></label>
    {!diff.value ? <Notice error={diff.error}/> : <>
      <p>{t("{changed} changed · {added} added · {removed} removed · {unchanged} unchanged", {changed: diff.value.summary.changed, added: diff.value.summary.added, removed: diff.value.summary.removed, unchanged: diff.value.summary.unchanged})}{diff.value.summary.pct_max !== null &&
        " · " + t("change min {min}% / median {median}% / max {max}%", {min: diff.value.summary.pct_min ?? "", median: diff.value.summary.pct_median ?? "", max: diff.value.summary.pct_max})}</p>
      {diff.value.items.length ? <div className="op-table"><table><thead><tr><th>{t("Place")}</th><th>{t("Port")}</th><th>{t("Old")}</th><th>{t("New")}</th><th>%</th></tr></thead>
        <tbody>{diff.value.items.map(item => <tr key={item.row_key}><td>{item.place_text}</td><td>{item.port_text}</td>
          <td>{item.old_amount ? `${item.old_amount} ${item.old_currency}` : "—"}</td>
          <td>{item.new_amount ? `${item.new_amount} ${item.new_currency}` : "—"}</td><td>{item.pct ?? h(item.kind)}</td></tr>)}</tbody>
      </table></div> : <p>{t("No rows in this view.")}</p>}</>}
  </section>;
}

function VersionActions({version, diffAcks}: {version: TariffVersion; diffAcks: string[]}) {
  const {t, h} = useT();
  const [acks, setAcks] = useState<string[]>([]);
  const [reason, setReason] = useState("");
  const [done, setDone] = useState<string | null>(null);
  const action = useAction();
  if (version.status !== "DRAFT") return null;
  const required = [...new Set([...version.issues.filter(i => i.severity === "ACK").map(i => i.code), ...diffAcks])];
  const blocking = version.issues.some(i => i.severity === "BLOCKING") || version.amounts_to_confirm > 0;
  return <fieldset disabled={action.busy || done !== null} aria-label={t("Review this draft")}>
    {required.map(code => <label key={code} className="op-check"><input type="checkbox" checked={acks.includes(code)}
      onChange={e => setAcks(e.target.checked ? [...acks, code] : acks.filter(c => c !== code))}/>{t("I acknowledge:")} {h(code)}</label>)}
    <button disabled={blocking || !required.every(code => acks.includes(code))}
      onClick={() => void action.run(() => inland.activate(version.version_id, acks), () => setDone(t("Version activated.")))}>{t("Activate version")}</button>
    <label>{t("Rejection reason")}<input value={reason} maxLength={500} onChange={e => setReason(e.target.value)}/></label>
    <button disabled={!reason.trim()} onClick={() => void action.run(() => inland.reject(version.version_id, reason.trim()),
      () => setDone(t("Version rejected.")))}>{t("Reject version")}</button>
    {done && <p role="status">{done}</p>}<Notice error={action.error}/></fieldset>;
}

function AmountConfirm({version, row, changed}: {version: string; row: {row_id: string; amount_text: string | null}; changed: () => void}) {
  const {t, h} = useT();
  const [amount, setAmount] = useState("");
  const action = useAction();
  return <span><input aria-label={t("Confirmed amount for {text}", {text: row.amount_text ?? t("this row")})} value={amount} inputMode="decimal"
    onChange={e => setAmount(e.target.value)}/><button disabled={action.busy || !/^[0-9]{1,12}(\.[0-9]{1,6})?$/.test(amount)}
    onClick={() => void action.run(() => inland.confirmAmount(version, row.row_id, amount), changed)}>{t("Confirm amount")}</button>
    <Notice error={action.error}/></span>;
}

function VersionView({id}: {id: string}) {
  const {t, h} = useT();
  const [offset, setOffset] = useState(0);
  const data = useResource(useCallback(signal => inland.version(id, offset, signal), [id, offset]));
  const [diffAcks, setDiffAcks] = useState<string[]>([]);
  const action = useAction();
  const llmOn = useLlm().state === "on";
  const mapHint = useId();
  if (!data.value) return data.error ? <Notice error={data.error}/> : <p role="status">{t("Loading version…")}</p>;
  const v = data.value;
  return <section className="op-card" aria-label={t("Tariff version")}><h2>{t("Version {n}", {n: v.version_no})} · {h(v.status)}</h2>
    <p>{t("Valid from")} {v.valid_from}{v.valid_to ? ` ${t("to")} ${v.valid_to}` : ""} · {t("{n} rows", {n: v.rows_count})} · {h(v.created_from)}
      {v.adjustment_percent && ` ${v.adjustment_percent}%`}{v.original_filename && ` · ${v.original_filename}`}
      {v.mapping_source && ` · ${t("columns:")} ${h(v.mapping_source)}`}</p>
    {v.issues.length > 0 && <ul aria-label={t("Tariff issues")}>{v.issues.map((i, n) => <li key={n}
      className={i.severity === "BLOCKING" ? "field-error" : undefined}>{h(i.severity)}: {h(i.code)}</li>)}</ul>}
    {v.status === "DRAFT" && v.rows_count === 0 && <><button disabled={action.busy || !llmOn} aria-describedby={llmOn ? undefined : mapHint}
      onClick={() => void action.run(() => inland.mapColumns(v.version_id), data.refresh)}>{t("Propose column mapping (AI, needs acknowledgement)")}</button>
      {!llmOn && <p id={mapHint} className="field-warning">{t("AI is off. Use Edit column mapping.")}</p>}</>}
    <MappingEditor version={v} saved={data.refresh}/>
    {v.amounts_to_confirm > 0 && <p className="field-warning">{t("{n} ambiguous amounts need confirmation before activation.", {n: v.amounts_to_confirm})}</p>}
    <div className="op-table"><table><thead><tr><th>{t("Place")}</th><th>{t("Port")}</th><th>{t("Equipment")}</th><th>{t("Weight band")}</th><th>{t("Amount")}</th></tr></thead>
      <tbody>{v.rows.map(row => <tr key={row.row_id}><td>{row.place_text}</td><td>{row.port_text}</td><td>{row.equipment}</td>
        <td>{row.weight_max_kg ? `≤ ${row.weight_max_kg} kg` : "—"}</td>
        <td>{row.amount ? `${row.amount} ${row.currency} ${h(row.basis)}` : <AmountConfirm version={v.version_id} row={row}
          changed={data.refresh}/>}</td></tr>)}</tbody></table></div>
    <Pager offset={offset} size={v.rows.length} change={setOffset}/>
    <Diff key={v.version_id + v.amounts_to_confirm} version={v} acks={setDiffAcks}/>
    <VersionActions key={diffAcks.join(",")} version={v} diffAcks={diffAcks}/><Notice error={action.error}/></section>;
}

function Fees() {
  const {t, h} = useT();
  const fees = useResource(useCallback((signal: AbortSignal) => inland.fees(signal), []));
  const action = useAction();
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    void action.run(() => inland.createFee({code: "EXPORT_CUSTOMS_CLEARANCE", amount: value(form, "amount"),
      currency: value(form, "currency"), valid_from: value(form, "valid_from")}), fees.refresh);
  };
  return <section className="op-card" aria-label={t("Service fees")}><h2>{t("Export customs clearance fee")}</h2>
    {fees.value?.length ? <ul>{fees.value.map(fee => <li key={fee.fee_id}>{fee.amount} {fee.currency} · {fee.port_name ?? t("all ports")} ·
      {t("from")} {fee.valid_from}{fee.valid_to ? ` ${t("to")} ${fee.valid_to}` : ""}{fee.is_active ? <> <button disabled={action.busy}
        onClick={() => void action.run(() => inland.closeFee(fee.fee_id, ""), fees.refresh)}>{t("Close fee")}</button></> : " · " + t("closed")}</li>)}</ul>
      : fees.error ? <Notice error={fees.error}/> : <p>{t("No fee recorded.")}</p>}
    <form aria-label={t("New service fee")} onSubmit={submit}><fieldset disabled={action.busy}>
      <label>{t("Amount")}<input name="amount" required pattern="[0-9]{1,12}(\.[0-9]{1,6})?" inputMode="decimal"/></label>
      <label>{t("Currency")}<select name="currency" defaultValue="TRY">{["TRY","EUR","USD"].map(c => <option key={c}>{c}</option>)}</select></label>
      <label>{t("Valid from")}<input type="date" name="valid_from" required defaultValue={today()}/></label>
      <button type="submit">{t("Add fee")}</button></fieldset></form><Notice error={action.error}/></section>;
}

function Workspace() {
  const {t, h} = useT();
  const [version, setVersion] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  // `revision` reloads the family list whenever a version is opened (after upload, adjustment or review).
  const families = useResource(useCallback((signal: AbortSignal) => inland.families(signal), [revision]));
  const open = (id: string) => { setVersion(id); setRevision(n => n + 1); };
  return <>
    <section className="op-card" aria-label={t("Tariff families")}><h2>{t("Tariff families")}</h2>
      {!families.value ? <Notice error={families.error}/> : !families.value.length ? <p>{t("No tariffs uploaded yet.")}</p> :
        <div className="op-table"><table><thead><tr><th>{t("Family")}</th><th>{t("Direction")}</th><th>{t("Active version")}</th><th>{t("Drafts")}</th><th>{t("Fuel / % change")}</th></tr></thead>
          <tbody>{families.value.map(f => <tr key={f.family_id}><td>{f.name}<small>{f.supplier_name ?? t("Own fleet")}</small></td>
            <td>{h(f.direction)}</td>
            <td>{f.active_version ? <button onClick={() => open(f.active_version!.version_id)}>
              v{f.active_version.version_no} · {t("{n} rows", {n: f.active_version.rows_count})} · {t("from")} {f.active_version.valid_from}</button> : t("None")}</td>
            <td>{f.draft_version_ids.map((d, n) => <button key={d} onClick={() => open(d)}>{t("Draft {n}", {n: n + 1})}</button>)}</td>
            <td>{f.active_version && <AdjustForm family={f} created={open}/>}</td></tr>)}</tbody></table></div>}
    </section>
    <UploadForm families={families.value ?? []} uploaded={open}/>
    {version && <VersionView key={version + revision} id={version}/>}
    <Fees/>
  </>;
}

function TariffsWorkspace() {
  const {t} = useT();
  const [disabled, setDisabled] = useState(false);
  const deny = useCallback(() => setDisabled(true), []);
  return <main className="op-workspace"><header className="site-header">
    <a href="/" className="brand"><span className="brand-mark" aria-hidden="true">C</span>CargoAI</a><SessionBar/><LanguageSwitch/></header>
    <div className="op-column"><h1>{t("Inland haulage tariffs")}</h1>
      <aside className="verification-notice" role="note">{t("Internal operator mode - shows trucker tariffs and buy prices")}</aside>
      {disabled ? <section className="op-card"><h2>{t("Operator mode is disabled")}</h2>
        <p>{t("Enable local internal operator access for the demo tenant to open this workspace.")}</p></section>
        : <AccessDisabled.Provider value={deny}><LlmStateProvider><nav className="op-nav"><a href="/internal/sourcing">{t("Carrier sourcing")}</a></nav>
          <LlmOffNotice/><Workspace/></LlmStateProvider></AccessDisabled.Provider>}</div></main>;
}

export default function TariffsPage() {
  return <LanguageProvider><TariffsWorkspace/></LanguageProvider>;
}
