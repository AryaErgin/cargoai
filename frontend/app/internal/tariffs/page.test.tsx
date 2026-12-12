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
    if(url.endsWith("/internal/sourcing/settings/llm")) return json({enabled:true,changed_at:null,consent_version:"llm-consent-v1"});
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

it("lets the operator enter a column mapping for an unmapped sheet and sends the server contract",async()=>{
  const unmapped={...summary,rows_count:0,mapping_source:null,content_available:true,issues:[{code:"TARIFF_NO_ROWS",severity:"BLOCKING",params:{}}],
    mapping:{sheets:[{sheet:"Fiyatlar",mapping:null,origin:null},{sheet:"Notlar",mapping:null,origin:null}]}};
  const mock=stub((url,init)=>{
    if(url.includes("/versions/v2?")) return json({...unmapped,rows:[]});
    if(url.endsWith("/versions/v2/mapping")&&init?.method==="POST") return json({...unmapped,rows_count:3,mapping_source:"MANUAL"});
    return undefined;
  });
  render(<TariffsPage/>);
  await screen.findByRole("button",{name:"Draft 1"});
  fireEvent.click(btn("Draft 1"));
  await screen.findByText("Edit column mapping");
  const form=screen.getByRole("form",{name:"Column mapping for Fiyatlar"});
  const field=(label:string,value:string)=>fireEvent.change(within(form).getByLabelText(label),{target:{value}});
  field("Header row","2");
  field("Province (il) column","a");
  field("District (ilçe) column","B");
  field("Port column","C");
  fireEvent.click(within(form).getByRole("button",{name:"Save column mapping"}));
  expect(within(form).getByRole("alert").textContent).toContain("at least one equipment");
  field("40HC price column","C");
  fireEvent.click(within(form).getByRole("button",{name:"Save column mapping"}));
  expect(within(form).getByRole("alert").textContent).toContain("only once");
  field("40HC price column","E");
  field("40HC currency","TRY");
  fireEvent.click(within(form).getByRole("button",{name:"Save column mapping"}));
  await waitFor(()=>expect(mock.mock.calls.some(([u])=>u.endsWith("/versions/v2/mapping"))).toBe(true));
  const call=mock.mock.calls.find(([u])=>u.endsWith("/versions/v2/mapping"))!;
  expect(JSON.parse(call[1]!.body as string)).toEqual({mappings:{Fiyatlar:{header_row:2,place_col:null,province_col:"A",
    district_col:"B",port_col:"C",currency_col:null,weight_col:null,weight_unit:null,
    equipment_columns:[{equipment:"40HC",column:"E",currency:"TRY"}]}}});
});

it("prefills the detected mapping of a draft sheet",async()=>{
  const detected={header_row:1,place_col:null,province_col:"A",district_col:"B",port_col:"C",currency_col:"G",weight_col:null,
    weight_unit:null,equipment_columns:[{equipment:"40HC",column:"F",currency:null}]};
  stub(url=>url.includes("/versions/v2?") ? json({...summary,content_available:true,
    mapping:{sheets:[{sheet:"Tarife",mapping:detected,origin:"DETECTED"}]},rows:[row]}) : undefined);
  render(<TariffsPage/>);
  await screen.findByRole("button",{name:"Draft 1"});
  fireEvent.click(btn("Draft 1"));
  await screen.findByText("Edit column mapping");
  const form=screen.getByRole("form",{name:"Column mapping for Tarife"});
  expect((within(form).getByLabelText("40HC price column") as HTMLInputElement).value).toBe("F");
  expect((within(form).getByLabelText("Currency column") as HTMLInputElement).value).toBe("G");
});

it("asks the operator to confirm an unconfirmed AI proposal before saving it as their own and reports the rows read",async()=>{
  const proposal={header_row:1,place_col:null,province_col:"A",district_col:"B",port_col:"C",currency_col:null,weight_col:null,
    weight_unit:null,equipment_columns:[{equipment:"40HC",column:"F",currency:"TRY"}]};
  const mock=stub((url,init)=>{
    if(url.includes("/versions/v2?")) return json({...summary,content_available:true,
      mapping:{sheets:[{sheet:"Tarife",mapping:proposal,origin:"LLM"}]},rows:[row]});
    if(url.endsWith("/versions/v2/mapping")&&init?.method==="POST") return json({...summary,rows_count:4,mapping_source:"MANUAL"});
    return undefined;
  });
  render(<TariffsPage/>);
  await screen.findByRole("button",{name:"Draft 1"});
  fireEvent.click(btn("Draft 1"));
  const form=await screen.findByRole("form",{name:"Column mapping for Tarife"});
  const save=within(form).getByRole("button",{name:"Save column mapping"}) as HTMLButtonElement;
  expect(save.disabled).toBe(true);
  fireEvent.click(within(form).getByLabelText(/I checked the AI proposal/));
  fireEvent.click(save);
  expect(await within(form).findByText("Column mapping saved; 4 rows read.")).toBeTruthy();
  expect(mock.mock.calls.filter(([u])=>u.endsWith("/versions/v2/mapping")).length).toBe(1);
});

