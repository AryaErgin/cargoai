// @vitest-environment jsdom
import {cleanup,fireEvent,render,screen,waitFor,within} from "@testing-library/react";
import {afterEach,expect,it,vi} from "vitest";
import TariffsPage from "./page";

const json=(d:unknown,status=200)=>new Response(JSON.stringify(d),{status});
const btn=(name:string|RegExp)=>screen.getByRole("button",{name}) as HTMLButtonElement;
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

const summary={version_id:"v2",family_id:"f1",version_no:2,status:"DRAFT",valid_from:"2027-01-01",valid_to:null,created_from:"UPLOAD",
  adjustment_percent:null,original_filename:"ocak.xlsx",rows_count:1,amounts_to_confirm:0,issues:[],mapping_source:"HEADER_SYNONYMS"};
const active={...summary,version_id:"v1",version_no:1,status:"ACTIVE"};
const family={family_id:"f1",name:"Kocaeli trucks",direction:"PRE_CARRIAGE",supplier_name:null,default_currency:"TRY",
  active_version:active,draft_version_ids:["v2"]};
const row={row_id:"r1",place_text:"Gebze",port_text:"Mersin",equipment:"40HC",weight_max_kg:null,amount:"18000.000000",
  amount_text:"18.000,00",currency:"TRY",basis:"PER_CONTAINER",cell_ref:"C2"};
const diff={kind:"changed",total:1,summary:{added:0,removed:0,changed:1,unchanged:3,pct_min:"20.00",pct_median:"20.00",pct_max:"20.00"},
  items:[{row_key:"k1",kind:"AMOUNT_CHANGED",place_text:"Gebze",port_text:"Mersin",old_amount:"15000.000000",new_amount:"18000.000000",
    old_currency:"TRY",new_currency:"TRY",pct:"20.00"}],issues:[{code:"TARIFF_LARGE_CHANGE",severity:"ACK",params:{count:1}}]};

function stub(extra:(url:string,init?:RequestInit)=>Response|undefined=()=>undefined){
  const mock=vi.fn(async(url:string,init?:RequestInit)=>{
    const special=extra(url,init);if(special) return special;
    if(url.endsWith("/internal/inland-tariffs")) return json([family]);
    if(url.includes("/versions/v2/diff")) return json(diff);
    if(url.includes("/versions/v2?")) return json({...summary,rows:[row]});
    if(url.endsWith("/internal/service-fees")&&!init?.method) return json([]);
    if(init?.method==="POST") return json(url.includes("service-fees") ?
      {fee_id:"fee1",code:"EXPORT_CUSTOMS_CLEARANCE",port_name:null,amount:"2500",currency:"TRY",valid_from:"2027-01-01",valid_to:null,is_active:true}
      : {...summary,status:url.endsWith("/activate")?"ACTIVE":summary.status});
    throw Error(url);
  });vi.stubGlobal("fetch",mock);return mock;
}

it("lists families, shows the diff with percentages and activates only after acknowledging large changes",async()=>{
  const mock=stub();
  render(<TariffsPage/>);
  await screen.findByRole("button",{name:"Draft 1"});
  fireEvent.click(btn("Draft 1"));
  await screen.findByText(/Version 2 · draft/);
  expect(await screen.findByText(/change min 20.00% \/ median 20.00% \/ max 20.00%/)).toBeTruthy();
  const table=screen.getByRole("region",{name:"Changes against the active version"});
  expect(within(table).getByText("15000.000000 TRY")).toBeTruthy();
  expect(btn("Activate version").disabled).toBe(true);
  fireEvent.click(screen.getByLabelText(/I acknowledge: tariff large change/));
  fireEvent.click(btn("Activate version"));
  await screen.findByText("Version activated.");
  const call=mock.mock.calls.find(([u])=>u.endsWith("/versions/v2/activate"))!;
  expect(JSON.parse(call[1]!.body as string)).toEqual({acknowledged_warnings:["TARIFF_LARGE_CHANGE"]});
});

