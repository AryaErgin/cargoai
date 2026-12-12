// @vitest-environment jsdom
import {cleanup, fireEvent, render, screen} from "@testing-library/react";
import {afterEach, expect, it, vi} from "vitest";
import SessionBar from "./SessionBar";
import {LanguageProvider} from "../../lib/i18n";

afterEach(() => {cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); localStorage.clear();});
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), {status});

it("asks for no session in the local demo build", () => {
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  const {container} = render(<SessionBar/>);
  expect(container.textContent).toBe("");
  expect(fetcher).not.toHaveBeenCalled();
});

it("renders nothing when the pilot session is local or unreadable", async () => {
  vi.stubEnv("NEXT_PUBLIC_PASSWORD_LOGIN", "1");
  vi.stubGlobal("fetch", vi.fn(async () => json({mode: "local", user: null})));
  const {container} = render(<SessionBar/>);
  await vi.waitFor(() => expect(fetch).toHaveBeenCalled());
  expect(container.textContent).toBe("");
});

it("shows the user and logs out in Turkish", async () => {
  vi.stubEnv("NEXT_PUBLIC_PASSWORD_LOGIN", "1");
  localStorage.setItem("cargoai.operatorLanguage", "tr");
  const assign = vi.fn();
  vi.stubGlobal("location", {...window.location, assign});
  const fetcher = vi.fn(async (url: string) => url.endsWith("/auth/session")
    ? json({mode: "password", user: {email: "op@t.example", role: "OPERATOR", tenant_name: "Pilot Forwarder"},
            idle_expires_at: "x", expires_at: "y"})
    : new Response(null, {status: 204}));
  vi.stubGlobal("fetch", fetcher);
  render(<LanguageProvider><SessionBar/></LanguageProvider>);
  expect(await screen.findByText("op@t.example · Pilot Forwarder")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", {name: "Çıkış yap"}));
  await vi.waitFor(() => expect(assign).toHaveBeenCalledWith("/login"));
  const logout = fetcher.mock.calls.find(([url]) => url.endsWith("/auth/logout")) as unknown as [string, RequestInit];
  expect(logout[1].method).toBe("POST");
  expect(logout[1].credentials).toBe("include");
});

it("stays on the page and says so when the server did not confirm the logout", async () => {
  vi.stubEnv("NEXT_PUBLIC_PASSWORD_LOGIN", "1");
  const assign = vi.fn();
  vi.stubGlobal("location", {...window.location, assign});
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/auth/session")
    ? json({mode: "password", user: {email: "op@t.example", role: "OPERATOR", tenant_name: "T"}, idle_expires_at: "x", expires_at: "y"})
    : json({status: "ORIGIN_REJECTED"}, 403)));
  render(<SessionBar/>);
  fireEvent.click(await screen.findByRole("button", {name: "Log out"}));
  expect((await screen.findByRole("alert")).textContent).toContain("still signed in");
  expect(assign).not.toHaveBeenCalled();
});
