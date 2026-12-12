"use client";
import { useState } from "react";
import { operator, type ReplyDocument } from "../../../lib/internalSourcing";
import { Notice, useAction } from "./state";
import { useT } from "../../../lib/i18n";

export default function Attachment({doc,refresh}: {doc:ReplyDocument;refresh:()=>void}) {
  const {t, h} = useT();
  const [confirmed,setConfirmed] = useState(false);
  const action = useAction();
  const image = doc.kind === "IMAGE";
  const eligible = (doc.parse_status === "PENDING" || doc.parse_status === "FAILED") && doc.kind !== "UNSUPPORTED";
  return <li><strong>{doc.original_filename || h(doc.kind)}</strong> · {h(doc.parse_status)}
    {doc.parse_error_code && <p>{h(doc.parse_error_code)}</p>}{eligible && <fieldset disabled={action.busy}>
    {image && <label className="op-check"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)}/>
      {t("I confirm the image contains no personal data or has been cropped to remove it.")}</label>}
    <button disabled={image && !confirmed} onClick={() => void action.run(() => operator.parseDocument(doc.document_id,confirmed),refresh)}>
      {image ? t("Transcribe screenshot") : t("Parse attachment")}</button></fieldset>}<Notice error={action.error}/></li>;
}
