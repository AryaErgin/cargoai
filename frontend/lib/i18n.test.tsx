// @vitest-environment jsdom
import {cleanup, fireEvent, render, screen} from "@testing-library/react";
import {afterEach, expect, it, vi} from "vitest";
import {LANGUAGE_KEY, LanguageProvider, LanguageSwitch, translate, translateCode, useT} from "./i18n";
import {TR} from "./operatorMessages";

afterEach(() => {cleanup(); vi.restoreAllMocks(); localStorage.clear();});

const placeholders = (text: string) => [...text.matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort();

it("keeps English as the key and fills placeholders in both languages", () => {
  expect(translate("en", "Reply inbox")).toBe("Reply inbox");
  expect(translate("tr", "Reply inbox")).toBe("Yanıt kutusu");
  expect(translate("tr", "{days} days left", {days: 3})).toBe("3 gün kaldı");
  expect(translate("en", "{days} days left", {days: 3})).toBe("3 days left");
  expect(translateCode("tr", "PICKUP")).toBe("ön taşıma");
  expect(translateCode("en", "PICKUP")).toBe("pickup");
  expect(translateCode("tr", "SOME_NEW_CODE")).toBe("some new code");
});

it("has a Turkish text with the same placeholders for every key and keeps logistics abbreviations", () => {
  for (const [key, value] of Object.entries(TR)) {
    expect(value.trim(), key).not.toBe("");
    expect(placeholders(value), key).toEqual(placeholders(key));
    for (const abbreviation of ["RFQ", "FTL", "LTL", "POL", "POD", ".eml", "AI"]) {
      if (new RegExp(`\\b${abbreviation.replace(".", "\\.")}\\b`).test(key)) expect(value, key).toContain(abbreviation);
    }
  }
});

function Probe() {
  const {t} = useT();
  return <p>{t("Carrier sourcing")}</p>;
}

it("defaults to English, switches to Turkish and remembers the choice", async () => {
  const first = render(<LanguageProvider><LanguageSwitch/><Probe/></LanguageProvider>);
  expect(screen.getByText("Carrier sourcing")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", {name: "TR"}));
  expect(screen.getByText("Taşıyıcı tedariki")).toBeTruthy();
  expect(screen.getByRole("group", {name: "Ekran dili"})).toBeTruthy();
  expect(localStorage.getItem(LANGUAGE_KEY)).toBe("tr");
  first.unmount();
  render(<LanguageProvider><LanguageSwitch/><Probe/></LanguageProvider>);
  expect(await screen.findByText("Taşıyıcı tedariki")).toBeTruthy();
  expect(screen.getByRole("button", {name: "TR"}).getAttribute("aria-pressed")).toBe("true");
});

it("still works when the browser blocks storage", () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("blocked"); });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked"); });
  render(<LanguageProvider><LanguageSwitch/><Probe/></LanguageProvider>);
  expect(screen.getByText("Carrier sourcing")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", {name: "TR"}));
  expect(screen.getByText("Taşıyıcı tedariki")).toBeTruthy();
});
