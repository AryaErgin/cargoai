// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import Home from "./page";

const extracted = { origin: "Shanghai", destination: "Ambarli", container_type: "40HQ", container_count: 2,
  cargo_ready_date: "2026-10-15", dangerous_goods: false, incoterm: "FOB" };
const baseLookups = { locations: [{ id: "origin", label: "Shanghai (CNSHA)" }, { id: "dest", label: "Ambarli (TRAMR)" }],
  equipment: [{ id: "equip", label: "40HC" }], customers: [], demo_data: true };
const started = { quote_request_id: "qr-1", sourcing_status: "RFQ_DRAFTED", rfq_drafts_created: 2, already_existed: false, nothing_sent: true };
const noRate = { detail: { status: "NO_RATE_FOUND", error: "No valid rate for shipment" } };

function response(body: unknown, status = 200) { return new Response(JSON.stringify(body), { status }); }

let extraction: Record<string, unknown>;
let lookups: Record<string, unknown>;

beforeEach(() => {
  extraction = { ...extracted };
  lookups = { ...baseLookups };
  vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
    const url = new URL(input);
    if (url.pathname === "/parse/spot") return response({ result: extraction });
    if (url.pathname === "/quote/lookups") return response(lookups);
    if (url.pathname.endsWith("/resolve")) {
      return response({ id: url.searchParams.get("kind") === "equipment" ? "equip" : url.searchParams.get("value") === "Shanghai" ? "origin" : "dest" });
    }
    if (url.pathname === "/quote/spot" && init?.method === "POST") return response(noRate, 422);
    if (url.pathname === "/sourcing/requests" && init?.method === "POST") return response(started);
    throw new Error(`Unexpected request ${input}`);
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const roleSelect = () => screen.getByLabelText("Customer role") as HTMLSelectElement;
const incotermInput = () => screen.getByLabelText("Incoterm") as HTMLInputElement;
const notice = () => document.getElementById("charge-scope-notice");
const requestButton = () => screen.getByRole("button", { name: "Request carrier rates" }) as HTMLButtonElement;

async function extractOnly() {
  render(<Home />);
  fireEvent.change(screen.getByPlaceholderText(/Please quote Shanghai/), { target: { value: "Synthetic RFQ" } });
  fireEvent.click(screen.getByRole("button", { name: "Extract RFQ" }));
  await waitFor(() => expect((screen.getByRole("button", { name: "Calculate quote" }) as HTMLButtonElement).disabled).toBe(false));
}

async function calculate() {
  fireEvent.click(screen.getByRole("button", { name: "Calculate quote" }));
  await screen.findByRole("alert");
}

function bodyOf(path: string) {
  const call = vi.mocked(fetch).mock.calls.filter(([url]) => new URL(String(url)).pathname === path).at(-1);
  return JSON.parse(String(call?.[1]?.body)) as Record<string, unknown>;
}

function sourcingCalls() {
  return vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/sourcing/"));
}

describe("Customer role", () => {
  it.each([
    [undefined, "UNKNOWN"], ["BUYER", "BUYER"], ["SELLER", "SELLER"], ["seller", "SELLER"], ["bogus", "UNKNOWN"],
  ] as const)("preselects the tenant default %s as %s", async (fromLookups, expected) => {
    if (fromLookups !== undefined) lookups.default_customer_role = fromLookups;
    await extractOnly();
    expect(roleSelect().value).toBe(expected);
    expect([...roleSelect().options].map(option => option.value)).toEqual(["UNKNOWN", "BUYER", "SELLER"]);
  });

  it("uses the chosen role consistently for pricing and sourcing", async () => {
    lookups.default_customer_role = "BUYER";
    await extractOnly();
    fireEvent.change(roleSelect(), { target: { value: "SELLER" } });
    await calculate();
    expect(bodyOf("/quote/spot")).toMatchObject({customer_role: "SELLER", has_pickup_address: false});
    fireEvent.click(requestButton());
    await screen.findByText(/2 RFQ drafts prepared/);
    expect(bodyOf("/sourcing/requests")).toMatchObject({ customer_role: "SELLER", incoterm: "FOB" });
  });

  it("changing the role clears the sourcing panel", async () => {
    await extractOnly();
    await calculate();
    expect(screen.getByRole("region", { name: "Carrier sourcing" })).toBeTruthy();
    fireEvent.change(roleSelect(), { target: { value: "BUYER" } });
    expect(screen.queryByRole("region", { name: "Carrier sourcing" })).toBeNull();
    expect(roleSelect().value).toBe("BUYER");
  });

  it.each([
    ["BUYER", "DAP"], ["BUYER", "DPU"], ["BUYER", "ddp Istanbul"], ["SELLER", "EXW"],
  ])("%s + %s shows the notice and blocks the carrier request", async (role, incoterm) => {
    await extractOnly();
    fireEvent.change(roleSelect(), { target: { value: role } });
    fireEvent.change(incotermInput(), { target: { value: incoterm } });
    expect(notice()?.textContent).toMatch(/No carrier RFQ is needed/);
    expect(notice()?.getAttribute("role")).toBe("status");
    expect(roleSelect().getAttribute("aria-describedby")).toBe("charge-scope-notice");
    await calculate();
    expect(requestButton().disabled).toBe(true);
    expect(document.getElementById("sourcing-blocked-reason")?.textContent).toBe(notice()?.textContent);
    fireEvent.click(requestButton());
    expect(sourcingCalls()).toHaveLength(0);
  });

  it("unblocks after switching to a role that needs carrier rates", async () => {
    await extractOnly();
    fireEvent.change(roleSelect(), { target: { value: "BUYER" } });
    fireEvent.change(incotermInput(), { target: { value: "DAP" } });
    await calculate();
    expect(requestButton().disabled).toBe(true);
    fireEvent.change(roleSelect(), { target: { value: "SELLER" } });
    expect(notice()).toBeNull();
    await calculate();
    expect(requestButton().disabled).toBe(false);
    fireEvent.click(requestButton());
    await screen.findByText(/2 RFQ drafts prepared/);
    expect(bodyOf("/sourcing/requests")).toMatchObject({ customer_role: "SELLER", incoterm: "DAP" });
  });

  it.each(["CFR", "CIF", "CPT", "CIP"])("BUYER + %s notes freight paid by the seller without blocking", async code => {
    await extractOnly();
    fireEvent.change(roleSelect(), { target: { value: "BUYER" } });
    fireEvent.change(incotermInput(), { target: { value: code } });
    expect(notice()?.textContent).toBe(`Freight is paid by the seller under ${code}. Carriers will be asked for destination charges only.`);
    await calculate();
    expect(requestButton().disabled).toBe(false);
    expect(document.getElementById("sourcing-blocked-reason")).toBeNull();
    fireEvent.click(requestButton());
    await screen.findByText(/2 RFQ drafts prepared/);
    expect(bodyOf("/sourcing/requests")).toMatchObject({ customer_role: "BUYER", incoterm: code });
  });

  it.each([
    ["UNKNOWN", "DAP"], ["UNKNOWN", "EXW"], ["SELLER", "CIF"], ["BUYER", "FOB"], ["BUYER", "FOB or DAP"], ["BUYER", ""],
  ])("%s + %j shows no notice", async (role, incoterm) => {
    await extractOnly();
    fireEvent.change(roleSelect(), { target: { value: role } });
    fireEvent.change(incotermInput(), { target: { value: incoterm } });
    expect(notice()).toBeNull();
    expect(roleSelect().getAttribute("aria-describedby")).toBeNull();
  });
});