it("shows the tariffs page in Turkish with the TR/EN switch",async()=>{
  localStorage.setItem("cargoai.operatorLanguage","tr");
  stub();
  render(<TariffsPage/>);
  await screen.findByRole("button",{name:"Taslak 1"});
  expect(screen.getByRole("heading",{name:"Kara nakliye tarifeleri"})).toBeTruthy();
  expect(screen.getByRole("heading",{name:"Tarife aileleri"})).toBeTruthy();
  expect(screen.getByRole("heading",{name:"İhracat gümrükleme ücreti"})).toBeTruthy();
  expect(screen.getByText("ön taşıma")).toBeTruthy();
  fireEvent.click(btn("Taslak 1"));
  expect(await screen.findByText(/Sürüm 2 · taslak/)).toBeTruthy();
  fireEvent.click(btn("EN"));
  expect(screen.getByRole("heading",{name:"Inland haulage tariffs"})).toBeTruthy();
  localStorage.clear();
});

const BANNER="AI features are off for this company. No content is sent to an AI service. A company administrator can ask CargoAI to turn them on.";
const unmappedDraft={...summary,rows_count:0,mapping_source:null,content_available:true,issues:[],
  mapping:{sheets:[{sheet:"Fiyatlar",mapping:null,origin:null}]}};
const llmOff=(url:string)=>url.endsWith("/settings/llm") ? json({enabled:false,changed_at:null,consent_version:null}) : undefined;

it("disables the AI column proposal with a hint and shows the banner when AI is off, keeping the manual editor",async()=>{
  const mock=stub(url=>llmOff(url) ?? (url.includes("/versions/v2?") ? json({...unmappedDraft,rows:[]}) : undefined));
  render(<TariffsPage/>);
  expect((await screen.findByText(BANNER)).getAttribute("role")).toBe("note");
  fireEvent.click(await screen.findByRole("button",{name:"Draft 1"}));
  const propose=await screen.findByRole("button",{name:"Propose column mapping (AI, needs acknowledgement)"}) as HTMLButtonElement;
  expect(propose.disabled).toBe(true);
  const hint=screen.getByText("AI is off. Use Edit column mapping.");
  expect(propose.getAttribute("aria-describedby")).toBe(hint.id);
  expect(screen.getByText("Edit column mapping")).toBeTruthy();
  expect(mock.mock.calls.some(([u])=>u.endsWith("/map-columns"))).toBe(false);
});

it("shows the AI-off banner and hint in Turkish",async()=>{
  localStorage.setItem("cargoai.operatorLanguage","tr");
  stub(url=>llmOff(url) ?? (url.includes("/versions/v2?") ? json({...unmappedDraft,rows:[]}) : undefined));
  render(<TariffsPage/>);
  expect(await screen.findByText(/^Bu şirket için AI özellikleri kapalı\. Hiçbir içerik bir AI servisine gönderilmez\./)).toBeTruthy();
  fireEvent.click(await screen.findByRole("button",{name:"Taslak 1"}));
  expect(await screen.findByText("AI kapalı. Sütun eşlemeyi düzenle bölümünü kullanın.")).toBeTruthy();
  localStorage.clear();
});

it("refreshes the AI state after a 409 LLM_DISABLED so the proposal button becomes disabled",async()=>{
  let enabled=true;
  const mock=stub(url=>{
    if(url.endsWith("/settings/llm")) return json({enabled,changed_at:null,consent_version:enabled ? "llm-consent-v1" : null});
    if(url.endsWith("/map-columns")){enabled=false;return json({detail:{status:"LLM_DISABLED",error:"AI extraction is turned off",metadata:{}}},409);}
    if(url.includes("/versions/v2?")) return json({...unmappedDraft,rows:[]});
    return undefined;
  });
  render(<TariffsPage/>);
  fireEvent.click(await screen.findByRole("button",{name:"Draft 1"}));
  const name="Propose column mapping (AI, needs acknowledgement)";
  await waitFor(()=>expect(btn(name).disabled).toBe(false));
  expect(screen.queryByText(BANNER)).toBeNull();
  fireEvent.click(btn(name));
  expect(await screen.findByText(BANNER)).toBeTruthy();
  expect(btn(name).disabled).toBe(true);
  expect(mock.mock.calls.filter(([u])=>u.endsWith("/settings/llm"))).toHaveLength(2);
});
