// Occupify AI Agent Console Client
(function () {
  "use strict";

  // State
  let currentSessionId = null;
  let isStreaming = false;
  let isLogPaused = false;
  let sessionLogs = null;
  let sessionNavigation = 0;

  // DOM Elements
  const userIdInput = document.getElementById("user-id-input");
  const sessionListEl = document.getElementById("session-list");
  const newChatBtn = document.getElementById("new-chat-btn");
  const currentChatTitleEl = document.getElementById("current-chat-title");
  const chatStatusEl = document.getElementById("chat-status");
  const chatMessagesEl = document.getElementById("chat-messages");
  const emptyStateEl = document.getElementById("empty-state");
  const chatFormEl = document.getElementById("chat-form");
  const messageInputEl = document.getElementById("message-input");
  const contextInputEl = document.getElementById("context-input");
  const filesInputEl = document.getElementById("files-input");
  const filesSelectedCountEl = document.getElementById("files-selected-count");
  const sendBtn = document.getElementById("send-btn");
  const stopBtn = document.getElementById("stop-btn");
  const attachBtn = document.getElementById("attach-btn");
  const attachmentsPreviewEl = document.getElementById("attachments-preview");
  const composerBoxEl = document.getElementById("composer-box");
  const formErrorEl = document.getElementById("form-error");

  let currentAbortController = null;
  let selectedFiles = [];

  // Trace & Log Panel Elements
  const togglePanelBtn = document.getElementById("toggle-panel-btn");
  const logPanelEl = document.getElementById("log-panel");
  const traceViewEl = document.getElementById("trace-view");
  const traceFeedEl = document.getElementById("trace-feed");
  const pipelineStepperEl = document.getElementById("pipeline-stepper");
  const toggleSubrunsBtn = document.getElementById("toggle-subruns-btn");
  const logStatusEl = document.getElementById("log-status");
  const logWatchInput = document.getElementById("log-watch-input");
  const logPauseBtn = document.getElementById("log-pause-btn");
  const logClearBtn = document.getElementById("log-clear-btn");
  const rawLogViewEl = document.getElementById("raw-log-view");
  const logTableBodyEl = document.getElementById("log-table-body");
  const tabTraceBtn = document.getElementById("tab-trace-btn");
  const tabRawBtn = document.getElementById("tab-raw-btn");
  const statTokensInEl = document.getElementById("stat-tokens-in");
  const statTokensOutEl = document.getElementById("stat-tokens-out");
  const statTokensReasoningEl = document.getElementById("stat-tokens-reasoning");
  const statTokensTotalEl = document.getElementById("stat-tokens-total");

  // State & Memory Proof Elements
  const stateStageBadgeEl = document.getElementById("state-stage-badge");
  const stateSeqEl = document.getElementById("state-seq");
  const stateNextActionEl = document.getElementById("state-next-action");
  const stateCompletedStepsEl = document.getElementById("state-completed-steps");
  const stateBlockersEl = document.getElementById("state-blockers");
  const stateMemoryCountEl = document.getElementById("state-memory-count");
  const stateMemoryItemsEl = document.getElementById("state-memory-items");
  const clearMemoryBtn = document.getElementById("clear-memory-btn");

  async function refreshStateAndMemory(sessionId) {
    const targetSession = sessionId || "new";
    const owner = getUserId(), navigation = sessionNavigation;
    try {
      const res = await fetch(`/ai/dev/state/${targetSession}`, { headers: getHeaders() });
      if (!res.ok) return;
      const json = await res.json();
      if (owner !== getUserId() || navigation !== sessionNavigation) return;
      const data = json.data || {};
      const cp = data.latest_checkpoint;
      const mem = data.active_user_memory || [];

      if (cp) {
        if (stateStageBadgeEl) stateStageBadgeEl.textContent = cp.stage || "DISCOVERY";
        if (stateSeqEl) stateSeqEl.textContent = `#${cp.checkpoint_seq || 1}`;
        if (stateNextActionEl) stateNextActionEl.textContent = cp.next_action || "None";
        if (stateCompletedStepsEl) stateCompletedStepsEl.textContent = `${(cp.completed_steps || []).length} steps`;
        if (stateBlockersEl) stateBlockersEl.textContent = `${(cp.blockers || []).length}`;
      } else {
        if (stateStageBadgeEl) stateStageBadgeEl.textContent = "DISCOVERY";
        if (stateSeqEl) stateSeqEl.textContent = "#0";
        if (stateNextActionEl) stateNextActionEl.textContent = "Awaiting prompt...";
        if (stateCompletedStepsEl) stateCompletedStepsEl.textContent = "0 steps";
        if (stateBlockersEl) stateBlockersEl.textContent = "0";
      }
      if (stateMemoryCountEl) stateMemoryCountEl.textContent = `${mem.length}`;
      if (stateMemoryItemsEl) {
        if (mem.length === 0) {
          stateMemoryItemsEl.innerHTML = '<span class="empty-hint">No facts stored for this user yet</span>';
        } else {
          stateMemoryItemsEl.innerHTML = "";
          mem.forEach(it => {
            const pill = document.createElement("div");
            pill.className = `memory-pill ${it.is_confirmed ? "confirmed" : "inferred"}`;
            pill.title = `Source: ${it.source} | Confidence: ${it.confidence}`;

            const textSpan = document.createElement("span");
            textSpan.className = "memory-pill-text";
            textSpan.textContent = `[${it.category}] ${it.key}: ${typeof it.value === "object" ? JSON.stringify(it.value) : it.value} (${it.is_confirmed ? "✓" : "?"})`;

            const removeBtn = document.createElement("button");
            removeBtn.type = "button";
            removeBtn.className = "memory-pill-remove";
            removeBtn.innerHTML = "&times;";
            removeBtn.title = `Xóa fact [${it.category}] ${it.key}`;
            removeBtn.addEventListener("click", async (e) => {
              e.stopPropagation();
              if (!confirm(`Xóa ghi nhớ [${it.category}] ${it.key}?`)) return;
              try {
                const delRes = await fetch(`/ai/chat/memory?category=${encodeURIComponent(it.category)}&key=${encodeURIComponent(it.key)}`, {
                  method: "DELETE",
                  headers: getHeaders(),
                });
                if (delRes.ok) {
                  await refreshStateAndMemory(sessionId);
                }
              } catch (_) {}
            });

            pill.appendChild(textSpan);
            pill.appendChild(removeBtn);
            stateMemoryItemsEl.appendChild(pill);
          });
        }
      }
    } catch (_) { }
  }

  function renderStateProofDetails(card, state, memory) {
    if (!state && (!memory || memory.length === 0)) return;
    const details = document.createElement("details");
    details.className = "state-proof-details";

    const isDraftState = Boolean(state && state.slots && typeof state.slots === "object");
    const stage = state ? state.stage : "DISCOVERY";
    const summary = document.createElement("summary");

    if (isDraftState) {
      const entries = Object.entries(state.slots);
      const setCount = entries.filter(([, s]) => s && s.status === "SET").length;
      const resolvedCount = entries.filter(([, s]) => s && s.status !== "UNSET").length;
      const rev = state.revision ?? 0;
      summary.textContent = `🔍 Project Draft Proof (Stage: ${stage} · rev #${rev} | ${setCount}/${entries.length} Set · ${resolvedCount}/${entries.length} Resolved)`;
    } else {
      const seq = state ? (state.checkpoint_seq ?? 1) : 1;
      const memCount = memory ? memory.length : 0;
      summary.textContent = `🔍 Injected State & Memory Proof (Stage: ${stage} #${seq} | ${memCount} Facts)`;
    }
    details.appendChild(summary);

    const content = document.createElement("div");
    content.className = "state-proof-content";

    if (isDraftState) {
      const stateHeader = document.createElement("div");
      stateHeader.className = "state-proof-section-title";
      stateHeader.textContent = `UC5 Project Draft (rev #${state.revision ?? 0} - ${stage})`;
      content.appendChild(stateHeader);

      const list = document.createElement("div");
      list.style.display = "flex";
      list.style.flexDirection = "column";
      list.style.gap = "0.2rem";
      Object.entries(state.slots).forEach(([field, slot]) => {
        if (!slot || (slot.status === "UNSET" && !slot.pending_date)) return;
        const row = document.createElement("div");
        const val = slot.status === "SET"
          ? escapeHtml(String(slot.value))
          : slot.pending_date
            ? `pending (${escapeHtml(String(slot.pending_date.day || "date"))})`
            : escapeHtml(slot.status);
        const badgeColor = slot.status === "SET" ? "#34d399" : "#fbbf24";
        row.innerHTML = `• <code>${escapeHtml(field)}</code>: <strong>${val}</strong> (<span style='color:${badgeColor};'>${escapeHtml(slot.status)}</span>)`;
        list.appendChild(row);
      });
      if (!list.childElementCount) {
        const empty = document.createElement("div");
        empty.textContent = "Chưa có trường nào được ghi nhận.";
        list.appendChild(empty);
      }
      content.appendChild(list);
    } else if (state) {
      const stateHeader = document.createElement("div");
      stateHeader.className = "state-proof-section-title";
      stateHeader.textContent = `Task Checkpoint (#${state.checkpoint_seq ?? 1} - ${state.stage})`;
      content.appendChild(stateHeader);

      if (state.goal) {
        const goalDiv = document.createElement("div");
        goalDiv.innerHTML = `<strong>Goal:</strong> ${escapeHtml(state.goal)}`;
        content.appendChild(goalDiv);
      }
      if (state.completed_steps && state.completed_steps.length > 0) {
        const compDiv = document.createElement("div");
        compDiv.innerHTML = `<strong>Completed:</strong> ${escapeHtml(state.completed_steps.join(", "))}`;
        content.appendChild(compDiv);
      }
      if (state.pending_steps && state.pending_steps.length > 0) {
        const pendDiv = document.createElement("div");
        pendDiv.innerHTML = `<strong>Pending:</strong> ${escapeHtml(state.pending_steps.join(", "))}`;
        content.appendChild(pendDiv);
      }
      if (state.next_action) {
        const nextDiv = document.createElement("div");
        nextDiv.innerHTML = `<strong>Next Action:</strong> ${escapeHtml(state.next_action)}`;
        content.appendChild(nextDiv);
      }
    }

    if (memory && memory.length > 0) {
      const memHeader = document.createElement("div");
      memHeader.className = "state-proof-section-title";
      memHeader.style.marginTop = "0.4rem";
      memHeader.textContent = "Active User Memory Injected";
      content.appendChild(memHeader);

      const memList = document.createElement("div");
      memList.style.display = "flex";
      memList.style.flexDirection = "column";
      memList.style.gap = "0.2rem";

      memory.forEach(it => {
        const mRow = document.createElement("div");
        const status = it.is_confirmed ? "<span style='color:#34d399;'>confirmed</span>" : "<span style='color:#fbbf24;'>inferred</span>";
        const valStr = typeof it.value === "object" ? JSON.stringify(it.value) : it.value;
        mRow.innerHTML = `• <code>[${it.category}] ${it.key}</code>: <strong>${valStr}</strong> (${status})`;
        memList.appendChild(mRow);
      });
      content.appendChild(memList);
    }

    details.appendChild(content);
    card.appendChild(details);
  }

  function escapeHtml(str) {
    if (!str) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  function appendInlineMarkdown(parent, raw) {
    if (!raw) return;
    // Tokenize **bold**, `code`, [label](url), *italic* using pure DOM nodes (no innerHTML / createTextNode).
    const tokenRe = /(\*\*[^*\n]+?\*\*|`[^`\n]+?`|\[[^\]\n]+\]\((?:https?:\/\/|\/)[^)\s]+\)|\*[^*\n]+?\*)/g;
    let lastIndex = 0;
    let match;
    let hasTokens = false;
    while ((match = tokenRe.exec(raw)) !== null) {
      hasTokens = true;
      if (match.index > lastIndex) {
        const plain = document.createElement("span");
        plain.textContent = raw.slice(lastIndex, match.index);
        parent.appendChild(plain);
      }
      const tok = match[0];
      if (tok.startsWith("**") && tok.endsWith("**")) {
        const strong = document.createElement("strong");
        strong.textContent = tok.slice(2, -2);
        parent.appendChild(strong);
      } else if (tok.startsWith("`") && tok.endsWith("`")) {
        const code = document.createElement("code");
        code.textContent = tok.slice(1, -1);
        parent.appendChild(code);
      } else if (tok.startsWith("[")) {
        const mLink = tok.match(/^\[([^\]\n]+)\]\(((?:https?:\/\/|\/)[^)\s]+)\)$/);
        if (mLink) {
          const title = mLink[1];
          const url = mLink[2];
          const isDownload = url.includes("/ai/cv-improvement/download/") || url.endsWith(".pdf") || url.endsWith(".tex");
          const a = document.createElement("a");
          a.setAttribute("href", url);
          a.setAttribute("target", "_blank");
          a.setAttribute("rel", "noopener noreferrer");
          if (isDownload) {
            a.className = "chat-download-btn";
            a.setAttribute("download", "");
            a.textContent = `📥 ${title}`;
          } else {
            a.className = "chat-inline-link";
            a.textContent = title;
          }
          parent.appendChild(a);
        } else {
          const span = document.createElement("span");
          span.textContent = tok;
          parent.appendChild(span);
        }
      } else if (tok.startsWith("*") && tok.endsWith("*")) {
        const em = document.createElement("em");
        em.textContent = tok.slice(1, -1);
        parent.appendChild(em);
      }
      lastIndex = tokenRe.lastIndex;
    }
    if (!hasTokens) {
      parent.textContent = raw;
    } else if (lastIndex < raw.length) {
      const tail = document.createElement("span");
      tail.textContent = raw.slice(lastIndex);
      parent.appendChild(tail);
    }
  }

  function renderMarkdownInto(container, text) {
    if (!container) return;
    container.textContent = "";
    if (!text) return;
    const lines = String(text).replace(/\r\n/g, "\n").split("\n");
    let currentList = null;
    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) {
        currentList = null;
        continue;
      }
      const hMatch = trimmed.match(/^(#{2,4})\s+(.*)$/);
      if (hMatch) {
        currentList = null;
        const level = hMatch[1].length;
        const heading = document.createElement(`h${level}`);
        heading.className = `md-h${level}`;
        appendInlineMarkdown(heading, hMatch[2].trim());
        container.appendChild(heading);
        continue;
      }
      if (trimmed.startsWith("> ")) {
        currentList = null;
        const bq = document.createElement("blockquote");
        bq.className = "md-blockquote";
        appendInlineMarkdown(bq, trimmed.slice(2));
        container.appendChild(bq);
        continue;
      }
      if (/^[-*]\s+/.test(trimmed)) {
        if (!currentList) {
          currentList = document.createElement("ul");
          currentList.className = "md-list";
          container.appendChild(currentList);
        }
        const li = document.createElement("li");
        appendInlineMarkdown(li, trimmed.replace(/^[-*]\s+/, ""));
        currentList.appendChild(li);
        continue;
      }
      currentList = null;
      const p = document.createElement("p");
      p.className = "md-p";
      appendInlineMarkdown(p, trimmed);
      container.appendChild(p);
    }
  }

  function truncateSessionTitle(raw, maxLen = 42) {
    const clean = String(raw || "").trim();
    if (clean.length <= maxLen) return clean;
    const cut = clean.slice(0, maxLen);
    const lastSpace = cut.lastIndexOf(" ");
    const base = lastSpace >= Math.floor(maxLen * 0.5) ? cut.slice(0, lastSpace) : cut;
    return base.trim() + "…";
  }

  function formatMessageText(str) {
    if (!str) return "";
    let escaped = escapeHtml(str);

    // Bold: **text**, Italic: *text*
    escaped = escaped.replace(/\*\*(.*?)\*\*/g, "<strong>$1</strong>");
    escaped = escaped.replace(/\*([^*\n]+?)\*/g, "<em>$1</em>");

    // Markdown links: [Title](URL)
    escaped = escaped.replace(/\[(.*?)\]\((.*?)\)/g, function (match, title, url) {
      const cleanUrl = url.replace(/&amp;/g, "&");
      const isDownload = cleanUrl.includes("/ai/cv-improvement/download/") || cleanUrl.endsWith(".pdf") || cleanUrl.endsWith(".tex");
      if (isDownload) {
        return `<a href="${cleanUrl}" download target="_blank" class="chat-download-btn">📥 ${title}</a>`;
      }
      return `<a href="${cleanUrl}" target="_blank" rel="noopener noreferrer" class="chat-inline-link">${title}</a>`;
    });

    return escaped;
  }

  function renderCvSuggestions(card, bodyText, rawText) {
    if (!rawText || !rawText.includes("<!-- CV_SUGGESTIONS_START")) return;
    if (card.querySelector(".cv-suggestions-container")) return; // Prevent duplicate render

    const match = rawText.match(/<!-- CV_SUGGESTIONS_START\s*([\s\S]*?)\s*CV_SUGGESTIONS_END -->/);
    if (!match) return;

    let payload = null;
    try {
      payload = JSON.parse(match[1]);
    } catch (e) {
      console.error("Failed to parse CV suggestions payload", e);
      return;
    }

    const { sessionId, targetRole, suggestions } = payload;
    if (!sessionId || !suggestions || suggestions.length === 0) return;

    // Clean comment from displayed text
    if (bodyText) {
      const cleanText = rawText.replace(/<!-- CV_SUGGESTIONS_START[\s\S]*?CV_SUGGESTIONS_END -->/, "").trim();
      renderMarkdownInto(bodyText, cleanText);
    }

    const container = document.createElement("div");
    container.className = "cv-suggestions-container";
    container.dataset.sessionId = sessionId;

    const titleEl = document.createElement("div");
    titleEl.className = "cv-suggestions-title";
    titleEl.innerHTML = `<span>🎯 Đề Xuất Cải Thiện CV</span> <span class="badge-role">${escapeHtml(targetRole || "Mục tiêu")}</span>`;
    container.appendChild(titleEl);

    const subhint = document.createElement("div");
    subhint.className = "cv-suggestions-hint";
    subhint.textContent = "Bạn hãy xem xét từng đề xuất bên dưới và đưa ra quyết định duyệt trước khi xuất CV:";
    container.appendChild(subhint);

    const listEl = document.createElement("div");
    listEl.className = "cv-suggestions-list";

    suggestions.forEach((sug, idx) => {
      const sugId = sug.id || `sug-${idx + 1}`;
      const cardEl = document.createElement("div");
      cardEl.className = "suggestion-card";
      cardEl.dataset.suggestionId = sugId;

      const header = document.createElement("div");
      header.className = "suggestion-header";
      header.innerHTML = `<strong>#${escapeHtml(sugId)} [${escapeHtml(sug.section || "Mục CV")}]</strong> <span class="suggestion-status-badge pending">Chờ duyệt</span>`;
      cardEl.appendChild(header);

      const origEl = document.createElement("div");
      origEl.className = "suggestion-orig";
      origEl.innerHTML = `<span class="label">Văn bản gốc:</span> <em>"${escapeHtml(sug.target_original_text || "")}"</em>`;
      cardEl.appendChild(origEl);

      const revEl = document.createElement("div");
      revEl.className = "suggestion-revised";
      revEl.innerHTML = `<span class="label">Đề xuất cải thiện:</span> <strong>"${escapeHtml(sug.suggested_revised_text || "")}"</strong>`;
      cardEl.appendChild(revEl);

      if (sug.reason) {
        const reasonEl = document.createElement("div");
        reasonEl.className = "suggestion-reason";
        reasonEl.innerHTML = `<span class="label">Lý do:</span> ${escapeHtml(sug.reason)}`;
        cardEl.appendChild(reasonEl);
      }

      // Inline edit box
      const editBox = document.createElement("div");
      editBox.className = "suggestion-edit-box";
      editBox.style.display = "none";
      const editArea = document.createElement("textarea");
      editArea.className = "suggestion-edit-textarea";
      editArea.rows = 2;
      editArea.value = sug.suggested_revised_text || "";
      const saveEditBtn = document.createElement("button");
      saveEditBtn.className = "btn btn-sm btn-primary";
      saveEditBtn.textContent = "Lưu sửa đổi";
      editBox.appendChild(editArea);
      editBox.appendChild(saveEditBtn);
      cardEl.appendChild(editBox);

      // Actions row
      const actions = document.createElement("div");
      actions.className = "suggestion-actions";

      const approveBtn = document.createElement("button");
      approveBtn.type = "button";
      approveBtn.className = "btn btn-sm btn-outline-success btn-approve";
      approveBtn.textContent = "✓ Chấp thuận";

      const rejectBtn = document.createElement("button");
      rejectBtn.type = "button";
      rejectBtn.className = "btn btn-sm btn-outline-danger btn-reject";
      rejectBtn.textContent = "✕ Từ chối";

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn btn-sm btn-outline btn-edit";
      editBtn.textContent = "Chỉnh sửa";

      actions.appendChild(approveBtn);
      actions.appendChild(rejectBtn);
      actions.appendChild(editBtn);
      cardEl.appendChild(actions);

      const statusBadge = header.querySelector(".suggestion-status-badge");

      approveBtn.addEventListener("click", async () => {
        approveBtn.disabled = true;
        try {
          const res = await fetch(`/ai/cv-improvement/${sessionId}/decide`, {
            method: "POST",
            headers: { ...getHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ suggestion_id: sugId, decision: "APPROVED" })
          });
          if (res.ok) {
            statusBadge.textContent = "✓ Đã duyệt";
            statusBadge.className = "suggestion-status-badge approved";
            editBox.style.display = "none";
          }
        } catch (e) {
          console.error("Failed to approve suggestion", e);
        } finally {
          approveBtn.disabled = false;
        }
      });

      rejectBtn.addEventListener("click", async () => {
        rejectBtn.disabled = true;
        try {
          const res = await fetch(`/ai/cv-improvement/${sessionId}/decide`, {
            method: "POST",
            headers: { ...getHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ suggestion_id: sugId, decision: "REJECTED" })
          });
          if (res.ok) {
            statusBadge.textContent = "✕ Đã từ chối";
            statusBadge.className = "suggestion-status-badge rejected";
            editBox.style.display = "none";
          }
        } catch (e) {
          console.error("Failed to reject suggestion", e);
        } finally {
          rejectBtn.disabled = false;
        }
      });

      editBtn.addEventListener("click", () => {
        editBox.style.display = editBox.style.display === "none" ? "block" : "none";
        if (editBox.style.display === "block") {
          editArea.focus();
        }
      });

      saveEditBtn.addEventListener("click", async () => {
        const newText = editArea.value.trim();
        if (!newText) return;
        saveEditBtn.disabled = true;
        try {
          const res = await fetch(`/ai/cv-improvement/${sessionId}/decide`, {
            method: "POST",
            headers: { ...getHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ suggestion_id: sugId, decision: "EDITED", user_text: newText })
          });
          if (res.ok) {
            statusBadge.textContent = "✎ Đã sửa";
            statusBadge.className = "suggestion-status-badge edited";
            revEl.querySelector("strong").textContent = `"${newText}"`;
            editBox.style.display = "none";
          }
        } catch (e) {
          console.error("Failed to save edited suggestion", e);
        } finally {
          saveEditBtn.disabled = false;
        }
      });

      listEl.appendChild(cardEl);
    });

    container.appendChild(listEl);

    // Bottom action bar
    const footerBar = document.createElement("div");
    footerBar.className = "cv-suggestions-footer";

    const finalizeBtn = document.createElement("button");
    finalizeBtn.type = "button";
    finalizeBtn.className = "btn btn-primary btn-finalize-cv";
    finalizeBtn.innerHTML = "Xuất File PDF";

    const downloadContainer = document.createElement("div");
    downloadContainer.className = "cv-download-result";
    downloadContainer.style.display = "none";

    finalizeBtn.addEventListener("click", async () => {
      finalizeBtn.disabled = true;
      finalizeBtn.textContent = "Đang tạo file PDF & tải lên...";
      try {
        const res = await fetch(`/ai/cv-improvement/${sessionId}/generate`, {
          method: "POST",
          headers: getHeaders(),
        });
        const json = await res.json();
        if (res.ok && json.data && json.data.pdf_url) {
          const pdfUrl = json.data.pdf_url;
          downloadContainer.style.display = "block";
          downloadContainer.innerHTML = `
            <div style="background-color: #064e3b; border: 1px solid #059669; border-radius: 4px; padding: 0.6rem; color: #a7f3d0; margin-top: 0.4rem;">
              <strong>Xuất CV thành công!</strong><br/>
              <a href="${pdfUrl}" target="_blank" class="btn btn-sm btn-outline-success" style="margin-top:0.4rem; display:inline-block; text-decoration:none; font-weight:600;">📥 Tải File PDF CV</a>
            </div>
          `;
          finalizeBtn.style.display = "none";
        } else {
          const errMsg = (json && json.message) || "Không thể tạo file PDF.";
          alert(`Lỗi xuất CV: ${errMsg}`);
          finalizeBtn.textContent = "Thử Xuất PDF Lại";
          finalizeBtn.disabled = false;
        }
      } catch (e) {
        console.error("Failed to generate CV", e);
        alert("Đã xảy ra lỗi khi kết nối tới máy chủ.");
        finalizeBtn.textContent = "Thử Xuất PDF Lại";
        finalizeBtn.disabled = false;
      }
    });

    footerBar.appendChild(finalizeBtn);
    footerBar.appendChild(downloadContainer);
    container.appendChild(footerBar);

    card.appendChild(container);
  }


  // User ID setup
  function getUserId() {
    return userIdInput.value.trim() || "dev-user-1";
  }

  function initUserId() {
    const saved = localStorage.getItem("occupify_user_id");
    userIdInput.value = saved || "dev-user-1";
    userIdInput.addEventListener("change", function () {
      const val = userIdInput.value.trim() || "dev-user-1";
      localStorage.setItem("occupify_user_id", val);
      currentSessionId = null;
      sessionNavigation++;
      if (currentAbortController) currentAbortController.abort();
      chatMessagesEl.textContent = "";
      chatMessagesEl.appendChild(emptyStateEl);
      currentChatTitleEl.textContent = "New Conversation";
      stateMemoryItemsEl.textContent = "";
      stateMemoryCountEl.textContent = "0";
      if (sessionLogs) sessionLogs.setSession(null);
      loadSessions();
      refreshStateAndMemory(null);
    });
  }

  // File selection & preview
  function updateFilesPreview() {
    if (!attachmentsPreviewEl) return;
    attachmentsPreviewEl.innerHTML = "";
    if (selectedFiles.length === 0) {
      attachmentsPreviewEl.style.display = "none";
      if (filesSelectedCountEl) filesSelectedCountEl.textContent = "";
      return;
    }
    attachmentsPreviewEl.style.display = "flex";
    if (filesSelectedCountEl) {
      filesSelectedCountEl.textContent = `${selectedFiles.length}/3`;
    }

    selectedFiles.forEach((file, index) => {
      const chip = document.createElement("div");
      chip.className = "file-preview-chip";

      const nameSpan = document.createElement("span");
      nameSpan.className = "file-chip-name";
      nameSpan.title = file.name;
      nameSpan.textContent = `📄 ${file.name}`;

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "file-chip-remove";
      removeBtn.title = "Bỏ file này";
      removeBtn.innerHTML = "&times;";
      removeBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        selectedFiles.splice(index, 1);
        updateFilesPreview();
      });

      chip.appendChild(nameSpan);
      chip.appendChild(removeBtn);
      attachmentsPreviewEl.appendChild(chip);
    });
  }

  if (attachBtn) {
    attachBtn.addEventListener("click", () => {
      filesInputEl.click();
    });
  }

  filesInputEl.addEventListener("change", function () {
    const newFiles = Array.from(filesInputEl.files);
    for (const f of newFiles) {
      if (selectedFiles.length >= 3) {
        showError("Chỉ được đính kèm tối đa 3 file PDF.");
        break;
      }
      if (!selectedFiles.some((existing) => existing.name === f.name && existing.size === f.size)) {
        selectedFiles.push(f);
      }
    }
    filesInputEl.value = "";
    updateFilesPreview();
  });

  // Drag & drop files onto composer box
  if (composerBoxEl) {
    composerBoxEl.addEventListener("dragover", (e) => {
      e.preventDefault();
      composerBoxEl.classList.add("drag-over");
    });
    composerBoxEl.addEventListener("dragleave", () => {
      composerBoxEl.classList.remove("drag-over");
    });
    composerBoxEl.addEventListener("drop", (e) => {
      e.preventDefault();
      composerBoxEl.classList.remove("drag-over");
      if (e.dataTransfer && e.dataTransfer.files) {
        const dropped = Array.from(e.dataTransfer.files).filter((f) =>
          f.name.toLowerCase().endsWith(".pdf")
        );
        if (dropped.length === 0) {
          showError("Chỉ chấp nhận file định dạng PDF.");
          return;
        }
        for (const f of dropped) {
          if (selectedFiles.length >= 3) {
            showError("Chỉ được đính kèm tối đa 3 file PDF.");
            break;
          }
          if (!selectedFiles.some((existing) => existing.name === f.name && existing.size === f.size)) {
            selectedFiles.push(f);
          }
        }
        updateFilesPreview();
      }
    });
  }

  // Auto-resize textarea
  function autoResizeTextarea() {
    messageInputEl.style.height = "auto";
    messageInputEl.style.height = Math.min(messageInputEl.scrollHeight, 180) + "px";
  }
  messageInputEl.addEventListener("input", autoResizeTextarea);

  // Stop button listener
  if (stopBtn) {
    stopBtn.addEventListener("click", function () {
      if (currentAbortController) {
        currentAbortController.abort();
        chatStatusEl.textContent = "Đã dừng";
        chatStatusEl.className = "chat-status-badge interrupted";
      }
    });
  }

  // Enter to send in textarea
  messageInputEl.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!isStreaming && messageInputEl.value.trim()) {
        chatFormEl.dispatchEvent(new Event("submit", { cancelable: true }));
      }
    }
  });

  // API Call helpers
  function getHeaders() {
    return {
      "x-user-id": getUserId(),
      "x-user-role": "ROLE_USER",
    };
  }

  // Load Sessions List
  async function loadSessions() {
    const navigation = sessionNavigation;
    const owner = getUserId();
    try {
      const res = await fetch("/ai/chat/sessions?limit=50", {
        headers: getHeaders(),
      });
      if (!res.ok) return;
      const data = await res.json();
      if (owner !== getUserId()) return;
      const sessions = data.data || [];
      renderSessionList(sessions);
      if (!currentSessionId && sessions.length > 0 && navigation === sessionNavigation) {
        selectSession(sessions[0].id, sessions[0].title);
      } else if (!currentSessionId) {
        refreshStateAndMemory(null);
      }
    } catch (err) {
      console.error("Failed to load sessions:", err);
    }
  }

  function renderSessionList(sessions) {
    sessionListEl.textContent = "";
    if (sessions.length === 0) {
      const emptyDiv = document.createElement("div");
      emptyDiv.className = "session-meta";
      emptyDiv.style.padding = "0.75rem";
      emptyDiv.textContent = "No saved chats";
      sessionListEl.appendChild(emptyDiv);
      return;
    }

    sessions.forEach((s) => {
      const item = document.createElement("div");
      item.className = "session-item" + (s.id === currentSessionId ? " active" : "");
      item.dataset.sessionId = s.id;

      const info = document.createElement("div");
      info.className = "session-info";

      const title = document.createElement("span");
      title.className = "session-title";
      const fullTitle = s.title || "Untitled Chat";
      title.textContent = truncateSessionTitle(fullTitle, 42);
      title.setAttribute("title", fullTitle);

      const meta = document.createElement("span");
      meta.className = "session-meta";
      const dt = new Date(s.updatedAt || s.createdAt);
      meta.textContent = dt.toLocaleDateString() + " " + dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

      info.appendChild(title);
      info.appendChild(meta);

      const delBtn = document.createElement("button");
      delBtn.className = "session-delete-btn";
      delBtn.title = "Delete session";
      delBtn.textContent = "✕";
      delBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        deleteSession(s.id);
      });

      item.appendChild(info);
      item.appendChild(delBtn);

      item.addEventListener("click", function () {
        selectSession(s.id, s.title);
      });

      sessionListEl.appendChild(item);
    });
  }

  async function selectSession(sessionId, title) {
    if (isStreaming) return;
    sessionNavigation++;
    const navigation = sessionNavigation, owner = getUserId();
    currentSessionId = sessionId;
    currentChatTitleEl.textContent = truncateSessionTitle(title || "Conversation", 64);
    resetTokenStats();
    refreshStateAndMemory(sessionId);

    // Update active highlight
    const items = sessionListEl.querySelectorAll(".session-item");
    items.forEach((it) => {
      if (it.dataset.sessionId === sessionId) {
        it.classList.add("active");
      } else {
        it.classList.remove("active");
      }
    });

    if (sessionLogs) sessionLogs.setSession(currentSessionId);

    // Fetch messages
    try {
      chatMessagesEl.textContent = "";
      const res = await fetch(`/ai/chat/sessions/${sessionId}/messages?limit=100`, {
        headers: getHeaders(),
      });
      if (!res.ok) return;
      const data = await res.json();
      if (owner !== getUserId() || navigation !== sessionNavigation || currentSessionId !== sessionId) return;
      const messages = data.data || [];
      if (messages.length === 0) {
        chatMessagesEl.appendChild(emptyStateEl);
      } else {
        messages.forEach((m) => {
          const rendered = appendMessageCard(m.role, m.displayText || m.content || "", m.status, m.model, m.tokensIn, m.tokensOut, m.attachments);
          if (m.role === "assistant") renderDraftActions(rendered.card, m.draftActions, sessionId, m.id);
        });
      }
      chatMessagesEl.scrollTop = chatMessagesEl.scrollHeight;
    } catch (err) {
      console.error("Failed to load session messages:", err);
    }
  }

  async function deleteSession(sessionId) {
    if (!confirm("Delete this chat?")) return;
    try {
      const res = await fetch(`/ai/chat/sessions/${sessionId}`, {
        method: "DELETE",
        headers: getHeaders(),
      });
      if (!res.ok) {
        showError("Failed to delete session.");
        return;
      }
      if (currentSessionId === sessionId) {
        startNewChat();
      }
      await loadSessions();
    } catch (err) {
      console.error("Failed to delete session:", err);
      showError("Failed to delete session.");
    }
  }

  function startNewChat() {
    if (isStreaming) return;
    sessionNavigation++;
    currentSessionId = null;
    currentChatTitleEl.textContent = "New Conversation";
    chatMessagesEl.textContent = "";
    chatMessagesEl.appendChild(emptyStateEl);
    resetTokenStats();
    refreshStateAndMemory(null);

    const items = sessionListEl.querySelectorAll(".session-item");
    items.forEach((it) => it.classList.remove("active"));
    if (sessionLogs) sessionLogs.setSession(null);
    messageInputEl.focus();
  }

  newChatBtn.addEventListener("click", startNewChat);

  // Render Attachment Summary with textContent (F-02)
  function renderAttachments(card, attachments) {
    if (!attachments || !attachments.length) return;
    let container = card.querySelector(".message-attachments");
    if (!container) {
      container = document.createElement("div");
      container.className = "message-attachments";
      card.appendChild(container);
    }
    container.textContent = "";
    attachments.forEach((att) => {
      const item = document.createElement("div");
      item.className = "attachment-item";
      const fileName = att.fileName || att.file_name || "Attachment";
      const pages = att.pages ?? 0;
      let removedDesc = "none";
      if (att.removed && typeof att.removed === "object") {
        const parts = Object.entries(att.removed)
          .filter(([_, count]) => count > 0)
          .map(([type, count]) => `${type}: ${count}`);
        if (parts.length > 0) {
          removedDesc = parts.join(", ");
        }
      }
      item.textContent = `📎 ${fileName} (${pages} page${pages === 1 ? "" : "s"}, removed: ${removedDesc})`;
      container.appendChild(item);
    });
  }

  // Append Message Card to UI
  function appendMessageCard(role, text, status, model, tokensIn, tokensOut, attachments) {
    if (emptyStateEl.parentNode === chatMessagesEl) {
      chatMessagesEl.removeChild(emptyStateEl);
    }

    const card = document.createElement("div");
    card.className = `message-card message-${role}`;
    if (status === "interrupted") {
      card.classList.add("interrupted");
    }

    const tag = document.createElement("div");
    tag.className = "message-tag";
    tag.textContent = role === "user" ? "You" : (status === "interrupted" ? "Assistant (interrupted)" : "Assistant");
    card.appendChild(tag);

    const bodyText = document.createElement("div");
    bodyText.className = "message-body";
    if (role === "assistant") {
      renderMarkdownInto(bodyText, text);
    } else {
      bodyText.textContent = text;
    }
    card.appendChild(bodyText);

    if (role === "assistant" && (model || tokensIn || tokensOut)) {
      const footer = document.createElement("div");
      footer.className = "message-meta-footer";
      if (model) {
        const mSpan = document.createElement("span");
        mSpan.textContent = `Model: ${model}`;
        footer.appendChild(mSpan);
      }
      if (tokensIn || tokensOut) {
        const uSpan = document.createElement("span");
        uSpan.textContent = `Tokens: ${tokensIn || 0} in / ${tokensOut || 0} out`;
        footer.appendChild(uSpan);
      }
      card.appendChild(footer);
    }

    if (attachments && attachments.length > 0) {
      renderAttachments(card, attachments);
    }

    if (role === "assistant" && text) {
      renderCvSuggestions(card, bodyText, text);
    }

    chatMessagesEl.appendChild(card);
    chatMessagesEl.scrollTop = chatMessagesEl.scrollHeight;
    return { card, bodyText };
  }

  const draftActionLabels = {
    confirm_draft: "Xác nhận bản nháp",
    request_creation: "Tiếp tục tạo Project",
    create_project: "Tạo bản nháp lên Core",
  };
  const draftCommandPrefixes = {
    confirm_draft: "XÁC NHẬN BẢN NHÁP ",
    request_creation: "YÊU CẦU TẠO PROJECT ",
    create_project: "TẠO PROJECT THẬT ",
  };

  function disableDraftActions() {
    chatMessagesEl.querySelectorAll(".draft-action-button").forEach(button => { button.disabled = true; });
    chatMessagesEl.querySelectorAll(".draft-recovery-button").forEach(button => { button.disabled = true; });
  }

  function renderDraftActions(card, actions, sessionId, messageId) {
    if (!Array.isArray(actions) || sessionId !== currentSessionId) return;
    const owner = getUserId(), navigation = sessionNavigation;
    const valid = actions.filter(a => a && Object.hasOwn(draftActionLabels, a.kind)
      && a.sessionId === sessionId && a.messageId === messageId
      && typeof a.command === "string" && a.command.startsWith(draftCommandPrefixes[a.kind])
      && /^[A-Z2-7]{16}$/.test(a.command.slice(draftCommandPrefixes[a.kind].length))
      && typeof a.previewHash === "string" && /^[a-f0-9]{64}$/.test(a.previewHash)
      && Number.isInteger(a.revision) && Number.isInteger(a.previewVersion));
    if (!valid.length) return;
    const group = document.createElement("div");
    group.className = "draft-actions";
    if (valid.some(a => a.kind === "create_project")) {
      const note = document.createElement("p");
      note.className = "draft-action-note";
      note.textContent = "Bước này sẽ xác nhận bản nháp và gửi yêu cầu tạo dự án lên hệ thống Core.";
      group.appendChild(note);
    }
    // The server exposes only the current eligible action. Never derive one from prose or tokens.
    valid.slice(0, 1).forEach(action => {
      const button = document.createElement("button");
      button.className = "btn btn-primary draft-action-button";
      button.setAttribute("type", "button");
      button.textContent = draftActionLabels[action.kind];
      button.setAttribute("aria-label", draftActionLabels[action.kind]);
      const invoke = async (recover = false) => {
        if ((!recover && button.disabled) || isStreaming || owner !== getUserId()
          || navigation !== sessionNavigation || sessionId !== currentSessionId) return;
        disableDraftActions();
        isStreaming = true;
        button.setAttribute("aria-busy", "true");
        currentAbortController = new AbortController();
        sendBtn.disabled = true;
        clearError();
        const data = new FormData();
        data.append("message", action.command);
        data.append("sessionId", sessionId);
        // Stable for this persisted action, including reload/recovery after an ambiguous response.
        data.append("clientMessageId", `uc5-action:${action.kind}:${action.messageId}`);
        appendMessageCard("user", draftActionLabels[action.kind]);
        let replyData = null, rendered = null;
        try {
          const res = await fetch("/ai/chat/messages", {
            method: "POST", headers: getHeaders(), body: data, signal: currentAbortController.signal,
          });
          const envelope = await res.json();
          if (owner !== getUserId() || navigation !== sessionNavigation || sessionId !== currentSessionId) return;
          if (!res.ok) {
            if (res.status >= 400 && res.status < 500) {
              showError(envelope.message || "Yêu cầu chưa được chấp nhận. Hãy tải lại cuộc trò chuyện.");
              return;
            }
            throw new Error("Chưa hoàn tất thao tác.");
          }
          replyData = envelope.data;
          if (!replyData || replyData.sessionId !== sessionId || !replyData.messageId) throw new Error("Phản hồi chưa đầy đủ.");
          rendered = appendMessageCard("assistant", replyData.reply || "", "complete", replyData.model,
            replyData.usage?.tokensIn, replyData.usage?.tokensOut, replyData.attachments);
          refreshStateAndMemory(sessionId);
        } catch (_) {
          if (owner === getUserId() && navigation === sessionNavigation && sessionId === currentSessionId) {
            showError("Chưa xác định kết quả thao tác. Tải lại cuộc trò chuyện để kiểm tra; không gửi lại yêu cầu tạo mới.");
            const recovery = document.createElement("button");
            recovery.className = "btn draft-recovery-button";
            recovery.setAttribute("type", "button");
            recovery.textContent = "Kiểm tra lại kết quả";
            recovery.addEventListener("click", () => {
              if (recovery.disabled || isStreaming || owner !== getUserId()
                || navigation !== sessionNavigation || sessionId !== currentSessionId) return;
              recovery.disabled = true;
              invoke(true); // identical command and request ID; durable receipts/claim decide recovery
            });
            group.appendChild(recovery);
          }
        } finally {
          isStreaming = false;
          currentAbortController = null;
          button.setAttribute("aria-busy", "false");
          sendBtn.disabled = false;
          if (rendered && replyData && owner === getUserId() && navigation === sessionNavigation && sessionId === currentSessionId) {
            renderDraftActions(rendered.card, replyData.draftActions, sessionId, replyData.messageId);
          }
        }
      };
      button.addEventListener("click", () => invoke());
      group.appendChild(button);
    });
    card.appendChild(group);
  }

  // Chat Form Submit (Streaming Send)
  chatFormEl.addEventListener("submit", async function (e) {
    e.preventDefault();
    if (isStreaming) return;

    const messageText = messageInputEl.value.trim();
    if (!messageText) return;

    const contextText = contextInputEl.value.trim();
    const files = filesInputEl.files;
    const requestOwner = getUserId();
    const requestNavigation = sessionNavigation;

    if (selectedFiles.length > 3) {
      showError("Chỉ được đính kèm tối đa 3 file PDF.");
      return;
    }

    clearError();
    disableDraftActions();
    isStreaming = true;
    currentAbortController = new AbortController();
    sendBtn.style.display = "none";
    if (stopBtn) stopBtn.style.display = "inline-flex";
    chatStatusEl.textContent = "Streaming...";
    chatStatusEl.className = "chat-status-badge streaming";

    // 1. Append user bubble
    const userElements = appendMessageCard("user", messageText);
    messageInputEl.value = "";
    messageInputEl.style.height = "auto";

    // 2. Prepare assistant bubble with live streaming cursor
    const asstElements = appendMessageCard("assistant", "");
    const cursor = document.createElement("span");
    cursor.className = "typing-cursor";
    asstElements.bodyText.appendChild(cursor);
    let stageBannerEl = null;
    function updateStageBanner(stage, done = false) {
      if (!stageBannerEl) {
        stageBannerEl = document.createElement("div");
        stageBannerEl.className = "stream-stage-banner";
        asstElements.card.insertBefore(stageBannerEl, asstElements.bodyText);
      }
      if (done) {
        stageBannerEl.classList.add("done");
        stageBannerEl.textContent = "✓ Hoàn tất pipeline";
      } else {
        stageBannerEl.classList.remove("done");
        const label = STAGE_LABELS[stage] || stage;
        const icon = stage === "s5_rerank" ? "🧠" : (stage === "s2_profile" || stage === "s5b_skill_match" || stage === "s9_assessment" || stage === "s7_search_agent" ? "🤖" : "⚙️");
        stageBannerEl.textContent = `${icon} Đang xử lý: ${stage} — ${label}…`;
      }
    }

    // Build FormData
    const formData = new FormData();
    formData.append("message", messageText);
    if (currentSessionId) {
      formData.append("sessionId", currentSessionId);
    }
    if (contextText) {
      formData.append("context", contextText);
    }
    for (let i = 0; i < selectedFiles.length; i++) {
      formData.append("files", selectedFiles[i]);
    }

    let fullReply = "";
    let responseModel = "";
    let finalUsage = null;
    let lastDoneState = null;
    let lastDoneMemory = null;
    let lastDoneActions = null, persistedMessageId = null;
    let successfulDone = false, streamHadError = false;

    try {
      const res = await fetch("/ai/chat/messages?stream=true", {
        method: "POST",
        headers: getHeaders(),
        body: formData,
        signal: currentAbortController.signal,
      });
      if (requestOwner !== getUserId() || requestNavigation !== sessionNavigation) return;

      if (!res.ok) {
        let errJson = null;
        try {
          errJson = await res.json();
        } catch (_) { }
        const errMsg = (errJson && errJson.message) || `Request failed with status ${res.status}`;
        throw new Error(errMsg);
      }

      // Read SSE stream
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { done, value } = await reader.read();
        if (requestOwner !== getUserId() || requestNavigation !== sessionNavigation) {
          if (reader.cancel) await reader.cancel();
          return;
        }
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const blocks = buffer.split("\n\n");
        buffer = blocks.pop(); // keep partial chunk

        for (const block of blocks) {
          if (!block.trim()) continue;
          const lines = block.split("\n");
          let eventName = "";
          let dataStr = "";

          for (const line of lines) {
            if (line.startsWith(":")) {
              // Ignore SSE comments/pings
              continue;
            }
            if (line.startsWith("event:")) {
              eventName = line.substring(6).trim();
            } else if (line.startsWith("data:")) {
              dataStr = line.substring(5).trim();
            }
          }

          if (eventName === "meta" && dataStr) {
            try {
              const meta = JSON.parse(dataStr);
              persistedMessageId = meta.messageId || null;
              if (meta.sessionId && !currentSessionId && requestOwner === getUserId() && requestNavigation === sessionNavigation) {
                currentSessionId = meta.sessionId;
                if (sessionLogs) sessionLogs.setSession(currentSessionId);
                currentChatTitleEl.textContent = truncateSessionTitle(messageText, 42);
                loadSessions();
              }
              if (meta.attachments && meta.attachments.length > 0) {
                renderAttachments(userElements.card, meta.attachments);
              }
            } catch (_) { }
          } else if (eventName === "progress" && dataStr) {
            try {
              const prog = JSON.parse(dataStr);
              if (prog.stage) {
                updateStageBanner(prog.stage, false);
                chatMessagesEl.scrollTop = chatMessagesEl.scrollHeight;
              }
            } catch (_) { }
          } else if (eventName === "delta" && dataStr) {
            try {
              const delta = JSON.parse(dataStr);
              if (delta.text) {
                fullReply += delta.text;
                renderMarkdownInto(asstElements.bodyText, fullReply);
                asstElements.bodyText.appendChild(cursor);
                chatMessagesEl.scrollTop = chatMessagesEl.scrollHeight;
              }
            } catch (_) { }
          } else if (eventName === "done" && dataStr) {
            try {
              const doneData = JSON.parse(dataStr);
              responseModel = doneData.model || "";
              finalUsage = doneData.usage || null;
              lastDoneState = doneData.state || null;
              lastDoneMemory = doneData.memory || null;
              lastDoneActions = doneData.draftActions || null;
              successfulDone = true;
              if (stageBannerEl) updateStageBanner("", true);
            } catch (_) { }
          } else if (eventName === "error" && dataStr) {
            streamHadError = true;
            try {
              const errPayload = JSON.parse(dataStr);
              const errMsg = errPayload.message || "Failed to generate reply.";
              showError(errMsg);
              fullReply += `\n[${errMsg}]`;
              renderMarkdownInto(asstElements.bodyText, fullReply);
            } catch (_) { }
          }
        }
      }

      // Stream completed
      if (cursor.parentNode) {
        cursor.parentNode.removeChild(cursor);
      }
      renderMarkdownInto(asstElements.bodyText, fullReply);

      if (responseModel || finalUsage) {
        const footer = document.createElement("div");
        footer.className = "message-meta-footer";
        if (responseModel) {
          const mSpan = document.createElement("span");
          mSpan.textContent = `Model: ${responseModel}`;
          footer.appendChild(mSpan);
        }
        if (finalUsage) {
          const uSpan = document.createElement("span");
          uSpan.textContent = `Tokens: ${finalUsage.tokensIn || 0} in / ${finalUsage.tokensOut || 0} out`;
          footer.appendChild(uSpan);
        }
        asstElements.card.appendChild(footer);
      }

      // Render In-Message State & Memory Proof (K4)
      if (lastDoneState || (lastDoneMemory && lastDoneMemory.length > 0)) {
        renderStateProofDetails(asstElements.card, lastDoneState, lastDoneMemory);
      }
      renderCvSuggestions(asstElements.card, asstElements.bodyText, fullReply);
      if (currentSessionId) {
        refreshStateAndMemory(currentSessionId);
      }

      // Clear file selection
      selectedFiles = [];
      updateFilesPreview();
      loadSessions();

    } catch (err) {
      streamHadError = true;
      if (cursor.parentNode) {
        cursor.parentNode.removeChild(cursor);
      }
      if (err.name === "AbortError") {
        fullReply += (fullReply ? "\n\n" : "") + "*⏹ Phản hồi đã được dừng bởi người dùng.*";
        asstElements.bodyText.textContent = fullReply;
        asstElements.card.classList.add("interrupted");
      } else {
        const msg = err.message || "Failed to send message.";
        showError(msg);
        asstElements.bodyText.textContent = fullReply ? (fullReply + `\n[${msg}]`) : `[${msg}]`;
        asstElements.card.classList.add("interrupted");
      }
    } finally {
      isStreaming = false;
      currentAbortController = null;
      sendBtn.style.display = "inline-flex";
      sendBtn.disabled = false;
      if (stopBtn) stopBtn.style.display = "none";
      if (chatStatusEl.textContent !== "Đã dừng") {
        chatStatusEl.textContent = "Ready";
        chatStatusEl.className = "chat-status-badge";
      }
      if (successfulDone && !streamHadError && requestOwner === getUserId() && requestNavigation === sessionNavigation) {
        renderDraftActions(asstElements.card, lastDoneActions, currentSessionId, persistedMessageId);
      }
      messageInputEl.focus();
    }
  });

  function showError(msg) {
    formErrorEl.textContent = msg;
    formErrorEl.style.display = "block";
  }

  function clearError() {
    formErrorEl.textContent = "";
    formErrorEl.style.display = "none";
  }

  // --- Session-scoped process metadata, reusing the existing panel ---
  const STAGE_LABELS = {
    s0_extract_text: "Trích văn bản CV",
    s0a_precheck: "Kiểm tra cấu trúc CV",
    s2_profile: "LLM trích hồ sơ & kỹ năng",
    s3_build_queries: "Dựng câu truy vấn",
    s4_retrieval: "Tìm ứng viên công việc",
    s5_rerank: "Rerank ngữ nghĩa",
    s5b_skill_match: "LLM ghép kỹ năng",
    s6_scoring: "Chấm điểm & lọc ngưỡng",
    s7_search_agent: "Tìm mở rộng",
    s8_freshness: "Kiểm tra job còn mở",
    s9_assessment: "LLM viết nhận xét",
    s10_finalize: "Chốt danh sách",
  };

  const PIPELINE_STEPS = [
    { key: "s0_extract_text", short: "S0" },
    { key: "s0a_precheck", short: "S0a" },
    { key: "s2_profile", short: "S2" },
    { key: "s3_build_queries", short: "S3" },
    { key: "s4_retrieval", short: "S4" },
    { key: "s5_rerank", short: "S5" },
    { key: "s5b_skill_match", short: "S5b" },
    { key: "s6_scoring", short: "S6" },
    { key: "s7_search_agent", short: "S7" },
    { key: "s8_freshness", short: "S8" },
    { key: "s9_assessment", short: "S9" },
    { key: "s10_finalize", short: "S10" },
  ];

  const ACTOR_META = {
    LLM: { label: "🤖 LLM", cls: "actor-llm" },
    LOCAL_ML: { label: "🧠 LOCAL ML", cls: "actor-ml" },
    CODE_GATE: { label: "⚙️ CODE GATE", cls: "actor-code" },
    PRIVACY_GATE: { label: "🛡️ PRIVACY", cls: "actor-privacy" },
  };

  function resolveActor(entry) {
    if (entry.actor && ACTOR_META[entry.actor]) return entry.actor;
    const ev = entry.event || "";
    if (ev === "job_match.cv_gated" || ev.startsWith("pii.")) return "PRIVACY_GATE";
    if (ev === "job_match.rerank_started" || ev === "job_match.rerank_completed" || entry.stage === "s5_rerank") return "LOCAL_ML";
    if (ev === "llm.request" || ev === "llm.response" || ev === "job_match.skill_match_summary" || ev === "job_match.assessment_summary") return "LLM";
    if (ev === "chat.route_selected" || ev === "job_match.precheck_passed" || ev === "job_match.queries_built" || ev === "job_match.retrieved" || ev === "job_match.scored" || ev === "job_match.stage_skipped" || ev === "job_match.freshness_checked" || ev === "job_match.fallback" || ev.startsWith("tool.") || ev.startsWith("agent.tool_")) {
      return "CODE_GATE";
    }
    return null;
  }

  function isSubrunCard(entry) {
    if (!entry) return false;
    const ev = entry.event || "";
    const role = entry.agent_role || "";
    return (
      (ev === "run.start" || ev === "llm.request" || ev === "llm.response" || ev === "run.end") &&
      (role === "skill_match" || role === "assessment")
    );
  }

  function formatKeyCounts(obj) {
    if (!obj || typeof obj !== "object") return "none";
    const pairs = Object.entries(obj).filter(([, v]) => typeof v === "number" && v > 0);
    if (!pairs.length) return "none detected";
    return pairs.map(([k, v]) => `${k}: ${v}`).join(", ");
  }

  function updateSubrunsButtonLabel(entries) {
    if (!toggleSubrunsBtn) return;
    const subCount = (entries || []).filter(isSubrunCard).length;
    const compact = traceFeedEl.classList.contains("compact-subruns");
    if (compact) {
      toggleSubrunsBtn.textContent = subCount ? `Hiện từng LLM call con (${subCount})` : "Hiện từng LLM call con";
    } else {
      toggleSubrunsBtn.textContent = subCount ? `Thu gọn LLM call con (${subCount})` : "Thu gọn LLM call con";
    }
  }

  function updatePipelineStepper(entries) {
    if (!pipelineStepperEl) return;
    const list = entries || [];
    const stageEvents = list.filter(e => e.event === "job_match.stage" || e.event === "job_match.stage_skipped" || e.event === "job_match.end");
    if (!stageEvents.length) {
      pipelineStepperEl.style.display = "none";
      pipelineStepperEl.textContent = "";
      return;
    }
    pipelineStepperEl.style.display = "flex";
    const seen = new Set();
    const skipped = new Set();
    let lastStage = null;
    let finished = false;
    let s5bDone = 0;
    for (const e of list) {
      if (e.event === "job_match.stage" && e.stage) {
        seen.add(e.stage);
        lastStage = e.stage;
      } else if (e.event === "job_match.stage_skipped" && e.skipped_stage) {
        skipped.add(e.skipped_stage);
      } else if (e.event === "job_match.end") {
        finished = true;
      } else if (e.event === "llm.response" && e.agent_role === "skill_match") {
        s5bDone++;
      }
    }
    let s5bTotal = 0;
    const smSummary = list.find(e => e.event === "job_match.skill_match_summary");
    if (smSummary && typeof smSummary.projects_n === "number") s5bTotal = smSummary.projects_n;

    pipelineStepperEl.textContent = "";
    const row = document.createElement("div");
    row.className = "stepper-row";
    for (const step of PIPELINE_STEPS) {
      const chip = document.createElement("span");
      let st = "pending";
      if (skipped.has(step.key)) st = "skipped";
      else if (seen.has(step.key)) st = (!finished && step.key === lastStage) ? "active" : "done";
      chip.className = `stepper-chip ${st}`;
      let label = step.short;
      if (step.key === "s5b_skill_match" && s5bDone > 0) {
        label += s5bTotal ? ` (${s5bDone}/${s5bTotal})` : ` (${s5bDone})`;
      }
      chip.textContent = label;
      chip.setAttribute("title", `${step.key}: ${STAGE_LABELS[step.key] || step.key} [${st}]`);
      row.appendChild(chip);
    }
    pipelineStepperEl.appendChild(row);
  }

  function resetTokenStats(entries) {
    const byRun = new Map();
    for (const entry of entries || (sessionLogs ? sessionLogs.getEntries() : [])) {
      if (entry.session_id !== currentSessionId) continue;
      if (entry.event !== "run.end" && entry.event !== "run.interrupted" && entry.event !== "run.error") continue;
      const key = entry.run_id || JSON.stringify(entry);
      const prev = byRun.get(key);
      if (!prev || entry.event === "run.end") byRun.set(key, entry);
    }
    const usage = Array.from(byRun.values());
    function sum(field) {
      const values = usage.map(e => e[field]).filter(v => typeof v === "number");
      return values.length ? values.reduce((a, b) => a + b, 0) : "—";
    }
    const totalIn = sum("tokens_in");
    const totalOut = sum("tokens_out");
    statTokensInEl.textContent = totalIn;
    statTokensOutEl.textContent = totalOut;
    statTokensReasoningEl.textContent = sum("tokens_reasoning");
    statTokensTotalEl.textContent = typeof totalIn === "number" && typeof totalOut === "number" ? totalIn + totalOut : "—";
  }

  function initLogs() {
    sessionLogs = OccupifySessionLogs.createViewer({
      doc: document, feed: traceFeedEl, status: logStatusEl, scroller: traceViewEl,
      onEntries(entries) {
        resetTokenStats(entries);
        renderRawLogs(entries);
        updatePipelineStepper(entries);
        updateSubrunsButtonLabel(entries);
      },
      renderEntry(entry) {
        return isHighSignalTraceEvent(entry) ? createTraceStepElement(entry) : null;
      },
      getHeaders,
    });
    if (toggleSubrunsBtn) {
      traceFeedEl.classList.add("compact-subruns");
      toggleSubrunsBtn.addEventListener("click", function () {
        traceFeedEl.classList.toggle("compact-subruns");
        updateSubrunsButtonLabel(sessionLogs ? sessionLogs.getEntries() : []);
      });
    }
    sessionLogs.setEnabled(logWatchInput.checked);
    logPauseBtn.disabled = !logWatchInput.checked;
    sessionLogs.setSession(currentSessionId);
    function selectLogTab(raw) {
      traceViewEl.style.display = raw ? "none" : "";
      rawLogViewEl.style.display = raw ? "" : "none";
      tabTraceBtn.classList.toggle("active", !raw);
      tabRawBtn.classList.toggle("active", raw);
      tabTraceBtn.setAttribute("aria-selected", String(!raw));
      tabRawBtn.setAttribute("aria-selected", String(raw));
    }
    tabTraceBtn.addEventListener("click", () => selectLogTab(false));
    tabRawBtn.addEventListener("click", () => selectLogTab(true));
    selectLogTab(false);
    togglePanelBtn.addEventListener("click", function () {
      const collapsed = logPanelEl.classList.toggle("collapsed");
      togglePanelBtn.classList.toggle("active", !collapsed);
      togglePanelBtn.setAttribute("aria-expanded", String(!collapsed));
      sessionLogs.setOpen(!collapsed);
    });
    logWatchInput.addEventListener("change", function () {
      sessionLogs.setEnabled(logWatchInput.checked);
      logPauseBtn.disabled = !logWatchInput.checked;
    });
    logPauseBtn.addEventListener("click", function () {
      isLogPaused = !isLogPaused;
      logPauseBtn.textContent = isLogPaused ? "Tiếp tục" : "Tạm dừng";
      logPauseBtn.setAttribute("aria-pressed", String(isLogPaused));
      sessionLogs.setPaused(isLogPaused);
    });
    logClearBtn.addEventListener("click", () => sessionLogs.clear());
    window.addEventListener("pagehide", event => {
      if (event.persisted) sessionLogs.setOpen(false);
      else sessionLogs.dispose();
    });
    window.addEventListener("pageshow", () => sessionLogs.setOpen(!logPanelEl.classList.contains("collapsed")));

    // Clear active user memory & checkpoints
    if (clearMemoryBtn) {
      clearMemoryBtn.addEventListener("click", async function () {
        if (!confirm("Bạn có chắc chắn muốn xóa toàn bộ memory facts và checkpoints của user này không?")) {
          return;
        }
        try {
          const res = await fetch("/ai/chat/memory", {
            method: "DELETE",
            headers: getHeaders(),
          });
          if (res.ok) {
            await refreshStateAndMemory(currentSessionId);
          } else {
            alert("Không thể xóa user memory. Vui lòng thử lại.");
          }
        } catch (err) {
          console.error("Failed to clear memory:", err);
          alert("Lỗi kết nối khi xóa user memory.");
        }
      });
    }
  }

  // --- High-Signal Activity Trace ---
  function renderRawLogs(entries) {
    const follow = rawLogViewEl.scrollHeight - rawLogViewEl.clientHeight - rawLogViewEl.scrollTop < 48;
    const top = rawLogViewEl.scrollTop;
    logTableBodyEl.textContent = "";
    entries.slice(-500).forEach(appendLogRowToTable);
    rawLogViewEl.scrollTop = follow ? rawLogViewEl.scrollHeight : top;
  }

  function isHighSignalTraceEvent(entry) {
    if (!entry || !entry.event) return false;
    if (entry.level === "WARNING" || entry.level === "ERROR") return true;
    const ev = entry.event;
    if (
      ev.startsWith("run.") ||
      ev.startsWith("llm.") ||
      ev.startsWith("state.") ||
      ev.startsWith("memory.") ||
      ev.startsWith("job_match.") ||
      ev.startsWith("multi_agent.") ||
      ev.startsWith("job_sync.") ||
      ev.startsWith("role_policy.") ||
      ev.startsWith("tool.") ||
      ev.startsWith("agent.tool_") ||
      ev === "pii.blocked" ||
      ev === "chat.route_selected" ||
      ev === "job_match.fallback"
    ) {
      return true;
    }
    return false;
  }

  function formatCompactArgs(obj, maxPairs = 5) {
    if (!obj || typeof obj !== "object") return "";
    const entries = Object.entries(obj).filter(([, v]) => v !== undefined && v !== null && v !== "");
    if (!entries.length) return "(none)";
    const parts = entries.slice(0, maxPairs).map(([k, v]) => {
      if (Array.isArray(v)) return `${k}=[${v.slice(0, 4).join(", ")}${v.length > 4 ? "…" : ""}]`;
      if (typeof v === "object") return `${k}=${JSON.stringify(v).slice(0, 80)}`;
      if (typeof v === "string") return `${k}="${v.length > 50 ? v.slice(0, 49) + "…" : v}"`;
      return `${k}=${v}`;
    });
    if (entries.length > maxPairs) parts.push(`+${entries.length - maxPairs} more`);
    return parts.join(", ");
  }

  function formatProjectsPreview(preview, maxProjects = 3) {
    if (!preview || typeof preview !== "object" || !Array.isArray(preview.projects) || !preview.projects.length) {
      return "";
    }
    const items = preview.projects.slice(0, maxProjects).map(p => {
      const name = p.title || p.id || "project";
      const jn = Array.isArray(p.jobs) ? p.jobs.length : 0;
      return jn ? `${name} (${jn} jobs)` : name;
    });
    const extra = preview.projects.length > maxProjects ? "…" : "";
    return items.join(", ") + extra;
  }

  function formatToolOutputPreview(output) {
    if (output === null || output === undefined) return "";
    if (typeof output !== "object") return String(output).slice(0, 140);
    if (typeof output.preview === "string") {
      return `preview: ${output.preview.slice(0, 120)}${typeof output.chars === "number" ? ` (${output.chars} chars)` : ""}`;
    }
    if (Array.isArray(output.projects) && output.projects.length) {
      const total = typeof output.total === "number" ? output.total : output.projects.length;
      return `${total} projects: ${formatProjectsPreview(output)}`;
    }
    const parts = [];
    if (output.outcome) parts.push(`outcome: ${output.outcome}`);
    if (typeof output.itemCount === "number") parts.push(`${output.itemCount} items`);
    else if (Array.isArray(output.items)) parts.push(`${output.items.length} items`);
    if (parts.length) return parts.join(" · ");
    return formatCompactArgs(output, 4);
  }

  function formatScorePct(score) {
    if (typeof score !== "number" || !Number.isFinite(score)) return "?";
    return score > 0 && score <= 1 ? `${Math.round(score * 100)}%` : `${Math.round(score)}%`;
  }

  function summarizeEntryDetail(entry) {
    const parts = [];
    if (entry.agent_role && entry.agent_role !== "primary") parts.push(`[${entry.agent_role}]`);
    if (entry.stage) parts.push(entry.stage);
    if (entry.last_stage && !entry.stage) parts.push(`last: ${entry.last_stage}`);
    if (entry.tool || entry.tool_name) parts.push(entry.tool || entry.tool_name);
    if (entry.rpc_args && typeof entry.rpc_args === "object") {
      const compact = formatCompactArgs(entry.rpc_args, 2);
      if (compact && compact !== "(none)") parts.push(compact);
    } else if (entry.tool_args && typeof entry.tool_args === "object") {
      const compact = formatCompactArgs(entry.tool_args, 2);
      if (compact && compact !== "(none)") parts.push(compact);
    }
    if (entry.q0) parts.push(`q0:"${entry.q0.slice(0, 48)}"`);
    if (entry.ok === false) parts.push("FAIL");
    if (typeof entry.result_count === "number") parts.push(`count:${entry.result_count}`);
    if (entry.result_preview) {
      const pTxt = formatProjectsPreview(entry.result_preview, 2);
      if (pTxt) parts.push(pTxt);
    }
    if (Array.isArray(entry.ranked_jobs) && entry.ranked_jobs.length) {
      const top = entry.ranked_jobs[0];
      parts.push(`#1 ${top.job_title || "?"} (${formatScorePct(top.score)})`);
    }
    if (entry.outcome) parts.push(entry.outcome);
    if (entry.status) parts.push(entry.status);
    if (entry.reason) parts.push(entry.reason);
    if (entry.error_code) parts.push(entry.error_code);
    if (entry.source && entry.event && entry.event.startsWith("pii.")) parts.push(entry.source);
    return parts.join(" · ");
  }

  function createTraceStepElement(entry) {
    const el = document.createElement("div");
    el.className = "trace-step";

    let badgeText = "EVENT";
    let titleText = entry.event || "action";
    let subText = "";
    let formulaLines = [];

    if (isSubrunCard(entry)) {
      el.classList.add("trace-subrun-item");
    }

    const tsStr = entry.ts || "";
    let timeFormatted = "";
    if (tsStr) {
      const d = new Date(tsStr);
      timeFormatted = d.toTimeString().split(" ")[0];
    }

    const ev = entry.event || "";
    const role = entry.agent_role || "";
    const rolePrefix = role && role !== "primary" ? `[${role}] ` : "";
    const runShort = entry.run_id ? String(entry.run_id).slice(0, 8) : "";
    const costPart = typeof entry.cost_usd === "number" && entry.cost_usd > 0 ? `$${entry.cost_usd.toFixed(5)}` : "";

    if (ev === "run.start") {
      badgeText = "RUN";
      titleText = role && role !== "primary" ? `Sub-agent [${role}] started` : "Turn started";
      const parts = [];
      if (entry.model) parts.push(`Model: ${entry.model}`);
      if (typeof entry.prompt_chars === "number") parts.push(`${entry.prompt_chars} chars`);
      if (runShort) parts.push(`run: ${runShort}`);
      subText = parts.join(" · ");
    } else if (ev === "run.end") {
      badgeText = "DONE";
      titleText = role && role !== "primary"
        ? `[${role}] completed${entry.ms ? ` (${entry.ms}ms)` : ""}`
        : `Turn completed${entry.ms ? ` (${entry.ms}ms)` : ""}`;
      const parts = [`Tokens: ${entry.tokens_in ?? "—"} in / ${entry.tokens_out ?? "—"} out`];
      if (typeof entry.steps === "number") parts.push(`${entry.steps} steps`);
      if (costPart) parts.push(costPart);
      subText = parts.join(" · ");
    } else if (ev === "run.interrupted") {
      el.classList.add("log-warning");
      badgeText = "STOP";
      titleText = `${rolePrefix}Run interrupted (${entry.ms ?? "—"}ms)`;
      const parts = [];
      if (entry.reason) parts.push(entry.reason);
      if (entry.last_stage) parts.push(`last_stage: ${entry.last_stage}`);
      if (typeof entry.steps === "number") parts.push(`${entry.steps} steps`);
      parts.push(`Tokens: ${entry.tokens_in ?? "—"} in / ${entry.tokens_out ?? "—"} out`);
      subText = parts.join(" · ");
    } else if (ev === "run.error") {
      el.classList.add("log-error");
      badgeText = "ERROR";
      titleText = `${rolePrefix}Run error: ${entry.error_type || entry.error_code || "failed"}`;
      const parts = [];
      if (entry.status_code !== undefined) parts.push(`status: ${entry.status_code}`);
      if (entry.ms !== undefined) parts.push(`${entry.ms}ms`);
      if (role) parts.push(`role: ${role}`);
      subText = parts.join(" · ");
    } else if (ev === "chat.route_selected") {
      el.classList.add("trace-route");
      badgeText = "ROUTE";
      titleText = `Route selected → ${entry.intent || "general"} (${entry.source || "router"})`;
      const parts = [];
      if (typeof entry.attachments_n === "number") parts.push(`attachments: ${entry.attachments_n}`);
      if (entry.source) parts.push(`source: ${entry.source}`);
      subText = parts.join(" · ");
    } else if (ev === "llm.request") {
      badgeText = "LLM";
      const skillTag = entry.skill_name ? `[${entry.skill_name}] ` : "";
      const targetTag = entry.target_label ? ` · ${entry.target_label}` : "";
      titleText = `${rolePrefix}${skillTag}Prompt → ${entry.model || "model"}${targetTag}`;
      const parts = [];
      if (entry.output_schema) parts.push(`schema: ${entry.output_schema}`);
      if (Array.isArray(entry.available_tools) && entry.available_tools.length) {
        parts.push(`tools(${entry.available_tools.length}): ${entry.available_tools.slice(0, 4).join(", ")}${entry.available_tools.length > 4 ? "…" : ""}`);
      }
      if (entry.input_summary && typeof entry.input_summary === "object") {
        parts.push(formatCompactArgs(entry.input_summary, 3));
      } else if (typeof entry.prompt_chars === "number") {
        parts.push(`${entry.prompt_chars} chars`);
      }
      if (entry.prompt_preview) parts.push("Click để xem prompt & input");
      subText = parts.join(" · ");
    } else if (ev === "llm.response") {
      badgeText = "LLM";
      const targetTag = entry.target_label ? ` · ${entry.target_label}` : "";
      const decTag = entry.decision ? ` → ${entry.decision}` : "";
      titleText = `${rolePrefix}Response${targetTag}${decTag}`;
      const parts = [];
      if (entry.output_summary && typeof entry.output_summary === "object") {
        const outTxt = formatCompactArgs(entry.output_summary, 4);
        if (outTxt && outTxt !== "(none)") parts.push(outTxt);
      }
      parts.push(`In: ${entry.tokens_in ?? "—"} / Out: ${entry.tokens_out ?? "—"} tokens`);
      if (costPart) parts.push(costPart);
      subText = parts.join(" · ");
    } else if (ev === "job_match.cv_gated") {
      el.classList.add("trace-privacy");
      badgeText = "PRIVACY";
      titleText = `CV Privacy Gate passed (${entry.cv_chars ?? 0} clean chars)`;
      subText = `Removed PII: ${formatKeyCounts(entry.removed_pii)} · 0 PII sent to LLM`;
    } else if (ev === "job_match.precheck_passed") {
      el.classList.add("trace-stage");
      badgeText = "CHECK";
      const secs = Array.isArray(entry.matched_sections) ? entry.matched_sections.join(", ") : "";
      titleText = "CV Structure Precheck passed";
      if (secs) subText = `sections: ${secs}`;
    } else if (ev === "job_match.fallback") {
      el.classList.add("log-warning");
      badgeText = "FALLBACK";
      titleText = `Fallback at ${entry.stage || "stage"} (${entry.reason || "error"})`;
    } else if (ev === "job_match.rerank_started") {
      el.classList.add("trace-ml");
      badgeText = "ML";
      titleText = `Cross-Encoder Reranker started (${entry.pairs_n ?? 0} pairs)`;
      if (entry.model) subText = `model: ${entry.model}`;
    } else if (ev === "job_match.rerank_completed") {
      el.classList.add("trace-ml");
      badgeText = "ML";
      titleText = `Cross-Encoder Reranker completed (${entry.pairs_n ?? 0} pairs · ${entry.ms ?? "—"}ms)`;
      if (Array.isArray(entry.top_rerank) && entry.top_rerank.length) {
        subText = entry.top_rerank.slice(0, 4).map(it => `${it.job_title || "?"} (r=${it.r})`).join(" · ");
      }
    } else if (ev === "job_match.skill_match_summary") {
      el.classList.add("trace-summary-card");
      badgeText = "SUMMARY";
      titleText = `Skill Matching Summary (${entry.projects_n ?? 0} projects · ${entry.llm_ok_n ?? 0} LLM · ${entry.fallback_n ?? 0} fallback)`;
      if (Array.isArray(entry.project_results) && entry.project_results.length) {
        subText = entry.project_results.slice(0, 3).map(p =>
          `${p.project_title || p.job_title || "?"}: ${Math.round((p.coverage || 0) * 100)}%`
        ).join(" · ");
      }
    } else if (ev === "job_match.assessment_summary") {
      el.classList.add("trace-summary-card");
      badgeText = "SUMMARY";
      titleText = `Fit Assessment Summary (${entry.llm_ok_n ?? 0} LLM · ${entry.fallback_n ?? 0} fallback)`;
      if (Array.isArray(entry.assessments) && entry.assessments.length) {
        const first = entry.assessments[0];
        subText = `${first.job_title || first.project_title || "Job"}: ${first.summary || ""}`;
      }
    } else if (ev === "job_match.stage_skipped") {
      el.classList.add("trace-skipped");
      badgeText = "SKIP";
      titleText = `Skipped ${entry.skipped_stage || "stage"}`;
    } else if (ev === "job_match.start") {
      el.classList.add("trace-pipeline");
      badgeText = "PIPELINE";
      titleText = "Job Match pipeline started";
      if (runShort) subText = `run: ${runShort}`;
    } else if (ev === "job_match.stage") {
      el.classList.add("trace-stage");
      badgeText = "STAGE";
      const label = STAGE_LABELS[entry.stage] || "";
      titleText = `${entry.stage || "stage"}${label ? ` — ${label}` : ""}`;
      if (entry.prev_stage && entry.prev_ms !== undefined) {
        subText = `prev (${entry.prev_stage}): ${entry.prev_ms}ms`;
      }
    } else if (ev === "job_match.end") {
      el.classList.add("trace-pipeline");
      badgeText = "PIPELINE";
      const outcomeLabel = entry.outcome || entry.status || "done";
      titleText = `Job Match finished (${outcomeLabel}${entry.ms !== undefined ? ` · ${entry.ms}ms` : ""})`;
      const parts = [];
      if (entry.status) parts.push(`status: ${entry.status}`);
      if (typeof entry.ranked_n === "number") parts.push(`ranked: ${entry.ranked_n}`);
      parts.push(`Tokens: ${entry.tokens_in ?? "—"} in / ${entry.tokens_out ?? "—"} out`);
      if (costPart) parts.push(costPart);
      if (entry.error_code) {
        el.classList.add("log-error");
        parts.push(`error: ${entry.error_code}`);
      }
      subText = parts.join(" · ");
    } else if (ev === "job_match.profile_extracted") {
      el.classList.add("trace-profile");
      badgeText = "PROFILE";
      titleText = `Profile extracted (${entry.skills_n ?? 0} skills${entry.experience_level ? ` · ${entry.experience_level}` : ""})`;
      const parts = [];
      if (Array.isArray(entry.target_roles) && entry.target_roles.length) {
        parts.push(`roles: [${entry.target_roles.join(", ")}]`);
      }
      if (Array.isArray(entry.skills) && entry.skills.length) {
        parts.push(`skills: ${entry.skills.slice(0, 8).join(", ")}${(entry.skills_n || entry.skills.length) > 8 ? "…" : ""}`);
      }
      subText = parts.join(" · ");
    } else if (ev === "job_match.queries_built") {
      el.classList.add("trace-query");
      badgeText = "QUERY";
      const qCount = entry.queries_n ?? (Array.isArray(entry.queries) ? entry.queries.length : 0);
      titleText = `Built ${qCount} search queries`;
      const parts = [`q0: "${entry.q0 || ""}"`];
      if (entry.criteria && typeof entry.criteria === "object" && Object.keys(entry.criteria).length) {
        parts.push(`filters: ${JSON.stringify(entry.criteria)}`);
      }
      subText = parts.join(" · ");
    } else if (ev === "job_match.retrieved") {
      el.classList.add("trace-search");
      badgeText = "SEARCH";
      titleText = `Retrieved ${entry.pool_jobs_n ?? 0} jobs / ${entry.pool_projects_n ?? 0} projects (${entry.retrieval_mode || "search"})`;
      const parts = [];
      if (Array.isArray(entry.rpc_keywords) && entry.rpc_keywords.length) {
        parts.push(`keywords: [${entry.rpc_keywords.join(", ")}]`);
      } else if (typeof entry.dense_hits_n === "number" || typeof entry.lex_hits_n === "number") {
        parts.push(`dense_hits: ${entry.dense_hits_n ?? 0} · lex_hits: ${entry.lex_hits_n ?? 0}`);
      }
      if (Array.isArray(entry.candidates) && entry.candidates.length) {
        const jobNames = entry.candidates.slice(0, 3).map(c => c.job_title || c.project_title || c.job_id).filter(Boolean);
        if (jobNames.length) parts.push(`→ ${jobNames.join(", ")}${entry.candidates.length > 3 ? "…" : ""}`);
      }
      subText = parts.join(" · ");
    } else if (ev === "job_match.scored") {
      el.classList.add("trace-score");
      badgeText = "SCORE";
      titleText = `Scored ${entry.evaluated_jobs_n ?? 0} jobs → ${entry.fitting_projects_n ?? 0} fitting projects`;
      const parts = [];
      if (entry.formula) parts.push(entry.formula);
      if (Array.isArray(entry.ranked_jobs) && entry.ranked_jobs.length) {
        parts.push(entry.ranked_jobs.slice(0, 3).map((j, idx) =>
          `#${idx + 1} ${j.job_title || "?"} (${formatScorePct(j.score)} ${j.fits ? "✓" : "✗"})`
        ).join(" · "));
        const fitExamples = entry.ranked_jobs.filter(j => j.fits && j.formula_detail).slice(0, 3);
        const filteredExamples = entry.ranked_jobs.filter(j => !j.fits && j.formula_detail).slice(0, 2);
        formulaLines = [...fitExamples, ...filteredExamples].map(j => `${j.job_title || "?"}: ${j.formula_detail}`);
      }
      subText = parts.join(" · ");
    } else if (ev === "job_match.freshness_checked") {
      el.classList.add("trace-verify");
      badgeText = "VERIFY";
      titleText = `Freshness verified: ${entry.open_n ?? 0}/${entry.checked_n ?? 0} open`;
      const parts = [];
      if (Array.isArray(entry.open_projects) && entry.open_projects.length) {
        parts.push(`open: ${entry.open_projects.join(", ")}`);
      }
      if (Array.isArray(entry.dropped_projects) && entry.dropped_projects.length) {
        parts.push(`dropped: ${entry.dropped_projects.join(", ")}`);
      }
      subText = parts.join(" · ");
    } else if (ev === "agent.tool_call") {
      el.classList.add("trace-tool");
      badgeText = "TOOL";
      titleText = `Agent tool call → ${entry.tool_name || "tool"}`;
      subText = `args: ${formatCompactArgs(entry.tool_args) || "(none)"}`;
    } else if (ev === "agent.tool_result") {
      el.classList.add("trace-tool");
      badgeText = "TOOL";
      const failed = entry.ok === false;
      if (failed) el.classList.add("log-error");
      const statusTxt = `${failed ? "RETRY/FAIL" : "OK"}${entry.ms !== undefined ? ` · ${entry.ms}ms` : ""}`;
      titleText = `Agent tool result ← ${entry.tool_name || "tool"} (${statusTxt})`;
      subText = failed ? (entry.reason || "tool error") : formatToolOutputPreview(entry.tool_output);
    } else if (ev === "tool.call") {
      el.classList.add("trace-rpc");
      badgeText = "RPC";
      titleText = `RPC call → ${entry.tool || entry.tool_name || "tool"}`;
      const rpcArgsText = entry.rpc_args && typeof entry.rpc_args === "object"
        ? formatCompactArgs(entry.rpc_args)
        : "";
      if (rpcArgsText && rpcArgsText !== "(none)") {
        subText = rpcArgsText;
      } else if (Array.isArray(entry.arg_keys) && entry.arg_keys.length) {
        subText = `args: [${entry.arg_keys.join(", ")}]`;
      }
    } else if (ev === "tool.result") {
      el.classList.add("trace-rpc");
      badgeText = "RPC";
      const failed = entry.ok === false;
      if (failed) el.classList.add("log-error");
      const statusLabel = failed ? (entry.error_code || "FAILED") : "OK";
      titleText = `RPC result ← ${entry.tool || entry.tool_name || "tool"} (${statusLabel} · ${entry.ms ?? "—"}ms)`;
      const parts = [
        `${entry.result_count ?? 0} results`,
        `status: ${entry.status_code ?? "—"}`,
      ];
      const previewTxt = formatProjectsPreview(entry.result_preview, 3);
      if (previewTxt) parts.push(`→ ${previewTxt}`);
      subText = parts.join(" · ");
    } else if (ev === "pii.blocked") {
      el.classList.add("log-error");
      badgeText = "PII";
      titleText = `PII blocked (${entry.source || "input"})`;
      if (entry.reason) subText = entry.reason;
    } else if (ev === "pii.cleaned") {
      badgeText = "PII";
      titleText = `PII cleaned (${entry.source || "input"})`;
      if (entry.reason) subText = entry.reason;
    } else if (ev.startsWith("state.")) {
      badgeText = "STATE";
      titleText = `State: ${ev.replace("state.", "").replace("_", " ")}`;
    } else if (ev.startsWith("memory.")) {
      badgeText = "MEMORY";
      titleText = ev === "memory.recorded" ? "Recorded new user memory" : "Loaded active memory";
    } else if (ev.startsWith("multi_agent.coordinator.")) {
      el.classList.add("trace-coordinator");
      badgeText = "COORDINATOR";
      const action = ev.replace("multi_agent.coordinator.", "");
      const isUc3 = entry.use_case === "applicant_ranking" || typeof entry.boards_n === "number";
      if (action === "start") {
        titleText = "Orchestrator started";
        subText = entry.trace_id ? `trace: ${String(entry.trace_id).slice(0, 8)} · lang: ${entry.lang || "vi"}` : "";
      } else if (action === "allocate") {
        titleText = `Allocated → ${entry.target_agent || "subagent"}`;
        if (typeof entry.batches_n === "number" && entry.batches_n > 1) {
          subText = `${entry.batches_n} batches · ${entry.applicants_n ?? 0} applicants`;
        }
      } else if (action === "parallel_fanout") {
        const targets = Array.isArray(entry.targets) ? entry.targets.join(" || ") : "ranker || explainer";
        titleText = `Parallel fan-out → ${targets}`;
        if (entry.lang) subText = `shared brief lang: ${entry.lang}`;
      } else if (action === "aggregated") {
        if (isUc3) {
          const appsN = entry.ranked_applicants_n ?? entry.ranked_n ?? 0;
          const boardsN = entry.boards_n ?? 0;
          titleText = `Aggregated ${appsN} ranked applicants (${boardsN} ${boardsN === 1 ? "board" : "boards"})`;
        } else {
          titleText = `Aggregated ${entry.ranked_n ?? 0} ranked items`;
        }
        if (entry.rejected_hallucinations) subText = `rejected hallucinations: ${entry.rejected_hallucinations}`;
      } else if (action === "end") {
        if (isUc3) {
          const appsN = entry.ranked_applicants_n ?? entry.ranked_n ?? 0;
          const boardsN = entry.boards_n ?? 0;
          titleText = `Orchestrator finished (${appsN} ranked · ${boardsN} ${boardsN === 1 ? "board" : "boards"})`;
        } else {
          titleText = `Orchestrator finished (${entry.ranked_n ?? 0} ranked)`;
        }
        if (entry.tokens_in || entry.tokens_out) {
          subText = `Tokens: ${entry.tokens_in ?? "—"} in / ${entry.tokens_out ?? "—"} out`;
        } else if (entry.outcome) {
          subText = `Outcome: ${entry.outcome}`;
        }
      } else {
        titleText = `Coordinator: ${action}`;
      }
    } else if (ev.startsWith("multi_agent.matcher.")) {
      el.classList.add("trace-matcher");
      badgeText = "MATCHER";
      const action = ev.replace("multi_agent.matcher.", "");
      const isUc3 =
        entry.use_case === "applicant_ranking" ||
        typeof entry.target_jobs_n === "number" ||
        typeof entry.valid_applicants_n === "number";
      if (action === "profile") {
        if (typeof entry.valid_applicants_n === "number") {
          const n = entry.valid_applicants_n;
          titleText = `Extracted ${n} applicant ${n === 1 ? "profile" : "profiles"}`;
          if (entry.invalid_applicants_n) {
            subText = `skipped invalid: ${entry.invalid_applicants_n}`;
          }
        } else {
          titleText = `Extracted profile (${entry.skills_n ?? 0} skills)`;
        }
      } else if (action === "retrieve") {
        if (typeof entry.target_jobs_n === "number") {
          const n = entry.target_jobs_n;
          titleText = `Retrieved ${n} target ${n === 1 ? "job" : "jobs"}`;
        } else {
          titleText = `Retrieved ${entry.projects_n ?? 0} candidate projects`;
        }
      } else if (action === "classify") {
        const n = entry.classified_n ?? 0;
        titleText = isUc3
          ? `Classified ${n} applicant-job ${n === 1 ? "pair" : "pairs"}`
          : `Classified ${n} jobs`;
      } else if (action === "end") {
        titleText = `Matcher done (${entry.stop_reason || "ok"})`;
      } else {
        titleText = `Matcher: ${action}`;
      }
    } else if (ev.startsWith("multi_agent.ranker.")) {
      el.classList.add("trace-ranker");
      badgeText = "RANKER";
      const action = ev.replace("multi_agent.ranker.", "");
      if (action === "rerank") {
        if (typeof entry.pairs_n === "number") {
          const n = entry.pairs_n;
          titleText = `Reranked ${n} applicant-job ${n === 1 ? "pair" : "pairs"}`;
        } else {
          titleText = `Reranked ${entry.filtered_n ?? 0} jobs`;
        }
        subText = `cross-encoder: ${entry.reranker_available ? "active" : "degraded"}`;
      } else if (action === "end") {
        titleText = `Ranker finished (${entry.ranked_n ?? 0} ranked)`;
      } else {
        titleText = `Ranker: ${action}`;
      }
    } else if (ev.startsWith("multi_agent.explainer.")) {
      el.classList.add("trace-explainer");
      badgeText = "EXPLAINER";
      const action = ev.replace("multi_agent.explainer.", "");
      if (action === "end") {
        titleText = `Explainer finished (${entry.explained_n ?? 0} explained)`;
        if (entry.rejected_hallucinations) {
          subText = `rejected hallucinations: ${entry.rejected_hallucinations}`;
        }
      } else {
        titleText = `Explainer: ${action}`;
      }
    } else if (ev.startsWith("job_sync.")) {
      el.classList.add("trace-sync");
      badgeText = "SYNC";
      const action = ev.replace("job_sync.", "").replace(/_/g, " ");
      titleText = `Job Sync: ${action}`;
      const parts = [];
      if (entry.project_id) parts.push(`project: ${String(entry.project_id).slice(0, 8)}`);
      if (typeof entry.jobs_n === "number") parts.push(`jobs: ${entry.jobs_n}`);
      if (entry.routing_key) parts.push(`route: ${entry.routing_key}`);
      subText = parts.join(" · ");
    } else if (ev.startsWith("role_policy.")) {
      el.classList.add("trace-policy");
      badgeText = "POLICY";
      titleText = `Role denied: ${entry.role || "?"} → ${entry.target_name || "?"}`;
    } else if (ev.startsWith("job_match.") || ev.startsWith("tool.")) {
      badgeText = "TOOL";
      titleText = `Tool: ${ev}`;
      if (entry.ms) subText = `${entry.ms}ms`;
    } else {
      badgeText = (entry.level || "INFO").toUpperCase();
      titleText = ev;
      if (entry.ms) subText = `${entry.ms}ms`;
    }

    const top = document.createElement("div");
    top.className = "trace-step-top";

    const topLeft = document.createElement("span");
    topLeft.className = "trace-step-badges";

    const actorKey = resolveActor(entry);
    if (actorKey && ACTOR_META[actorKey]) {
      const actorPill = document.createElement("span");
      actorPill.className = `actor-pill ${ACTOR_META[actorKey].cls}`;
      actorPill.textContent = ACTOR_META[actorKey].label;
      topLeft.appendChild(actorPill);
    }

    const badge = document.createElement("span");
    badge.className = "trace-badge";
    badge.textContent = badgeText;
    topLeft.appendChild(badge);
    top.appendChild(topLeft);

    const time = document.createElement("span");
    time.className = "trace-time";
    time.textContent = timeFormatted;
    top.appendChild(time);

    el.appendChild(top);

    const text = document.createElement("div");
    text.className = "trace-text";
    text.textContent = titleText;
    el.appendChild(text);

    if (entry.why) {
      const whyEl = document.createElement("div");
      whyEl.className = "trace-why";
      whyEl.textContent = `Why: ${entry.why}`;
      el.appendChild(whyEl);
    }

    if (subText) {
      const sub = document.createElement("div");
      sub.className = "trace-subtext";
      sub.textContent = subText;
      el.appendChild(sub);
    }

    if (formulaLines.length) {
      const fList = document.createElement("div");
      fList.className = "trace-formula-list";
      for (const fl of formulaLines) {
        const fItem = document.createElement("div");
        fItem.className = "trace-formula-item";
        fItem.textContent = fl;
        fList.appendChild(fItem);
      }
      el.appendChild(fList);
    }

    const meta = document.createElement("pre");
    meta.className = "log-metadata";
    meta.style.display = "none";
    meta.textContent = JSON.stringify(entry, null, 2);
    el.appendChild(meta);

    el.style.cursor = "pointer";
    el.addEventListener("click", function () {
      meta.style.display = meta.style.display === "none" ? "block" : "none";
    });

    return el;
  }

  function appendLogRowToTable(entry) {
    const tr = document.createElement("tr");
    tr.style.cursor = "pointer";

    // 1. Time (HH:MM:SS)
    const tdTime = document.createElement("td");
    const tsStr = entry.ts || "";
    let timeFormatted = "";
    if (tsStr) {
      const d = new Date(tsStr);
      timeFormatted = d.toTimeString().split(" ")[0];
    }
    tdTime.textContent = timeFormatted;
    tr.appendChild(tdTime);

    // 2. Level Badge
    const tdLevel = document.createElement("td");
    const badge = document.createElement("span");
    const lvl = (entry.level || "INFO").toUpperCase();
    badge.className = `badge-level badge-${lvl.toLowerCase()}`;
    badge.textContent = lvl;
    tdLevel.appendChild(badge);
    tr.appendChild(tdLevel);

    // 3. Event
    const tdEvent = document.createElement("td");
    tdEvent.className = "event-name";
    tdEvent.textContent = entry.event || "log";
    tr.appendChild(tdEvent);

    // 4. Detail
    const tdDetail = document.createElement("td");
    tdDetail.className = "log-detail-cell";
    const detailText = summarizeEntryDetail(entry);
    tdDetail.textContent = detailText || "-";
    if (detailText) tdDetail.setAttribute("title", detailText);
    tr.appendChild(tdDetail);

    // 5. Tokens (In/Out)
    const tdTokens = document.createElement("td");
    if (typeof entry.tokens_in === "number" || typeof entry.tokens_out === "number") {
      tdTokens.textContent = `${entry.tokens_in ?? "—"}/${entry.tokens_out ?? "—"}`;
    } else {
      tdTokens.className = "text-muted";
      tdTokens.textContent = "-";
    }
    tr.appendChild(tdTokens);

    // 6. Latency ms
    const tdLatency = document.createElement("td");
    if (typeof entry.ms === "number") {
      tdLatency.textContent = `${entry.ms}`;
    } else {
      tdLatency.className = "text-muted";
      tdLatency.textContent = "-";
    }
    tr.appendChild(tdLatency);

    const detailTr = document.createElement("tr");
    detailTr.className = "log-detail-row";
    detailTr.style.display = "none";
    const detailTd = document.createElement("td");
    detailTd.setAttribute("colspan", "6");
    const pre = document.createElement("pre");
    pre.className = "log-metadata";
    pre.textContent = JSON.stringify(entry, null, 2);
    detailTd.appendChild(pre);
    detailTr.appendChild(detailTd);

    tr.addEventListener("click", function () {
      detailTr.style.display = detailTr.style.display === "none" ? "" : "none";
    });

    logTableBodyEl.appendChild(tr);
    logTableBodyEl.appendChild(detailTr);
  }

  // Initialization
  initUserId();
  loadSessions();
  initLogs();
})();
