const test = require("node:test");
const assert = require("node:assert/strict");
const { setImmediate: tick } = require("node:timers/promises");
const { Document } = require("./dom.cjs");
const { createViewer } = require("../../frontend/session-logs.js");

function setup() {
  const doc = new Document(), feed = doc.createElement("div"), status = doc.createElement("div"), scroller = doc.createElement("div");
  const sources = [], requests = [];
  class Source {
    constructor(url) { this.url = url; this.listeners = {}; this.closed = false; sources.push(this); }
    addEventListener(type, fn) { this.listeners[type] = fn; }
    close() { this.closed = true; }
    log(entry) { this.listeners.log({ data: JSON.stringify(entry) }); }
  }
  const fetchImpl = (url, options) => new Promise(resolve => requests.push({ url, options, respond: data => resolve({ ok: true, json: async () => ({ data }) }) }));
  const viewer = createViewer({ doc, feed, status, scroller, fetchImpl, EventSourceImpl: Source, getHeaders: () => ({"X-User-Id":"owner"}) });
  return { viewer, feed, status, scroller, sources, requests };
}
function event(session_id = "a", index = 1) { return { session_id, ts: `2026-11-28T12:00:${String(index % 60).padStart(2, "0")}.000Z`, level: "INFO", event: "job_sync.project_upserted", run_id: `run-${index}` }; }

test("waits for session, URL-encodes server filter, deduplicates snapshot/live and rejects foreign entries", async () => {
  const h = setup(); assert.equal(h.requests.length, 0); assert.equal(h.sources.length, 0);
  h.viewer.setSession("a /?&");
  assert.equal(h.sources[0].url, "/ai/dev/logs/stream?sessionId=a%20%2F%3F%26");
  assert.match(h.requests[0].url, /sessionId=a%20%2F%3F%26/);
  const entry = event("a /?&"); h.sources[0].log(entry); h.sources[0].log(event("other"));
  h.requests[0].respond([entry, event("other")]); await tick();
  assert.equal(h.viewer.getEntries().length, 1); assert.equal(h.feed.children.length, 1);
});

test("session switch, new chat and stale JSON/event completion never leak old entries", async () => {
  const h = setup(); h.viewer.setSession("a"); const old = h.sources[0];
  h.viewer.setSession("b"); assert.ok(old.closed);
  old.log(event("a")); h.requests[0].respond([event("a")]); await tick();
  assert.equal(h.viewer.getEntries().length, 0);
  h.sources[1].log(event("b")); assert.equal(h.viewer.getEntries().length, 1);
  h.viewer.setSession(null); h.sources[1].log(event("b"));
  assert.ok(h.sources[1].closed); assert.equal(h.viewer.getEntries().length, 0);
  assert.equal(h.sources.length, 2);
});

test("close/pause/disable/dispose abort fetch and keep at most one stream; error uses native reconnect", async () => {
  const h = setup(); h.viewer.setSession("a"); h.viewer.setSession("a"); assert.equal(h.sources.length, 1);
  h.sources[0].onerror(); assert.match(h.status.textContent, /kết nối lại/i); assert.equal(h.sources.length, 1);
  h.sources[0].onopen(); assert.match(h.status.textContent, /đang theo dõi/i);
  h.viewer.setPaused(true); assert.ok(h.sources[0].closed); assert.ok(h.requests[0].options.signal.aborted);
  h.viewer.setPaused(false); h.viewer.setOpen(false); assert.ok(h.sources[1].closed);
  h.viewer.setOpen(true); h.viewer.setEnabled(false); assert.ok(h.sources[2].closed);
  h.viewer.setEnabled(true); assert.equal(h.sources.filter(s => !s.closed).length, 1);
  h.viewer.dispose(); h.sources.at(-1).log(event()); h.viewer.setOpen(true);
  assert.ok(h.sources.every(s => s.closed)); assert.equal(h.viewer.getEntries().length, 0);
});

test("clear only local view, invalidates late snapshot and does not DELETE or immediately reload history", async () => {
  const h = setup(); h.viewer.setSession("a"); h.sources[0].log(event()); h.viewer.clear();
  h.requests[0].respond([event()]); await tick();
  assert.equal(h.viewer.getEntries().length, 0); assert.equal(h.requests.length, 1);
  h.sources.at(-1).log(event("a", 2)); assert.equal(h.viewer.getEntries().length, 1);
  assert.ok(h.requests.every(r => !r.options.method || r.options.method === "GET"));
});

