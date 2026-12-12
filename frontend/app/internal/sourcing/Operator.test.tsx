// @vitest-environment jsdom
import {act,cleanup,fireEvent,render,screen,waitFor,within} from "@testing-library/react";
import {afterEach,expect,it,vi} from "vitest";
import {parseQuote,parseRfq} from "../../../lib/internalSourcing";
import OperatorWorkspace from "./page";
import ReplyUpload from "./ReplyUpload";
import {QuotePanel} from "./QuoteReview";
import {DraftEditor} from "./RfqDrafts";

const base = {message_id:"a",received_at:"2026-12-10",from_address:null,subject:"A inbox",match_status:"UNMATCHED",match_method:null,warnings:[]};
const receipt = {message_id:"a",match_status:"MATCHED",match_method:"MANUAL",carrier_quote_id:null,carrier_rfq_id:"r",warnings:[],duplicate:false};
const detail = {...base,body_text:"The body",reply_text:"The body",carrier_quote_id:null,suggestions:[{rfq_id:"r",reference_code:"RFQ1",carrier:"Carrier"}]};
const rawQuote = {quote_id:"q",status:"NEEDS_REVIEW",carrier:"Carrier",reference_code:"RFQ",origin:"Shanghai",destination:"Izmir",
  issue_counts:{BLOCKING:0,ACK:1,INFO:0},reply_text:"100 USD",requested_components:["FREIGHT"],extraction_attempts:1,attempts_left:2,
  valid_from:null,valid_to:null,transit_days_min:null,transit_days_max:null,free_time_text:null,notes:null,
  validation_issues:[{code:"SCOPE",severity:"ACK",line_id:null,params:{}}],lines:[{line_id:"l",line_source:"EXTRACTED",raw_label:"Ocean",
    charge_type_code:"OCEAN_FREIGHT",component:"FREIGHT",amount_text:"100",amount:"100.00",currency:"USD",basis:"PER_SHIPMENT",equipment_code:null,
    mandatory:true,status:"ACCEPTED",evidence:"100 USD",quoted_pol_text:null,quoted_pod_text:null,validation_issues:[]}]};
const json = (data:unknown, status=200) => new Response(JSON.stringify(data),{status});
const btn = (name:string) => screen.getByRole("button",{name}) as HTMLButtonElement;
afterEach(()=> {cleanup();vi.unstubAllGlobals();});

