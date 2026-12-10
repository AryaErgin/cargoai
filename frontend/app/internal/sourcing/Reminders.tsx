"use client";
import { useCallback, useState } from "react";
import { operator } from "../../../lib/internalSourcing";
import { download, human, Notice, useAction, useResource } from "./state";

export default function Reminders() {
  const [days,setDays] = useState("");
  const [range,setRange] = useState("");
  const data = useResource(useCallback(signal => operator.reminders(range,signal),[range]));
  const action = useAction();
  return <section className="op-card"><h2>Reminders</h2>
    <form onSubmit={e => {e.preventDefault();setRange(days);if (range===days) data.refresh();}}>
      <label>Expiry window (days)<input type="number" min="1" max="60" step="1" placeholder="Tenant default" value={days} onChange={e => setDays(e.target.value)}/></label>
      <button>Apply window</button></form><Notice error={data.error}/><Notice error={action.error}/>
    {data.value ? <><h3>Overdue RFQs</h3>{!data.value.overdue.length && <p>No overdue RFQs.</p>}
      <ul className="op-list">{data.value.overdue.map(r => <li key={r.rfq_id}><strong>{r.reference_code} · {r.carrier}</strong>
        <p>Due {r.response_due_at} · {r.followup_count} follow-ups recorded</p>{r.can_follow_up ?
          <div className="op-actions"><button disabled={action.busy} onClick={() => void action.run(() => operator.followupEml(r.rfq_id),
            blob => download(blob,r.reference_code+"-followup.eml"))}>Download follow-up .eml</button>
          <button disabled={action.busy} onClick={() => void action.run(() => operator.followupSent(r.rfq_id),data.refresh)}>Mark follow-up manually sent</button></div>
          : <p>Follow-up unavailable{r.skip_reason ? " · "+human(r.skip_reason) : ""}.</p>}</li>)}</ul>
      <h3>Expiring offers and rates</h3>{!data.value.expiring.length && <p>No expiring offers or rates.</p>}
      <ul>{data.value.expiring.map(r => <li key={r.kind+r.id}>{r.label} · {human(r.kind)} · Valid to {r.valid_to}</li>)}</ul></>
      : !data.error && <p role="status">Loading reminders…</p>}</section>;
}
