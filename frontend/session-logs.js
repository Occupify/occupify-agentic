// Generic session metadata viewer. No private trace API, raw prompts or global stream.
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory(root);
  else root.OccupifySessionLogs = factory(root);
})(globalThis, function (root) {
  "use strict";
  const LIMIT = 1000;
  // Intentionally no message/exception/arguments/prompt/headers/env/user_id/raw output.
  const STRINGS = ["ts", "event", "level", "session_id", "run_id", "correlation_id", "trace_id", "parent_run_id", "use_case", "agent_role", "stage", "prev_stage", "last_stage", "tool", "status", "reason", "source", "mode", "operation", "error_type", "error_code", "tool_name", "tool_call_id", "trace_event", "trace_status", "capture_status", "model", "lang", "target_agent", "stop_reason", "outcome", "project_id", "routing_key", "role", "target_name", "q0", "lexical", "retrieval_mode", "experience_level", "actor", "why", "decision", "skill_name", "target_label", "output_schema", "cv_source", "formula", "skipped_stage", "prompt_preview"];
  const NUMBERS = ["tokens_in", "tokens_out", "tokens_reasoning", "tokens_total", "requests", "request_limit", "latency_ms", "ms", "prev_ms", "result_count", "result_bytes", "cost_usd", "cost_vnd", "steps", "prompt_chars", "revision_before", "revision_after", "committed_revision", "change_count", "issue_count", "messages", "status_code", "trace_seq", "ranked_n", "rejected_hallucinations", "skills_n", "roles_n", "projects_n", "classified_n", "filtered_n", "explained_n", "jobs_n", "queries_n", "dense_queries_n", "dense_hits_n", "lex_hits_n", "pool_projects_n", "pool_jobs_n", "evaluated_jobs_n", "fitting_projects_n", "checked_n", "open_n", "cv_chars", "pairs_n", "attachments_n", "llm_ok_n", "fallback_n"];
  const BOOLEANS = ["reranker_available", "ok", "exhausted", "has_attachments"];
  const STRING_ARRAYS = ["targets", "arg_keys", "queries", "skills", "target_roles", "role_titles", "rpc_keywords", "open_projects", "dropped_projects", "matched_sections", "available_tools"];
  const STRUCTURED_KEYS = ["tool_args", "tool_output", "rpc_args", "result_preview", "criteria", "candidates", "ranked_jobs", "removed_pii", "input_summary", "output_summary", "top_rerank", "project_results", "assessments", "output_preview"];
  const FORBIDDEN_STRUCTURED_KEY = /^(authorization|api_?key|token|secret|password|prompt|message|exception|user_?id|employer|cv_?text|raw_?text|cleaned_?text|jd_?text|fact)$/i;
  function sanitizeStructured(val, depth = 0, maxStr = 300) {
    if (val === null || val === undefined) return val;
    if (typeof val === "boolean") return val;
    if (typeof val === "number") return Number.isFinite(val) ? val : undefined;
    if (typeof val === "string") return val.length > maxStr ? val.slice(0, maxStr - 1) + "…" : val;
    if (depth >= 4) return "[truncated]";
    if (Array.isArray(val)) {
      return val.slice(0, 15).map(item => sanitizeStructured(item, depth + 1, maxStr)).filter(v => v !== undefined);
    }
    if (typeof val === "object") {
      const out = {};
      let count = 0;
      for (const [k, v] of Object.entries(val)) {
        if (count >= 16) break;
        if (FORBIDDEN_STRUCTURED_KEY.test(k)) continue;
        const cleaned = sanitizeStructured(v, depth + 1, maxStr);
        if (cleaned !== undefined) { out[k] = cleaned; count++; }
      }
      return out;
    }
    return undefined;
  }
  function safeEntry(raw) {
    const entry = {};
    for (const key of STRINGS) if (typeof raw[key] === "string") entry[key] = raw[key];
    for (const key of NUMBERS) if (typeof raw[key] === "number" && Number.isFinite(raw[key])) entry[key] = raw[key];
    for (const key of BOOLEANS) if (typeof raw[key] === "boolean") entry[key] = raw[key];
    for (const key of STRING_ARRAYS) {
      if (Array.isArray(raw[key])) {
        entry[key] = raw[key].filter(v => typeof v === "string").slice(0, 25).map(v => (v.length > 300 ? v.slice(0, 299) + "…" : v));
      }
    }
    for (const key of STRUCTURED_KEYS) {
      const maxStr = key === "output_preview" ? 1500 : 300;
      if (raw[key] !== undefined && raw[key] !== null) {
        if (typeof raw[key] === "object") {
          entry[key] = sanitizeStructured(raw[key], 0, maxStr);
        } else if (key === "output_preview" && typeof raw[key] === "string") {
          entry[key] = sanitizeStructured(raw[key], 0, maxStr);
        }
      }
    }
    return entry;
  }

  function createViewer({ doc, feed, status, scroller, fetchImpl = root.fetch.bind(root), EventSourceImpl = root.EventSource, onEntries = () => {}, renderEntry = null, getHeaders = () => ({}) }) {
    let session = null, enabled = true, paused = false, open = true, disposed = false;
    let source = null, pending = null, epoch = 0, requestId = 0;
    let entries = new Map(), rows = new Map(), suppressed = new Set();
    const uc5Runs = new Set();
    let emptyHint = true;
    const active = () => !!session && enabled && !paused && open && !disposed;
    const current = (version, id) => active() && version === epoch && id === session;
    function stateText() {
      return disposed ? "Đã đóng theo dõi" : !session ? "Chờ chọn hoặc tạo một phiên chat" : !open ? "Khung log đang đóng" : !enabled ? "Đã tắt theo dõi" : paused ? "Đã tạm dừng" : "Đang kết nối…";
    }
    function stop() {
      epoch++; requestId++;
      if (source) source.close(); source = null;
      if (pending) pending.abort(); pending = null;
    }
    function row(entry) {
      const detail = doc.createElement("details"); detail.className = "trace-step";
      const summary = doc.createElement("summary"); summary.className = "trace-summary";
      const level = entry.level ? entry.level.toUpperCase() : "—";
      const severity = ["DEBUG", "INFO", "WARNING", "ERROR"].includes(level) ? level.toLowerCase() : level === "CRITICAL" ? "error" : "info";
      const badge = doc.createElement("span");
      badge.className = "badge-level badge-" + severity; badge.textContent = level;
      const stamp = doc.createElement("time"); const time = new Date(entry.ts);
      stamp.textContent = Number.isNaN(time.getTime()) ? "—" : time.toLocaleTimeString([], { hour12: false });
      if (entry.ts) stamp.setAttribute("datetime", entry.ts);
      const title = doc.createElement("span"); title.className = "trace-text";
      title.textContent = entry.event || "Log";
      summary.appendChild(badge); summary.appendChild(stamp); summary.appendChild(title); detail.appendChild(summary);
      const metrics = [];
      if (entry.run_id) metrics.push("run: " + entry.run_id);
      if (entry.tokens_in !== undefined) metrics.push("In: " + entry.tokens_in);
      if (entry.tokens_out !== undefined) metrics.push("Out: " + entry.tokens_out);
      const latency = entry.latency_ms ?? entry.ms;
      if (latency !== undefined) metrics.push(latency + " ms");
      if (entry.revision_before !== undefined) metrics.push("revision trước: " + entry.revision_before);
      if (entry.revision_after !== undefined) metrics.push("revision sau: " + entry.revision_after);
      if (entry.committed_revision !== undefined) metrics.push("revision commit: " + entry.committed_revision);
      const sub = doc.createElement("div"); sub.className = "trace-subtext"; sub.textContent = metrics.join(" · ");
      summary.appendChild(sub);
      if (level === "ERROR" || level === "CRITICAL" || entry.error_type) detail.classList.add("log-error");
      if (level === "WARNING") detail.classList.add("log-warning");
      const json = doc.createElement("pre"); json.className = "log-metadata"; json.textContent = JSON.stringify(entry, null, 2);
      detail.appendChild(json); return detail;
    }
    function render() {
      const follow = scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 48;
      const top = scroller.scrollTop;
      for (const [key, node] of rows) if (!entries.has(key)) { feed.removeChild(node); rows.delete(key); }
      if (!entries.size) { feed.textContent = "Chưa có log của phiên trong bộ đệm."; rows.clear();emptyHint=true; }
      else {
        if (emptyHint) {feed.textContent = "";emptyHint=false;}
        let index = 0;
        for (const [key, entry] of entries) {
          let node = rows.get(key);
          if (!node) { node = renderEntry ? renderEntry(entry) : row(entry); if (!node) continue; rows.set(key, node); }
          if (feed.children[index] !== node) feed.insertBefore(node, feed.children[index] || null);
          index++;
        }
      }
      scroller.scrollTop = follow ? scroller.scrollHeight : top;
      onEntries(Array.from(entries.values()));
    }
    // Presentation-only filtering from definite server metadata. Unclassified
    // generic events remain visible; no prose/time guesses or private trace reads.
    function definiteUC5(raw) {
      const event = typeof raw.event === "string" ? raw.event : "";
      return event === "uc5" || event.startsWith("uc5.") || event === "uc5_v2" || event.startsWith("uc5_v2.")
        || ["uc5", "uc5_v2"].includes(raw.use_case)
        || raw.intent === "uc5" || raw.workflow === "project_draft_v2"
        || (typeof raw.error_code === "string" && raw.error_code.startsWith("UC5_"));
    }
    function identities(raw) {
      return [raw.run_id, raw.correlation_id, raw.trace_id, raw.parent_run_id].filter(id => typeof id === "string" && id);
    }
    function rememberUC5(raw) {
      for (const id of identities(raw)) {
        uc5Runs.delete(id); uc5Runs.add(id);
        while (uc5Runs.size > LIMIT) uc5Runs.delete(uc5Runs.values().next().value);
      }
    }
    function relatedUC5(raw) { return identities(raw).some(id => uc5Runs.has(id)); }
    function accept(batch) {
      const owned = batch.filter(raw => raw && raw.session_id === session);
      // First classify a full initial/backfill batch, including markers that
      // follow their generic run events. Do not retain any private raw objects.
      for (const raw of owned) if (definiteUC5(raw)) rememberUC5(raw);
      for (const raw of owned) {
        if (definiteUC5(raw) || relatedUC5(raw)) continue;
        const entry = safeEntry(raw), key = JSON.stringify(entry);
        if (!suppressed.has(key)) entries.set(key, entry);
      }
      // A late live marker also removes buffered rows/stats for that same run.
      for (const [key, entry] of entries) if (relatedUC5(entry)) entries.delete(key);
      entries = new Map(Array.from(entries).sort((a, b) => (a[1].ts || "").localeCompare(b[1].ts || "")).slice(-LIMIT));
      render();
    }
    async function recent(version, id) {
      if (pending) pending.abort();
      const controller = new AbortController(); pending = controller;
      const request = ++requestId;
      try {
        const res = await fetchImpl("/ai/dev/logs?limit=1000&sessionId=" + encodeURIComponent(id), { headers: getHeaders(), signal: controller.signal });
        if (!res.ok) throw new Error("Unavailable");
        const body = await res.json();
        if (current(version, id) && request === requestId) accept(Array.isArray(body.data) ? body.data : []);
      } catch (err) {
        if (current(version, id) && request === requestId && err.name !== "AbortError") status.textContent = "Không tải được log gần nhất; chức năng chỉ có ở local/test. Có thể tắt rồi bật theo dõi để thử lại.";
      } finally { if (pending === controller) pending = null; }
    }
    function start(backfill = true) {
      stop(); status.textContent = stateText();
      if (!active()) return;
      const version = epoch, id = session;
      try {
        const stream = new EventSourceImpl("/ai/dev/logs/stream?sessionId=" + encodeURIComponent(id)); source = stream;
        let opened = false;
        stream.addEventListener("log", evt => {
          if (!current(version, id) || source !== stream) return;
          try { accept([JSON.parse(evt.data)]); } catch (_) { /* Malformed log cannot break chat. */ }
        });
        stream.onopen = () => {
          if (!current(version, id) || source !== stream) return;
          status.textContent = "Đang theo dõi phiên hiện tại";
          if (opened) recent(version, id); // Best-effort backfill after native reconnect.
          opened = true;
        };
        stream.onerror = () => {
          if (current(version, id) && source === stream) status.textContent = stream.readyState === 2 ? "Luồng log đã đóng; kiểm tra local/test rồi tắt/bật theo dõi." : "Mất kết nối log; đang kết nối lại…";
        };
      } catch (_) { status.textContent = "Không mở được luồng log; chat vẫn sử dụng được."; }
      if (backfill) recent(version, id);
    }
    function setSession(id) {
      const next = typeof id === "string" && id ? id : null;
      if (next === session || disposed) return;
      stop(); session = next; entries.clear(); suppressed.clear(); uc5Runs.clear(); feed.textContent="";rows.clear();render(); start();
    }
    render(); status.textContent = stateText();
    return {
      setSession,
      setEnabled(value) { if (enabled !== !!value) { enabled = !!value; start(); } },
      setPaused(value) { if (paused !== !!value) { paused = !!value; start(); } },
      setOpen(value) { if (open !== !!value) { open = !!value; start(); } },
      clear() { stop(); suppressed = new Set([...suppressed, ...entries.keys()].slice(-LIMIT)); entries.clear();feed.textContent="";rows.clear(); render(); start(false); },
      getEntries() { return Array.from(entries.values()); },
      dispose() { stop(); disposed = true; status.textContent = stateText(); },
    };
  }
  return { createViewer };
});
