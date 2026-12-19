const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { setImmediate: tick } = require("node:timers/promises");
const { Document } = require("./dom.cjs");
const root = path.join(__dirname, "../..");

async function loadUI(sessions = [], chatResponse = null, responses = {}) {
  const doc = new Document(), requests = [], sources = [], lifecycle = {};
  const html = fs.readFileSync(path.join(root, "frontend/index.html"), "utf8");
  for (const m of html.matchAll(/<(\w+)[^>]*\bid="([^"]+)"/g)) {
    assert.ok(!doc.ids.has(m[2]), "duplicate actual HTML id: " + m[2]);
    doc.ids.set(m[2], doc.createElement(m[1]));
  }
  class Source {
    constructor(url) { this.url = url; this.listeners = {}; sources.push(this); }
    addEventListener(t, fn) { this.listeners[t] = fn; }
    close() { this.closed = true; }
  }
  const fetch = async (url, options) => {
    requests.push({ url, options });
    if (url === "/ai/chat/messages?stream=true" && chatResponse) return await chatResponse;
    if (Object.hasOwn(responses, url)) return {ok:true,json:async()=>({data:await responses[url]})};
    return { ok: true, json: async () => ({ data: url.startsWith("/ai/chat/sessions?") ? await sessions : [] }) };
  };
  const ctx = { document: doc, fetch, EventSource: Source, AbortController, FormData, TextDecoder, console, Date,
    localStorage: { getItem() { return null; }, setItem() {} },
    window: { addEventListener(t, fn) { lifecycle[t] = fn; } }, confirm:()=>true, alert:()=>{}, setTimeout, clearTimeout };
  vm.createContext(ctx);
  const modulePath = path.join(root,"frontend/session-logs.js");
  if (fs.existsSync(modulePath)) vm.runInContext(fs.readFileSync(modulePath,"utf8"),ctx);
  vm.runInContext(fs.readFileSync(path.join(root,"frontend/app.js"),"utf8"),ctx);
  await tick();
  return { doc, requests, sources, lifecycle };
}

function chatMeta(sessionId) {
  let sent = false;
  return { ok: true, body: { getReader: () => ({ read: async () => {
    if (sent) return {done:true};
    sent = true;
    return {done:false,value:new TextEncoder().encode(`event: meta\ndata: ${JSON.stringify({sessionId})}\n\n`)};
  } }) } };
}
function submit(h) {
  h.doc.getElementById("message-input").value = "Synthetic new chat";
  h.doc.getElementById("files-input").files = [];
  return h.doc.getElementById("chat-form").listeners.submit[0]({preventDefault(){}});
}

test("actual UI has no global log fetch/stream before a chat exists", async () => {
  const h = await loadUI();
  assert.equal(h.requests.filter(r => r.url.startsWith("/ai/dev/logs")).length, 0);
  assert.equal(h.sources.length, 0);
});

test("actual session/new/user/panel controls drive one session-only viewer", async () => {
  const h = await loadUI([{ id:"a",title:"A" },{ id:"b",title:"B" }]);
  assert.equal(h.sources[0].url,"/ai/dev/logs/stream?sessionId=a");
  h.doc.getElementById("session-list").children[1].click(); await tick();
  assert.ok(h.sources[0].closed); assert.equal(h.sources[1].url,"/ai/dev/logs/stream?sessionId=b");
  h.doc.getElementById("toggle-panel-btn").click(); assert.ok(h.sources[1].closed);
  h.doc.getElementById("toggle-panel-btn").click(); assert.equal(h.sources.filter(s=>!s.closed).length,1);
  h.doc.getElementById("new-chat-btn").click(); assert.ok(h.sources.every(s=>s.closed));
  h.doc.getElementById("session-list").children[0].click(); await tick();
  h.doc.getElementById("user-id-input").dispatchEvent({type:"change"});
  assert.ok(h.sources.every(s=>s.closed));
  assert.ok(h.requests.filter(r=>r.url.startsWith("/ai/dev/logs")).every(r=>r.url.includes("sessionId=")));
});