test("bounds DOM/storage to 1000 and keeps JSON details/scroll position while reading", () => {
  const h = setup(); h.viewer.setSession("a");
  h.sources[0].log(event()); const first = h.feed.children[0]; first.open = true;
  h.scroller.scrollHeight = 2000; h.scroller.scrollTop = 10;
  h.sources[0].log(event("a", 2)); assert.equal(h.scroller.scrollTop, 10); assert.equal(h.feed.children[0], first); assert.ok(first.open);
  for (let i = 3; i <= 1005; i++) h.sources[0].log(event("a", i));
  assert.equal(h.viewer.getEntries().length, 1000); assert.equal(h.feed.children.length, 1000);
});

test("log values remain text; details allow only safe metadata and do not invent absent counters", () => {
  const h = setup(); h.viewer.setSession("a");
  h.sources[0].log({ ...event(), level: "ERROR", event: '<img src=x onerror="boom()">', tokens_in: 12, latency_ms: 40, revision_after: 3, authorization: "SECRET_HEADER", api_key: "SECRET_KEY", prompt: "SECRET_PROMPT", exception: "SECRET_EXCEPTION" });
  assert.ok(h.feed.textContent.includes('<img src=x onerror="boom()">'));
  assert.ok(h.feed.textContent.includes("run-1")); assert.ok(h.feed.textContent.includes("40"));
  assert.ok(!h.feed.textContent.includes("SECRET_")); assert.ok(!h.feed.textContent.includes("tokens_out"));
  assert.equal(h.feed.querySelectorAll(".badge-error").length, 1);
});

test("native reconnect backfills only current session; malformed/errors do not add connections or crash", async () => {
  const h = setup(); h.viewer.setSession("a");
  const stream = h.sources[0]; stream.onopen(); stream.onerror(); stream.onopen();
  assert.equal(h.sources.length,1);assert.equal(h.requests.length,2);
  assert.ok(h.requests[0].options.signal.aborted);
  h.requests[0].respond([event("a",1)]);h.requests[1].respond([event("a",2)]);await tick();
  assert.equal(h.viewer.getEntries().length,1);assert.equal(h.viewer.getEntries()[0].run_id,"run-2");
  stream.listeners.log({data:"invalid JSON"});
  assert.equal(h.viewer.getEntries().length,1);
});

test("generic failed event is highlighted while retaining its actual INFO level", () => {
  const h=setup();h.viewer.setSession("a");
  h.sources[0].log({...event(),event:"job_sync.producer_error",error_type:"SyntheticError"});
  assert.equal(h.feed.querySelectorAll(".log-error").length,1);
  assert.ok(h.feed.textContent.includes("INFO"));
});

test("filters definite UC5 initial snapshots before display/stats, preserving nonUC5 and unclassified logs",async()=>{
  const h=setup();h.viewer.setSession("a");
  const sample=[
    {...event(),event:"run.end",run_id:"linked",tokens_in:9000}, // Comes before the identifying marker.
    {...event(),event:"uc5_v2.trace.event",run_id:"linked",trace_seq:1},
    {...event(),event:"chat.route_selected",run_id:"route",intent:"uc5"},
    {...event(),event:"job_sync.producer_returned",run_id:"send",use_case:"uc5_v2"},
    {...event(),event:"uc5.tool.failed",run_id:"old-v1",level:"ERROR"},
    {...event(),event:"unclassified.progress",run_id:"unknown"},
    {...event(),event:"multi_agent.coordinator.start",run_id:"uc4"},
    {...event(),event:"uc50.status",run_id:"neighbor"},
  ];
  h.requests[0].respond(sample);await tick();
  assert.deepEqual(h.viewer.getEntries().map(e=>e.run_id).sort(),["neighbor","uc4","unknown"]);
  assert.ok(!h.feed.textContent.includes("9000"));
  assert.ok(h.feed.textContent.includes("unclassified.progress"));
  assert.ok(h.requests.every(r=>!r.url.includes("uc5-traces")));
});

for(const [metadata,hidden] of [
  [{event:"generic.failed",level:"ERROR",error_code:"UC5_V2_CONFLICT"},true],
  [{event:"generic.status",workflow:"project_draft_v2"},true],
  [{event:"generic.status",use_case:"uc5"},true],
  [{event:"generic.failed",level:"ERROR",error_code:"OTHER_FAILURE"},false],
  [{event:"generic.status",use_case:"uc4"},false],
]) test("structured metadata filter preserves unrelated logs: "+JSON.stringify(metadata),()=>{
  const h=setup();h.viewer.setSession("a");h.sources[0].log({...event(),...metadata});
  assert.equal(h.viewer.getEntries().length,hidden?0:1);
});

