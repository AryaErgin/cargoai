// @vitest-environment jsdom
import {cleanup,fireEvent,render,screen,waitFor,within} from "@testing-library/react";
import {afterEach,expect,it,vi} from "vitest";
import DoorToDoor from "./DoorToDoor";
import {LanguageProvider} from "../../../lib/i18n";

const json=(d:unknown,status=200)=>new Response(JSON.stringify(d),{status});
const btn=(name:string)=>screen.getByRole("button",{name}) as HTMLButtonElement;
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

const base={component:"FREIGHT",status:"PRICED",source_kind:"STORED_RATE",buy_amount:"2400.00",sell_amount:"2688.00",source_label:"Stored rate"};
const ambiguous={status:"BLOCKED",currency:"USD",buy_total:null,sell_total:null,excluded:["DUTIES_AND_TAXES"],valid_until:null,
  preview_token:"a".repeat(64),
  components:[{component:"PICKUP",status:"MISSING",source_kind:null,buy_amount:null,sell_amount:null,candidates:[
    {row_id:"row1",family:"Trucker A",version_no:2,place_text:"Gebze",weight_max_kg:null,amount:"15000.000000",currency:"TRY",basis:"PER_CONTAINER",shipment_cost:"900.00",cheapest:true},
    {row_id:"row2",family:"Trucker B",version_no:1,place_text:"Gebze OSB",weight_max_kg:"28000.000",amount:"15500.000000",currency:"TRY",basis:"PER_CONTAINER",shipment_cost:"930.00",cheapest:false}]},
    base,{component:"ORIGIN",status:"OUT_OF_SCOPE",source_kind:null,buy_amount:null,sell_amount:null}],
  issues:[{code:"HAULAGE_PLACE_AMBIGUOUS",severity:"ACK",params:{component:"PICKUP"}},
    {code:"COMPONENT_MISSING",severity:"BLOCKING",params:{component:"PICKUP"}}]};
const priced={...ambiguous,status:"PRICED",buy_total:"3330.00",sell_total:"3729.60",valid_until:"2026-11-30",preview_token:"b".repeat(64),
  components:[{component:"PICKUP",status:"PRICED",source_kind:"TARIFF",buy_amount:"930.00",sell_amount:"1041.60",
    source_label:"Tariff Trucker B v1",override:true},base,{component:"ORIGIN",status:"OUT_OF_SCOPE",source_kind:null,buy_amount:null,sell_amount:null}],
  issues:[{code:"STORED_PERCENTAGE_CHARGE",severity:"ACK",params:{component:"FREIGHT"}}]};

it("shows sources, lets the operator pick an ambiguous tariff row, acknowledges and assembles",async()=>{
  const mock=vi.fn(async(url:string,init?:RequestInit)=>{
    const body=JSON.parse(init?.body as string);
    if(url.endsWith("/door-to-door/preview")) return json(body.overrides.PICKUP ? priced : ambiguous);
    if(url.endsWith("/door-to-door/assemble")) return json({quote_id:"q1",sell_total:"3729.60",currency:"USD",valid_until:"2026-11-30",existing:false});
    if(url.endsWith("/door-to-door/customer-draft")) return json({draft_id:"d1",subject:"Kapıdan kapıya teklif | Mersin → Shanghai",body:"Toplam: 3729.60 USD",sell_total:"3729.60",currency:"USD",existing:true});
    throw Error(url);
  });vi.stubGlobal("fetch",mock);
  render(<DoorToDoor requestId="r1"/>);
  await screen.findByText("Missing");
  expect(screen.getByText("Out of scope")).toBeTruthy();
  expect(screen.getByText("Stored rate",{selector:"span"})).toBeTruthy();
  const rows=screen.getByRole("list",{name:"Tariff rows for pickup"});
  expect(rows.children.length).toBe(2);
  expect(rows.children[0].textContent).toContain("900.00 USD for this shipment");
  expect(within(rows.children[0] as HTMLElement).getByText("Cheapest")).toBeTruthy();
  expect(within(rows.children[1] as HTMLElement).queryByText("Cheapest")).toBeNull();
  expect(btn("Assemble quote").disabled).toBe(true);
  expect(screen.getByText(/component missing/)).toBeTruthy();
  fireEvent.click(btn("Pick tariff row Trucker B v1 Gebze OSB"));
  await screen.findByText("Tariff",{selector:"span"});
  const sent=JSON.parse(mock.mock.calls.at(-1)![1]!.body as string);
  expect(sent).toEqual({overrides:{PICKUP:{kind:"TARIFF_ROW",id:"row2"}},excluded:[]});
  expect(screen.getByText(/Sell total: 3729.60/)).toBeTruthy();
  expect(btn("Assemble quote").disabled).toBe(true);
  fireEvent.click(screen.getByLabelText(/I acknowledge: stored percentage charge/));
  fireEvent.click(btn("Assemble quote"));
  await screen.findByText(/saved as draft/);
  const assembled=JSON.parse(mock.mock.calls.find(([u])=>u.endsWith("/assemble"))![1]!.body as string);
  expect(assembled).toEqual({overrides:{PICKUP:{kind:"TARIFF_ROW",id:"row2"}},excluded:[],
    preview_token:"b".repeat(64),acknowledged_warnings:["STORED_PERCENTAGE_CHARGE"]});
  fireEvent.click(btn("Create customer draft"));
  expect(((await screen.findByLabelText("Customer email body")) as HTMLTextAreaElement).value).toBe("Toplam: 3729.60 USD");
  expect(screen.getByText(/This draft already exists with the same content/)).toBeTruthy();
  expect(JSON.parse(mock.mock.calls.at(-1)![1]!.body as string)).toEqual({quote_id:"q1",language:"tr"});
});

