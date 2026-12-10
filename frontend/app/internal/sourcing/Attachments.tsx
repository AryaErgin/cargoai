"use client";
import { useState } from "react";
import { operator, type ReplyDocument } from "../../../lib/internalSourcing";
import { human, Notice, useAction } from "./state";

export default function Attachment({doc,refresh}: {doc:ReplyDocument;refresh:()=>void}) {
  const [confirmed,setConfirmed] = useState(false);
  const action = useAction();
  const image = doc.kind === "IMAGE";
  const eligible = (doc.parse_status === "PENDING" || doc.parse_status === "FAILED") && doc.kind !== "UNSUPPORTED";
  return <li><strong>{doc.original_filename || human(doc.kind)}</strong> · {human(doc.parse_status)}
    {doc.parse_error_code && <p>{human(doc.parse_error_code)}</p>}{eligible && <fieldset disabled={action.busy}>
    {image && <label className="op-check"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)}/>
      I confirm the image contains no personal data or has been cropped to remove it.</label>}
    <button disabled={image && !confirmed} onClick={() => void action.run(() => operator.parseDocument(doc.document_id,confirmed),refresh)}>
      {image ? "Transcribe screenshot" : "Parse attachment"}</button></fieldset>}<Notice error={action.error}/></li>;
}
