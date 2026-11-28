// Dev console metadata viewer. No raw prompts, authentication fields or global stream.
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory(root);
  else root.OccupifySessionLogs = factory(root);
})(globalThis, function (root) {
  "use strict";
  const LIMIT = 1000;
  const LABELS = {
    "uc5_v2.turn.started": "Bắt đầu lượt", "uc5_v2.turn.ended": "Kết thúc lượt xử lý",
    "uc5_v2.model.started": "Đang gọi model", "uc5_v2.model.completed": "Model đã trả kết quả",
    "uc5_v2.model.failed": "Lỗi kết quả model", "uc5_v2.validation.completed": "Đã kiểm tra cập nhật",
    "uc5_v2.mutation_committed": "Đã commit bản nháp", "uc5_v2.output.completed": "Đã chuẩn bị phản hồi",
    "uc5_v2.chat_message.persisted": "Đã lưu tin nhắn", "uc5_v2.chat_message.persistence_failed": "Lỗi lưu/liên kết phản hồi",
    "uc5_v2.turn.replayed": "Phát lại phản hồi đã lưu", "uc5.turn.started": "Bắt đầu tư vấn UC5",
    "uc5.tool.started": "Bắt đầu công cụ", "uc5.tool.completed": "Công cụ đã trả kết quả",
  };
  // Intentionally no message/exception/arguments/prompt/headers/env/user_id/raw output.
  const STRINGS = ["ts", "event", "level", "session_id", "run_id", "correlation_id", "trace_id", "parent_run_id", "use_case", "agent_role", "mode", "operation", "error_type", "error_code", "tool_name"];
  const NUMBERS = ["tokens_in", "tokens_out", "tokens_reasoning", "tokens_total", "requests", "request_limit", "latency_ms", "ms", "revision_before", "revision_after", "committed_revision", "change_count", "issue_count", "messages", "status_code"];
  function safeEntry(raw) {
    const entry = {};
    for (const key of STRINGS) if (typeof raw[key] === "string") entry[key] = raw[key];
    for (const key of NUMBERS) if (typeof raw[key] === "number" && Number.isFinite(raw[key])) entry[key] = raw[key];
    return entry;
  }

  function createViewer({ doc, feed, status, scroller, fetchImpl = root.fetch.bind(root), EventSourceImpl = root.EventSource, onEntries = () => {} }) {
    let session = null, enabled = true, paused = false, open = true, disposed = false;
    let source = null, pending = null, epoch = 0, requestId = 0;
    let entries = new Map(), rows = new Map(), suppressed = new Set();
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
      title.textContent = Object.hasOwn(LABELS, entry.event) ? LABELS[entry.event] : (entry.event || "Log");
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
      if (level === "ERROR" || level === "CRITICAL" || entry.error_type || ["uc5_v2.model.failed", "uc5_v2.chat_message.persistence_failed"].includes(entry.event)) detail.classList.add("log-error");
      if (level === "WARNING") detail.classList.add("log-warning");
      const json = doc.createElement("pre"); json.className = "log-metadata"; json.textContent = JSON.stringify(entry, null, 2);
      detail.appendChild(json); return detail;
    }
    function render() {
      const follow = scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 48;
      const top = scroller.scrollTop;
      for (const [key, node] of rows) if (!entries.has(key)) { feed.removeChild(node); rows.delete(key); }
      if (!entries.size) { feed.textContent = "Chưa có log của phiên trong bộ đệm."; rows.clear(); }
      else {
        if (!rows.size) feed.textContent = "";
        let index = 0;
        for (const [key, entry] of entries) {
          let node = rows.get(key);
          if (!node) { node = row(entry); rows.set(key, node); }
          if (feed.children[index] !== node) feed.insertBefore(node, feed.children[index] || null);
          index++;
        }
      }
      scroller.scrollTop = follow ? scroller.scrollHeight : top;
      onEntries(Array.from(entries.values()));
    }
    function accept(batch) {
      for (const raw of batch) {
        if (!raw || raw.session_id !== session) continue;
        const entry = safeEntry(raw), key = JSON.stringify(entry);
        if (!suppressed.has(key)) entries.set(key, entry);
      }
      entries = new Map(Array.from(entries).sort((a, b) => (a[1].ts || "").localeCompare(b[1].ts || "")).slice(-LIMIT));
      render();
    }
    async function recent(version, id) {
      if (pending) pending.abort();
      const controller = new AbortController(); pending = controller;
      const request = ++requestId;
      try {
        const res = await fetchImpl("/ai/dev/logs?limit=1000&sessionId=" + encodeURIComponent(id), { signal: controller.signal });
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
      stop(); session = next; entries.clear(); suppressed.clear(); render(); start();
    }
    render(); status.textContent = stateText();
    return {
      setSession,
      setEnabled(value) { if (enabled !== !!value) { enabled = !!value; start(); } },
      setPaused(value) { if (paused !== !!value) { paused = !!value; start(); } },
      setOpen(value) { if (open !== !!value) { open = !!value; start(); } },
      clear() { stop(); suppressed = new Set([...suppressed, ...entries.keys()].slice(-LIMIT)); entries.clear(); render(); start(false); },
      getEntries() { return Array.from(entries.values()); },
      dispose() { stop(); disposed = true; status.textContent = stateText(); },
    };
  }
  return { createViewer };
});
