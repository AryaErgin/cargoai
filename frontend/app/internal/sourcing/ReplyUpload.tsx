"use client";

import { useState } from "react";
import { operator, type Receipt } from "../../../lib/internalSourcing";
import { human, Notice, useAction } from "./state";
import RfqPicker from "./RfqPicker";

export default function ReplyUpload({onReceipt}: {onReceipt: (r: Receipt) => void}) {
  const [mode, setMode] = useState("text");
  const [text, setText] = useState("");
  const [subject, setSubject] = useState("");
  const [from, setFrom] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [result, setResult] = useState("");
  const action = useAction();
  const [rfq, setRfq] = useState("");
  const fileMode = mode === "eml" || mode === "image";
  const limit = mode === "image" ? 5 : 10;
  const tooLarge = !!file && file.size > limit * 1024 * 1024;
  const invalidImage = mode === "image" && !!file && !["image/jpeg","image/png"].includes(file.type);
  function received(r: Receipt) {
    setResult(r.duplicate ? "Reply already ingested." : "Reply recorded · " + human(r.match_status));
    onReceipt(r);
  }
  return <details className="op-card" open><summary>Record a carrier reply</summary>
    <form onSubmit={e => {
      e.preventDefault();
      if (mode === "eml" && file && !tooLarge) void action.run(() => operator.upload(file), received);
      if (mode === "image" && file && !tooLarge && !invalidImage) void action.run(() => operator.image(file,rfq),received);
      if (mode === "chat" && text.trim()) void action.run(() => operator.chat(text,rfq),received);
      if (mode === "text" && text.trim()) void action.run(() => operator.paste({
        text, ...(subject.trim() ? {subject: subject.trim()} : {}), ...(from.trim() ? {from_address: from.trim()} : {}),
      }), received);
    }}>
      <fieldset disabled={action.busy}><label>Reply format<select value={mode} onChange={e => {setMode(e.target.value); setResult(""); setFile(null);setRfq("");}}>
        <option value="text">Pasted email</option><option value="eml">Email file (.eml)</option>
        <option value="chat">Chat conversation</option><option value="image">Screenshot</option></select></label>
      {(mode === "image" || mode === "chat") && <RfqPicker value={rfq} choose={setRfq}/>}
      {fileMode ? <>
        <label>{mode === "eml" ? "Email file" : "Image file"}<input key={mode} type="file"
          accept={mode === "eml" ? ".eml,message/rfc822" : "image/png,image/jpeg"} onChange={e => setFile(e.target.files?.[0] ?? null)} /></label>
        {tooLarge && <p role="alert">Choose a file of at most {limit} MB.</p>}
        {invalidImage && <p role="alert">Choose a PNG or JPEG image.</p>}
      </> : <>
        {mode === "text" && <div className="op-grid"><label>Subject (optional)<input value={subject} maxLength={998} onChange={e => setSubject(e.target.value)} /></label>
        <label>Sender email (optional)<input type="email" value={from} maxLength={320} onChange={e => setFrom(e.target.value)} /></label></div>}
        <label>Reply text<textarea value={text} rows={4} maxLength={20000} required onChange={e => setText(e.target.value)} /></label>
      </>}
      <button className="op-primary" disabled={fileMode ? !file || tooLarge || invalidImage : !text.trim()}>Record reply</button></fieldset>
    </form><Notice error={action.error}/>{result && <p role="status">{result}</p>}
  </details>;
}
