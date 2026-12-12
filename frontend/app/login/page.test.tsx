// @vitest-environment jsdom
import {cleanup, fireEvent, render, screen} from "@testing-library/react";
import {afterEach, expect, it, vi} from "vitest";
import LoginPage from "./page";

afterEach(() => {cleanup(); vi.unstubAllGlobals(); localStorage.clear();});
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), {status});

function fill(email: string, password: string) {
  fireEvent.change(screen.getByLabelText(/Email|E-posta/), {target: {value: email}});
  fireEvent.change(screen.getByLabelText(/Password|Şifre/), {target: {value: password}});
}

it("logs in and goes to a safe next page, never an external one", async () => {
  const assign = vi.fn();
  vi.stubGlobal("location", {...window.location, search: "?next=%2Finternal%2Ftariffs", assign});
  vi.stubGlobal("fetch", vi.fn(async () => json({user: {email: "op@t.example", role: "OPERATOR", tenant_name: "T"}, expires_at: "x"})));
  render(<LoginPage/>);
  expect((screen.getByLabelText("Email") as HTMLInputElement).autocomplete).toBe("username");
  expect((screen.getByLabelText("Password") as HTMLInputElement).autocomplete).toBe("current-password");
  fill("op@t.example", "a long pilot password");
  fireEvent.click(screen.getByRole("button", {name: "Sign in"}));
  await vi.waitFor(() => expect(assign).toHaveBeenCalledWith("/internal/tariffs"));
  vi.stubGlobal("location", {...window.location, search: "?next=https%3A%2F%2Fevil.example", assign});
  fill("op@t.example", "a long pilot password");
  fireEvent.click(screen.getByRole("button", {name: "Sign in"}));
  await vi.waitFor(() => expect(assign).toHaveBeenLastCalledWith("/internal/sourcing"));
});

it("shows generic errors in English and Turkish and clears the password after each attempt", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({detail: "Invalid email or password"}, 401)));
  render(<LoginPage/>);
  fill("op@t.example", "wrong password here");
  fireEvent.click(screen.getByRole("button", {name: "Sign in"}));
  expect((await screen.findByRole("alert")).textContent).toBe("Invalid email or password.");
  expect((screen.getByLabelText("Password") as HTMLInputElement).value).toBe("");
  fireEvent.click(screen.getByRole("button", {name: "TR"}));
  expect(screen.getByRole("alert").textContent).toBe("E-posta veya şifre hatalı.");
  expect(screen.getByRole("heading", {name: "Operatör girişi"})).toBeTruthy();
  vi.stubGlobal("fetch", vi.fn(async () => json({detail: "Too many attempts. Try again later."}, 429)));
  fill("op@t.example", "another password!");
  fireEvent.click(screen.getByRole("button", {name: "Giriş yap"}));
  expect(await screen.findByText("Çok fazla deneme. Daha sonra tekrar deneyin.")).toBeTruthy();
  vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("network"); }));
  fill("op@t.example", "another password!");
  fireEvent.click(screen.getByRole("button", {name: "Giriş yap"}));
  expect(await screen.findByText("Giriş servisine ulaşılamadı. Tekrar deneyin.")).toBeTruthy();
});
