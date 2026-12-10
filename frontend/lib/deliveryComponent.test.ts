import { describe, expect, it } from "vitest";

import { components } from "./internalSourcing";
import { scopeExclusions, type CustomerQuote } from "./pricing";

describe("DELIVERY component (door-to-door, migration 0013)", () => {
  it("is a known operator component", () => {
    expect(components).toContain("DELIVERY");
  });

  it("labels an excluded on-carriage component", () => {
    const quote = { warnings: [{ code: "RATE_SCOPE_INCOMPLETE", severity: "ACK", missing_components: ["DELIVERY"] }] };
    expect(scopeExclusions(quote as unknown as CustomerQuote)).toEqual(["on-carriage / delivery"]);
  });
});
