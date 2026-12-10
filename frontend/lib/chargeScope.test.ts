import { describe, expect, it } from "vitest";

// Shared Incoterms 2020 x customer_role table, also asserted against charge_scope() in
// tests/test_rfq_customer_role.py, so the TS mirror and the Python authority cannot drift apart.
import table from "../../tests/fixtures/charge_scope_cases.json";
import {
  buildSourcingRequest, chargeScopeNotice, CUSTOMER_ROLES, incotermCode, toCustomerRole, type CustomerRole,
} from "./sourcing";

type Case = {
  incoterm: string | null; customer_role: CustomerRole; incoterm_code: string | null;
  rfq_required: boolean; components: string[]; note_code: string | null;
};
const cases = table.cases as Case[];

function expectedKind(c: Case) {
  if (!c.rfq_required) return "rfq_not_required";
  if (c.note_code === "FREIGHT_PAID_BY_SELLER") return "freight_paid_by_seller";
  return null;
}

describe("charge scope mirror (shared table with the backend)", () => {
  it("has the full role x incoterm matrix", () => {
    expect(cases.length).toBeGreaterThan(80);
    for (const role of CUSTOMER_ROLES) expect(cases.some(c => c.customer_role === role)).toBe(true);
  });

  it.each(cases.map(c => [c.customer_role, JSON.stringify(c.incoterm), c] as const))(
    "%s + %s matches the backend rule", (_role, _incoterm, c) => {
      expect(incotermCode(c.incoterm)).toBe(c.incoterm_code);
      const notice = chargeScopeNotice(c.incoterm, c.customer_role);
      expect(notice?.kind ?? null).toBe(expectedKind(c));
      if (notice) {
        expect(notice.message).toContain(c.incoterm_code);
        expect(notice.message.length).toBeGreaterThan(20);
      }
    });
});

describe("chargeScopeNotice wording", () => {
  it("blocks a buyer under D-terms and a seller under EXW", () => {
    expect(chargeScopeNotice("DAP", "BUYER")?.message).toMatch(/seller arranges and pays carriage/);
    expect(chargeScopeNotice("ddp Istanbul", "BUYER")?.message).toMatch(/Under DDP/);
    expect(chargeScopeNotice("EXW", "SELLER")?.message).toMatch(/buyer collects the goods/);
  });

  it("notes that freight is paid by the seller for a buyer under C-terms", () => {
    for (const code of ["CFR", "CIF", "CPT", "CIP"]) {
      expect(chargeScopeNotice(code, "BUYER")).toEqual({
        kind: "freight_paid_by_seller",
        message: `Freight is paid by the seller under ${code}. Carriers will be asked for destination charges only.`,
      });
    }
  });

  it("shows nothing for UNKNOWN, missing or ambiguous incoterms", () => {
    for (const incoterm of ["DAP", "EXW", "CIF", null, undefined, "", "FOB or CIF"]) {
      expect(chargeScopeNotice(incoterm, "UNKNOWN")).toBeNull();
    }
    expect(chargeScopeNotice(null, "BUYER")).toBeNull();
    expect(chargeScopeNotice("DAP/DDP", "BUYER")).toBeNull();
  });
});

describe("toCustomerRole", () => {
  it.each([
    ["BUYER", "BUYER"], ["buyer", "BUYER"], [" Seller ", "SELLER"], ["unknown", "UNKNOWN"],
    ["", "UNKNOWN"], ["   ", "UNKNOWN"], [undefined, "UNKNOWN"], [null, "UNKNOWN"], ["SHIPPER", "UNKNOWN"],
    [1, "UNKNOWN"], [["BUYER"], "UNKNOWN"],
  ] as const)("%j -> %s", (value, expected) => {
    expect(toCustomerRole(value)).toBe(expected);
  });
});

describe("buildSourcingRequest customer_role", () => {
  const input = {
    origin_location_id: "origin", destination_location_id: "dest", equipment_type_id: "equip",
    container_count: 2, effective_date: "2026-10-15", requested_currency: "USD", dangerous_goods: false, incoterm: "FOB",
  };

  it("normalizes a provided role and omits a missing one", () => {
    expect(buildSourcingRequest({ ...input, customer_role: "seller" }).customer_role).toBe("SELLER");
    expect(buildSourcingRequest({ ...input, customer_role: "BUYER" }).customer_role).toBe("BUYER");
    expect(buildSourcingRequest({ ...input, customer_role: "bogus" }).customer_role).toBe("UNKNOWN");
    expect(buildSourcingRequest({ ...input, customer_role: null })).not.toHaveProperty("customer_role");
    expect(buildSourcingRequest({ ...input, customer_role: "" })).not.toHaveProperty("customer_role");
    expect(buildSourcingRequest(input)).not.toHaveProperty("customer_role");
  });
});

describe("buildSourcingRequest pickup_address", () => {
  const input = {
    origin_location_id: "origin", destination_location_id: "dest", equipment_type_id: "equip",
    container_count: 2, effective_date: "2026-10-15", requested_currency: "USD", dangerous_goods: false, incoterm: "FOB",
  };

  it("trims a provided address and omits a blank or missing one", () => {
    expect(buildSourcingRequest({ ...input, pickup_address: "  Street 1, Mersin  " }).pickup_address).toBe("Street 1, Mersin");
    for (const pickup_address of [null, undefined, "", "   ", "\n\t"]) {
      expect(buildSourcingRequest({ ...input, pickup_address })).not.toHaveProperty("pickup_address");
    }
    expect(buildSourcingRequest(input)).not.toHaveProperty("pickup_address");
  });

  it("ignores a non-string address", () => {
    const body = buildSourcingRequest({ ...input, pickup_address: 42 } as unknown as typeof input);
    expect(body).not.toHaveProperty("pickup_address");
  });
});

describe("buildSourcingRequest delivery_address", () => {
  const input = {
    origin_location_id: "origin", destination_location_id: "dest", equipment_type_id: "equip",
    container_count: 2, effective_date: "2026-10-15", requested_currency: "USD", dangerous_goods: false, incoterm: "FOB",
  };

  it("trims a provided address and omits a blank, missing or non-string one", () => {
    expect(buildSourcingRequest({ ...input, delivery_address: "  Hafenstrasse 12, Hamburg  " }).delivery_address)
      .toBe("Hafenstrasse 12, Hamburg");
    for (const delivery_address of [null, undefined, "", "   ", "\n\t"]) {
      expect(buildSourcingRequest({ ...input, delivery_address })).not.toHaveProperty("delivery_address");
    }
    expect(buildSourcingRequest(input)).not.toHaveProperty("delivery_address");
    const body = buildSourcingRequest({ ...input, delivery_address: 42 } as unknown as typeof input);
    expect(body).not.toHaveProperty("delivery_address");
  });
});
