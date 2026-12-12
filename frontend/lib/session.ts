import { apiBaseUrl, ApiError } from "./pricing";

/** Pilot login client. Only /auth, /internal and /parse fetches send cookies; customer-facing pricing is unchanged. */
export type SessionUser = {email: string; role: string; tenant_name: string};
export type Session = {mode: "local"; user: null} | {mode: "password"; user: SessionUser; idle_expires_at: string; expires_at: string};

export class LoginRequired extends Error {
  constructor() { super("Login required."); }
}
export class TooManyAttempts extends Error {
  constructor() { super("Too many attempts."); }
}
export class InvalidCredentials extends Error {
  constructor() { super("Invalid email or password."); }
}
export class PasswordLoginDisabled extends Error {
  constructor() { super("Password login is not enabled."); }
}

/** Only same-site operator paths may be used after login (no //host, schemes or backslashes). */
export function safeNext(next: string | null | undefined): string | null {
  if (!next || !next.startsWith("/internal/") || next.startsWith("//") || next.includes("\\")) return null;
  if (/[\u0000-\u001f]/.test(next)) return null;
  return next;
}

export function redirectToLogin() {
  if (typeof window === "undefined") return;
  const here = window.location.pathname + window.location.search;
  const next = safeNext(here);
  window.location.assign("/login" + (next ? "?" + new URLSearchParams({next}) : ""));
}

const auth = (path: string, init: RequestInit = {}) =>
  fetch(apiBaseUrl() + "/auth" + path, {...init, cache: "no-store", credentials: "include"});

export async function login(email: string, password: string) {
  let response: Response;
  try {
    response = await auth("/login", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({email, password})});
  } catch {
    throw new ApiError("Could not reach the login service.", 0);
  }
  if (response.status === 401) throw new InvalidCredentials();
  if (response.status === 429) throw new TooManyAttempts();
  if (response.status === 403) {
    const body = await response.json().catch(() => null) as {status?: string} | null;
    throw body?.status === "PASSWORD_LOGIN_DISABLED" ? new PasswordLoginDisabled() : new ApiError("Login refused.", 403);
  }
  if (!response.ok) throw new ApiError("Login failed.", response.status);
  return response.json() as Promise<{user: SessionUser; expires_at: string}>;
}

/** Throws unless the server confirmed the logout, so the screen never claims a sign-out that did not happen. */
export async function logout() {
  const response = await auth("/logout", {method: "POST"});
  if (!response.ok) throw new ApiError("Logout failed.", response.status);
}

export async function getSession(signal?: AbortSignal): Promise<Session> {
  const response = await auth("/session", {signal});
  if (response.status === 401) throw new LoginRequired();
  if (!response.ok) throw new ApiError("Could not read the session.", response.status);
  const data = await response.json() as Session;
  if (data.mode !== "local" && data.mode !== "password") throw new ApiError("Unexpected session response.", 0);
  return data;
}