test("a late initial session list cannot reopen old logs after explicit New chat", async () => {
  let finish;
  const h = await loadUI(new Promise(resolve => { finish = resolve; }));
  h.doc.getElementById("new-chat-btn").click();
  finish([{id:"old",title:"Old"}]); await tick();
  assert.equal(h.sources.length,0);
});

test("new chat attaches its log viewer only once the chat SSE supplies a session", async () => {
  const h = await loadUI([], chatMeta("new / session"));
  await submit(h);
  assert.equal(h.sources.length,1);
  assert.equal(h.sources[0].url,"/ai/dev/logs/stream?sessionId=new%20%2F%20session");
  assert.ok(h.requests.some(r=>r.url==="/ai/dev/logs?limit=1000&sessionId=new%20%2F%20session"));
});

test("late chat meta cannot reopen the previous user's log viewer after an owner switch", async () => {
  let finish;
  const h = await loadUI([],new Promise(resolve=>{finish=resolve;}));
  const pending = submit(h);
  h.doc.getElementById("user-id-input").value="another-owner";
  h.doc.getElementById("user-id-input").dispatchEvent({type:"change"});
  finish(chatMeta("old-owner-session")); await pending;
  assert.equal(h.sources.length,0);
  assert.ok(!h.requests.some(r=>r.url.includes("sessionId=old-owner-session")));
});

test("actual watch/pause/clear and page lifecycle stop subscriptions without modifying server logs", async () => {
  const h = await loadUI([{id:"a",title:"A"}]);
  const watch=h.doc.getElementById("log-watch-input");
  watch.checked=false;watch.dispatchEvent({type:"change"}); assert.ok(h.sources.at(-1).closed);
  watch.checked=true;watch.dispatchEvent({type:"change"});
  const pause=h.doc.getElementById("log-pause-btn");pause.click();assert.ok(h.sources.at(-1).closed);
  pause.click(); assert.equal(h.sources.filter(s=>!s.closed).length,1);
  h.doc.getElementById("log-clear-btn").click();assert.equal(h.sources.filter(s=>!s.closed).length,1);
  h.lifecycle.pagehide({persisted:true});assert.ok(h.sources.every(s=>s.closed));
  h.lifecycle.pageshow();assert.equal(h.sources.filter(s=>!s.closed).length,1);
  h.lifecycle.pagehide({persisted:false});assert.ok(h.sources.every(s=>s.closed));
  assert.ok(h.requests.every(r=>!r.options?.method));
});

test("Activity/Raw tabs preserve UC4 while definite UC5 data has no UI or private API fetch", async () => {
  const h=await loadUI([{id:"a",title:"A"}]), source=h.sources[0];
  const emit=e=>source.listeners.log({data:JSON.stringify({session_id:"a",ts:"2026-11-29T12:00:00Z",level:"INFO",...e})});
  emit({event:"multi_agent.coordinator.aggregated",ranked_n:7,run_id:"uc4"});
  emit({event:"multi_agent.matcher.profile",skills_n:6,run_id:"uc4"});
  emit({event:"run.end",tokens_in:12,run_id:"uc4"});
  emit({event:"uc5_v2.trace.event",run_id:"uc5",trace_seq:1,trace_event:"input.received"});
  const feed=h.doc.getElementById("trace-feed");
  assert.ok(feed.querySelector(".trace-coordinator"));
  assert.match(feed.textContent,/Aggregated 7 ranked items/);
  assert.match(feed.textContent,/6 skills/);
  assert.equal(feed.querySelector(".trace-run"),null);
  assert.equal(h.doc.getElementById("trace-runs-btn"),null);
  assert.ok(!h.doc.getElementById("log-panel-title").textContent.includes("UC5"));
  h.doc.getElementById("tab-raw-btn").click();
  assert.equal(h.doc.getElementById("trace-view").style.display,"none");
  assert.notEqual(h.doc.getElementById("raw-log-view").style.display,"none");
  const raw=h.doc.getElementById("log-table-body");
  assert.match(raw.textContent,/multi_agent.coordinator.aggregated/);
  assert.ok(!raw.textContent.includes("uc5_v2.trace.event"));
  assert.match(raw.textContent,/12\/—/); // Missing counters stay unknown, not fabricated zero.
  assert.equal(h.doc.getElementById("stat-tokens-out").textContent,"—");
  h.doc.getElementById("tab-trace-btn").click();
  assert.equal(h.doc.getElementById("raw-log-view").style.display,"none");
  assert.equal(h.sources.filter(s=>!s.closed).length,1);
  emit({event:"run.end",run_id:"uc5-model",use_case:"uc5_v2",tokens_in:9000,tokens_out:9000});
  emit({event:"generic.error",run_id:"uc5",level:"ERROR"});
  emit({event:"custom.progress",run_id:"unclassified"});
  assert.equal(h.doc.getElementById("stat-tokens-in").textContent,"12");
  assert.ok(!raw.textContent.includes("generic.error"));
  assert.match(raw.textContent,/custom.progress/); // No blanket suppression of generic metadata.
  assert.ok(h.requests.every(r=>!r.url.includes("uc5-traces")));
  h.doc.getElementById("log-clear-btn").click();assert.equal(raw.children.length,0);
});

