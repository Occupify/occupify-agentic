const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { setImmediate: tick } = require("node:timers/promises");
const { Document } = require("./dom.cjs");
const root = path.join(__dirname, "../..");

async function loadUI(sessions = [], chatResponse = null) {
  const doc = new Document(), requests = [], sources = [], lifecycle = {};
  const html = fs.readFileSync(path.join(root, "frontend/index.html"), "utf8");
  for (const m of html.matchAll(/<(\w+)[^>]*\bid="([^"]+)"/g)) doc.ids.set(m[2], doc.createElement(m[1]));
  class Source {
    constructor(url) { this.url = url; this.listeners = {}; sources.push(this); }
    addEventListener(t, fn) { this.listeners[t] = fn; }
    close() { this.closed = true; }
  }
  const fetch = async (url, options) => {
    requests.push({ url, options });
    if (url === "/ai/chat/messages?stream=true" && chatResponse) return await chatResponse;
    return { ok: true, json: async () => ({ data: url.startsWith("/ai/chat/sessions?") ? await sessions : [] }) };
  };
  const ctx = { document: doc, fetch, EventSource: Source, AbortController, FormData, TextDecoder, console, Date,
    localStorage: { getItem() { return null; }, setItem() {} },
    window: { addEventListener(t, fn) { lifecycle[t] = fn; } }, setTimeout, clearTimeout };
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
