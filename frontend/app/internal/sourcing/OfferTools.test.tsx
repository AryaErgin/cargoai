// @vitest-environment jsdom
import {cleanup,fireEvent,render,screen,waitFor} from "@testing-library/react";
import {afterEach,expect,it,vi} from "vitest";
import Attachment from "./Attachments";
import Provenance from "./Provenance";
import Offers from "./Offers";
import Reminders from "./Reminders";
import ReplyUpload from "./ReplyUpload";
import {LlmStateProvider} from "../LlmState";
import {LanguageProvider} from "../../../lib/i18n";

const json=(d:unknown)=>new Response(JSON.stringify(d));
const btn=(name:string)=>screen.getByRole("button",{name}) as HTMLButtonElement;
afterEach(()=>{cleanup();vi.unstubAllGlobals();});
const llmOn={enabled:true,changed_at:null,consent_version:"llm-consent-v1"};
it("posts chats without modifying their source and uploads screenshots with the chosen RFQ",async()=>{
  const receipt={message_id:"m",match_status:"UNMATCHED",match_method:null,carrier_rfq_id:null,carrier_quote_id:null,warnings:[],duplicate:false};
  const request={quote_request_id:"r",origin:"Izmir",destination:"Shanghai",equipment:"40HC",effective_date:"2026-12-10",
    sourcing_status:"RFQ_DRAFTED",rfq_drafts:1,rfqs_sent:0,rfqs_cancelled:0,replies_received:0};
  const rfq={rfq_id:"rfq1",reference_code:"RFQ1",carrier:"Carrier A",recipient_email:"a@example.com",status:"SENT",subject:"RFQ1",body:"",response_due_at:"2026-12-12"};
  const mock=vi.fn(async(url:string,init?:RequestInit)=> {
    if(url.includes("/requests?")) return json([request]);
    if(url.endsWith("/requests/r")) return json({...request,rfqs:[rfq]});
    if(init?.method==="POST") return json(receipt);throw Error(url);
  });vi.stubGlobal("fetch",mock);
  render(<ReplyUpload onReceipt={()=>{}}/>);
  fireEvent.change(screen.getByLabelText("Reply format"),{target:{value:"chat"}});
  const chat="[09:15] Carrier: USD 1.250,00";
  fireEvent.change(screen.getByLabelText("Reply text"),{target:{value:chat}});
  fireEvent.click(btn("Record reply"));await screen.findByText(/Reply recorded/);
  expect(JSON.parse(mock.mock.calls.find(([p])=>p.endsWith("/chat"))![1]!.body as string)).toEqual({text:chat});
  fireEvent.change(screen.getByLabelText("Reply format"),{target:{value:"image"}});
  await screen.findByRole("option",{name:/Izmir/});
  fireEvent.change(screen.getByLabelText("Sourcing request (optional)"),{target:{value:"r"}});
  await screen.findByRole("option",{name:/RFQ1/});fireEvent.change(screen.getByLabelText("Carrier RFQ"),{target:{value:"rfq1"}});
  const png=new File(["image"],"screenshot.png",{type:"image/png"});
  fireEvent.change(screen.getByLabelText("Image file"),{target:{files:[png]}});fireEvent.click(btn("Record reply"));
  await screen.findByText(/Reply recorded/);
  expect(mock.mock.calls.find(([p])=>p.includes("/replies/image?carrier_rfq_id=rfq1"))![1]?.body).toBe(png);
});
it("requires explicit privacy confirmation before image transcription",async()=>{
  const mock=vi.fn(async (u:string,_i?:RequestInit)=>json(u.endsWith("/settings/llm") ? llmOn : {}));vi.stubGlobal("fetch",mock);
  render(<LlmStateProvider><ul><Attachment doc={{kind:"IMAGE",document_id:"d",original_filename:"rates.png",parse_status:"PENDING",parse_error_code:null}} refresh={()=>{}}/></ul></LlmStateProvider>);
  // While the AI state loads the button is disabled with a hint; once it is on only the privacy box gates it.
  expect(screen.getByText(/AI reading is off/)).toBeTruthy();
  await waitFor(()=>expect(screen.queryByText(/AI reading is off/)).toBeNull());
  expect(btn("Transcribe screenshot").disabled).toBe(true);
  fireEvent.click(screen.getByRole("checkbox"));fireEvent.click(btn("Transcribe screenshot"));
  const parses=()=>mock.mock.calls.filter(([u])=>u.endsWith("/documents/d/parse"));
  await waitFor(()=>expect(parses()).toHaveLength(1));
  expect(JSON.parse(parses()[0][1]?.body as string)).toEqual({pii_confirmed:true});
});
it("highlights PDF text with Unicode offsets and the original cell in its grid",async()=>{
  const mock=vi.fn(async (url:string)=>json(url.includes("pdf") ?
    {kind:"PDF_TEXT",locator:"EXACT",text_window:"🚢 USD 150",char_start:6,char_end:9,page_no:2,bbox:[120,385.4,160,390.1],purged:false}
    : {kind:"SHEET_CELL",locator:"EXACT",sheet_name:"Rates",cell_ref:"B2",cells:[{cell_ref:"A2",value:"USD"},{cell_ref:"B2",value:"00150.00"}],purged:false}));
  vi.stubGlobal("fetch",mock);const {rerender}=render(<Provenance id="pdf"/>);
  fireEvent.click(btn("Line source"));await screen.findByText(/Page 2/);expect(screen.getByText("150").tagName).toBe("MARK");
  rerender(<Provenance key="sheet" kind="rate-charges" id="sheet"/>);fireEvent.click(btn("Rate charge source"));
  await screen.findByRole("table",{name:"Source cells"});expect(screen.getByText("00150.00").tagName).toBe("MARK");
  expect(mock.mock.calls.at(-1)![0]).toMatch(/rate-charges\/sheet\/source$/);
});
it("renders coordinates only for purged evidence",async()=>{
  vi.stubGlobal("fetch",vi.fn(async()=>json({kind:"IMAGE_REGION",locator:"LLM_HINT",text_window:"private",document_id:"d",bbox:[0,0,1,1],purged:true})));
  render(<Provenance id="q"/>);fireEvent.click(btn("Line source"));await screen.findByText(/Source content was purged/);
  expect(screen.queryByText("private")).toBeNull();expect(fetch).toHaveBeenCalledTimes(1);
});
it("selects an approved offer explicitly and generates an acknowledged, language-specific customer draft",async()=>{
  const offer={quote_id:"q",carrier:"Carrier A",status:"APPROVED",total:"123456789.99120",total_basis:"APPROVED_LINES",valid_to:null,
    days_left:null,transit_days_min:2,transit_days_max:3,free_time_text:null,missing_components:["DESTINATION"],issue_counts:{INFO:0,ACK:0,BLOCKING:0},issue_codes:[]};
  let selected:string|null=null;
  const mock=vi.fn(async (url:string,init?:RequestInit)=>{
    if(url.endsWith("/comparison")) return json({selected_carrier_quote_id:selected,requested_currency:"USD",rows:[offer]});
    if(url.endsWith("/select-offer")) {selected="q";return json({selected_carrier_quote_id:selected});}
    if(url.endsWith("/customer-draft") && init?.method==="POST") return json({draft_id:"d",subject:"Customer quote",body:"Excluded: destination local charges",
      sell_total:"123987000.99",currency:"USD",excluded_components:["DESTINATION"]});
    throw Error(url);
  });vi.stubGlobal("fetch",mock);render(<Offers requestId="r"/>);await screen.findByText("123456789.99120");
  expect(screen.queryByText("Selected")).toBeNull();expect(screen.queryByRole("button",{name:"Create customer draft"})).toBeNull();
  fireEvent.click(btn("Select offer"));await screen.findByText("Selected");expect(btn("Create customer draft").disabled).toBe(true);
  expect(JSON.parse(mock.mock.calls.find(([p])=>p.endsWith("/select-offer"))![1]?.body as string)).toEqual({carrier_quote_id:"q"});
  fireEvent.click(screen.getByRole("checkbox"));fireEvent.change(screen.getByLabelText("Draft language"),{target:{value:"en"}});
  fireEvent.click(btn("Create customer draft"));await screen.findByLabelText("Customer email body");
  expect(JSON.parse(mock.mock.calls.find(([p])=>p.endsWith("/customer-draft"))![1]?.body as string)).toEqual({language:"en",acknowledged_warnings:["RATE_SCOPE_INCOMPLETE"]});
  fireEvent.click(screen.getByRole("checkbox"));expect(screen.queryByRole("button",{name:"Copy customer draft"})).toBeNull();
});
it("refreshes reminders after recording a manual follow-up",async()=>{
  let sent=0;const mock=vi.fn(async(url:string,init?:RequestInit)=>{
    if(url.endsWith("/followup-sent") && init?.method==="POST") {sent++;return json({followup_count:sent});}
    return json({overdue:[{rfq_id:"r",reference_code:"REF",carrier:"Carrier A",response_due_at:"2026-12-01",followup_count:sent,can_follow_up:true}],
      expiring:[{id:"q",kind:"RATE",label:"Rate Q",valid_to:"2026-12-12"}]});
  });vi.stubGlobal("fetch",mock);render(<Reminders/>);await screen.findByText(/0 follow-ups/);
  fireEvent.change(screen.getByLabelText("Expiry window (days)"),{target:{value:"10"}});fireEvent.click(btn("Apply window"));
  await screen.findByText(/Rate Q/);expect(mock.mock.calls.some(([url])=>url.endsWith("?days=10"))).toBe(true);
  fireEvent.click(btn("Mark follow-up manually sent"));await screen.findByText(/1 follow-ups/);expect(sent).toBe(1);
});

