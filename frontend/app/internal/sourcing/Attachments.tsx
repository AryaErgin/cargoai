"use client";
import { useId, useState } from "react";
import { operator, type ReplyDocument } from "../../../lib/internalSourcing";
import { Notice, useAction } from "./state";
import { useT } from "../../../lib/i18n";
import { useLlm } from "../LlmState";

export default function Attachment({doc,refresh}: {doc:ReplyDocument;refresh:()=>void}) {
  const {t, h} = useT();
  const [confirmed,setConfirmed] = useState(false);
  const action = useAction();
  const image = doc.kind === "IMAGE";
  // PDF and IMAGE parsing reach an AI service; XLSX parsing is deterministic and stays available.
  const llm = useLlm();
  const blocked = (image || doc.kind === "PDF") && llm.state !== "on";
  const hint = useId();
  const eligible = (doc.parse_status === "PENDING" || doc.parse_status === "FAILED") && doc.kind !== "UNSUPPORTED";
  return <li><strong>{doc.original_filename || h(doc.kind)}</strong> · {h(doc.parse_status)}
    {doc.parse_error_code && <p>{h(doc.parse_error_code)}</p>}{eligible && <fieldset disabled={action.busy}>
    {image && <label className="op-check"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)}/>
      {t("I confirm the image contains no personal data or has been cropped to remove it.")}</label>}
    <button disabled={blocked || (image && !confirmed)} aria-describedby={blocked ? hint : undefined}
      onClick={() => void action.run(() => operator.parseDocument(doc.document_id,confirmed),refresh)}>
      {image ? t("Transcribe screenshot") : t("Parse attachment")}</button>
    {blocked && <p id={hint} className="field-warning">{t("AI reading is off for this company. Add the lines by hand.")}</p>}</fieldset>}<Notice error={action.error}/></li>;
}
