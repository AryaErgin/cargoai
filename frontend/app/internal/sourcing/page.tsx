"use client";

import { useCallback, useState } from "react";
import ReplyInbox from "./ReplyInbox";
import QuoteReview from "./QuoteReview";
import RfqDrafts from "./RfqDrafts";
import Reminders from "./Reminders";
import { AccessDisabled } from "./state";
import { LanguageProvider, LanguageSwitch, useT } from "../../../lib/i18n";
import "./operator.css";
import SessionBar from "../SessionBar";
import { LlmOffNotice, LlmStateProvider } from "../LlmState";

const tabs = ["Reply inbox","Quote review","RFQ drafts","Offer comparison","Reminders"] as const;
function Workspace() {
  const {t} = useT();
  const [tab,setTab] = useState<typeof tabs[number]>("Reply inbox");
  const [quote,setQuote] = useState<string | null>(null);
  const [disabled,setDisabled] = useState(false);
  const [ready,setReady] = useState(false);
  const deny = useCallback(() => setDisabled(true),[]);
  const allow = useCallback(() => setReady(true),[]);
  return <main className="op-workspace"><header className="site-header">
    <a href="/" className="brand"><span className="brand-mark" aria-hidden="true">C</span>CargoAI</a><SessionBar/><LanguageSwitch/></header>
    <div className="op-column"><h1>{t("Carrier sourcing")}</h1>
    <aside className="verification-notice" role="note">{process.env.NEXT_PUBLIC_SALES_DEMO === "1" &&
      <strong>Demo verisi · </strong>}{t("Internal operator mode - shows carrier data and buy prices")}</aside>
    {disabled ? <section className="op-card"><h2>{t("Operator mode is disabled")}</h2><p>{t("Enable local internal operator access for the demo tenant to open this workspace.")}</p></section>
      // The AI state is read only after the first operator request succeeded, so a 403 still closes the page alone.
      : <AccessDisabled.Provider value={deny}><LlmStateProvider active={ready}>
        <nav className="op-nav" aria-label={t("Operator views")}>{tabs.map(tab_ => <button disabled={!ready} key={tab_}
          aria-pressed={tab===tab_} onClick={() => {setTab(tab_);setQuote(null);}}>{t(tab_)}</button>)}
          {ready && <a href="/internal/road">{t("Road freight · FTL/LTL")}</a>}
          {ready && <a href="/internal/tariffs">{t("Inland tariffs")}</a>}</nav>
        <LlmOffNotice/>
        {tab === "Reply inbox" && <ReplyInbox ready={allow} openQuote={id => {setQuote(id);setTab("Quote review");}}/>}
        {tab === "Quote review" && <QuoteReview initialId={quote}/>}
        {tab === "RFQ drafts" && <RfqDrafts/>}
        {tab === "Offer comparison" && <RfqDrafts comparison/>}
        {tab === "Reminders" && <Reminders/>}
      </LlmStateProvider></AccessDisabled.Provider>}</div></main>;
}

export default function OperatorWorkspace() {
  return <LanguageProvider><Workspace/></LanguageProvider>;
}
