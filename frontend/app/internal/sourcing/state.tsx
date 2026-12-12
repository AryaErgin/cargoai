"use client";

import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { OperatorModeDisabled, pageSize } from "../../../lib/internalSourcing";
import { useT } from "../../../lib/i18n";
import { LoginRequired } from "../../../lib/session";
import { ApiError } from "../../../lib/pricing";
import { useLlm } from "../LlmState";

export const AccessDisabled = createContext<() => void>(() => {});
export const human = (value: string) => value.toLowerCase().replaceAll("_", " ");
export function useResource<T>(load: (signal: AbortSignal) => Promise<T>) {
  const disabled = useContext(AccessDisabled);
  const [revision, setRevision] = useState(0);
  const [state, setState] = useState<{load: typeof load; value?: T; error?: string}>();
  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal).then(value => {
      if (!controller.signal.aborted) setState({load, value});
    }, error => {
      if (controller.signal.aborted) return;
      if (error instanceof LoginRequired) return;  // the browser is already going to the login page
      if (error instanceof OperatorModeDisabled) disabled();
      else setState({load, error: error instanceof Error ? error.message : "Could not load records."});
    });
    return () => controller.abort();
  }, [load, revision, disabled]);
  return {value: state?.load === load ? state.value : undefined, error: state?.load === load ? state.error : undefined,
    refresh: useCallback(() => setRevision(n => n + 1), [])};
}
export function useAction() {
  const disabled = useContext(AccessDisabled);
  const llm = useLlm();
  const alive = useRef(true);
  const lock = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  async function run<T>(operation: () => Promise<T>, done: (value: T) => void) {
    if (lock.current) return;
    lock.current = true;
    setBusy(true); setError(null);
    try {
      const value = await operation();
      if (alive.current) done(value);
    } catch (failure) {
      if (!alive.current) return;
      if (failure instanceof LoginRequired) return;
      if (failure instanceof OperatorModeDisabled) disabled();
      else setError(failure instanceof Error ? failure : new Error("The action failed."));
      // The server is authoritative: AI use was turned off, so reload the state and disable the AI buttons.
      if (failure instanceof ApiError && failure.status === 409 && failure.code === "LLM_DISABLED") llm.refresh();
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  return {run, busy, error};
}
export function Pager({offset, size, change}: {offset: number; size: number; change: (offset: number) => void}) {
  const {t} = useT();
  return offset || size >= pageSize ? <div className="op-actions" aria-label={t("Pagination")}>
    <button disabled={!offset} onClick={() => change(Math.max(0, offset-pageSize))}>{t("Previous page")}</button>
    <button disabled={size < pageSize} onClick={() => change(offset+pageSize)}>{t("Next page")}</button>
  </div> : null;
}
export function Notice({error}: {error?: string | Error | null}) {
  return error ? <p role="alert" className="api-error">{typeof error === "string" ? error : error.message}</p> : null;
}
export function download(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url; link.download = filename; link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
