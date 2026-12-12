"use client";

import { useCallback, useState } from "react";
import { operator } from "../../../lib/internalSourcing";
import { Notice, Pager, useResource } from "./state";
import { useT } from "../../../lib/i18n";

function Rfqs({requestId, value, choose}: {requestId:string; value:string; choose:(id:string)=>void}) {
  const {t, h} = useT();
  const data = useResource(useCallback(signal => operator.request(requestId,signal),[requestId]));
  if (!data.value) return data.error ? <Notice error={data.error}/> : <p role="status">{t("Loading RFQs…")}</p>;
  return <label>{t("Carrier RFQ")}<select value={value} onChange={e => choose(e.target.value)}><option value="">{t("Unassigned")}</option>
    {data.value.rfqs.filter(r => r.status !== "CANCELLED" && r.status !== "CLOSED").map(r =>
      <option key={r.rfq_id} value={r.rfq_id}>{r.reference_code} · {r.carrier}</option>)}</select></label>;
}
export default function RfqPicker({value,choose}: {value:string;choose:(id:string)=>void}) {
  const {t, h} = useT();
  const [request,setRequest] = useState("");
  const [offset,setOffset] = useState(0);
  const data = useResource(useCallback(signal => operator.requests(offset,signal),[offset]));
  return <div><label>{t("Sourcing request (optional)")}<select value={request} onChange={e => {choose("");setRequest(e.target.value);}}>
    <option value="">{t("Match from the reply")}</option>{data.value?.map(r => <option key={r.quote_request_id} value={r.quote_request_id}>
      {r.origin} → {r.destination} · {r.equipment} · {r.effective_date}</option>)}</select></label>
    <Notice error={data.error}/>{data.value && <Pager offset={offset} size={data.value.length} change={v=>{setOffset(v);setRequest("");choose("");}}/>}
    {request && <Rfqs requestId={request} value={value} choose={choose}/>}</div>;
}