it("marks a component excluded and shows API errors such as a stale preview",async()=>{
  const mock=vi.fn(async(url:string,init?:RequestInit)=>{
    const body=JSON.parse(init?.body as string);
    if(url.endsWith("/preview")) return json(body.excluded.includes("PICKUP") ?
      {...priced,components:[{component:"PICKUP",status:"EXCLUDED",source_kind:null,buy_amount:null,sell_amount:null},base],
        excluded:["PICKUP","DUTIES_AND_TAXES"],issues:[{code:"COMPONENT_EXCLUDED",severity:"ACK",params:{component:"PICKUP"}}]} : ambiguous);
    if(url.endsWith("/assemble")) return json({detail:{status:"STALE_PREVIEW",error:"Sources changed since the preview; preview again"}},409);
    throw Error(url);
  });vi.stubGlobal("fetch",mock);
  render(<DoorToDoor requestId="r1"/>);
  await screen.findByText("Missing");
  fireEvent.click(screen.getAllByLabelText("Mark excluded")[0]);
  await screen.findByText("Excluded",{selector:"span"});
  expect(screen.getByText(/Excluded for the customer: pickup, duties and taxes/)).toBeTruthy();
  fireEvent.click(screen.getByLabelText(/I acknowledge: component excluded/));
  fireEvent.click(btn("Assemble quote"));
  expect((await screen.findByRole("alert")).textContent).toMatch(/preview again/);
  await waitFor(()=>expect(btn("Refresh breakdown").disabled).toBe(false));
});


it("offers a reset when a preview with choices fails",async()=>{
  const mock=vi.fn(async(_url:string,init?:RequestInit)=>{
    const body=JSON.parse(init?.body as string);
    return body.overrides.PICKUP ? json({detail:{status:"INVALID_REQUEST",error:"The tariff row does not apply to this shipment"}},422) : json(ambiguous);
  });vi.stubGlobal("fetch",mock);
  render(<DoorToDoor requestId="r1"/>);
  await screen.findByText("Missing");
  fireEvent.click(btn("Pick tariff row Trucker A v2 Gebze"));
  expect((await screen.findByRole("alert")).textContent).toMatch(/does not apply/);
  fireEvent.click(btn("Reset choices"));
  await screen.findByText("Missing");
  expect(JSON.parse(mock.mock.calls.at(-1)![1]!.body as string)).toEqual({overrides:{},excluded:[]});
});

it("renders the door-to-door panel in Turkish inside the operator language provider",async()=>{
  localStorage.setItem("cargoai.operatorLanguage","tr");
  vi.stubGlobal("fetch",vi.fn(async()=>json(ambiguous)));
  render(<LanguageProvider><DoorToDoor requestId="r1"/></LanguageProvider>);
  expect(await screen.findByText("Eksik")).toBeTruthy();
  expect(screen.getByRole("heading",{name:"Kapıdan kapıya teklif"})).toBeTruthy();
  expect(screen.getByText("En ucuz")).toBeTruthy();
  expect(screen.getByText("Kapsam dışı")).toBeTruthy();
  expect(screen.getByRole("list",{name:"ön taşıma için tarife satırları"})).toBeTruthy();
  expect(screen.getAllByRole("button",{name:/^Tarife satırını seç Trucker/}).length).toBe(2);
  expect(screen.getByText(/Kabul ediyorum: nakliye yeri belirsiz/)).toBeTruthy();
  localStorage.clear();
});
