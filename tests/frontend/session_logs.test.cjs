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
function event(session_id = "a", index = 1) { return { session_id, ts: `2026-11-28T12:00:${String(index % 60).padStart(2, "0")}.000Z`, level: "INFO", event: "uc5_v2.turn.started", run_id: `run-${index}` }; }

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

test("failed UC5 event is highlighted while retaining its actual INFO level", () => {
  const h=setup();h.viewer.setSession("a");
  h.sources[0].log({...event(),event:"uc5_v2.model.failed",error_type:"SyntheticError"});
  assert.equal(h.feed.querySelectorAll(".log-error").length,1);
  assert.ok(h.feed.textContent.includes("INFO"));
});

function traceMeta(seq=1) { return {...event(),event:"uc5_v2.trace.event",trace_seq:seq,trace_event:"step",trace_status:"observed"}; }
test("trace groups load owner-checked details and order by actual seq, with explicit partial status", async () => {
  const h=setup();h.viewer.setSession("a");
  h.sources[0].log(traceMeta(2));h.sources[0].log(traceMeta(1));h.sources[0].log(traceMeta(1));
  const group=h.feed.querySelector(".trace-run"); assert.ok(group);
  group.open=true;group.dispatchEvent({type:"toggle"});
  const req=h.requests.find(r=>r.url.startsWith("/ai/dev/uc5-traces/"));assert.ok(req);
  assert.equal(req.options.headers["X-User-Id"],"owner");assert.ok(!req.url.includes("owner"));
  req.respond({run_id:"run-1",session_id:"a",last_seq:2,status:"failed",capture_status:"partial",events:[
    {seq:2,event:"final.failed",status:"failed",payload:{error_type:"Synthetic"}},
    {seq:1,event:"input.received",payload:{received:'<img onerror="boom()">'}}],persisted:{status:"COMMITTED"}});
  await tick();
  const text=group.textContent;assert.match(text,/partial/);assert.match(text,/failed/);
  assert.ok(text.indexOf("input.received")<text.indexOf("final.failed"));
  assert.equal(JSON.parse(group.querySelector(".log-metadata").textContent).received,'<img onerror="boom()">');
  assert.equal(h.viewer.getEntries().length,2); // Stable run/seq identity, not JSON text/timestamp.
});

test("late owned trace detail is aborted and cannot render after session or owner switch", async () => {
  const h=setup();h.viewer.setSession("a");h.sources[0].log(traceMeta());
  const group=h.feed.querySelector(".trace-run");assert.ok(group);group.open=true;group.dispatchEvent({type:"toggle"});
  const req=h.requests.at(-1);h.viewer.setSession(null);assert.ok(req.options.signal.aborted);
  req.respond({run_id:"run-1",session_id:"a",events:[{seq:1,event:"input.received",payload:{received:"OLD_OWNER_CONTENT"}}]});await tick();
  assert.ok(!h.feed.textContent.includes("OLD_OWNER_CONTENT"));
});

test("owner-checked run index can recover a retained run whose metadata fell out of global feed", async () => {
  const h=setup();h.viewer.setSession("a");
  const pending=h.viewer.loadRuns();const req=h.requests.at(-1);
  assert.equal(req.url,"/ai/dev/uc5-traces?sessionId=a");assert.equal(req.options.headers["X-User-Id"],"owner");
  req.respond({runs:[{run_id:"retained",session_id:"a",last_seq:9,status:"completed",capture_status:"complete"}],retention:{durable:false}});
  await pending;assert.match(h.feed.textContent,/retained/);assert.match(h.feed.textContent,/chưa tải/i);
});

test("live detail refresh preserves an opened event node while the user reads above bottom", async () => {
  const h=setup();h.viewer.setSession("a");h.sources[0].log(traceMeta(1));
  const g=h.feed.querySelector(".trace-run");g.open=true;g.dispatchEvent({type:"toggle"});
  const fixture=events=>({run_id:"run-1",session_id:"a",last_seq:events.length,status:"running",capture_status:"complete",events,persisted:{status:"not_committed"}});
  const first={seq:1,event:"input.received",payload:{received:"Reading"}};
  h.requests.at(-1).respond(fixture([first]));await tick();
  const node=g.querySelector(".trace-step");node.open=true;h.scroller.scrollHeight=2000;h.scroller.scrollTop=10;
  h.sources[0].log(traceMeta(2));h.requests.at(-1).respond(fixture([first,{seq:2,event:"routing.resolved",payload:{}}]));await tick();
  assert.equal(g.querySelector(".trace-step"),node);assert.ok(node.open);assert.equal(h.scroller.scrollTop,10);
});
