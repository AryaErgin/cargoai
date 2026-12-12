"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { operator } from "../../lib/internalSourcing";
import { useT } from "../../lib/i18n";

/**
 * Tenant LLM (AI) state for the operator screens. The browser only shows it; the host CLI changes it.
 * Fail closed: anything other than a well-formed `{enabled: true}` answer counts as "off", and "loading" disables
 * AI actions too. A 401 is handled by the operator client (login redirect) and also leaves the state "off".
 */
export type LlmState = "on" | "off" | "loading";
type LlmContext = {state: LlmState; refresh: () => void};

// Outside a provider nothing has confirmed consent, so AI actions stay disabled.
const Context = createContext<LlmContext>({state: "off", refresh: () => {}});

/** `active=false` defers the settings request (the sourcing page waits until operator access is confirmed). */
export function LlmStateProvider({children, active = true}: {children: ReactNode; active?: boolean}) {
  const [state, setState] = useState<LlmState>("loading");
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    operator.llmSettings(controller.signal).then(settings => {
      if (!controller.signal.aborted) setState(settings.enabled === true ? "on" : "off");
    }, () => {
      if (!controller.signal.aborted) setState("off");
    });
    return () => controller.abort();
  }, [active, revision]);
  const refresh = useCallback(() => { setState("loading"); setRevision(n => n + 1); }, []);
  const value = useMemo(() => ({state, refresh}), [state, refresh]);
  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function useLlm(): LlmContext {
  return useContext(Context);
}

/** Banner shown only when AI use is confirmed off (not while loading). */
export function LlmOffNotice() {
  const {state} = useLlm();
  const {t} = useT();
  if (state !== "off") return null;
  return <aside className="verification-notice" role="note">
    {t("AI features are off for this company. No content is sent to an AI service. A company administrator can ask CargoAI to turn them on.")}
  </aside>;
}