it("uploads a new family with typed query parameters and the raw file body",async()=>{
  const mock=stub();
  render(<TariffsPage/>);
  await screen.findByRole("button",{name:"Draft 1"});
  const upload=screen.getByRole("form",{name:"Upload tariff"});
  fireEvent.change(within(upload).getByLabelText("Family name"),{target:{value:"Izmir trucks"}});
  fireEvent.change(within(upload).getByLabelText("Valid from"),{target:{value:"2027-02-01"}});
  const file=new File(["xlsx"],"subat.xlsx",{type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"});
  fireEvent.change(within(upload).getByLabelText("Excel file"),{target:{files:[file]}});
  fireEvent.click(within(upload).getByRole("button",{name:"Upload tariff"}));
  await waitFor(()=>expect(mock.mock.calls.some(([u])=>u.includes("/upload?"))).toBe(true));
  const [url,init]=mock.mock.calls.find(([u])=>u.includes("/upload?"))!;
  const params=new URL(url).searchParams;
  expect(Object.fromEntries(params)).toEqual({valid_from:"2027-02-01",filename:"subat.xlsx",family_name:"Izmir trucks",direction:"PRE_CARRIAGE"});
  expect(init!.body).toBe(file);
});

it("creates a percent adjustment draft, confirms ambiguous amounts and records a clearance fee",async()=>{
  const mock=stub((url)=>url.includes("/versions/v2?") ?
    json({...summary,amounts_to_confirm:1,rows:[{...row,amount:null,amount_text:"1.250"}]}) : undefined);
  render(<TariffsPage/>);
  await screen.findByRole("button",{name:"Draft 1"});
  const adjust=screen.getByRole("form",{name:"Adjust Kocaeli trucks"});
  fireEvent.change(within(adjust).getByLabelText("Change (%)"),{target:{value:"8"}});
  fireEvent.change(within(adjust).getByLabelText("Reason"),{target:{value:"Diesel +8%"}});
  fireEvent.click(within(adjust).getByRole("button",{name:"Create adjusted draft"}));
  await screen.findByText(/ambiguous amounts need confirmation/);
  const body=JSON.parse(mock.mock.calls.find(([u])=>u.endsWith("/families/f1/adjust"))![1]!.body as string);
  expect(body.percent).toBe("8");expect(body.reason).toBe("Diesel +8%");
  expect(((await screen.findByRole("button",{name:"Activate version"})) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(screen.getByLabelText("Confirmed amount for 1.250"),{target:{value:"1250"}});
  fireEvent.click(btn("Confirm amount"));
  await waitFor(()=>expect(mock.mock.calls.some(([u])=>u.endsWith("/rows/r1/confirm-amount"))).toBe(true));
  const fee=screen.getByRole("form",{name:"New service fee"});
  fireEvent.change(within(fee).getByLabelText("Amount"),{target:{value:"2500"}});
  fireEvent.click(within(fee).getByRole("button",{name:"Add fee"}));
  await waitFor(()=>expect(mock.mock.calls.some(([u,i])=>u.endsWith("/internal/service-fees")&&i?.method==="POST")).toBe(true));
});

it("shows the disabled state when operator mode is off",async()=>{
  stub(()=>json({detail:"off"},403));
  render(<TariffsPage/>);
  expect(await screen.findByText("Operator mode is disabled")).toBeTruthy();
});


it("still lets the operator reject a draft when the diff cannot load",async()=>{
  const mock=stub((url)=>url.includes("/diff") ? json({detail:"down"},503) : undefined);
  render(<TariffsPage/>);
  fireEvent.click(await screen.findByRole("button",{name:"Draft 1"}));
  await screen.findByText(/Version 2 · draft/);
  fireEvent.change(screen.getByLabelText("Rejection reason"),{target:{value:"Wrong file"}});
  fireEvent.click(btn("Reject version"));
  await screen.findByText("Version rejected.");
  expect(JSON.parse(mock.mock.calls.find(([u])=>u.endsWith("/reject"))![1]!.body as string)).toEqual({reason:"Wrong file"});
});
