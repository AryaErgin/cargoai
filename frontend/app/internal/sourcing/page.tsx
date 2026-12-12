"use client";

import { useCallback, useState } from "react";
import ReplyInbox from "./ReplyInbox";
import QuoteReview from "./QuoteReview";
import RfqDrafts from "./RfqDrafts";
import Reminders from "./Reminders";
import { AccessDisabled } from "./state";
import "./operator.css";

const tabs = ["Reply inbox","Quote review","RFQ drafts","Offer comparison","Reminders"] as const;
export default function OperatorWorkspace() {
  const [tab,setTab] = useState<typeof tabs[number]>("Reply inbox");
  const [quote,setQuote] = useState<string | null>(null);
  const [disabled,setDisabled] = useState(false);
  const [ready,setReady] = useState(false);
  const deny = useCallback(() => setDisabled(true),[]);
  const allow = useCallback(() => setReady(true),[]);
  return <main className="op-workspace"><header className="site-header">
    <a href="/" className="brand"><span className="brand-mark" aria-hidden="true">C</span>CargoAI</a></header>
    <div className="op-column"><h1>Carrier sourcing</h1>
    <aside className="verification-notice" role="note">{process.env.NEXT_PUBLIC_SALES_DEMO === "1" &&
      <strong>Demo verisi · </strong>}Internal operator mode - shows carrier data and buy prices</aside>
    {disabled ? <section className="op-card"><h2>Operator mode is disabled</h2><p>Enable local internal operator access for the demo tenant to open this workspace.</p></section>
      : <AccessDisabled.Provider value={deny}>
        <nav className="op-nav" aria-label="Operator views">{tabs.map(t => <button disabled={!ready} key={t}
          aria-pressed={tab===t} onClick={() => {setTab(t);setQuote(null);}}>{t}</button>)}
          {ready && <a href="/internal/road">Road freight · FTL/LTL</a>}
          {ready && <a href="/internal/tariffs">Inland tariffs</a>}</nav>
        {tab === "Reply inbox" && <ReplyInbox ready={allow} openQuote={id => {setQuote(id);setTab("Quote review");}}/>}
        {tab === "Quote review" && <QuoteReview initialId={quote}/>}
        {tab === "RFQ drafts" && <RfqDrafts/>}
        {tab === "Offer comparison" && <RfqDrafts comparison/>}
        {tab === "Reminders" && <Reminders/>}
      </AccessDisabled.Provider>}</div></main>;
}