test("live and reconnect filtering removes positively correlated UC5 entries without blanketing unknown logs",async()=>{
  const h=setup();h.viewer.setSession("a");
  h.sources[0].log({...event(),event:"run.end",run_id:"late",tokens_in:1234});
  h.sources[0].log({...event(),event:"generic.progress",run_id:"keep"});
  h.sources[0].log({...event(),event:"uc5_v2.turn.started",run_id:"late"});
  assert.deepEqual(h.viewer.getEntries().map(e=>e.run_id),["keep"]);
  h.sources[0].log({...event(),event:"generic.finished",correlation_id:"late",run_id:"child"});
  assert.equal(h.viewer.getEntries().length,1);
  const source=h.sources[0];source.onopen();source.onerror();source.onopen();
  h.requests.at(-1).respond([{...event(),event:"generic.finished",run_id:"late"}, {...event(),event:"custom.info",run_id:"other"}]);await tick();
  assert.deepEqual(h.viewer.getEntries().map(e=>e.run_id).sort(),["keep","other"]);
  assert.ok(h.requests.every(r=>r.url.includes("sessionId=")&&!r.url.includes("uc5-traces")));
});

test("safeEntry preserves diagnostic fields while stripping sensitive fields", () => {
  const h = setup(); h.viewer.setSession("a");
  h.sources[0].log({
    ...event("a", 1),
    event: "tool.result",
    stage: "s4_retrieval",
    prev_stage: "s3_build_queries",
    prev_ms: 12,
    last_stage: "s4_retrieval",
    tool: "search_projects",
    ok: false,
    result_count: 5,
    result_bytes: 2048,
    cost_usd: 0.0012,
    cost_vnd: 30,
    steps: 4,
    prompt_chars: 1200,
    arg_keys: ["query", "limit"],
    reason: "client_disconnected",
    source: "cv",
    status: "FAILED",
    prompt: "SECRET_PROMPT",
    exception: "SECRET_TRACEBACK",
    api_key: "SECRET_KEY",
    authorization: "Bearer SECRET",
    message: "SECRET_MESSAGE",
    arguments: { token: "SECRET" },
  });
  const entry = h.viewer.getEntries()[0];
  assert.equal(entry.stage, "s4_retrieval");
  assert.equal(entry.prev_stage, "s3_build_queries");
  assert.equal(entry.prev_ms, 12);
  assert.equal(entry.last_stage, "s4_retrieval");
  assert.equal(entry.tool, "search_projects");
  assert.equal(entry.ok, false);
  assert.equal(entry.result_count, 5);
  assert.equal(entry.result_bytes, 2048);
  assert.equal(entry.cost_usd, 0.0012);
  assert.equal(entry.steps, 4);
  assert.equal(entry.prompt_chars, 1200);
  assert.deepEqual(entry.arg_keys, ["query", "limit"]);
  assert.equal(entry.reason, "client_disconnected");
  assert.equal(entry.source, "cv");
  assert.equal(entry.status, "FAILED");
  assert.equal(entry.prompt, undefined);
  assert.equal(entry.exception, undefined);
  assert.equal(entry.api_key, undefined);
  assert.equal(entry.authorization, undefined);
  assert.equal(entry.message, undefined);
  assert.equal(entry.arguments, undefined);
});

