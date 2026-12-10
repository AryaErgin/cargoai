"use client";

import { FormEvent, useEffect, useState } from "react";
import { apiBaseUrl, errorFromResponse } from "../../../lib/pricing";
import "../sourcing/operator.css";

type Preview = {subject: string; body: string; language: "tr" | "en"; mode: "FTL" | "LTL"};
const names = new Intl.DisplayNames(["tr"], {type: "region"});

function Place({prefix, label, countries}: {prefix: string; label: string; countries: string[]}) {
  return <fieldset><legend>{label}</legend>
    <label>Ülke<select name={prefix + "_country"} defaultValue={prefix === "origin" ? "TR" : ""} required>
      <option value="">Seçiniz</option>{countries.map(code => <option key={code} value={code}>{names.of(code)} ({code})</option>)}
    </select></label>
    <label>Şehir<input required maxLength={120} name={prefix + "_city"}/></label>
    <label>Posta kodu (isteğe bağlı)<input maxLength={20} name={prefix + "_postal"}/></label>
  </fieldset>;
}

export default function RoadWorkspace() {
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
        const response = await fetch(apiBaseUrl() + "/internal/road/options", {cache: "no-store", signal: controller.signal});
        if (response.status === 403) { setDisabled(true); return; }
        const data = await response.json();
        if (!response.ok) throw errorFromResponse(response.status, data);
        setCountries(data.countries);
      } catch (e) { if (!controller.signal.aborted) setError(e instanceof Error ? e.message : "Ülkeler yüklenemedi."); }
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
        method: "POST", cache: "no-store", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({language: value("language"), origin: place("origin"), destination: place("destination"),
          pickup_date: value("pickup_date"), delivery_by: value("delivery_by") || null, commodity: value("commodity"),
          gross_weight_kg: value("gross_weight_kg"), load}),
      });
      if (response.status === 403) { setDisabled(true); return; }
      const data = await response.json();
      if (!response.ok) throw errorFromResponse(response.status, data);
      setPreview(data);
    } catch (e) { setError(e instanceof Error ? e.message : "Taslak oluşturulamadı."); }
    finally { setBusy(false); }
  }

  async function copy() {
    if (!preview) return;
    try {
      await navigator.clipboard.writeText(preview.subject + "\n\n" + preview.body);
      setCopyState("Taslak kopyalandı.");
    } catch { setCopyState("Taslağı seçip kopyalayabilirsiniz."); }
  }

  return <main className="op-workspace"><div className="op-column">
    <a href="/internal/sourcing">← Operatör ekranı</a><h1>Karayolu taşıma talebi</h1>
    {disabled && <p role="alert">Bu ekran için yerel demo operatör erişimi gerekir.</p>}
    {error && <p role="alert">{error}</p>}
    {!disabled && !error && !countries.length && <p role="status">Yükleniyor…</p>}
    {!disabled && countries.length > 0 && <form className="op-card" onSubmit={review}
      onChange={() => {setPreview(null); setCopyState(""); setError("");}}>
      <fieldset disabled={busy}><legend>Türkiye–Avrupa</legend>
      <div className="op-grid">
        <label>Taşıma türü<select value={mode} onChange={e => setMode(e.target.value as "FTL" | "LTL")}>
          <option value="FTL">FTL · Komple araç</option><option value="LTL">LTL · Parsiyel yük</option>
        </select></label>
        <label>Taslak dili<select name="language"><option value="tr">Türkçe</option><option value="en">English</option></select></label>
        <Place prefix="origin" label="Yükleme yeri" countries={countries}/>
        <Place prefix="destination" label="Teslim yeri" countries={countries}/>
        <label>Yükleme tarihi<input name="pickup_date" type="date" required/></label>
        <label>Son teslim tarihi (isteğe bağlı)<input name="delivery_by" type="date"/></label>
      </div>
      <label>Yük açıklaması<input name="commodity" required maxLength={500}/></label>
      <label>Toplam brüt ağırlık (kg)<input name="gross_weight_kg" type="number" min="0.000001" step="0.000001" required/></label>
      {mode === "FTL" ? <div key="ftl" className="op-grid">
        <label>Araç tipi<input name="vehicle_type" maxLength={120} required/></label>
        <label>Araç sayısı<input name="vehicle_count" type="number" min="1" max="1000000" step="1" required defaultValue="1"/></label>
      </div> : <div key="ltl" className="op-grid">
        <label>Ambalaj türü<input name="package_type" maxLength={120} required/></label>
        <label>Kap adedi<input name="package_count" type="number" min="1" max="1000000" step="1" required/></label>
        <label>Hacim (m³, isteğe bağlı)<input name="volume_m3" type="number" min="0.000001" step="0.000001"/></label>
        <label>Yükleme metresi (isteğe bağlı)<input name="loading_meters" type="number" min="0.000001" step="0.000001"/></label>
      </div>}
      <button className="op-primary" type="submit">{busy ? "Hazırlanıyor…" : "Taşıyıcı taslağını incele"}</button>
      </fieldset>
    </form>}
    {!disabled && preview && <section className="op-card" aria-label="Taşıyıcı taslağı">
      <h2>Taşıyıcı talep taslağı</h2><div lang={preview.language}><h3>{preview.subject}</h3>
      <pre className="op-source">{preview.body}</pre></div><div className="op-actions">
      <button type="button" onClick={() => void copy()}>Taslağı kopyala</button><span role="status">{copyState}</span></div>
    </section>}
  </div></main>;
}