test("merged page keeps main CV suggestion cards, attachments controls and one memory-clear listener",async()=>{
  const payload={sessionId:"a",targetRole:"Engineer",suggestions:[{id:"s1",section:"Experience",target_original_text:"Old",suggested_revised_text:"Improved",reason:"Synthetic reason"}]};
  const text="Advice\n<!-- CV_SUGGESTIONS_START "+JSON.stringify(payload)+" CV_SUGGESTIONS_END -->";
  const h=await loadUI([{id:"a",title:"A"}],null,{"/ai/chat/sessions/a/messages?limit=100":[{role:"assistant",displayText:text,status:"complete"}]});
  assert.ok(h.doc.getElementById("chat-messages").querySelector(".cv-suggestions-container"));
  assert.equal(h.doc.getElementById("attach-btn").listeners.click.length,1);
  const clear=h.doc.getElementById("clear-memory-btn");assert.equal(clear.listeners.click.length,1);
  clear.click();await tick();
  assert.equal(h.requests.filter(r=>r.url==="/ai/chat/memory"&&r.options.method==="DELETE").length,1);
});

test("late message history from a previous session cannot render into the newly selected chat",async()=>{
  let finish;
  const pending=new Promise(r=>{finish=r;});
  const h=await loadUI([{id:"a",title:"A"},{id:"b",title:"B"}],null,{"/ai/chat/sessions/a/messages?limit=100":pending});
  h.doc.getElementById("session-list").children[1].click();await tick();
  finish([{role:"assistant",displayText:"OLD_SESSION_PRIVATE",status:"complete"}]);await tick();
  assert.equal(h.doc.getElementById("chat-messages").querySelectorAll(".message-card").length,0);
  assert.ok(h.sources[0].closed);
});

test("owner switch clears old chat and late streaming content cannot attach to the new owner",async()=>{
  let finish;
  const h=await loadUI([],new Promise(r=>{finish=r;}));
  const pending=submit(h);
  h.doc.getElementById("user-id-input").value="new-owner";
  h.doc.getElementById("user-id-input").dispatchEvent({type:"change"});
  finish(chatMeta("old-owner-session"));await pending;
  assert.equal(h.doc.getElementById("chat-messages").querySelectorAll(".message-card").length,0);
  assert.equal(h.sources.length,0);
});

test("late state/memory snapshot cannot overwrite a newer session's widget",async()=>{
  let finish;
  const h=await loadUI([{id:"a"},{id:"b"}],null,{"/ai/dev/state/a":new Promise(r=>{finish=r;})});
  h.doc.getElementById("session-list").children[1].click();await tick();
  finish({latest_checkpoint:{stage:"OLD_STAGE"},active_user_memory:[{category:"x",key:"old",value:"OLD_MEMORY"}]});await tick();
  assert.notEqual(h.doc.getElementById("state-stage-badge").textContent,"OLD_STAGE");
  assert.equal(h.doc.getElementById("state-memory-items").querySelectorAll(".memory-pill").length,0);
});

