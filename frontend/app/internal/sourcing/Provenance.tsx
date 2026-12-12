"use client";

import { useCallback, useEffect, useState } from "react";
import { operator, type Source } from "../../../lib/internalSourcing";
import { Notice, useResource } from "./state";
import { useT } from "../../../lib/i18n";

function ImageRegion({documentId,box}: {documentId:string;box:number[] | null}) {
  const {t, h} = useT();
  const file = useResource(useCallback(signal => operator.imageContent(documentId,signal),[documentId]));
  const [src,setSrc] = useState("");
  useEffect(() => {
    if (!file.value) return;
    const url = URL.createObjectURL(file.value);
    setSrc(url);
    return () => URL.revokeObjectURL(url);
  },[file.value]);
  return <><Notice error={file.error}/>{src && <div className="op-image">
    <img src={src} alt={t("Carrier screenshot used for extraction")}/>
    {box && box.every(c => c >= 0 && c <= 1) && <span aria-label={t("Approximate evidence region")} style={{left:box[0]*100+"%",top:box[1]*100+"%",
      width:(box[2]-box[0])*100+"%",height:(box[3]-box[1])*100+"%"}}/>}</div>}</>;
}
function Cells({source}: {source:Source}) {
  const {t, h} = useT();
  const rows = new Map<string, NonNullable<Source["cells"]>>();
  for (const cell of source.cells ?? []) {
    const row = cell.cell_ref.match(/[0-9]+$/)?.[0] ?? "";
    rows.set(row,[...(rows.get(row) ?? []),cell]);
  }
  return <><p>{source.sheet_name} · {source.cell_ref}</p>{!!rows.size && <div className="op-table"><table aria-label={t("Source cells")}>
    <tbody>{Array.from(rows,([row,cells]) => <tr key={row}>{cells.map(cell =>
      <td key={cell.cell_ref}><small>{cell.cell_ref}</small>{cell.cell_ref === source.cell_ref ? <mark>{cell.value}</mark> : cell.value}</td>)}</tr>)}</tbody></table></div>}</>;
}
function SourceDetail({kind,id}: {kind:"quote-lines" | "rate-charges";id:string}) {
  const {t, h} = useT();
  const data = useResource(useCallback(signal => operator.source(kind,id,signal),[kind,id]));
  if (!data.value) return data.error ? <Notice error={data.error}/> : <p role="status">{t("Loading source…")}</p>;
  const s = data.value;
  const chars = Array.from(s.text_window ?? "");
  const start = s.char_start, end = s.char_end;
  return <section aria-label={t("Source evidence")}><p>{h(s.kind)} · {h(s.locator)}{s.page_no != null && " · "+t("Page {n}", {n: s.page_no})}</p>
    {s.bbox && <small>{t("Source coordinates:")} {s.bbox.join(", ")}</small>}
    {s.kind === "SHEET_CELL" && (s.purged ? <p>{s.sheet_name} · {s.cell_ref}</p> : <Cells source={s}/>)}
    {s.purged ? <p>{t("Source content was purged.")}</p> : <>
      {s.kind === "IMAGE_REGION" && s.document_id && <ImageRegion documentId={s.document_id} box={s.bbox}/>}
      {s.text_window && <pre className="op-source">{start != null && end != null && start >= 0 && end > start && end <= chars.length ?
        <>{chars.slice(0,start).join("")}<mark>{chars.slice(start,end).join("")}</mark>{chars.slice(end).join("")}</> : s.text_window}</pre>}
      {s.kind === "MANUAL" && <p>{t("This line was entered by an operator.")}</p>}
    </>}</section>;
}
export default function Provenance({kind="quote-lines",id}: {kind?:"quote-lines" | "rate-charges";id:string}) {
  const {t, h} = useT();
  const [open,setOpen] = useState(false);
  const title = kind === "rate-charges" ? t("Rate charge source") : t("Line source");
  return <div><button aria-expanded={open} onClick={() => setOpen(!open)}>{title}</button>
    {open && <SourceDetail kind={kind} id={id}/>}</div>;
}
