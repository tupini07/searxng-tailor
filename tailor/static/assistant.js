/* Tailor Assistant — Multi-turn AI chat with SearXNG web_search tool loop */
(() => {
  const appEl = document.getElementById("tailor-assistant-app");
  if (!appEl) return;

  const HANDOFF_KEY = "tailor_asst_pending_followup_v1";
  const SIDEBAR_PREF_KEY = "tailor_asst_sidebar_collapsed_v1";
  const MAX_IMAGES = 4;
  const MAX_IMAGE_DIM = 1440;

  const sidebarEl = document.getElementById("tailor-asst-sidebar");
  const backdropEl = document.getElementById("tailor-asst-backdrop");
  const sidebarToggleBtn = document.getElementById("tailor-asst-sidebar-toggle");
  const newBtn = document.getElementById("tailor-asst-new-btn");
  const topNewBtn = document.getElementById("tailor-asst-top-new");
  const searchInput = document.getElementById("tailor-asst-search");
  const threadsEl = document.getElementById("tailor-asst-threads");

  const titleBtn = document.getElementById("tailor-asst-title-btn");
  const titleTextEl = document.getElementById("tailor-asst-title-text");
  const titleInput = document.getElementById("tailor-asst-title-input");

  const scrollEl = document.getElementById("tailor-asst-scroll");
  const setupEl = document.getElementById("tailor-asst-setup");
  const emptyEl = document.getElementById("tailor-asst-empty");
  const messagesEl = document.getElementById("tailor-asst-messages");

  const composerForm = document.getElementById("tailor-asst-composer");
  const attachmentsEl = document.getElementById("tailor-asst-attachments");
  const promptInput = document.getElementById("tailor-asst-input");
  const fileInput = document.getElementById("tailor-asst-file");
  const attachBtn = document.getElementById("tailor-asst-attach-btn");

  const modelBtn = document.getElementById("tailor-asst-model-btn");
  const modelLabelEl = document.getElementById("tailor-asst-model-label");
  const modelMenu = document.getElementById("tailor-asst-model-menu");
  const modelCustomInput = document.getElementById("tailor-asst-model-custom");
  const modelRefreshBtn = document.getElementById("tailor-asst-model-refresh");
  const modelListEl = document.getElementById("tailor-asst-model-list");
  const saveDefaultChk = document.getElementById("tailor-asst-save-default");

  const webBtn = document.getElementById("tailor-asst-web-btn");
  const sendBtn = document.getElementById("tailor-asst-send-btn");
  const stopBtn = document.getElementById("tailor-asst-stop-btn");

  const lightboxEl = document.getElementById("tailor-asst-lightbox");
  const lightboxImg = document.getElementById("tailor-asst-lightbox-img");
  const lightboxClose = document.getElementById("tailor-asst-lightbox-close");

  const state = {
    aiReady: appEl.getAttribute("data-ai-ready") === "1",
    qaModel: "",
    defaultModel: "",
    pinnedModels: [],
    remoteModels: [],
    modelsLoaded: false,
    modelsLoading: false,
    selectedModel: "",
    modelManuallyChosen: false,
    webSearch: true,
    threads: [],
    searchQuery: "",
    activeThreadId:
      new URLSearchParams(window.location.search).get("thread") ||
      appEl.getAttribute("data-initial-thread") ||
      "",
    activeThread: null,
    messages: [],
    pendingImages: [],
    streaming: false,
    abortCtrl: null,
    stickToBottom: true,
  };

  const escapeHtml = (s) =>
    String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const isMobileViewport = () => window.matchMedia("(max-width: 860px)").matches;

  const getClientOverride = () => {
    if (window.TailorAI && typeof window.TailorAI.getClientOverride === "function") {
      return window.TailorAI.getClientOverride();
    }
    return null;
  };

  const formatModelDisplay = (m) => {
    const s = String(m || "").trim();
    if (!s) return "Select model";
    const slashIdx = s.lastIndexOf("/");
    return slashIdx > 0 && slashIdx < s.length - 1 ? s.slice(slashIdx + 1) : s;
  };

  /* === Responsive Sidebar === */
  const applyInitialSidebarState = () => {
    if (isMobileViewport()) {
      appEl.classList.remove("is-sidebar-open");
      if (backdropEl) backdropEl.hidden = true;
    } else {
      try {
        if (localStorage.getItem(SIDEBAR_PREF_KEY) === "1") {
          appEl.classList.add("is-sidebar-collapsed");
        }
      } catch (_) {}
    }
  };

  const closeMobileSidebar = () => {
    appEl.classList.remove("is-sidebar-open");
    if (backdropEl) backdropEl.hidden = true;
  };

  const toggleSidebar = () => {
    if (isMobileViewport()) {
      const opening = !appEl.classList.contains("is-sidebar-open");
      appEl.classList.toggle("is-sidebar-open", opening);
      if (backdropEl) backdropEl.hidden = !opening;
    } else {
      const collapsed = appEl.classList.toggle("is-sidebar-collapsed");
      try {
        localStorage.setItem(SIDEBAR_PREF_KEY, collapsed ? "1" : "0");
      } catch (_) {}
    }
  };

  if (sidebarToggleBtn) sidebarToggleBtn.addEventListener("click", toggleSidebar);
  if (backdropEl) backdropEl.addEventListener("click", closeMobileSidebar);

  /* === Scroll Management === */
  if (scrollEl) {
    scrollEl.addEventListener("scroll", () => {
      const dist = scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight;
      state.stickToBottom = dist < 90;
    });
  }

  const scrollToBottom = (force = false) => {
    if (!scrollEl) return;
    if (force || state.stickToBottom) {
      scrollEl.scrollTop = scrollEl.scrollHeight;
    }
  };

  /* === Markdown, Code Blocks, Citations & <think> Extraction === */
  const extractInlineThink = (rawContent) => {
    let text = String(rawContent || "");
    const thoughts = [];
    text = text.replace(/<think>([\s\S]*?)<\/think>/gi, (_, inner) => {
      if (inner && inner.trim()) thoughts.push(inner.trim());
      return "";
    });
    const openIdx = text.search(/<think>/i);
    let thinkingOpen = false;
    if (openIdx !== -1) {
      const trailing = text.slice(openIdx + 7).trim();
      if (trailing) thoughts.push(trailing);
      text = text.slice(0, openIdx);
      thinkingOpen = true;
    }
    return { cleanContent: text.trimStart(), inlineThought: thoughts.join("\n\n"), thinkingOpen };
  };

  const renderInlineMd = (escaped, sources, citedSet) => {
    const inlineCode = [];
    let out = escaped.replace(/`([^`\n]+)`/g, (_, code) => {
      const id = inlineCode.length;
      inlineCode.push(`<code>${code}</code>`);
      return `@@TAILOR_IC_${id}@@`;
    });

    out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, url) => {
      return `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    });
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, "$1<em>$2</em>");
    out = out.replace(/\[(\d{1,2})\]/g, (full, numStr) => {
      const idx = parseInt(numStr, 10);
      if (!sources || idx < 1 || idx > sources.length) return full;
      citedSet.add(idx);
      const src = sources[idx - 1];
      const titleAttr = escapeHtml(`${src.title || src.domain} — ${src.domain || ""}`);
      const urlAttr = escapeHtml(src.url || "");
      return `<a class="tailor-cite-badge" href="${urlAttr}" target="_blank" rel="noopener noreferrer" title="${titleAttr}">${idx}</a>`;
    });

    out = out.replace(/@@TAILOR_IC_(\d+)@@/g, (_, id) => inlineCode[Number(id)] || "");
    return out;
  };

  const renderAssistantMarkdown = (mdText, sources) => {
    const citedSet = new Set();
    const codeBlocks = [];
    let normalized = String(mdText || "");

    const fenceCount = (normalized.match(/```/g) || []).length;
    if (fenceCount % 2 === 1) {
      normalized += "\n```";
    }

    const withPlaceholders = normalized.replace(/```([a-zA-Z0-9_+#.-]*)[ \t]*\r?\n?([\s\S]*?)```/g, (_, lang, code) => {
      const id = codeBlocks.length;
      const cleanLang = (lang || "text").trim().toLowerCase();
      const trimmedCode = code.replace(/\n$/, "");
      codeBlocks.push(
        `<div class="tailor-code-block">` +
          `<div class="tailor-code-head">` +
            `<span class="tailor-code-lang">${escapeHtml(cleanLang)}</span>` +
            `<button type="button" class="tailor-code-copy" data-copy-code="1">Copy</button>` +
          `</div>` +
          `<pre><code>${escapeHtml(trimmedCode)}</code></pre>` +
        `</div>`
      );
      return `\n@@TAILOR_CB_${id}@@\n`;
    });

    const lines = withPlaceholders.split(/\r?\n/);
    const htmlParts = [];
    let listType = null;
    let paraBuf = [];
    let quoteBuf = [];
    let tableBuf = [];

    const flushPara = () => {
      if (!paraBuf.length) return;
      const joined = paraBuf.map((l) => renderInlineMd(escapeHtml(l), sources, citedSet)).join("<br>");
      htmlParts.push(`<p>${joined}</p>`);
      paraBuf = [];
    };
    const closeList = () => {
      if (!listType) return;
      htmlParts.push(`</${listType}>`);
      listType = null;
    };
    const flushQuote = () => {
      if (!quoteBuf.length) return;
      const inner = quoteBuf.map((l) => renderInlineMd(escapeHtml(l), sources, citedSet)).join("<br>");
      htmlParts.push(`<blockquote>${inner}</blockquote>`);
      quoteBuf = [];
    };
    const flushTable = () => {
      if (!tableBuf.length) return;
      if (tableBuf.length < 2) {
        tableBuf.forEach((r) => paraBuf.push(r));
        tableBuf = [];
        flushPara();
        return;
      }
      const parseRow = (r) =>
        r
          .replace(/^\||\|$/g, "")
          .split("|")
          .map((c) => c.trim());
      const headCells = parseRow(tableBuf[0]);
      const isSep = /^[\s|:-]+$/.test(tableBuf[1]);
      const bodyRows = (isSep ? tableBuf.slice(2) : tableBuf.slice(1)).map(parseRow);
      let tbl = '<div class="tailor-table-wrap"><table><thead><tr>';
      headCells.forEach((c) => {
        tbl += `<th>${renderInlineMd(escapeHtml(c), sources, citedSet)}</th>`;
      });
      tbl += "</tr></thead><tbody>";
      bodyRows.forEach((row) => {
        tbl += "<tr>";
        headCells.forEach((_, idx) => {
          tbl += `<td>${renderInlineMd(escapeHtml(row[idx] || ""), sources, citedSet)}</td>`;
        });
        tbl += "</tr>";
      });
      tbl += "</tbody></table></div>";
      htmlParts.push(tbl);
      tableBuf = [];
    };

    for (const rawLine of lines) {
      const trimmed = rawLine.trim();

      if (trimmed.startsWith("|") && trimmed.endsWith("|") && trimmed.length > 2) {
        flushPara();
        closeList();
        flushQuote();
        tableBuf.push(trimmed);
        continue;
      } else if (tableBuf.length) {
        flushTable();
      }

      if (!trimmed) {
        flushPara();
        closeList();
        flushQuote();
        continue;
      }

      const cbMatch = trimmed.match(/^@@TAILOR_CB_(\d+)@@$/);
      if (cbMatch) {
        flushPara();
        closeList();
        flushQuote();
        htmlParts.push(codeBlocks[Number(cbMatch[1])] || "");
        continue;
      }

      if (/^(?:---+|\*\*\*+)$/.test(trimmed)) {
        flushPara();
        closeList();
        flushQuote();
        htmlParts.push("<hr>");
        continue;
      }

      const quoteMatch = trimmed.match(/^>\s?(.*)$/);
      if (quoteMatch) {
        flushPara();
        closeList();
        quoteBuf.push(quoteMatch[1]);
        continue;
      } else if (quoteBuf.length) {
        flushQuote();
      }

      const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (headingMatch) {
        flushPara();
        closeList();
        const lvl = Math.min(4, headingMatch[1].length + 1);
        htmlParts.push(`<h${lvl}>${renderInlineMd(escapeHtml(headingMatch[2]), sources, citedSet)}</h${lvl}>`);
        continue;
      }

      const ulMatch = trimmed.match(/^[-*•]\s+(.+)$/);
      if (ulMatch) {
        flushPara();
        if (listType !== "ul") {
          closeList();
          listType = "ul";
          htmlParts.push("<ul>");
        }
        htmlParts.push(`<li>${renderInlineMd(escapeHtml(ulMatch[1]), sources, citedSet)}</li>`);
        continue;
      }

      const olMatch = trimmed.match(/^(\d+)\.\s+(.+)$/);
      if (olMatch) {
        flushPara();
        if (listType !== "ol") {
          closeList();
          listType = "ol";
          htmlParts.push(`<ol start="${Number(olMatch[1]) || 1}">`);
        }
        htmlParts.push(`<li>${renderInlineMd(escapeHtml(olMatch[2]), sources, citedSet)}</li>`);
        continue;
      }

      closeList();
      paraBuf.push(trimmed);
    }

    flushTable();
    flushQuote();
    flushPara();
    closeList();
    return { html: htmlParts.join(""), citedSet };
  };

  /* === Trace (Web Search & Reasoning) Renderer === */
  const buildTraceSummaryText = (searches, hasThought, activeStatus) => {
    if (activeStatus) return activeStatus;
    const parts = [];
    if (searches.length) {
      parts.push(`Searched ${searches.length} ${searches.length === 1 ? "query" : "queries"}`);
    }
    if (hasThought) {
      parts.push("Contemplated");
    }
    return parts.join(" · ") || "Processed";
  };

  const renderTraceBox = (container, traceSteps, inlineThought, activeStatus = "", preserveOpen = null) => {
    const searches = (traceSteps || []).filter((t) => t && t.type === "search");
    const reasoningParts = (traceSteps || [])
      .filter((t) => t && t.type === "reasoning" && t.text)
      .map((t) => t.text.trim());
    if (inlineThought && inlineThought.trim()) {
      reasoningParts.push(inlineThought.trim());
    }
    const fullThought = reasoningParts.join("\n\n");

    if (!searches.length && !fullThought && !activeStatus) {
      container.hidden = true;
      container.innerHTML = "";
      return;
    }

    const prevDetails = container.querySelector("details.tailor-asst-trace-details");
    const isOpen = preserveOpen !== null ? preserveOpen : prevDetails ? prevDetails.open : false;
    const summaryLabel = buildTraceSummaryText(searches, Boolean(fullThought), activeStatus);

    let innerHtml = "";
    if (fullThought) {
      innerHtml +=
        `<div class="tailor-asst-trace-section">` +
          `<div class="tailor-asst-trace-label">Reasoning</div>` +
          `<div class="tailor-asst-trace-thought">${escapeHtml(fullThought)}</div>` +
        `</div>`;
    }
    if (searches.length) {
      innerHtml += `<div class="tailor-asst-trace-section"><div class="tailor-asst-trace-label">SearXNG Web Searches</div><div class="tailor-asst-trace-queries">`;
      searches.forEach((s) => {
        const q = String(s.query || "").trim();
        const searchHref = `/search?q=${encodeURIComponent(q)}`;
        const results = Array.isArray(s.results) ? s.results : [];
        innerHtml +=
          `<div class="tailor-asst-query-item">` +
            `<div class="tailor-asst-query-bar">` +
              `<svg viewBox="0 0 18 18" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="8" cy="8" r="5"/><path d="M11.8 11.8L15.5 15.5"/></svg>` +
              `<span class="tailor-asst-query-text">${escapeHtml(q)}</span>` +
              `<span class="tailor-asst-query-count">${results.length} results</span>` +
              `<a class="tailor-asst-query-open" href="${escapeHtml(searchHref)}" target="_blank" rel="noopener noreferrer" title="Open in SearXNG">↗</a>` +
            `</div>`;
        if (results.length) {
          innerHtml += `<div class="tailor-asst-query-results">`;
          results.slice(0, 5).forEach((r) => {
            const fav = r.favicon ? `<img src="${escapeHtml(r.favicon)}" alt="" loading="lazy">` : "";
            innerHtml +=
              `<a class="tailor-asst-query-hit" href="${escapeHtml(r.url || "#")}" target="_blank" rel="noopener noreferrer">` +
                `${fav}<span class="tailor-asst-hit-title">${escapeHtml(r.title || r.domain || "")}</span>` +
                `<span class="tailor-asst-hit-domain">${escapeHtml(r.domain || "")}</span>` +
              `</a>`;
          });
          innerHtml += `</div>`;
        }
        innerHtml += `</div>`;
      });
      innerHtml += `</div></div>`;
    }

    container.hidden = false;
    container.innerHTML =
      `<details class="tailor-asst-trace-details"${isOpen ? " open" : ""}>` +
        `<summary class="tailor-asst-trace-summary">` +
          `${activeStatus ? '<span class="tailor-qa-spinner"></span>' : '<svg class="tailor-asst-trace-icon" viewBox="0 0 18 18" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="9" r="6.8"/><path d="M6.2 9l2 2 3.8-3.8"/></svg>'}` +
          `<span>${escapeHtml(summaryLabel)}</span>` +
          `<svg class="tailor-asst-trace-chev" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 6.2L8 9.8l3.5-3.6"/></svg>` +
        `</summary>` +
        `<div class="tailor-asst-trace-body">${innerHtml}</div>` +
      `</details>`;
  };

  const renderTurnSources = (container, sources, citedSet) => {
    if (!sources || !sources.length) {
      container.hidden = true;
      container.innerHTML = "";
      return;
    }
    const indices = citedSet && citedSet.size
      ? Array.from(citedSet).sort((a, b) => a - b)
      : sources.slice(0, Math.min(5, sources.length)).map((_, i) => i + 1);

    if (!indices.length) {
      container.hidden = true;
      container.innerHTML = "";
      return;
    }

    container.innerHTML = "";
    indices.forEach((idx) => {
      const src = sources[idx - 1];
      if (!src || !src.url) return;
      const a = document.createElement("a");
      a.className = "tailor-qa-source-chip";
      a.href = src.url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.title = src.title || src.domain || "";

      const num = document.createElement("span");
      num.className = "tailor-qa-source-num";
      num.textContent = String(idx);
      a.appendChild(num);

      if (src.favicon) {
        const img = document.createElement("img");
        img.className = "tailor-qa-source-fav";
        img.src = src.favicon;
        img.alt = "";
        a.appendChild(img);
      }

      const host = document.createElement("span");
      host.className = "tailor-qa-source-host";
      host.textContent = src.domain || src.url;
      a.appendChild(host);
      container.appendChild(a);
    });
    container.hidden = false;
  };

  /* === Message DOM Builders === */
  const createUserMessageEl = (msg) => {
    const wrap = document.createElement("article");
    wrap.className = "tailor-asst-msg is-user";
    if (msg.id) wrap.dataset.msgId = String(msg.id);

    const card = document.createElement("div");
    card.className = "tailor-asst-user-card";

    const images = Array.isArray(msg.images) ? msg.images : [];
    if (images.length) {
      const imgRow = document.createElement("div");
      imgRow.className = "tailor-asst-msg-images";
      images.forEach((url) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "tailor-asst-msg-img-btn";
        btn.dataset.previewImg = url;
        const img = document.createElement("img");
        img.src = url;
        img.alt = "Attached image";
        btn.appendChild(img);
        imgRow.appendChild(btn);
      });
      card.appendChild(imgRow);
    }

    const text = String(msg.content || "");
    if (text) {
      const lineCount = text.split(/\r?\n/).length;
      const isLong = lineCount > 9 || text.length > 560;
      const body = document.createElement("div");
      body.className = `tailor-asst-user-text${isLong ? " is-collapsed" : ""}`;
      body.textContent = text;
      card.appendChild(body);

      if (isLong) {
        const moreBtn = document.createElement("button");
        moreBtn.type = "button";
        moreBtn.className = "tailor-asst-show-more";
        moreBtn.innerHTML = `<span>Show more</span> <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 6.2L8 9.8l3.5-3.6"/></svg>`;
        moreBtn.addEventListener("click", () => {
          const collapsed = body.classList.toggle("is-collapsed");
          moreBtn.querySelector("span").textContent = collapsed ? "Show more" : "Show less";
          moreBtn.classList.toggle("is-expanded", !collapsed);
        });
        card.appendChild(moreBtn);
      }
    }

    wrap.appendChild(card);
    return wrap;
  };

  const createAssistantMessageEl = (msg, isLast = false) => {
    const wrap = document.createElement("article");
    wrap.className = "tailor-asst-msg is-assistant";
    if (msg.id) wrap.dataset.msgId = String(msg.id);

    const head = document.createElement("div");
    head.className = "tailor-asst-msg-head";
    const badge = document.createElement("span");
    badge.className = "tailor-asst-msg-avatar";
    badge.innerHTML = `<svg viewBox="0 0 18 18" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M9.8 1.8L3.8 9.4h4.3l-.7 5.2 6-7.6H9.1l.7-5.2z"/></svg>`;
    head.appendChild(badge);

    const modelSpan = document.createElement("span");
    modelSpan.className = "tailor-asst-msg-model";
    modelSpan.textContent = formatModelDisplay(msg.model || state.selectedModel || state.defaultModel || "Assistant");
    head.appendChild(modelSpan);

    const fromQa = Boolean(
      msg.from_quick_answer ||
        msg.meta?.from_quick_answer ||
        (Array.isArray(msg.trace) && msg.trace.some((t) => t && t.type === "quick_answer"))
    );
    if (fromQa) {
      const qaTag = document.createElement("span");
      qaTag.className = "tailor-asst-origin-tag";
      qaTag.textContent = "Quick Answer";
      head.appendChild(qaTag);
    }
    wrap.appendChild(head);

    const traceBox = document.createElement("div");
    traceBox.className = "tailor-asst-trace";
    traceBox.hidden = true;
    wrap.appendChild(traceBox);

    const prose = document.createElement("div");
    prose.className = "tailor-asst-prose";
    wrap.appendChild(prose);

    const sourcesBox = document.createElement("div");
    sourcesBox.className = "tailor-asst-turn-sources";
    sourcesBox.hidden = true;
    wrap.appendChild(sourcesBox);

    const actions = document.createElement("div");
    actions.className = "tailor-asst-turn-actions";
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "tailor-asst-action-btn";
    copyBtn.dataset.copyTurn = "1";
    copyBtn.title = "Copy response";
    copyBtn.innerHTML = `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="5.2" y="5.2" width="8.3" height="8.3" rx="1.5"/><path d="M3.2 10.8H2.7a1.4 1.4 0 0 1-1.4-1.4V2.7a1.4 1.4 0 0 1 1.4-1.4h6.7a1.4 1.4 0 0 1 1.4 1.4v.5"/></svg><span>Copy</span>`;
    actions.appendChild(copyBtn);

    if (isLast) {
      const regenBtn = document.createElement("button");
      regenBtn.type = "button";
      regenBtn.className = "tailor-asst-action-btn";
      regenBtn.dataset.regenTurn = "1";
      regenBtn.title = "Regenerate response";
      regenBtn.innerHTML = `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9"/><path d="M13.5 2.5v3h-3"/></svg><span>Retry</span>`;
      actions.appendChild(regenBtn);
    }
    wrap.appendChild(actions);

    wrap._rawMarkdown = String(msg.content || "");
    const { cleanContent, inlineThought } = extractInlineThink(wrap._rawMarkdown);
    renderTraceBox(traceBox, msg.trace || [], inlineThought, "");
    const rendered = renderAssistantMarkdown(cleanContent, msg.sources || []);
    prose.innerHTML = rendered.html || '<span class="tailor-qa-placeholder">…</span>';
    renderTurnSources(sourcesBox, msg.sources || [], rendered.citedSet);

    wrap._refs = { modelSpan, traceBox, prose, sourcesBox, actions };
    return wrap;
  };

  /* === Viewport State & Rendering === */
  const syncViewVisibility = () => {
    if (!state.aiReady) {
      if (setupEl) setupEl.hidden = false;
      if (emptyEl) emptyEl.hidden = true;
      if (messagesEl) messagesEl.hidden = true;
      return;
    }
    if (setupEl) setupEl.hidden = true;
    const hasMessages = state.messages.length > 0 || state.streaming;
    if (emptyEl) emptyEl.hidden = hasMessages;
    if (messagesEl) messagesEl.hidden = !hasMessages;
  };

  const renderAllMessages = () => {
    if (!messagesEl) return;
    messagesEl.innerHTML = "";
    state.messages.forEach((m, idx) => {
      const isLast = idx === state.messages.length - 1;
      const el = m.role === "user" ? createUserMessageEl(m) : createAssistantMessageEl(m, isLast);
      messagesEl.appendChild(el);
    });
    syncViewVisibility();
    scrollToBottom(true);
  };

  const updateHeaderTitle = (title) => {
    const clean = String(title || "").trim() || "New Thread";
    if (titleTextEl) titleTextEl.textContent = clean;
    const suffix = document.title.includes(" - ") ? document.title.slice(document.title.lastIndexOf(" - ")) : "";
    document.title = `${clean === "New Thread" ? "Assistant" : clean}${suffix}`;
  };

  /* === Sidebar Thread Grouping & Search === */
  const bucketLabelForDate = (val) => {
    if (val === null || val === undefined || val === "") return "Threads";
    let d;
    if (typeof val === "number" || /^\d+(\.\d+)?$/.test(String(val))) {
      const num = Number(val);
      d = new Date(num < 1e12 ? num * 1000 : num);
    } else {
      const iso = String(val);
      d = new Date(iso.endsWith("Z") || iso.includes("+") ? iso : `${iso}Z`);
    }
    if (Number.isNaN(d.getTime())) return "Threads";
    const now = new Date();
    const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const ts = d.getTime();
    if (ts >= startOfToday) return "Today";
    if (ts >= startOfToday - 86400000) return "Yesterday";
    if (ts >= startOfToday - 7 * 86400000) return "Previous 7 Days";
    return "Older";
  };

  const renderThreadsList = () => {
    if (!threadsEl) return;
    threadsEl.innerHTML = "";

    if (!state.threads.length) {
      const empty = document.createElement("div");
      empty.className = "tailor-asst-threads-empty";
      empty.textContent = state.searchQuery ? "No matching threads." : "No saved threads yet.";
      threadsEl.appendChild(empty);
      return;
    }

    let lastBucket = "";
    state.threads.forEach((t) => {
      const bucket = state.searchQuery ? "Search Results" : bucketLabelForDate(t.updated_at);
      if (bucket !== lastBucket) {
        lastBucket = bucket;
        const hdr = document.createElement("div");
        hdr.className = "tailor-asst-threads-group";
        hdr.textContent = bucket;
        threadsEl.appendChild(hdr);
      }

      const item = document.createElement("div");
      item.className = `tailor-asst-thread-item${t.id === state.activeThreadId ? " is-active" : ""}`;
      item.dataset.threadId = t.id;

      const selectBtn = document.createElement("button");
      selectBtn.type = "button";
      selectBtn.className = "tailor-asst-thread-select";
      selectBtn.textContent = t.title || "New Thread";
      selectBtn.title = t.title || "New Thread";
      selectBtn.addEventListener("click", () => {
        openThread(t.id);
        closeMobileSidebar();
      });
      item.appendChild(selectBtn);

      const tools = document.createElement("div");
      tools.className = "tailor-asst-thread-tools";

      const renBtn = document.createElement("button");
      renBtn.type = "button";
      renBtn.className = "tailor-asst-thread-tool";
      renBtn.title = "Rename";
      renBtn.setAttribute("aria-label", "Rename thread");
      renBtn.innerHTML = `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><path d="M11.3 2.2a1.5 1.5 0 0 1 2.1 2.1L5.2 12.5 2 13.3l.8-3.2 8.5-7.9z"/></svg>`;
      renBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        startSidebarInlineRename(item, t);
      });
      tools.appendChild(renBtn);

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "tailor-asst-thread-tool is-danger";
      delBtn.title = "Delete thread";
      delBtn.setAttribute("aria-label", "Delete thread");
      delBtn.innerHTML = `×`;
      delBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        deleteThread(t.id);
      });
      tools.appendChild(delBtn);

      item.appendChild(tools);
      threadsEl.appendChild(item);
    });
  };

  const fetchThreads = async () => {
    try {
      const qs = state.searchQuery ? `?q=${encodeURIComponent(state.searchQuery)}` : "";
      const res = await fetch(`/tailor/assistant/threads${qs}`, {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!res.ok) return;
      const data = await res.json();
      state.threads = Array.isArray(data.threads) ? data.threads : [];
      renderThreadsList();
    } catch (_) {}
  };

  /* === Thread Actions (Open, New, Rename, Delete, Auto-Title) === */
  const syncUrlToThread = (threadId) => {
    const target = threadId ? `/assistant?thread=${encodeURIComponent(threadId)}` : "/assistant";
    if (window.location.pathname + window.location.search !== target) {
      window.history.replaceState({ threadId }, "", target);
    }
  };

  const setWebSearchEnabled = (enabled) => {
    state.webSearch = Boolean(enabled);
    if (webBtn) {
      webBtn.classList.toggle("is-active", state.webSearch);
      webBtn.setAttribute("aria-pressed", state.webSearch ? "true" : "false");
    }
  };

  const setSelectedModel = (modelId) => {
    const clean = String(modelId || "").trim();
    if (!clean) return;
    state.selectedModel = clean;
    if (modelLabelEl) modelLabelEl.textContent = formatModelDisplay(clean);
  };

  const startNewThreadView = () => {
    if (state.abortCtrl) state.abortCtrl.abort();
    state.activeThreadId = "";
    state.activeThread = null;
    state.messages = [];
    state.modelManuallyChosen = false;
    updateHeaderTitle("New Thread");
    setSelectedModel(state.defaultModel || state.qaModel || state.selectedModel);
    syncUrlToThread("");
    renderThreadsList();
    renderAllMessages();
    promptInput?.focus();
  };

  const openThread = async (threadId) => {
    if (!threadId) {
      startNewThreadView();
      return;
    }
    if (state.abortCtrl) state.abortCtrl.abort();
    try {
      const res = await fetch(`/tailor/assistant/threads/${encodeURIComponent(threadId)}`, {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!res.ok) {
        startNewThreadView();
        return;
      }
      const data = await res.json();
      state.activeThreadId = data.thread.id;
      state.activeThread = data.thread;
      state.messages = Array.isArray(data.messages) ? data.messages : [];
      updateHeaderTitle(data.thread.title || "New Thread");
      if (data.thread.model) {
        setSelectedModel(data.thread.model);
      }
      setWebSearchEnabled(data.thread.web_search !== false);
      syncUrlToThread(state.activeThreadId);
      renderThreadsList();
      renderAllMessages();
    } catch (_) {
      startNewThreadView();
    }
  };

  const renameThreadRequest = async (threadId, newTitle) => {
    const trimmed = String(newTitle || "").trim();
    if (!threadId || !trimmed) return;
    try {
      const res = await fetch(`/tailor/assistant/threads/${encodeURIComponent(threadId)}`, {
        method: "PATCH",
        headers: {
          "Content-Type": "application/json",
          "X-Tailor-AI": "1",
        },
        body: JSON.stringify({ title: trimmed }),
      });
      if (!res.ok) return;
      const data = await res.json();
      const updated = data.thread;
      if (updated) {
        state.threads = state.threads.map((t) => (t.id === threadId ? updated : t));
        if (state.activeThreadId === threadId) {
          state.activeThread = updated;
          updateHeaderTitle(updated.title);
        }
        renderThreadsList();
      }
    } catch (_) {}
  };

  const startSidebarInlineRename = (itemEl, thread) => {
    const selectBtn = itemEl.querySelector(".tailor-asst-thread-select");
    if (!selectBtn) return;
    const inp = document.createElement("input");
    inp.type = "text";
    inp.className = "tailor-asst-sidebar-rename";
    inp.value = thread.title || "";
    inp.maxLength = 120;
    selectBtn.replaceWith(inp);
    inp.focus();
    inp.select();

    let finished = false;
    const finish = async (commit) => {
      if (finished) return;
      finished = true;
      const val = inp.value.trim();
      renderThreadsList();
      if (commit && val && val !== thread.title) {
        await renameThreadRequest(thread.id, val);
      }
    };
    inp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        finish(true);
      } else if (e.key === "Escape") {
        e.preventDefault();
        finish(false);
      }
    });
    inp.addEventListener("blur", () => finish(true));
  };

  if (titleBtn && titleInput) {
    titleBtn.addEventListener("click", () => {
      if (!state.activeThreadId) return;
      titleInput.value = state.activeThread?.title || titleTextEl?.textContent || "";
      titleBtn.hidden = true;
      titleInput.hidden = false;
      titleInput.focus();
      titleInput.select();
    });

    const commitTopRename = async (save) => {
      if (titleInput.hidden) return;
      const val = titleInput.value.trim();
      titleInput.hidden = true;
      titleBtn.hidden = false;
      if (save && state.activeThreadId && val && val !== state.activeThread?.title) {
        updateHeaderTitle(val);
        await renameThreadRequest(state.activeThreadId, val);
      }
    };

    titleInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        commitTopRename(true);
      } else if (e.key === "Escape") {
        e.preventDefault();
        commitTopRename(false);
      }
    });
    titleInput.addEventListener("blur", () => commitTopRename(true));
  }

  const deleteThread = async (threadId) => {
    try {
      const res = await fetch(`/tailor/assistant/threads/${encodeURIComponent(threadId)}`, {
        method: "DELETE",
        headers: { "X-Tailor-AI": "1" },
      });
      if (!res.ok) return;
      state.threads = state.threads.filter((t) => t.id !== threadId);
      if (state.activeThreadId === threadId) {
        startNewThreadView();
      } else {
        renderThreadsList();
      }
    } catch (_) {}
  };

  const triggerBackgroundAutotitle = async (threadId) => {
    if (!threadId) return;
    try {
      const payload = {};
      const clientOverride = getClientOverride();
      if (clientOverride) payload.client_config = clientOverride;
      const res = await fetch(`/tailor/assistant/threads/${encodeURIComponent(threadId)}/autotitle`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Tailor-AI": "1",
        },
        body: JSON.stringify(payload),
      });
      if (!res.ok) return;
      const data = await res.json();
      const newTitle = data.title || data.thread?.title;
      if (newTitle) {
        state.threads = state.threads.map((t) => (t.id === threadId ? { ...t, title: newTitle } : t));
        if (state.activeThreadId === threadId) {
          if (state.activeThread) state.activeThread.title = newTitle;
          updateHeaderTitle(newTitle);
        }
        renderThreadsList();
      }
    } catch (_) {}
  };

  /* === Model Picker & Endpoint Discovery === */
  const collectCandidateModels = () => {
    const out = [];
    const seen = new Set();
    const push = (m) => {
      const s = String(m || "").trim();
      if (!s || seen.has(s)) return;
      seen.add(s);
      out.push(s);
    };
    push(state.selectedModel);
    push(state.defaultModel);
    push(state.qaModel);
    state.pinnedModels.forEach(push);
    state.remoteModels.forEach(push);
    return out;
  };

  const persistAssistantModelPrefs = async (nextDefault, nextPinned) => {
    if (window.TailorAI && typeof window.TailorAI.updateBrowserAssistantPrefs === "function") {
      window.TailorAI.updateBrowserAssistantPrefs(nextDefault, nextPinned);
    }
    try {
      await fetch("/tailor/ai/assistant-prefs", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Tailor-AI": "1",
        },
        body: JSON.stringify({
          assistant_model: nextDefault,
          assistant_models: nextPinned,
        }),
      });
    } catch (_) {}
  };

  const selectModelFromMenu = async (modelId) => {
    const clean = String(modelId || "").trim();
    if (!clean) return;
    state.modelManuallyChosen = true;
    setSelectedModel(clean);
    if (!state.pinnedModels.includes(clean)) {
      state.pinnedModels = [clean, ...state.pinnedModels].slice(0, 24);
    }
    const makeDefault = saveDefaultChk ? saveDefaultChk.checked : true;
    if (makeDefault) {
      state.defaultModel = clean;
    }
    persistAssistantModelPrefs(makeDefault ? clean : state.defaultModel, state.pinnedModels);
    if (state.activeThreadId) {
      fetch(`/tailor/assistant/threads/${encodeURIComponent(state.activeThreadId)}`, {
        method: "PATCH",
        headers: {
          "Content-Type": "application/json",
          "X-Tailor-AI": "1",
        },
        body: JSON.stringify({ model: clean }),
      }).catch(() => {});
    }
    if (modelMenu) modelMenu.hidden = true;
    if (modelBtn) modelBtn.setAttribute("aria-expanded", "false");
  };

  const renderModelMenu = () => {
    if (!modelListEl) return;
    const filter = (modelCustomInput?.value || "").trim();
    const filterLower = filter.toLowerCase();
    const all = collectCandidateModels();
    const filtered = filterLower ? all.filter((m) => m.toLowerCase().includes(filterLower)) : all;

    modelListEl.innerHTML = "";

    if (filter && !all.some((m) => m.toLowerCase() === filterLower)) {
      const customBtn = document.createElement("button");
      customBtn.type = "button";
      customBtn.className = "tailor-asst-model-option is-custom";
      customBtn.innerHTML = `<span class="tailor-asst-model-opt-name">Use <strong>${escapeHtml(filter)}</strong></span><span class="tailor-asst-model-tag">Custom</span>`;
      customBtn.addEventListener("click", () => selectModelFromMenu(filter));
      modelListEl.appendChild(customBtn);
    }

    if (state.modelsLoading && !filtered.length) {
      const loadingEl = document.createElement("div");
      loadingEl.className = "tailor-asst-model-empty";
      loadingEl.textContent = "Fetching models from endpoint…";
      modelListEl.appendChild(loadingEl);
      return;
    }

    if (!filtered.length && !filter) {
      const empty = document.createElement("div");
      empty.className = "tailor-asst-model-empty";
      empty.textContent = "Type any model ID above and press Enter.";
      modelListEl.appendChild(empty);
      return;
    }

    filtered.forEach((m) => {
      const row = document.createElement("div");
      row.className = `tailor-asst-model-row${m === state.selectedModel ? " is-selected" : ""}`;

      const optBtn = document.createElement("button");
      optBtn.type = "button";
      optBtn.className = "tailor-asst-model-option";
      optBtn.dataset.selectModel = m;
      const tags = [];
      if (m === state.qaModel) tags.push("Quick Answer");
      if (m === state.defaultModel && m !== state.qaModel) tags.push("Default");
      optBtn.innerHTML =
        `<span class="tailor-asst-model-opt-name">${escapeHtml(m)}</span>` +
        (tags.length ? `<span class="tailor-asst-model-tag">${escapeHtml(tags.join(" · "))}</span>` : "");
      optBtn.addEventListener("click", () => selectModelFromMenu(m));
      row.appendChild(optBtn);

      const isPinned = state.pinnedModels.includes(m);
      const pinBtn = document.createElement("button");
      pinBtn.type = "button";
      pinBtn.className = `tailor-asst-pin-btn${isPinned ? " is-pinned" : ""}`;
      pinBtn.title = isPinned ? "Remove from saved models" : "Pin to saved models";
      pinBtn.textContent = isPinned ? "★" : "☆";
      pinBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        if (state.pinnedModels.includes(m)) {
          state.pinnedModels = state.pinnedModels.filter((x) => x !== m);
        } else {
          state.pinnedModels = [m, ...state.pinnedModels];
        }
        persistAssistantModelPrefs(state.defaultModel, state.pinnedModels);
        renderModelMenu();
      });
      row.appendChild(pinBtn);

      modelListEl.appendChild(row);
    });
  };

  const fetchEndpointModels = async (force = false) => {
    if (state.modelsLoading || (state.modelsLoaded && !force)) return;
    state.modelsLoading = true;
    renderModelMenu();
    try {
      const clientOverride = getClientOverride();
      const res = await fetch(
        "/tailor/ai/models",
        clientOverride
          ? {
              method: "POST",
              headers: { "Content-Type": "application/json", "X-Tailor-AI": "1" },
              body: JSON.stringify({ client_config: clientOverride }),
            }
          : { headers: { Accept: "application/json" }, cache: "no-store" }
      );
      if (res.ok) {
        const data = await res.json();
        if (data.qa_model) state.qaModel = data.qa_model;
        if (data.default_model) state.defaultModel = data.default_model;
        if (Array.isArray(data.saved_models) && data.saved_models.length && !state.pinnedModels.length) {
          state.pinnedModels = data.saved_models;
        }
        state.remoteModels = Array.isArray(data.remote_models) ? data.remote_models : [];
        state.modelsLoaded = true;
      }
    } catch (_) {
    } finally {
      state.modelsLoading = false;
      renderModelMenu();
    }
  };

  if (modelBtn && modelMenu) {
    modelBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const willOpen = modelMenu.hidden;
      modelMenu.hidden = !willOpen;
      modelBtn.setAttribute("aria-expanded", willOpen ? "true" : "false");
      if (willOpen) {
        if (modelCustomInput) modelCustomInput.value = "";
        renderModelMenu();
        fetchEndpointModels(false);
        setTimeout(() => modelCustomInput?.focus(), 20);
      }
    });
  }

  if (modelCustomInput) {
    modelCustomInput.addEventListener("input", renderModelMenu);
    modelCustomInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        const typed = modelCustomInput.value.trim();
        if (typed) {
          selectModelFromMenu(typed);
        }
      } else if (e.key === "Escape") {
        if (modelMenu) modelMenu.hidden = true;
        if (modelBtn) modelBtn.setAttribute("aria-expanded", "false");
      }
    });
  }

  if (modelRefreshBtn) {
    modelRefreshBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      fetchEndpointModels(true);
    });
  }

  document.addEventListener("click", (e) => {
    if (modelMenu && !modelMenu.hidden && !e.target.closest(".tailor-asst-model-picker")) {
      modelMenu.hidden = true;
      if (modelBtn) modelBtn.setAttribute("aria-expanded", "false");
    }
  });

  if (webBtn) {
    webBtn.addEventListener("click", () => {
      setWebSearchEnabled(!state.webSearch);
      if (state.activeThreadId) {
        fetch(`/tailor/assistant/threads/${encodeURIComponent(state.activeThreadId)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json", "X-Tailor-AI": "1" },
          body: JSON.stringify({ web_search: state.webSearch }),
        }).catch(() => {});
      }
    });
  }

  /* === Image Attachments (Upload, Paste, Drag-Drop & Canvas Downscale) === */
  const compressImageFile = (file) =>
    new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error("Could not read image"));
      reader.onload = () => {
        const dataUrl = String(reader.result || "");
        const img = new Image();
        img.onerror = () => reject(new Error("Invalid image file"));
        img.onload = () => {
          let { width, height } = img;
          if (width <= MAX_IMAGE_DIM && height <= MAX_IMAGE_DIM && dataUrl.length < 1_400_000) {
            resolve(dataUrl);
            return;
          }
          const scale = Math.min(1, MAX_IMAGE_DIM / Math.max(width, height));
          width = Math.max(1, Math.round(width * scale));
          height = Math.max(1, Math.round(height * scale));
          const canvas = document.createElement("canvas");
          canvas.width = width;
          canvas.height = height;
          const ctx = canvas.getContext("2d");
          ctx.drawImage(img, 0, 0, width, height);
          const outType = file.type === "image/png" ? "image/png" : "image/jpeg";
          const compressed = canvas.toDataURL(outType, 0.86);
          resolve(compressed.length > 1_900_000 ? canvas.toDataURL("image/jpeg", 0.75) : compressed);
        };
        img.src = dataUrl;
      };
      reader.readAsDataURL(file);
    });

  const renderPendingAttachments = () => {
    if (!attachmentsEl) return;
    if (!state.pendingImages.length) {
      attachmentsEl.hidden = true;
      attachmentsEl.innerHTML = "";
      return;
    }
    attachmentsEl.innerHTML = "";
    state.pendingImages.forEach((url, idx) => {
      const chip = document.createElement("div");
      chip.className = "tailor-asst-att-chip";

      const img = document.createElement("img");
      img.src = url;
      img.alt = `Attachment ${idx + 1}`;
      img.dataset.previewImg = url;
      chip.appendChild(img);

      const rm = document.createElement("button");
      rm.type = "button";
      rm.className = "tailor-asst-att-rm";
      rm.setAttribute("aria-label", "Remove attachment");
      rm.textContent = "×";
      rm.addEventListener("click", () => {
        state.pendingImages.splice(idx, 1);
        renderPendingAttachments();
      });
      chip.appendChild(rm);
      attachmentsEl.appendChild(chip);
    });
    attachmentsEl.hidden = false;
  };

  const addImageFiles = async (fileList) => {
    const files = Array.from(fileList || []).filter((f) => f && f.type && f.type.startsWith("image/"));
    for (const f of files) {
      if (state.pendingImages.length >= MAX_IMAGES) break;
      try {
        const dataUrl = await compressImageFile(f);
        state.pendingImages.push(dataUrl);
      } catch (_) {}
    }
    renderPendingAttachments();
  };

  if (attachBtn && fileInput) {
    attachBtn.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", () => {
      if (fileInput.files?.length) addImageFiles(fileInput.files);
      fileInput.value = "";
    });
  }

  if (promptInput) {
    promptInput.addEventListener("paste", (e) => {
      const items = Array.from(e.clipboardData?.items || []);
      const imgFiles = items
        .filter((it) => it.kind === "file" && it.type.startsWith("image/"))
        .map((it) => it.getAsFile())
        .filter(Boolean);
      if (imgFiles.length) {
        addImageFiles(imgFiles);
      }
    });
  }

  if (composerForm) {
    composerForm.addEventListener("dragover", (e) => {
      if (e.dataTransfer?.types?.includes("Files")) {
        e.preventDefault();
        composerForm.classList.add("is-dragover");
      }
    });
    composerForm.addEventListener("dragleave", () => {
      composerForm.classList.remove("is-dragover");
    });
    composerForm.addEventListener("drop", (e) => {
      composerForm.classList.remove("is-dragover");
      if (e.dataTransfer?.files?.length) {
        const hasImg = Array.from(e.dataTransfer.files).some((f) => f.type.startsWith("image/"));
        if (hasImg) {
          e.preventDefault();
          addImageFiles(e.dataTransfer.files);
        }
      }
    });
  }

  /* === Streaming Chat Submission & Agent Loop Handling === */
  const autoResizeTextarea = () => {
    if (!promptInput) return;
    promptInput.style.height = "auto";
    promptInput.style.height = `${Math.min(220, promptInput.scrollHeight)}px`;
  };

  if (promptInput) {
    promptInput.addEventListener("input", autoResizeTextarea);
    promptInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !isMobileViewport()) {
        e.preventDefault();
        composerForm?.requestSubmit();
      }
    });
  }

  const syncStreamingButtons = () => {
    if (sendBtn) sendBtn.hidden = state.streaming;
    if (stopBtn) stopBtn.hidden = !state.streaming;
  };

  if (stopBtn) {
    stopBtn.addEventListener("click", () => {
      if (state.abortCtrl) state.abortCtrl.abort();
    });
  }

  const sendMessage = async (overrideContent = null, regenerate = false) => {
    if (state.streaming) return;
    if (!state.aiReady) {
      window.TailorAI?.openSettings();
      return;
    }

    const content = overrideContent !== null ? String(overrideContent).trim() : (promptInput?.value || "").trim();
    const images = regenerate ? [] : [...state.pendingImages];

    if (!regenerate && !content && !images.length) {
      promptInput?.focus();
      return;
    }

    if (overrideContent === null && !regenerate && promptInput) {
      promptInput.value = "";
      autoResizeTextarea();
      state.pendingImages = [];
      renderPendingAttachments();
    }

    /* Hide retry buttons on prior assistant turns */
    messagesEl?.querySelectorAll("[data-regen-turn]").forEach((b) => b.remove());

    if (regenerate && state.messages.length && state.messages[state.messages.length - 1].role === "assistant") {
      state.messages.pop();
      const lastDom = messagesEl?.lastElementChild;
      if (lastDom && lastDom.classList.contains("is-assistant")) {
        lastDom.remove();
      }
    } else if (!regenerate) {
      const userMsg = { role: "user", content, images };
      state.messages.push(userMsg);
      messagesEl?.appendChild(createUserMessageEl(userMsg));
    }

    const liveMsg = {
      role: "assistant",
      content: "",
      model: state.selectedModel || state.defaultModel || state.qaModel || "Assistant",
      sources: [],
      trace: [],
    };
    state.messages.push(liveMsg);
    const asstEl = createAssistantMessageEl(liveMsg, true);
    const { modelSpan, traceBox, prose, sourcesBox } = asstEl._refs;
    prose.innerHTML = '<span class="tailor-qa-placeholder"><span class="tailor-qa-spinner"></span> Thinking…</span>';
    messagesEl?.appendChild(asstEl);

    state.stickToBottom = true;
    syncViewVisibility();
    scrollToBottom(true);

    const ctrl = new AbortController();
    state.abortCtrl = ctrl;
    state.streaming = true;
    syncStreamingButtons();

    let rawText = "";
    let reasoningStream = "";
    const traceSteps = [];
    let sources = [];
    let activeTraceStatus = "";

    try {
      const payload = {
        thread_id: state.activeThreadId || "",
        content,
        images,
        model: state.selectedModel || state.defaultModel || "",
        web_search: state.webSearch,
        regenerate,
      };
      const clientOverride = getClientOverride();
      if (clientOverride) payload.client_config = clientOverride;

      const res = await fetch("/tailor/assistant/chat", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Tailor-AI": "1",
        },
        body: JSON.stringify(payload),
        signal: ctrl.signal,
      });

      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        if (errData.needs_config) {
          window.TailorAI?.openSettings();
        }
        throw new Error(errData.error || `HTTP ${res.status}`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const chunks = buf.split("\n\n");
        buf = chunks.pop() || "";

        for (const chunk of chunks) {
          const dataLine = chunk.split("\n").find((l) => l.startsWith("data:"));
          if (!dataLine) continue;
          let evt;
          try {
            evt = JSON.parse(dataLine.slice(5).trim());
          } catch (_) {
            continue;
          }

          if (evt.type === "thread" && evt.thread) {
            state.activeThreadId = evt.thread.id;
            state.activeThread = evt.thread;
            if (evt.model) {
              liveMsg.model = evt.model;
              modelSpan.textContent = formatModelDisplay(evt.model);
            }
            updateHeaderTitle(evt.thread.title || "New Thread");
            syncUrlToThread(state.activeThreadId);
            const exists = state.threads.some((t) => t.id === evt.thread.id);
            state.threads = exists
              ? [evt.thread, ...state.threads.filter((t) => t.id !== evt.thread.id)]
              : [evt.thread, ...state.threads];
            renderThreadsList();
          } else if (evt.type === "search_start") {
            activeTraceStatus = `Searching "${evt.query || "web"}"…`;
            const { inlineThought } = extractInlineThink(rawText);
            renderTraceBox(traceBox, traceSteps, [reasoningStream, inlineThought].filter(Boolean).join("\n\n"), activeTraceStatus);
            prose.innerHTML = `<span class="tailor-qa-placeholder"><span class="tailor-qa-spinner"></span> Searching SearXNG for <strong>${escapeHtml(evt.query || "")}</strong>…</span>`;
            scrollToBottom(false);
          } else if (evt.type === "search_done") {
            traceSteps.push({
              type: "search",
              query: evt.query || "",
              count: evt.count || 0,
              results: evt.results || [],
            });
            if (Array.isArray(evt.sources)) {
              sources = evt.sources;
              liveMsg.sources = sources;
            }
            activeTraceStatus = "Synthesizing results…";
            const { inlineThought } = extractInlineThink(rawText);
            renderTraceBox(traceBox, traceSteps, [reasoningStream, inlineThought].filter(Boolean).join("\n\n"), activeTraceStatus);
            scrollToBottom(false);
          } else if (evt.type === "reasoning" && evt.text) {
            reasoningStream += evt.text;
            activeTraceStatus = "Thinking…";
            const { inlineThought } = extractInlineThink(rawText);
            renderTraceBox(traceBox, traceSteps, [reasoningStream, inlineThought].filter(Boolean).join("\n\n"), activeTraceStatus);
          } else if (evt.type === "delta" && evt.text) {
            rawText += evt.text;
            liveMsg.content = rawText;
            const { cleanContent, inlineThought, thinkingOpen } = extractInlineThink(rawText);
            activeTraceStatus = thinkingOpen ? "Thinking…" : "";
            renderTraceBox(traceBox, traceSteps, [reasoningStream, inlineThought].filter(Boolean).join("\n\n"), activeTraceStatus);
            if (cleanContent) {
              const rendered = renderAssistantMarkdown(cleanContent, sources);
              prose.innerHTML = rendered.html;
              renderTurnSources(sourcesBox, sources, rendered.citedSet);
            } else if (thinkingOpen) {
              prose.innerHTML = '<span class="tailor-qa-placeholder"><span class="tailor-qa-spinner"></span> Thinking…</span>';
            }
            asstEl._rawMarkdown = cleanContent || rawText;
            scrollToBottom(false);
          } else if (evt.type === "title" && evt.title) {
            if (state.activeThread && state.activeThread.id === evt.thread_id) {
              state.activeThread.title = evt.title;
              updateHeaderTitle(evt.title);
            }
            state.threads = state.threads.map((t) => (t.id === evt.thread_id ? { ...t, title: evt.title } : t));
            renderThreadsList();
          } else if (evt.type === "saved" || evt.type === "done") {
            if (Array.isArray(evt.sources)) sources = evt.sources;
            const incomingTrace = Array.isArray(evt.trace)
              ? evt.trace
              : Array.isArray(evt.steps)
                ? evt.steps
                : null;
            if (incomingTrace) {
              liveMsg.trace = incomingTrace;
            }
            liveMsg.sources = sources;
            if (evt.message_id) asstEl.dataset.msgId = String(evt.message_id);
          } else if (evt.type === "error") {
            throw new Error(evt.error || "Assistant request failed");
          }
        }
      }

      const { cleanContent, inlineThought } = extractInlineThink(rawText);
      const finalTrace = liveMsg.trace?.length
        ? liveMsg.trace
        : [
            ...(reasoningStream ? [{ type: "reasoning", text: reasoningStream }] : []),
            ...traceSteps,
          ];
      renderTraceBox(traceBox, finalTrace, inlineThought, "");
      if (cleanContent.trim()) {
        const rendered = renderAssistantMarkdown(cleanContent, sources);
        prose.innerHTML = rendered.html;
        renderTurnSources(sourcesBox, sources, rendered.citedSet);
        asstEl._rawMarkdown = cleanContent;
      } else {
        prose.innerHTML = '<span class="tailor-qa-placeholder">No response returned by the model.</span>';
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        const { cleanContent, inlineThought } = extractInlineThink(rawText);
        renderTraceBox(traceBox, traceSteps, [reasoningStream, inlineThought].filter(Boolean).join("\n\n"), "");
        if (!cleanContent.trim()) {
          prose.innerHTML = '<span class="tailor-qa-placeholder">Generation stopped.</span>';
        }
      } else {
        renderTraceBox(traceBox, traceSteps, reasoningStream, "");
        prose.innerHTML = `<div class="tailor-qa-error">${escapeHtml(err?.message || "Assistant failed")}</div>`;
      }
    } finally {
      if (state.abortCtrl === ctrl) {
        state.streaming = false;
        state.abortCtrl = null;
        syncStreamingButtons();
      }
    }
  };

  if (composerForm) {
    composerForm.addEventListener("submit", (e) => {
      e.preventDefault();
      sendMessage(null, false);
    });
  }

  /* === Delegated Clicks (Copy Code, Copy Turn, Retry, Starter Chips, Image Lightbox) === */
  document.addEventListener("click", (e) => {
    const starter = e.target.closest(".tailor-asst-starter");
    if (starter) {
      const prompt = starter.getAttribute("data-prompt") || "";
      if (prompt) sendMessage(prompt, false);
      return;
    }

    const codeCopy = e.target.closest("[data-copy-code]");
    if (codeCopy) {
      const codeEl = codeCopy.closest(".tailor-code-block")?.querySelector("pre code");
      if (codeEl && navigator.clipboard) {
        navigator.clipboard.writeText(codeEl.textContent || "").then(() => {
          codeCopy.textContent = "Copied ✓";
          setTimeout(() => {
            codeCopy.textContent = "Copy";
          }, 1500);
        });
      }
      return;
    }

    const turnCopy = e.target.closest("[data-copy-turn]");
    if (turnCopy) {
      const msgEl = turnCopy.closest(".tailor-asst-msg");
      const raw = msgEl?._rawMarkdown || msgEl?.querySelector(".tailor-asst-prose")?.innerText || "";
      if (raw && navigator.clipboard) {
        navigator.clipboard.writeText(raw).then(() => {
          const span = turnCopy.querySelector("span");
          if (span) {
            span.textContent = "Copied ✓";
            setTimeout(() => {
              span.textContent = "Copy";
            }, 1500);
          }
        });
      }
      return;
    }

    const regenBtn = e.target.closest("[data-regen-turn]");
    if (regenBtn) {
      sendMessage("", true);
      return;
    }

    const imgPreview = e.target.closest("[data-preview-img]");
    if (imgPreview && lightboxEl && lightboxImg) {
      lightboxImg.src = imgPreview.getAttribute("data-preview-img") || "";
      lightboxEl.hidden = false;
      return;
    }

    if (e.target === lightboxEl || e.target === lightboxClose) {
      if (lightboxEl) lightboxEl.hidden = true;
    }
  });

  if (newBtn) {
    newBtn.addEventListener("click", () => {
      startNewThreadView();
      closeMobileSidebar();
    });
  }
  if (topNewBtn) {
    topNewBtn.addEventListener("click", () => {
      startNewThreadView();
      closeMobileSidebar();
    });
  }

  let searchTimer = null;
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.searchQuery = searchInput.value.trim();
        fetchThreads();
      }, 160);
    });
  }

  /* React live when user configures or updates AI settings in modal */
  window.addEventListener("tailor:ai-status-changed", (e) => {
    const d = e.detail || {};
    const prevDefault = state.defaultModel || state.qaModel;
    state.aiReady = Boolean(d.ready);
    state.qaModel = d.model || state.qaModel;
    state.defaultModel = d.assistant_model || d.model || state.defaultModel;
    const nextDefault = state.defaultModel || state.qaModel;
    if (Array.isArray(d.assistant_models)) {
      state.pinnedModels = d.assistant_models;
    }
    if (
      !state.selectedModel ||
      state.selectedModel === "Model" ||
      (!state.activeThreadId && (!state.modelManuallyChosen || prevDefault !== nextDefault))
    ) {
      setSelectedModel(nextDefault);
    }
    state.modelsLoaded = false;
    syncViewVisibility();
  });

  /* === Bootstrap === */
  const init = async () => {
    applyInitialSidebarState();

    if (window.TailorAI && typeof window.TailorAI.refreshConfig === "function") {
      await window.TailorAI.refreshConfig();
      const s = window.TailorAI.getState();
      state.aiReady = Boolean(s.ready);
      state.qaModel = s.model || "";
      state.defaultModel = s.assistant_model || s.model || "";
      state.pinnedModels = Array.isArray(s.assistant_models) ? [...s.assistant_models] : [];
    }
    setSelectedModel(state.defaultModel || state.qaModel || "Model");
    syncViewVisibility();

    await fetchThreads();

    let handoff = null;
    try {
      const rawHandoff = sessionStorage.getItem(HANDOFF_KEY);
      if (rawHandoff) {
        sessionStorage.removeItem(HANDOFF_KEY);
        const parsed = JSON.parse(rawHandoff);
        if (parsed && (!parsed.ts || Date.now() - parsed.ts < 120_000)) {
          handoff = parsed;
        }
      }
    } catch (_) {}

    if (state.activeThreadId) {
      await openThread(state.activeThreadId);
      if (handoff && handoff.thread_id === state.activeThreadId) {
        if (handoff.autotitle) {
          triggerBackgroundAutotitle(state.activeThreadId);
        }
        if (handoff.followup && state.aiReady) {
          await sendMessage(handoff.followup, false);
        }
      }
    } else {
      syncViewVisibility();
      promptInput?.focus();
    }
  };

  init();
})();