test("Activity Trace and Raw Logs display stage, RPC tool, and interrupted warning details", async () => {
  const h = await loadUI([{ id: "a", title: "A" }]);
  const src = h.sources[0];
  const sendLog = e => src.listeners.log({ data: JSON.stringify(e) });
  sendLog({
    ts: "2026-12-19T10:00:01.000Z",
    level: "INFO",
    event: "job_match.stage",
    session_id: "a",
    run_id: "r1",
    stage: "s2_profile",
    prev_stage: "s0a_precheck",
    prev_ms: 45,
  });
  sendLog({
    ts: "2026-12-19T10:00:02.000Z",
    level: "INFO",
    event: "tool.result",
    session_id: "a",
    run_id: "r1",
    tool: "search_projects",
    ok: true,
    result_count: 10,
    ms: 120,
    status_code: 200,
  });
  sendLog({
    ts: "2026-12-19T10:00:03.000Z",
    level: "WARNING",
    event: "run.interrupted",
    session_id: "a",
    run_id: "r1",
    reason: "client_disconnected",
    last_stage: "s2_profile",
    steps: 3,
    ms: 5200,
    tokens_in: 100,
    tokens_out: 20,
  });
  const traceText = h.doc.getElementById("trace-feed").textContent;
  assert.ok(traceText.includes("s2_profile"));
  assert.ok(traceText.includes("prev (s0a_precheck): 45ms"));
  assert.ok(traceText.includes("search_projects"));
  assert.ok(traceText.includes("10 results"));
  assert.ok(traceText.includes("Run interrupted (5200ms)"));
  assert.ok(traceText.includes("client_disconnected"));
  assert.ok(traceText.includes("last_stage: s2_profile"));
  const rawText = h.doc.getElementById("log-table-body").textContent;
  assert.ok(rawText.includes("s2_profile"));
  assert.ok(rawText.includes("search_projects"));
  assert.ok(rawText.includes("client_disconnected"));
  assert.equal(h.doc.getElementById("stat-tokens-in").textContent, "100");
  assert.equal(h.doc.getElementById("stat-tokens-out").textContent, "20");
});