const doc=(kind:"XLSX"|"PDF"|"IMAGE",id:string)=>({kind,document_id:id,original_filename:id+"."+kind.toLowerCase(),parse_status:"PENDING" as const,parse_error_code:null});
function renderDocs(){
  return render(<LanguageProvider><LlmStateProvider><ul>
    <Attachment doc={doc("XLSX","sheet")} refresh={()=>{}}/><Attachment doc={doc("PDF","pdf")} refresh={()=>{}}/>
    <Attachment doc={doc("IMAGE","shot")} refresh={()=>{}}/></ul></LlmStateProvider></LanguageProvider>);
}
it("keeps XLSX parsing and disables PDF and screenshot reading with a hint when AI is off",async()=>{
  const mock=vi.fn(async (u:string,_i?:RequestInit)=>json(u.endsWith("/settings/llm") ? {enabled:false,changed_at:null,consent_version:null} : {}));
  vi.stubGlobal("fetch",mock);
  renderDocs();
  await waitFor(()=>expect(mock).toHaveBeenCalledTimes(1));
  const [xlsx,pdf]=screen.getAllByRole("button",{name:"Parse attachment"}) as HTMLButtonElement[];
  expect(pdf.disabled).toBe(true);
  const hints=screen.getAllByText("AI reading is off for this company. Add the lines by hand.");
  expect(hints).toHaveLength(2);
  expect(pdf.getAttribute("aria-describedby")).toBe(hints[0].id);
  fireEvent.click(screen.getByRole("checkbox"));
  expect(btn("Transcribe screenshot").disabled).toBe(true);
  expect(xlsx.disabled).toBe(false);
  expect(xlsx.getAttribute("aria-describedby")).toBeNull();
  fireEvent.click(xlsx);
  await waitFor(()=>expect(mock).toHaveBeenCalledTimes(2));
  expect(mock.mock.calls[1][0]).toMatch(/\/documents\/sheet\/parse$/);
});
it("shows the AI-off reading hint in Turkish",async()=>{
  localStorage.setItem("cargoai.operatorLanguage","tr");
  vi.stubGlobal("fetch",vi.fn(async()=>json({enabled:false,changed_at:null,consent_version:null})));
  renderDocs();
  expect(await screen.findAllByText("Bu şirket için AI ile okuma kapalı. Satırları elle ekleyin.")).toHaveLength(2);
  localStorage.clear();
});
