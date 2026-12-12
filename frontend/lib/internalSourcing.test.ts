import {readFileSync} from "node:fs";
import {describe,expect,it} from "vitest";
import {parseIssue,parseLine,parseComparison,parseLlmSettings,parseReceipt} from "./internalSourcing";

describe("operator API boundary", () => {
  it("rejects numeric amounts and unknown issue severities", () => {
    const row = {line_id:"l",line_source:"EXTRACTED",raw_label:"Freight",charge_type_code:null,component:null,amount_text:"987654321.12",
      amount:"987654321.12",currency:null,basis:null,equipment_code:null,mandatory:true,status:"PROPOSED",evidence:null,quoted_pol_text:null,
      quoted_pod_text:null,validation_issues:[]};
    expect(parseLine(row).amount).toBe("987654321.12");
    expect(() => parseLine({...row,amount:25})).toThrow();
    expect(() => parseLine({...row,amount_text:25})).toThrow();
    expect(() => parseIssue({code:"X",severity:"WARNING"})).toThrow();
    expect(() => parseComparison({selected_carrier_quote_id:null,requested_currency:"USD",rows:[{total:5}]})).toThrow();
  });
  it("drops undeclared fields from responses", () => {
    const r = {message_id:"m",match_method:null,match_status:"UNMATCHED",carrier_rfq_id:null,carrier_quote_id:null,warnings:[],duplicate:false};
    expect(parseReceipt({...r,extra:"secret"})).toEqual(r);
  });
  it("keeps only the three LLM state fields and rejects a non-boolean flag", () => {
    const state = {enabled:true,changed_at:"2026-12-12T10:00:00+00:00",consent_version:"llm-consent-v1"};
    expect(parseLlmSettings({...state,admin_name:"Jane Admin",evidence_ref:"form"})).toEqual(state);
    expect(() => parseLlmSettings({...state,enabled:"true"})).toThrow();
    expect(() => parseLlmSettings({...state,enabled:undefined})).toThrow();
  });
  it.each(["page.tsx","ReviewShipment.tsx","SourcingRequest.tsx","QuotationDraft.tsx"])("keeps %s independent of the internal workspace",file=>{
    expect(readFileSync("app/"+file,"utf8")).not.toMatch(/(?:import|export)[^;]*?(?:internalSourcing|internal\/sourcing)/);
  });
});
