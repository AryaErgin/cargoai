"use client";
import { useCallback, useState } from "react";
import { operator } from "../../../lib/internalSourcing";
import { download, Notice, useAction, useResource } from "./state";
import { useT } from "../../../lib/i18n";

export default function Reminders() {
  const {t, h} = useT();
  const [days,setDays] = useState("");
  const [range,setRange] = useState("");
  const data = useResource(useCallback(signal => operator.reminders(range,signal),[range]));
  const action = useAction();
  return <section className="op-card"><h2>{t("Reminders")}</h2>
    <form onSubmit={e => {e.preventDefault();setRange(days);if (range===days) data.refresh();}}>
      <label>{t("Expiry window (days)")}<input type="number" min="1" max="60" step="1" placeholder={t("Tenant default")} value={days} onChange={e => setDays(e.target.value)}/></label>
      <button>{t("Apply window")}</button></form><Notice error={data.error}/><Notice error={action.error}/>
    {data.value ? <><h3>{t("Overdue RFQs")}</h3>{!data.value.overdue.length && <p>{t("No overdue RFQs.")}</p>}
      <ul className="op-list">{data.value.overdue.map(r => <li key={r.rfq_id}><strong>{r.reference_code} · {r.carrier}</strong>
        <p>{t("Due {date} · {count} follow-ups recorded", {date: r.response_due_at, count: r.followup_count})}</p>{r.can_follow_up ?
          <div className="op-actions"><button disabled={action.busy} onClick={() => void action.run(() => operator.followupEml(r.rfq_id),
            blob => download(blob,r.reference_code+"-followup.eml"))}>{t("Download follow-up .eml")}</button>
          <button disabled={action.busy} onClick={() => void action.run(() => operator.followupSent(r.rfq_id),data.refresh)}>{t("Mark follow-up manually sent")}</button></div>
          : <p>{t("Follow-up unavailable")}{r.skip_reason ? " · "+h(r.skip_reason) : ""}.</p>}</li>)}</ul>
      <h3>{t("Expiring offers and rates")}</h3>{!data.value.expiring.length && <p>{t("No expiring offers or rates.")}</p>}
      <ul>{data.value.expiring.map(r => <li key={r.kind+r.id}>{r.label} · {h(r.kind)} · {t("Valid to")} {r.valid_to}</li>)}</ul></>
      : !data.error && <p role="status">{t("Loading reminders…")}</p>}</section>;
}
