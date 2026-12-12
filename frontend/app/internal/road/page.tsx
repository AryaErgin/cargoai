"use client";

import { FormEvent, useEffect, useState } from "react";
import { apiBaseUrl, errorFromResponse } from "../../../lib/pricing";
import { redirectToLogin } from "../../../lib/session";
import "../sourcing/operator.css";
import SessionBar from "../SessionBar";
import { LanguageProvider, LanguageSwitch, useT, type Message } from "../../../lib/i18n";

type Preview = {subject: string; body: string; language: "tr" | "en"; mode: "FTL" | "LTL"};

function Place({prefix, label, countries}: {prefix: string; label: Message; countries: string[]}) {
  const {t, language} = useT();
  const names = new Intl.DisplayNames([language], {type: "region"});
  return <fieldset><legend>{t(label)}</legend>
    <label>{t("Country")}<select name={prefix + "_country"} defaultValue={prefix === "origin" ? "TR" : ""} required>
      <option value="">{t("Select")}</option>{countries.map(code => <option key={code} value={code}>{names.of(code)} ({code})</option>)}
    </select></label>
    <label>{t("City")}<input required maxLength={120} name={prefix + "_city"}/></label>
    <label>{t("Postal code (optional)")}<input maxLength={20} name={prefix + "_postal"}/></label>
  </fieldset>;
}

function Road() {
  const {t} = useT();
  const [countries, setCountries] = useState<string[]>([]);
  const [mode, setMode] = useState<"FTL" | "LTL">("FTL");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState("");
  const [disabled, setDisabled] = useState(false);
  const [busy, setBusy] = useState(false);
  const [copyState, setCopyState] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    async function options() {
      try {
        const response = await fetch(apiBaseUrl() + "/internal/road/options", {cache: "no-store", credentials: "include", signal: controller.signal});
        if (response.status === 401) { redirectToLogin(); return; }
        if (response.status === 403) { setDisabled(true); return; }
        const data = await response.json();
        if (!response.ok) throw errorFromResponse(response.status, data);
        setCountries(data.countries);
      } catch (e) { if (!controller.signal.aborted) setError(e instanceof Error ? e.message : t("Countries could not be loaded.")); }
    }
    void options();
    return () => controller.abort();
  }, []);

  async function review(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const value = (key: string) => String(fields.get(key) ?? "").trim();
    const place = (key: string) => ({country: value(key + "_country"), city: value(key + "_city"),
      postal_code: value(key + "_postal") || null});
    const load = mode === "FTL"
      ? {mode, vehicle_type: value("vehicle_type"), vehicle_count: Number(value("vehicle_count"))}
      : {mode, package_type: value("package_type"), package_count: Number(value("package_count")),
        volume_m3: value("volume_m3") || null, loading_meters: value("loading_meters") || null};
    setBusy(true); setError(""); setPreview(null); setCopyState("");
    try {
      const response = await fetch(apiBaseUrl() + "/internal/road/rfq-preview", {
        method: "POST", cache: "no-store", credentials: "include", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({language: value("language"), origin: place("origin"), destination: place("destination"),
          pickup_date: value("pickup_date"), delivery_by: value("delivery_by") || null, commodity: value("commodity"),
          gross_weight_kg: value("gross_weight_kg"), load}),
      });
      if (response.status === 401) { redirectToLogin(); return; }
      if (response.status === 403) { setDisabled(true); return; }
      const data = await response.json();
      if (!response.ok) throw errorFromResponse(response.status, data);
      setPreview(data);
    } catch (e) { setError(e instanceof Error ? e.message : t("The draft could not be created.")); }
    finally { setBusy(false); }
  }

  async function copy() {
    if (!preview) return;
    try {
      await navigator.clipboard.writeText(preview.subject + "\n\n" + preview.body);
      setCopyState(t("Draft copied."));
    } catch { setCopyState(t("Select the draft and copy it.")); }
  }

  return <main className="op-workspace"><header className="site-header">
    <a href="/" className="brand"><span className="brand-mark" aria-hidden="true">C</span>CargoAI</a><SessionBar/><LanguageSwitch/></header>
    <div className="op-column">
    <a href="/internal/sourcing">← {t("Operator workspace")}</a><h1>{t("Road freight request")}</h1>
    {disabled && <p role="alert">{t("This screen needs local demo operator access.")}</p>}
    {error && <p role="alert">{error}</p>}
    {!disabled && !error && !countries.length && <p role="status">{t("Loading…")}</p>}
    {!disabled && countries.length > 0 && <form className="op-card" onSubmit={review}
      onChange={() => {setPreview(null); setCopyState(""); setError("");}}>
      <fieldset disabled={busy}><legend>{t("Türkiye–Europe")}</legend>
      <div className="op-grid">
        <label>{t("Transport type")}<select value={mode} onChange={e => setMode(e.target.value as "FTL" | "LTL")}>
          <option value="FTL">FTL · {t("Full truck")}</option><option value="LTL">LTL · {t("Part load")}</option>
        </select></label>
        <label>{t("Draft language")}<select name="language"><option value="tr">Türkçe</option><option value="en">English</option></select></label>
        <Place prefix="origin" label="Loading place" countries={countries}/>
        <Place prefix="destination" label="Delivery place" countries={countries}/>
        <label>{t("Loading date")}<input name="pickup_date" type="date" required/></label>
        <label>{t("Latest delivery date (optional)")}<input name="delivery_by" type="date"/></label>
      </div>
      <label>{t("Cargo description")}<input name="commodity" required maxLength={500}/></label>
      <label>{t("Total gross weight (kg)")}<input name="gross_weight_kg" type="number" min="0.000001" step="0.000001" required/></label>
      {mode === "FTL" ? <div key="ftl" className="op-grid">
        <label>{t("Vehicle type")}<input name="vehicle_type" maxLength={120} required/></label>
        <label>{t("Number of vehicles")}<input name="vehicle_count" type="number" min="1" max="1000000" step="1" required defaultValue="1"/></label>
      </div> : <div key="ltl" className="op-grid">
        <label>{t("Package type")}<input name="package_type" maxLength={120} required/></label>
        <label>{t("Number of packages")}<input name="package_count" type="number" min="1" max="1000000" step="1" required/></label>
        <label>{t("Volume (m³, optional)")}<input name="volume_m3" type="number" min="0.000001" step="0.000001"/></label>
        <label>{t("Loading meters (optional)")}<input name="loading_meters" type="number" min="0.000001" step="0.000001"/></label>
      </div>}
      <button className="op-primary" type="submit">{busy ? t("Preparing…") : t("Review the carrier draft")}</button>
      </fieldset>
    </form>}
    {!disabled && preview && <section className="op-card" aria-label={t("Carrier draft")}>
      <h2>{t("Carrier request draft")}</h2><div lang={preview.language}><h3>{preview.subject}</h3>
      <pre className="op-source">{preview.body}</pre></div><div className="op-actions">
      <button type="button" onClick={() => void copy()}>{t("Copy the draft")}</button><span role="status">{copyState}</span></div>
    </section>}
  </div></main>;
}

export default function RoadWorkspace() {
  return <LanguageProvider><Road/></LanguageProvider>;
}
