// @vitest-environment jsdom
import {afterEach, expect, it, vi} from "vitest";
import {getSession, InvalidCredentials, login, LoginRequired, PasswordLoginDisabled, safeNext, TooManyAttempts} from "./session";
import {operator, OperatorModeDisabled} from "./internalSourcing";

afterEach(() => {vi.unstubAllGlobals(); vi.restoreAllMocks();});
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), {status});

it("accepts only same-site operator paths after login", () => {
  expect(safeNext("/internal/tariffs?x=1")).toBe("/internal/tariffs?x=1");
  for (const bad of [null, "", "/", "/login", "//evil.example/internal/", "https://evil.example/internal/", "/\\evil",
                     "/internal/\\evil", "/internal/\nx"]) expect(safeNext(bad)).toBeNull();
});

it("sends cookies on login and maps 401, 429 and 403 to generic errors", async () => {
  const fetcher = vi.fn(async () => json({user: {email: "a@b.example", role: "OPERATOR", tenant_name: "T"}, expires_at: "x"}));
  vi.stubGlobal("fetch", fetcher);
  await login("a@b.example", "correct horse battery");
  const [url, init] = fetcher.mock.calls[0] as unknown as [string, RequestInit];
  expect(url).toMatch(/\/auth\/login$/);
  expect(init.credentials).toBe("include");
  expect(JSON.parse(String(init.body))).toEqual({email: "a@b.example", password: "correct horse battery"});
  for (const [status, error] of [[401, InvalidCredentials], [429, TooManyAttempts]] as const) {
    vi.stubGlobal("fetch", vi.fn(async () => json({}, status)));
    await expect(login("a@b.example", "x")).rejects.toBeInstanceOf(error);
  }
  vi.stubGlobal("fetch", vi.fn(async () => json({status: "PASSWORD_LOGIN_DISABLED"}, 403)));
  await expect(login("a@b.example", "x")).rejects.toBeInstanceOf(PasswordLoginDisabled);
  vi.stubGlobal("fetch", vi.fn(async () => json({status: "ORIGIN_REJECTED"}, 403)));
  const refused = await login("a@b.example", "x").catch(error => error);
  expect(refused).not.toBeInstanceOf(PasswordLoginDisabled);
});

it("reads the session and reports a missing login", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({mode: "local", user: null})));
  expect(await getSession()).toEqual({mode: "local", user: null});
  vi.stubGlobal("fetch", vi.fn(async () => json({status: "LOGIN_REQUIRED"}, 401)));
  await expect(getSession()).rejects.toBeInstanceOf(LoginRequired);
});

it("sends cookies on operator requests, redirects to login on 401 and keeps 403 as operator mode disabled", async () => {
  const assign = vi.fn();
  vi.stubGlobal("location", {...window.location, pathname: "/internal/tariffs", search: "", assign});
  const fetcher = vi.fn(async () => json({status: "LOGIN_REQUIRED"}, 401));
  vi.stubGlobal("fetch", fetcher);
  await expect(operator.reminders("")).rejects.toBeInstanceOf(LoginRequired);
  expect((fetcher.mock.calls[0] as unknown as [string, RequestInit])[1].credentials).toBe("include");
  expect(assign).toHaveBeenCalledWith("/login?next=%2Finternal%2Ftariffs");
  vi.stubGlobal("fetch", vi.fn(async () => json({}, 403)));
  await expect(operator.reminders("")).rejects.toBeInstanceOf(OperatorModeDisabled);
  expect(assign).toHaveBeenCalledTimes(1);
});
