"use client";

import { useState, type FormEvent } from "react";
import { inland, type HaulageMapping, type TariffVersion } from "../../../lib/internalSourcing";
import { Notice, useAction } from "../sourcing/state";
import { useT, type Message } from "../../../lib/i18n";

const ROLES = [["place_col", "Place column"], ["province_col", "Province (il) column"],
  ["district_col", "District (ilçe) column"], ["port_col", "Port column"], ["currency_col", "Currency column"],
  ["weight_col", "Weight column"]] as const satisfies readonly (readonly [string, Message])[];
const EQUIPMENT = ["20GP", "40GP", "40HC"] as const;
const CURRENCIES = ["TRY", "USD", "EUR", "GBP", "CHF", "CNY", "JPY", "AED", "SAR", "RUB"];
const COLUMN = /^[A-Z]{1,2}$/;
type Role = typeof ROLES[number][0];
type Fields = Record<string, string>;

function initial(mapping: HaulageMapping | null): Fields {
  const fields: Fields = {header_row: String(mapping?.header_row ?? 1), weight_unit: mapping?.weight_unit ?? ""};
  for (const [role] of ROLES) fields[role] = mapping?.[role] ?? "";
  for (const code of EQUIPMENT) {
    const column = mapping?.equipment_columns.find(c => c.equipment === code);
    fields[code] = column?.column ?? "";
    fields[code + "_currency"] = column?.currency ?? "";
  }
  return fields;
}

/** Client-side checks mirror the server contract; the server validates again and re-reads the workbook. */
export function toMapping(fields: Fields): {mapping?: HaulageMapping; error?: Message} {
  const header = Number(fields.header_row);
  if (!Number.isInteger(header) || header < 1 || header > 10) return {error: "Header row must be between 1 and 10."};
  const col = (value: string) => value.trim().toUpperCase() || null;
  const roles = Object.fromEntries(ROLES.map(([role]) => [role, col(fields[role])])) as Record<Role, string | null>;
  const equipment = EQUIPMENT.filter(code => col(fields[code])).map(code => ({equipment: code,
    column: col(fields[code])!, currency: fields[code + "_currency"] || null}));
  const columns = [...Object.values(roles).filter((c): c is string => c !== null), ...equipment.map(e => e.column)];
  if (columns.some(c => !COLUMN.test(c))) return {error: "Columns are Excel letters such as A, B or AA."};
  if (new Set(columns).size !== columns.length) return {error: "Each column can be used only once."};
  if (!roles.port_col) return {error: "The port column is required."};
  if (!roles.place_col && !roles.province_col && !roles.district_col)
    return {error: "Give a place, province or district column."};
  if (!equipment.length) return {error: "Give at least one equipment price column."};
  return {mapping: {header_row: header, ...roles, weight_unit: roles.weight_col ? fields.weight_unit || null : null,
    equipment_columns: equipment}};
}

function SheetForm({version, sheet, mapping, proposal, saved}: {version: string; sheet: string;
    mapping: HaulageMapping | null; proposal: boolean; saved: () => void}) {
  const {t, h} = useT();
  const [fields, setFields] = useState(() => initial(mapping));
  const [problem, setProblem] = useState<Message | null>(null);
  const [reviewed, setReviewed] = useState(false);
  const [done, setDone] = useState<string | null>(null);
  const action = useAction();
  const set = (name: string) => (event: {target: {value: string}}) => {
    setFields(current => ({...current, [name]: event.target.value}));
    setProblem(null);
    setDone(null);
  };
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const {mapping: checked, error} = toMapping(fields);
    if (!checked) { setProblem(error ?? null); return; }
    void action.run(() => inland.confirmMapping(version, {[sheet]: checked}), result => {
      setDone(t("Column mapping saved; {n} rows read.", {n: result.rows_count}));
      saved();
    });
  };
  return <form aria-label={t("Column mapping for {sheet}", {sheet})} onSubmit={submit}><fieldset disabled={action.busy}>
    <label>{t("Header row")}<input type="number" min={1} max={10} value={fields.header_row} onChange={set("header_row")}/></label>
    {ROLES.map(([role, label]) => <label key={role}>{t(label)}<input value={fields[role]} maxLength={2}
      onChange={set(role)}/></label>)}
    <label>{t("Weight unit (empty means kg)")}<select value={fields.weight_unit} onChange={set("weight_unit")}>
      <option value="">—</option><option value="KG">kg</option><option value="TON">ton</option></select></label>
    {EQUIPMENT.map(code => <span key={code}><label>{t("{code} price column", {code})}<input value={fields[code]} maxLength={2}
      onChange={set(code)}/></label><label>{t("{code} currency", {code})}<select value={fields[code + "_currency"]}
      onChange={set(code + "_currency")}><option value="">{t("From currency column or family default")}</option>
      {CURRENCIES.map(c => <option key={c} value={c}>{c}</option>)}</select></label></span>)}
    <p>{t("Saving re-reads the file with these columns. Ambiguous amounts confirmed earlier must be confirmed again.")}</p>
    {proposal && <label className="op-check"><input type="checkbox" checked={reviewed}
      onChange={e => setReviewed(e.target.checked)}/>{t("I checked the AI proposal against the file; saving makes it my own mapping and no acknowledgement is asked at activation.")}</label>}
    <button type="submit" disabled={proposal && !reviewed}>{t("Save column mapping")}</button></fieldset>
    {done && <p role="status">{done}</p>}
    {problem && <p role="alert" className="field-error">{t(problem)}</p>}<Notice error={action.error}/></form>;
}

/** Operator-entered column mapping for a draft version (no LLM); amounts always come from the workbook cells. */
export default function MappingEditor({version, saved}: {version: TariffVersion; saved: () => void}) {
  const {t, h} = useT();
  const sheets = version.mapping?.sheets ?? [];
  const [sheet, setSheet] = useState(sheets[0]?.sheet ?? "");
  if (version.status !== "DRAFT" || version.content_available === false || !sheets.length) return null;
  const current = sheets.find(s => s.sheet === sheet) ?? sheets[0];
  return <details className="op-card"><summary>{t("Edit column mapping")}</summary>
    <label>{t("Sheet")}<select value={current.sheet} onChange={e => setSheet(e.target.value)}>{sheets.map(s =>
      <option key={s.sheet} value={s.sheet}>{s.sheet}{s.origin ? ` (${h(s.origin)})` : ` (${t("not mapped")})`}</option>)}</select></label>
    <SheetForm key={version.version_id + current.sheet} version={version.version_id} sheet={current.sheet}
      mapping={current.mapping} proposal={current.origin === "LLM"} saved={saved}/></details>;
}