test("Activity Trace and Raw Logs render Phase 2 tool args, RPC previews, queries, retrieval, scores, and freshness", async () => {
  const h = await loadUI([{ id: "a", title: "A" }]);
  const src = h.sources[0];
  const emit = e => src.listeners.log({ data: JSON.stringify({ session_id: "a", level: "INFO", ...e }) });
  emit({ ts: "2026-12-19T10:01:01.000Z", event: "agent.tool_call", tool_name: "match_jobs_for_cv", tool_args: { salary_type: "MONTHLY", lang: "vi" } });
  emit({ ts: "2026-12-19T10:01:02.000Z", event: "job_match.profile_extracted", skills_n: 9, experience_level: "INTERMEDIATE", target_roles: ["Cloud Engineer"], skills: ["AWS", "Docker", "Kubernetes"] });
  emit({ ts: "2026-12-19T10:01:03.000Z", event: "job_match.queries_built", queries_n: 3, q0: "Cloud Engineer AWS Docker", criteria: { salary_type: "MONTHLY" } });
  emit({ ts: "2026-12-19T10:01:04.000Z", event: "tool.call", tool: "core.project.search", rpc_args: { keyword: "AWS" }, arg_keys: ["keyword"] });
  emit({ ts: "2026-12-19T10:01:05.000Z", event: "tool.result", tool: "core.project.search", ok: true, ms: 85, result_count: 2, status_code: 200, result_preview: { total: 2, projects: [{ id: "p1", title: "Di chuyển hệ thống lên AWS", jobs: [{ id: "j1", title: "DevOps" }, { id: "j2", title: "SRE" }] }] } });
  emit({ ts: "2026-12-19T10:01:06.000Z", event: "job_match.retrieved", retrieval_mode: "core_rpc_fallback", pool_jobs_n: 2, pool_projects_n: 1, rpc_keywords: ["AWS", "Docker"], candidates: [{ job_title: "Cloud/DevOps" }] });
  emit({ ts: "2026-12-19T10:01:07.000Z", event: "job_match.scored", evaluated_jobs_n: 3, fitting_projects_n: 2, ranked_jobs: [{ job_title: "Cloud/DevOps", score: 78, fits: true }, { job_title: "Data Engineer", score: 58, fits: true }, { job_title: "Node.js", score: 31, fits: false }] });
  emit({ ts: "2026-12-19T10:01:08.000Z", event: "job_match.freshness_checked", open_n: 1, checked_n: 2, open_projects: ["Di chuyển hệ thống lên AWS"], dropped_projects: ["Closed Project"] });
  emit({ ts: "2026-12-19T10:01:09.000Z", event: "agent.tool_result", tool_name: "match_jobs_for_cv", ok: true, ms: 1200, tool_output: { outcome: "OK", itemCount: 1 } });

  const traceText = h.doc.getElementById("trace-feed").textContent;
  assert.ok(traceText.includes("Agent tool call → match_jobs_for_cv"));
  assert.ok(traceText.includes('salary_type="MONTHLY"'));
  assert.ok(traceText.includes("Profile extracted (9 skills · INTERMEDIATE)"));
  assert.ok(traceText.includes("Built 3 search queries"));
  assert.ok(traceText.includes('q0: "Cloud Engineer AWS Docker"'));
  assert.ok(traceText.includes('keyword="AWS"'));
  assert.ok(traceText.includes("Di chuyển hệ thống lên AWS (2 jobs)"));
  assert.ok(traceText.includes("keywords: [AWS, Docker]"));
  assert.ok(traceText.includes("#1 Cloud/DevOps (78% ✓)"));
  assert.ok(traceText.includes("#3 Node.js (31% ✗)"));
  assert.ok(traceText.includes("Freshness verified: 1/2 open"));
  assert.ok(traceText.includes("dropped: Closed Project"));
  assert.ok(traceText.includes("outcome: OK · 1 items"));

  const rawText = h.doc.getElementById("log-table-body").textContent;
  assert.ok(rawText.includes('keyword="AWS"'));
  assert.ok(rawText.includes('q0:"Cloud Engineer AWS Docker"'));
  assert.ok(rawText.includes("#1 Cloud/DevOps (78%)"));
});

