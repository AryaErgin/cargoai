"use client";

import { useState, type FormEvent } from "react";
import { LanguageProvider, LanguageSwitch, useT, type Message } from "../../lib/i18n";
import { InvalidCredentials, login, PasswordLoginDisabled, safeNext, TooManyAttempts } from "../../lib/session";
import "../internal/sourcing/operator.css";

function errorMessage(error: unknown): Message {
  if (error instanceof InvalidCredentials) return "Invalid email or password.";
  if (error instanceof TooManyAttempts) return "Too many attempts. Try again later.";
  if (error instanceof PasswordLoginDisabled) return "Password login is not enabled on this server.";
  return "The login service could not be reached. Try again.";
}

function LoginForm() {
  const {t} = useT();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Message | null>(null);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(email.trim(), password);
      const next = safeNext(new URLSearchParams(window.location.search).get("next"));
      window.location.assign(next ?? "/internal/sourcing");
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setPassword("");  // never keep the password in the form after an attempt
      setBusy(false);
    }
  }
  return <main className="op-workspace"><header className="site-header">
    <a href="/" className="brand"><span className="brand-mark" aria-hidden="true">C</span>CargoAI</a><LanguageSwitch/></header>
    <div className="op-column"><h1>{t("Operator login")}</h1>
      <form className="op-card" aria-label={t("Operator login")} onSubmit={submit}><fieldset disabled={busy}>
        <label>{t("Email")}<input type="email" name="email" autoComplete="username" required maxLength={320}
          value={email} onChange={e => setEmail(e.target.value)}/></label>
        <label>{t("Password")}<input type="password" name="password" autoComplete="current-password" required
          maxLength={128} value={password} onChange={e => setPassword(e.target.value)}/></label>
        <button className="op-primary" type="submit">{busy ? t("Signing in…") : t("Sign in")}</button>
      </fieldset>{error && <p role="alert" className="api-error">{t(error)}</p>}</form>
      <p>{t("Accounts are created by your administrator. There is no self-registration.")}</p></div></main>;
}

export default function LoginPage() {
  return <LanguageProvider><LoginForm/></LanguageProvider>;
}
