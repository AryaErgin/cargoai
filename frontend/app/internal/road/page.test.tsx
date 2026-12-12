// @vitest-environment jsdom
import {cleanup, fireEvent, render, screen, within} from "@testing-library/react";
import {afterEach, beforeEach, expect, it, vi} from "vitest";
import RoadWorkspace from "./page";

afterEach(() => {cleanup(); vi.unstubAllGlobals(); localStorage.clear();});
// The road screen was Turkish-only before the TR/EN switch; these tests keep checking the Turkish screen.
beforeEach(() => localStorage.setItem("cargoai.operatorLanguage", "tr"));

it("keeps the form closed when operator access is disabled", async () => {
  const fetcher = vi.fn(async () => new Response("{}", {status: 403}));
  vi.stubGlobal("fetch", fetcher);
  render(<RoadWorkspace/>);
  expect((await screen.findByRole("alert")).textContent).toContain("operatör erişimi");
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it("previews reviewed LTL dimensions and clears the draft when the operator edits", async () => {
  const fetcher = vi.fn(async (url: string, _init?: RequestInit) => Response.json(
    url.endsWith("options") ? {countries: ["TR", "DE"]} :
    {subject: "Road inquiry", body: "3 pallets", language: "en", mode: "LTL"}));
  vi.stubGlobal("fetch", fetcher);
  render(<RoadWorkspace/>);
  const mode = await screen.findByLabelText("Taşıma türü");
  expect(screen.getByLabelText("Araç tipi")).toBeTruthy();
  const change = (element: HTMLElement, value: string) => fireEvent.change(element, {target: {value}});
  change(mode, "LTL");
  expect(screen.queryByLabelText("Araç tipi")).toBeNull();
  change(screen.getByLabelText("Taslak dili"), "en");
  const origin = within(screen.getByRole("group", {name:"Yükleme yeri"}));
  const dest = within(screen.getByRole("group", {name:"Teslim yeri"}));
  change(origin.getByLabelText("Şehir"), "Bursa");
  change(dest.getByLabelText("Ülke"), "DE");
  change(dest.getByLabelText("Şehir"), "Leipzig");
  change(screen.getByLabelText("Yükleme tarihi"), "2027-01-10");
  change(screen.getByLabelText("Yük açıklaması"), "Test cargo");
  change(screen.getByLabelText(/Toplam brüt/), "100.9");
  change(screen.getByLabelText("Kap adedi"), "3");
  change(screen.getByLabelText("Ambalaj türü"), "pallet");
  change(screen.getByLabelText(/Hacim/), "1.25");
  fireEvent.click(screen.getByRole("button", {name:"Taşıyıcı taslağını incele"}));
  expect(await screen.findByText("3 pallets")).toBeTruthy();
  const [url, init] = fetcher.mock.calls[1];
  expect(url).toMatch(/\/internal\/road\/rfq-preview$/);
  expect(JSON.parse(String(init?.body))).toMatchObject({language:"en", gross_weight_kg:"100.9",
    load:{mode:"LTL", package_count:3, package_type:"pallet", volume_m3:"1.25", loading_meters:null}});
  change(screen.getByLabelText("Kap adedi"), "2");
  expect(screen.queryByText("3 pallets")).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("shows the road screen in English when English is chosen, with FTL/LTL unchanged", async () => {
  localStorage.setItem("cargoai.operatorLanguage", "en");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({countries: ["TR", "DE"]})));
  render(<RoadWorkspace/>);
  const mode = await screen.findByLabelText("Transport type");
  expect(within(mode).getByRole("option", {name: "FTL · Full truck"})).toBeTruthy();
  expect(within(mode).getByRole("option", {name: "LTL · Part load"})).toBeTruthy();
  expect(screen.getByRole("heading", {name: "Road freight request"})).toBeTruthy();
  expect(within(screen.getByRole("group", {name: "Loading place"})).getByLabelText("City")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", {name: "TR"}));
  expect(await screen.findByLabelText("Taşıma türü")).toBeTruthy();
});