test("Phase 3 Activity Trace renders actor pills, why, formula details, stepper, subrun toggle, live progress, and pure-DOM Markdown", async () => {
  const sseBody =
    'event: meta\ndata: {"sessionId":"p3"}\n\n' +
    'event: progress\ndata: {"stage":"s5b_skill_match"}\n\n' +
    'event: delta\ndata: {"text":"### Kết quả\\n\\n#### 1. Backend Dev (84%)\\n- **Kỹ năng:** Python, FastAPI"}\n\n' +
    'event: done\ndata: {"model":"glm-4.5-air","usage":{"tokensIn":100,"tokensOut":20}}\n\n';
  let sent = false;
  const streamRes = {
    ok: true,
    body: {
      getReader: () => ({
        read: async () => {
          if (sent) return { done: true };
          sent = true;
          return { done: false, value: new TextEncoder().encode(sseBody) };
        },
      }),
    },
  };
  const h = await loadUI([{ id: "p3", title: "Tìm cho mình công việc phù hợp với CV này ngay bây giờ nhé" }], streamRes);
  const src = h.sources[0];
  const emit = e => src.listeners.log({ data: JSON.stringify({ session_id: "p3", level: "INFO", ...e }) });
  emit({ ts: "2026-12-19T11:00:01.000Z", event: "chat.route_selected", actor: "CODE_GATE", intent: "general", source: "semantic", why: "Semantic intent router selected general chat agent" });
  emit({ ts: "2026-12-19T11:00:02.000Z", event: "job_match.cv_gated", actor: "PRIVACY_GATE", cv_chars: 1800, removed_pii: { email: 1, phone: 1 }, why: "0 raw PII sent" });
  emit({ ts: "2026-12-19T11:00:03.000Z", event: "job_match.stage", stage: "s5b_skill_match", actor: "LLM", why: "Run parallel skill matching" });
  emit({ ts: "2026-12-19T11:00:04.000Z", event: "llm.request", agent_role: "skill_match", skill_name: "match-skills", target_label: "Hospital Booking", model: "glm-4.5-air", output_schema: "SkillMatchResult", input_summary: { candidate_skills_n: 8 } });
  emit({ ts: "2026-12-19T11:00:05.000Z", event: "run.error", agent_role: "skill_match", error_type: "TimeoutError", level: "WARNING" });
  emit({ ts: "2026-12-19T11:00:06.000Z", event: "job_match.skill_match_summary", actor: "LLM", projects_n: 1, llm_ok_n: 1, fallback_n: 0, project_results: [{ project_title: "Hospital Booking", coverage: 0.75 }] });
  emit({ ts: "2026-12-19T11:00:07.000Z", event: "job_match.scored", actor: "CODE_GATE", formula: "S = 0.60*r + 0.30*c + 0.10*e (fit >= 45%)", evaluated_jobs_n: 2, fitting_projects_n: 1, ranked_jobs: [{ job_title: "Backend Dev", score: 84, fits: true, formula_detail: "60%×0.850 + 30%×0.750 + 10%×1.00 = 84% (≥45% FIT)" }] });
  emit({ ts: "2026-12-19T11:00:08.000Z", event: "job_match.stage_skipped", actor: "CODE_GATE", skipped_stage: "s7_search_agent", why: "Enough fitting projects" });
  emit({ ts: "2026-12-19T11:00:09.000Z", event: "job_match.end", status: "succeeded", outcome: "OK" });

  const feed = h.doc.getElementById("trace-feed");
  assert.ok(feed.textContent.includes("Route selected → general"));
  assert.ok(feed.textContent.includes("Why: Semantic intent router selected general chat agent"));
  assert.ok(feed.textContent.includes("CV Privacy Gate passed (1800 clean chars)"));
  assert.ok(feed.textContent.includes("Removed PII: email: 1, phone: 1"));
  assert.ok(feed.textContent.includes("Skill Matching Summary (1 projects · 1 LLM · 0 fallback)"));
  assert.ok(feed.textContent.includes("60%×0.850 + 30%×0.750 + 10%×1.00 = 84% (≥45% FIT)"));
  assert.ok(feed.textContent.includes("Skipped s7_search_agent"));

  // Only skill_match llm.request is marked as subrun-item; run.error and summary are NOT hidden
  const subrunItems = feed.querySelectorAll(".trace-subrun-item");
  assert.equal(subrunItems.length, 1);
  assert.ok(subrunItems[0].textContent.includes("Hospital Booking"));

  // Toggle button flips compact-subruns class
  const toggleBtn = h.doc.getElementById("toggle-subruns-btn");
  assert.ok(toggleBtn.textContent.includes("Hiện từng LLM call con (1)"));
  toggleBtn.click();
  assert.ok(toggleBtn.textContent.includes("Thu gọn LLM call con (1)"));
  assert.ok(!feed.classList.contains("compact-subruns"));

  // Stepper shows S7 skipped
  const stepper = h.doc.getElementById("pipeline-stepper");
  assert.equal(stepper.style.display, "flex");
  assert.ok(stepper.textContent.includes("S7"));
  assert.equal(stepper.querySelectorAll(".skipped").length, 1);

  // Sidebar title truncated cleanly at word boundary (not mid-word)
  const sideTitle = h.doc.getElementById("session-list").children[0].querySelector(".session-title").textContent;
  assert.ok(sideTitle.endsWith("…"));
  assert.ok(!sideTitle.includes("ngay b"));

  // Submit chat message and verify progress banner + pure-DOM Markdown
  await submit(h);
  const chatMsgs = h.doc.getElementById("chat-messages");
  assert.ok(chatMsgs.querySelector(".stream-stage-banner"));
  assert.equal(chatMsgs.querySelectorAll(".md-h3").length, 1);
  assert.equal(chatMsgs.querySelectorAll(".md-h4").length, 1);
  assert.equal(chatMsgs.querySelectorAll(".md-list").length, 1);
  assert.ok(!chatMsgs.textContent.includes("###"));
  assert.ok(!chatMsgs.textContent.includes("**"));
});