test("safeEntry preserves Phase 2 structured fields while recursively stripping forbidden keys", () => {
  const h = setup(); h.viewer.setSession("a");
  h.sources[0].log({
    ...event("a", 2),
    event: "job_match.queries_built",
    q0: "Backend Python FastAPI",
    lexical: "python fastapi docker",
    retrieval_mode: "hybrid_index",
    experience_level: "INTERMEDIATE",
    tool_call_id: "tc-1234",
    roles_n: 2,
    queries_n: 3,
    dense_queries_n: 3,
    dense_hits_n: 12,
    lex_hits_n: 5,
    pool_projects_n: 4,
    pool_jobs_n: 6,
    evaluated_jobs_n: 6,
    fitting_projects_n: 2,
    checked_n: 2,
    open_n: 2,
    exhausted: false,
    queries: ["q1", "q2"],
    skills: ["Python", "FastAPI"],
    target_roles: ["Backend Engineer"],
    role_titles: ["Senior Dev"],
    rpc_keywords: ["Python"],
    open_projects: ["Project Alpha"],
    dropped_projects: ["Project Beta"],
    tool_args: { salary_type: "MONTHLY", token: "LEAK", nested: { employer: "LEAK_EMP", ok: true } },
    tool_output: { outcome: "OK", itemCount: 2, prompt: "LEAK_PROMPT" },
    rpc_args: { keyword: "AWS", api_key: "LEAK_API" },
    result_preview: { total: 2, projects: [{ id: "p1", title: "Cloud", employer: "LEAK_EMP", jobs: [{ id: "j1", title: "DevOps" }] }] },
    criteria: { salary_type: "MONTHLY" },
    candidates: [{ job_title: "DevOps", project_title: "Cloud", cv_text: "LEAK_CV" }],
    ranked_jobs: [{ job_title: "DevOps", score: 78, fits: true, secret: "LEAK_SECRET" }],
  });
  const entry = h.viewer.getEntries()[0];
  assert.equal(entry.q0, "Backend Python FastAPI");
  assert.equal(entry.exhausted, false);
  assert.equal(entry.queries_n, 3);
  assert.deepEqual(entry.queries, ["q1", "q2"]);
  assert.deepEqual(entry.skills, ["Python", "FastAPI"]);
  assert.deepEqual(entry.open_projects, ["Project Alpha"]);
  assert.equal(entry.tool_args.salary_type, "MONTHLY");
  assert.equal(entry.tool_args.nested.ok, true);
  assert.equal(entry.tool_args.token, undefined);
  assert.equal(entry.tool_args.nested.employer, undefined);
  assert.equal(entry.tool_output.outcome, "OK");
  assert.equal(entry.tool_output.prompt, undefined);
  assert.equal(entry.rpc_args.keyword, "AWS");
  assert.equal(entry.rpc_args.api_key, undefined);
  assert.equal(entry.result_preview.projects[0].title, "Cloud");
  assert.equal(entry.result_preview.projects[0].employer, undefined);
  assert.equal(entry.candidates[0].cv_text, undefined);
  assert.equal(entry.ranked_jobs[0].score, 78);
  assert.equal(entry.ranked_jobs[0].secret, undefined);
});

test("safeEntry preserves Phase 3 decision/IO fields while still blocking prompt and forbidden keys", () => {
  const h = setup(); h.viewer.setSession("a");
  h.sources[0].log({
    ...event("a", 3),
    event: "llm.request",
    actor: "LLM",
    why: "Invoke skill for project",
    skill_name: "match-skills",
    target_label: "Hospital Booking",
    output_schema: "SkillMatchResult",
    decision: "structured_output: SkillMatchResult",
    cv_source: "pre_cleaned_attachment",
    formula: "S = 0.60*r + 0.30*c + 0.10*e",
    skipped_stage: "s7_search_agent",
    cv_chars: 1850,
    pairs_n: 25,
    attachments_n: 1,
    has_attachments: true,
    llm_ok_n: 5,
    fallback_n: 0,
    matched_sections: ["experience", "skills"],
    available_tools: ["match_jobs_for_cv"],
    removed_pii: { email: 1, phone: 1 },
    input_summary: { project_title: "Hospital Booking", token: "LEAK_TOK" },
    output_summary: { exact_n: 3, prompt: "LEAK_PROMPT_INNER" },
    top_rerank: [{ job_title: "Backend", r: 0.85 }],
    project_results: [{ project_title: "Hospital Booking", coverage: 0.75 }],
    assessments: [{ job_title: "Backend", mode: "llm", summary: "Good fit" }],
    prompt: "SECRET_RAW_PROMPT",
    prompt_preview: "Safe masked prompt preview",
    output_preview: { status: "ok", employer: "LEAK_EMP" },
  });
  const entry = h.viewer.getEntries()[0];
  assert.equal(entry.actor, "LLM");
  assert.equal(entry.why, "Invoke skill for project");
  assert.equal(entry.skill_name, "match-skills");
  assert.equal(entry.target_label, "Hospital Booking");
  assert.equal(entry.decision, "structured_output: SkillMatchResult");
  assert.equal(entry.cv_chars, 1850);
  assert.equal(entry.has_attachments, true);
  assert.deepEqual(entry.matched_sections, ["experience", "skills"]);
  assert.deepEqual(entry.available_tools, ["match_jobs_for_cv"]);
  assert.deepEqual(entry.removed_pii, { email: 1, phone: 1 });
  assert.equal(entry.input_summary.token, undefined);
  assert.equal(entry.output_summary.prompt, undefined);
  assert.equal(entry.prompt, undefined);
  assert.equal(entry.prompt_preview, "Safe masked prompt preview");
  assert.equal(entry.output_preview.status, "ok");
  assert.equal(entry.output_preview.employer, undefined);
});