it("closes operator controls on the first 403 without further requests",async()=>{
  const fetcher=vi.fn(async()=>json({},403));vi.stubGlobal("fetch",fetcher);
  render(<OperatorWorkspace/>);
  expect(await screen.findByText("Operator mode is disabled")).toBeTruthy();
  expect(screen.getByText("Internal operator mode - shows carrier data and buy prices")).toBeTruthy();
  // Only the screen language switch remains; no operator control is rendered.
  expect(screen.queryAllByRole("button").filter(b => !b.closest('[aria-label="Screen language"]'))).toHaveLength(0);
  expect(fetcher).toHaveBeenCalledTimes(1);
});
it("posts the selected RFQ and ignores an older reply detail",async()=>{
  let finish!:(r:Response)=>void;
  const fetcher=vi.fn(async(path:string,init?:RequestInit)=>{
    if(path.endsWith("/assign")) return json(receipt);
    if(path.endsWith("/a")) return new Promise<Response>(resolve=>{finish=resolve;});
    if(path.endsWith("/b")) return json({...detail,message_id:"b",subject:"B detail"});
    if(init?.method !== "POST") return json([base,{...base,message_id:"b",subject:"B inbox"}]);
    throw Error("Unexpected request");
  });vi.stubGlobal("fetch",fetcher);
  render(<OperatorWorkspace/>);fireEvent.click(await screen.findByRole("button",{name:/A inbox/}));
  fireEvent.click(screen.getByRole("button",{name:/B inbox/}));await screen.findByRole("heading",{name:"B detail"});
  await act(async()=>{finish(json({...detail,subject:"A detail"}));});
  expect(screen.queryByRole("heading",{name:"A detail"})).toBeNull();
  fireEvent.change(screen.getByLabelText("Suggested RFQ"),{target:{value:"r"}});fireEvent.click(btn("Assign reply"));
  await waitFor(()=>expect(fetcher.mock.calls.find(([url])=>url.endsWith("/b/assign"))?.[1]?.body).toBe(JSON.stringify({carrier_rfq_id:"r"})));
});
it("shows duplicate receipts for pasted replies", async()=>{
  const cb=vi.fn();vi.stubGlobal("fetch",vi.fn(async()=>json({...receipt,duplicate:true})));
  render(<ReplyUpload onReceipt={cb}/>);fireEvent.change(screen.getByLabelText("Reply text"),{target:{value:"Rates attached"}});
  fireEvent.click(btn("Record reply"));expect(await screen.findByText(/already ingested/)).toBeTruthy();expect(cb).toHaveBeenCalledOnce();
});
it("requires every ACK and no blocking issue, sends exact codes, and surfaces priority conflicts",async()=>{
  const fetcher=vi.fn(async (_url:string,_init?:RequestInit)=>json({detail:{status:"AMBIGUOUS_RATE",error:"Rank collision"}},409));vi.stubGlobal("fetch",fetcher);
  const {rerender}=render(<QuotePanel quote={parseQuote({...rawQuote,validation_issues:[...rawQuote.validation_issues,{code:"INVALID",severity:"BLOCKING"}]})} refresh={()=>{}}/>);
  fireEvent.click(screen.getByLabelText("Acknowledge SCOPE"));expect(btn("Approve quote").disabled).toBe(true);
  rerender(<QuotePanel quote={parseQuote(rawQuote)} refresh={()=>{}}/>);expect(btn("Approve quote").disabled).toBe(false);
  fireEvent.click(screen.getByLabelText("Acknowledge SCOPE"));expect(btn("Approve quote").disabled).toBe(true);
  fireEvent.click(screen.getByLabelText("Acknowledge SCOPE"));fireEvent.change(screen.getByLabelText("Rate priority"),{target:{value:"7"}});
  fireEvent.click(btn("Approve quote"));await screen.findByText(/Choose a different priority/);
  expect(JSON.parse(fetcher.mock.calls[0][1]?.body as string)).toEqual({acknowledged_warnings:["SCOPE"],priority:7});
});
it("retains typed amounts and requires a reason for extracted line changes",async()=>{
  const fetcher=vi.fn(async (_url:string,_init?:RequestInit)=>json({quote_id:"q",status:"NEEDS_REVIEW",line_id:"l"}));vi.stubGlobal("fetch",fetcher);
  render(<QuotePanel quote={parseQuote(rawQuote)} refresh={()=>{}}/>);
  fireEvent.click(btn("Edit line"));fireEvent.change(screen.getByLabelText("Amount as quoted"),{target:{value:"000123.4500"}});
  expect(btn("Save line").disabled).toBe(true);
  const form=btn("Save line").closest("form")!;fireEvent.change(within(form).getByLabelText("Correction reason"),{target:{value:"EXTRACTION_ERROR"}});
  fireEvent.click(btn("Save line"));await waitFor(()=>expect(fetcher).toHaveBeenCalledTimes(1));
  expect(JSON.parse(fetcher.mock.calls[0][1]?.body as string)).toEqual({reason_code:"EXTRACTION_ERROR",amount_text:"000123.4500"});
});
it("shows the rejected RFQ edit and offers .eml only after approval",async()=>{
  const r=parseRfq({rfq_id:"r",reference_code:"ABC",carrier:"Carrier",recipient_email:"rates@example.com",status:"DRAFT",subject:"ABC",body:"ABC",response_due_at:"2026-12-11"});
  vi.stubGlobal("fetch",vi.fn(async()=>json({detail:{status:"INVALID_REQUEST",error:"Keep the reference code in the subject."}},422)));
  const {rerender}=render(<DraftEditor rfq={r} refresh={()=>{}}/>);expect(screen.queryByText("Download .eml")).toBeNull();
  fireEvent.change(screen.getByLabelText("RFQ subject"),{target:{value:"Offer"}});fireEvent.click(btn("Save draft"));
  expect(await screen.findByText(/Keep the reference code/)).toBeTruthy();
  rerender(<DraftEditor key="approved" rfq={{...r,status:"APPROVED"}} refresh={()=>{}}/>);expect(btn("Download .eml")).toBeTruthy();
});

it("shows the operator workspace in Turkish when chosen and keeps logistics abbreviations",async()=>{
  localStorage.setItem("cargoai.operatorLanguage","tr");
  const fetcher=vi.fn(async()=>json({},403));vi.stubGlobal("fetch",fetcher);
  render(<OperatorWorkspace/>);
  expect(await screen.findByText("Operatör modu kapalı")).toBeTruthy();
  expect(screen.getByRole("heading",{name:"Taşıyıcı tedariki"})).toBeTruthy();
  expect(screen.getByText("Dahili operatör modu - taşıyıcı verilerini ve alış fiyatlarını gösterir")).toBeTruthy();
  fireEvent.click(screen.getByRole("button",{name:"EN"}));
  expect(screen.getByText("Operator mode is disabled")).toBeTruthy();
  expect(localStorage.getItem("cargoai.operatorLanguage")).toBe("en");
  localStorage.clear();
});
