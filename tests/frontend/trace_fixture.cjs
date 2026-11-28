// Consume an actual synthetic API detail response from the Python boundary test.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { setImmediate: tick } = require("node:timers/promises");
const { Document } = require("./dom.cjs");
const { createViewer } = require("../../frontend/session-logs.js");
const data = JSON.parse(fs.readFileSync(0,"utf8"));
const doc = new Document(), feed = doc.createElement("div");
let source;
class Source {
  constructor() { source=this; }
  addEventListener(name,fn) { this[name]=fn; }
  close() {}
}
const viewer=createViewer({doc,feed,status:doc.createElement("div"),scroller:doc.createElement("div"),EventSourceImpl:Source,
  fetchImpl:async url=>({ok:true,json:async()=>({data:url.startsWith("/ai/dev/logs?")?[]:data})}),getHeaders:()=>({"X-User-Id":"synthetic"})});
(async()=>{
  viewer.setSession(data.session_id);
  for(const e of [...data.events].reverse()) source.log({data:JSON.stringify({event:"uc5_v2.trace.event",session_id:data.session_id,run_id:data.run_id,trace_seq:e.seq,trace_event:e.event,trace_status:e.status})});
  const group=feed.querySelector(".trace-run");group.open=true;group.dispatchEvent({type:"toggle"});await tick();
  const payloads=group.querySelectorAll(".log-metadata");
  assert.equal(payloads.length,data.events.length+1);
  assert.equal(JSON.parse(payloads[0].textContent).received,data.events[0].payload.received);
  const persisted=JSON.parse(payloads.at(-1).textContent.split("\n").slice(1).join("\n"));
  assert.equal(persisted.message.text,data.persisted.message.text);
  assert.match(group.textContent,/capture: complete/);
  assert.ok(!group.textContent.includes("undefined"));
  viewer.dispose();
})().catch(error=>{console.error(error);process.exitCode=1;});
