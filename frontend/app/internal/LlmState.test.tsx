// @vitest-environment jsdom
import {act,cleanup,render,screen,waitFor} from "@testing-library/react";
import {afterEach,expect,it,vi} from "vitest";
import {LlmOffNotice,LlmStateProvider,useLlm} from "./LlmState";
import {LanguageProvider} from "../../lib/i18n";

const json=(d:unknown,status=200)=>new Response(JSON.stringify(d),{status});
const BANNER="AI features are off for this company. No content is sent to an AI service. A company administrator can ask CargoAI to turn them on.";
afterEach(()=>{cleanup();vi.unstubAllGlobals();localStorage.clear();});

let refresh=()=>{};
function Probe(){const llm=useLlm();refresh=llm.refresh;return <output aria-label="llm">{llm.state}</output>;}
const state=()=>screen.getByLabelText("llm").textContent;
function renderState(active=true){
  return render(<LanguageProvider><LlmStateProvider active={active}><Probe/><LlmOffNotice/></LlmStateProvider></LanguageProvider>);
}

it("reports loading, then on, and asks only the read-only settings endpoint",async()=>{
  let finish!:(r:Response)=>void;
  const fetcher=vi.fn((_url:string,_init?:RequestInit)=>new Promise<Response>(resolve=>{finish=resolve;}));vi.stubGlobal("fetch",fetcher);
  renderState();
  expect(state()).toBe("loading");
  expect(screen.queryByText(BANNER)).toBeNull();
  await act(async()=>{finish(json({enabled:true,changed_at:"2026-12-12T10:00:00+00:00",consent_version:"llm-consent-v1"}));});
  expect(state()).toBe("on");
  expect(screen.queryByText(BANNER)).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(fetcher.mock.calls[0][0]).toMatch(/\/internal\/sourcing\/settings\/llm$/);
  expect(fetcher.mock.calls[0][1]).toMatchObject({credentials:"include"});
});

it.each([
  ["disabled", async()=>json({enabled:false,changed_at:null,consent_version:null})],
  ["a network failure", async()=>{throw new TypeError("network down");}],
  ["a server error", async()=>json({detail:"boom"},500)],
  ["operator mode disabled (403)", async()=>json({},403)],
  ["a string flag", async()=>json({enabled:"true",changed_at:null,consent_version:null})],
  ["a missing flag", async()=>json({changed_at:null,consent_version:null})],
  ["a non-object body", async()=>json([true])],
])("fails closed to off on %s and shows the banner",async(_name,answer)=>{
  vi.stubGlobal("fetch",vi.fn(answer));
  renderState();
  await waitFor(()=>expect(state()).toBe("off"));
  expect(screen.getByRole("note").textContent).toBe(BANNER);
});

it("follows the login redirect on 401 and stays off",async()=>{
  const assign=vi.fn();
  vi.stubGlobal("location",{...window.location,pathname:"/internal/sourcing",search:"",assign});
  vi.stubGlobal("fetch",vi.fn(async()=>json({detail:{status:"LOGIN_REQUIRED"}},401)));
  renderState();
  await waitFor(()=>expect(state()).toBe("off"));
  expect(assign).toHaveBeenCalledWith("/login?next=%2Finternal%2Fsourcing");
});

it("shows the banner in Turkish from the single dictionary",async()=>{
  localStorage.setItem("cargoai.operatorLanguage","tr");
  vi.stubGlobal("fetch",vi.fn(async()=>json({enabled:false,changed_at:null,consent_version:null})));
  renderState();
  expect((await screen.findByRole("note")).textContent).toMatch(/^Bu şirket için yapay zekâ özellikleri kapalı\./);
});

it("waits while inactive and refetches on refresh",async()=>{
  const fetcher=vi.fn(async()=>json({enabled:true,changed_at:null,consent_version:"llm-consent-v1"}));vi.stubGlobal("fetch",fetcher);
  const {rerender}=renderState(false);
  expect(state()).toBe("loading");
  expect(fetcher).not.toHaveBeenCalled();
  rerender(<LanguageProvider><LlmStateProvider active><Probe/><LlmOffNotice/></LlmStateProvider></LanguageProvider>);
  await waitFor(()=>expect(state()).toBe("on"));
  fetcher.mockResolvedValueOnce(json({enabled:false,changed_at:null,consent_version:null}));
  act(()=>refresh());
  expect(state()).toBe("loading");
  await waitFor(()=>expect(state()).toBe("off"));
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("counts as off outside a provider",()=>{
  render(<Probe/>);
  expect(state()).toBe("off");
});
