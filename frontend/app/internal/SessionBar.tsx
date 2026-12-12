"use client";

import { useEffect, useState } from "react";
import { useT } from "../../lib/i18n";
import { getSession, logout, type SessionUser } from "../../lib/session";

/** Builds for the pilot set NEXT_PUBLIC_PASSWORD_LOGIN=1; the local demo build never asks for a session. */
export const passwordLoginBuild = () => process.env.NEXT_PUBLIC_PASSWORD_LOGIN === "1";

/** Pilot mode only: shows the signed-in email and a logout button. Renders nothing in the local demo or on errors. */
export default function SessionBar() {
  const {t} = useT();
  const [user, setUser] = useState<SessionUser | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!passwordLoginBuild()) return;
    const controller = new AbortController();
    getSession(controller.signal).then(session => {
      if (!controller.signal.aborted && session.mode === "password") setUser(session.user);
    }, () => { /* local demo, signed out or unreachable: the page itself handles access */ });
    return () => controller.abort();
  }, []);
  if (!user) return null;
  return <div className="op-session"><span>{user.email} · {user.tenant_name}</span>
    <button type="button" disabled={busy} onClick={() => {
      setBusy(true);
      setFailed(false);
      logout().then(() => window.location.assign("/login"), () => { setFailed(true); setBusy(false); });
    }}>{t("Log out")}</button>
    {failed && <span role="alert">{t("Logout failed; you are still signed in. Try again.")}</span>}</div>;
}
