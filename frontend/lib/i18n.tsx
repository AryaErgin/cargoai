"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { TR, TR_CODES } from "./operatorMessages";

/** Operator screen language. Customer drafts have their own TR/EN choice and are not affected. */
export type Language = "en" | "tr";
export type Message = keyof typeof TR;
export const LANGUAGE_KEY = "cargoai.operatorLanguage";

export const humanCode = (code: string) => code.toLowerCase().replaceAll("_", " ");

/** English is the message key itself; Turkish comes from the dictionary. `{name}` placeholders are filled from vars. */
export function translate(language: Language, key: Message, vars?: Record<string, string | number>) {
  let text: string = language === "tr" ? (TR as Record<string, string>)[key] ?? key : key;
  for (const [name, value] of Object.entries(vars ?? {})) text = text.replaceAll(`{${name}}`, String(value));
  return text;
}

/** Status, component and issue codes: Turkish label when known, otherwise the humanized code (English default). */
export function translateCode(language: Language, code: string) {
  return language === "tr" ? TR_CODES[code] ?? humanCode(code) : humanCode(code);
}

function stored(): Language {
  try {
    return window.localStorage.getItem(LANGUAGE_KEY) === "tr" ? "tr" : "en";
  } catch {
    return "en";  // storage blocked (privacy mode, sandboxed frame): fall back to the default
  }
}

const LanguageContext = createContext<{language: Language; setLanguage: (language: Language) => void}>({
  language: "en", setLanguage: () => {}});

export function LanguageProvider({children}: {children: ReactNode}) {
  const [language, setState] = useState<Language>("en");
  // Read after mount so the server-rendered page (English) and the first client render match.
  useEffect(() => { setState(stored()); }, []);
  const setLanguage = useCallback((next: Language) => {
    setState(next);
    try { window.localStorage.setItem(LANGUAGE_KEY, next); } catch { /* not remembered; still switched */ }
  }, []);
  const value = useMemo(() => ({language, setLanguage}), [language, setLanguage]);
  return <LanguageContext.Provider value={value}>{children}</LanguageContext.Provider>;
}

export function useT() {
  const {language} = useContext(LanguageContext);
  return useMemo(() => ({
    language,
    t: (key: Message, vars?: Record<string, string | number>) => translate(language, key, vars),
    h: (code: string) => translateCode(language, code),
  }), [language]);
}

export function LanguageSwitch() {
  const {language, setLanguage} = useContext(LanguageContext);
  const {t} = useT();
  return <div className="op-language" role="group" aria-label={t("Screen language")}>
    {(["en", "tr"] as const).map(code => <button key={code} type="button" aria-pressed={language === code}
      lang={code} onClick={() => setLanguage(code)}>{code.toUpperCase()}</button>)}</div>;
}
