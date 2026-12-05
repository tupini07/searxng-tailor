(function () {
  "use strict";

  const root = document.getElementById("tailor-proofread-app");
  if (!root) return;

  const READING_LEVELS = [
    {
      value: "standard",
      title: "Standard (Context-Appropriate)",
      desc: "Natural, context-appropriate writing with no simplification",
    },
    {
      value: "A1",
      title: "CEFR A1 (Beginner)",
      desc: "Very simple everyday words and short, direct sentences",
    },
    {
      value: "A2",
      title: "CEFR A2 (Elementary)",
      desc: "High-frequency vocabulary and clear, straightforward phrasing",
    },
    {
      value: "B1",
      title: "CEFR B1 (Intermediate)",
      desc: "Clear standard language suitable for general readers",
    },
    {
      value: "B2",
      title: "CEFR B2 (Upper-Intermediate)",
      desc: "Fluent, detailed prose with accessible structure",
    },
    {
      value: "C1",
      title: "CEFR C1 (Advanced)",
      desc: "Nuanced, well-structured prose for fluent readers",
    },
    {
      value: "C2",
      title: "CEFR C2 (Mastery)",
      desc: "Sophisticated, idiomatic, publication-grade prose",
    },
  ];

  const DEFAULT_OPTIONS = {
    model: "",
    formality: "standard",
    writing_style: "general",
    correction_level: "standard",
    reading_level: "standard",
    language: "auto",
    context: "",
  };

  const AUTO_DEBOUNCE_MAX_CHARS = 2400;
  const DRAFT_STORAGE_KEY = "tailor.proofread.draft.v1";

  const state = {
    aiReady: root.dataset.aiReady === "1",
    options: Object.assign({}, DEFAULT_OPTIONS),
    presets: [],
    activePresetId: "",
    quickModel: "",
    assistantModel: "",
    pinnedModels: [],
    discoveredModels: [],
    modelsLoaded: false,
    viewMode: "diff",
    streaming: false,
    abortCtrl: null,
    sourceSnapshot: "",
    rawCorrected: "",
    hunks: [],
    revertedHunks: new Set(),
    undoInputSnapshot: null,
    saveTimer: null,
    autoRunTimer: null,
  };

  const els = {
    setup: document.getElementById("tailor-pr-setup"),
    workspace: document.getElementById("tailor-pr-workspace"),
    modelBtn: document.getElementById("tailor-pr-model-btn"),
    modelLabel: document.getElementById("tailor-pr-model-label"),
    modelMenu: document.getElementById("tailor-pr-model-menu"),
    modelFilter: document.getElementById("tailor-pr-model-filter"),
    modelRefresh: document.getElementById("tailor-pr-model-refresh"),
    modelList: document.getElementById("tailor-pr-model-list"),
    langSelect: document.getElementById("tailor-pr-lang"),
    stats: document.getElementById("tailor-pr-stats"),
    clearBtn: document.getElementById("tailor-pr-clear-btn"),
    pasteBtn: document.getElementById("tailor-pr-paste-btn"),
    optionsBtn: document.getElementById("tailor-pr-options-btn"),
    optionsBadge: document.getElementById("tailor-pr-options-badge"),
    popover: document.getElementById("tailor-pr-popover"),
    popoverBackdrop: document.getElementById("tailor-pr-popover-backdrop"),
    presetSelect: document.getElementById("tailor-pr-preset-select"),
    presetNewToggle: document.getElementById("tailor-pr-preset-new-toggle"),
    presetCreateWrap: document.getElementById("tailor-pr-preset-create"),
    presetNameInput: document.getElementById("tailor-pr-preset-name"),
    presetSaveBtn: document.getElementById("tailor-pr-preset-save-btn"),
    presetUpdateBtn: document.getElementById("tailor-pr-preset-update"),
    presetDeleteBtn: document.getElementById("tailor-pr-preset-delete"),
    resetBtn: document.getElementById("tailor-pr-reset-btn"),
    readingTitle: document.getElementById("tailor-pr-reading-title"),
    readingRange: document.getElementById("tailor-pr-reading-range"),
    readingDesc: document.getElementById("tailor-pr-reading-desc"),
    contextBox: document.getElementById("tailor-pr-context"),
    contextCount: document.getElementById("tailor-pr-context-count"),
    runBtn: document.getElementById("tailor-pr-run-btn"),
    input: document.getElementById("tailor-pr-input"),
    status: document.getElementById("tailor-pr-status"),
    viewDiffBtn: document.getElementById("tailor-pr-view-diff"),
    viewCleanBtn: document.getElementById("tailor-pr-view-clean"),
    applyBtn: document.getElementById("tailor-pr-apply-btn"),
    copyBtn: document.getElementById("tailor-pr-copy-btn"),
    copyLabel: document.getElementById("tailor-pr-copy-label"),
    output: document.getElementById("tailor-pr-output"),
  };

  function apiHeaders(extra) {
    return Object.assign(
      {
        "Content-Type": "application/json",
        "X-Tailor-AI": "1",
      },
      extra || {}
    );
  }

  function getClientOverride() {
    if (window.TailorAI && typeof window.TailorAI.getClientOverride === "function") {
      return window.TailorAI.getClientOverride();
    }
    return null;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  /* =====================================================================
   * Fine-grained Word / Punctuation / Markdown Myers Diff Engine
   * ===================================================================== */

  const TOKEN_RE = /\r?\n|[ \t]+|\[blank\]|[A-Za-z0-9_'\u2019\u00C0-\u024F]+|[^\sA-Za-z0-9_]/g;

  function tokenizeWords(text) {
    if (!text) return [];
    return text.match(TOKEN_RE) || [];
  }

  function myersDiffTokens(a, b, maxD) {
    const n = a.length;
    const m = b.length;
    if (n === 0 && m === 0) return [];
    if (n === 0) return b.map(function (tok) { return { type: "ins", text: tok }; });
    if (m === 0) return a.map(function (tok) { return { type: "del", text: tok }; });

    let start = 0;
    while (start < n && start < m && a[start] === b[start]) {
      start++;
    }
    let endA = n;
    let endB = m;
    while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
      endA--;
      endB--;
    }

    const prefixOps = [];
    for (let i = 0; i < start; i++) {
      prefixOps.push({ type: "eq", text: a[i] });
    }
    const suffixOps = [];
    for (let i = endA; i < n; i++) {
      suffixOps.push({ type: "eq", text: a[i] });
    }

    const subA = a.slice(start, endA);
    const subB = b.slice(start, endB);
    const N = subA.length;
    const M = subB.length;

    if (N === 0 && M === 0) {
      return prefixOps.concat(suffixOps);
    }
    if (N === 0) {
      return prefixOps
        .concat(subB.map(function (t) { return { type: "ins", text: t }; }))
        .concat(suffixOps);
    }
    if (M === 0) {
      return prefixOps
        .concat(subA.map(function (t) { return { type: "del", text: t }; }))
        .concat(suffixOps);
    }

    const limit = maxD || 1800;
    const max = N + M;
    if (max > limit * 3) {
      return null;
    }

    const offset = max + 1;
    const v = new Int32Array(2 * offset + 2);
    const trace = [];
    let foundD = -1;

    for (let d = 0; d <= Math.min(max, limit); d++) {
      trace.push(v.slice());
      for (let k = -d; k <= d; k += 2) {
        const idx = k + offset;
        let x;
        if (k === -d || (k !== d && v[idx - 1] < v[idx + 1])) {
          x = v[idx + 1];
        } else {
          x = v[idx - 1] + 1;
        }
        let y = x - k;
        while (x < N && y < M && subA[x] === subB[y]) {
          x++;
          y++;
        }
        v[idx] = x;
        if (x >= N && y >= M) {
          foundD = d;
          break;
        }
      }
      if (foundD !== -1) break;
    }

    if (foundD === -1) {
      return null;
    }

    const midOps = [];
    let x = N;
    let y = M;
    for (let d = foundD; d > 0; d--) {
      const vPrev = trace[d];
      const k = x - y;
      const idx = k + offset;
      let prevK;
      if (k === -d || (k !== d && vPrev[idx - 1] < vPrev[idx + 1])) {
        prevK = k + 1;
      } else {
        prevK = k - 1;
      }
      const prevX = vPrev[prevK + offset];
      const prevY = prevX - prevK;

      while (x > prevX && y > prevY) {
        midOps.push({ type: "eq", text: subA[x - 1] });
        x--;
        y--;
      }
      if (x === prevX) {
        midOps.push({ type: "ins", text: subB[y - 1] });
        y--;
      } else {
        midOps.push({ type: "del", text: subA[x - 1] });
        x--;
      }
    }
    while (x > 0 && y > 0) {
      midOps.push({ type: "eq", text: subA[x - 1] });
      x--;
      y--;
    }
    midOps.reverse();
    return prefixOps.concat(midOps).concat(suffixOps);
  }

  function computeDiffSegments(srcText, outText) {
    const srcNorm = String(srcText || "").replace(/\r\n/g, "\n");
    const outNorm = String(outText || "").replace(/\r\n/g, "\n");
    if (srcNorm === outNorm) {
      return outNorm ? [{ kind: "eq", text: outNorm }] : [];
    }

    let ops = myersDiffTokens(tokenizeWords(srcNorm), tokenizeWords(outNorm), 1800);
    if (!ops) {
      // Fallback for huge edits: line-level Myers diff, then word-diff inside replaced blocks
      const srcLines = srcNorm.match(/[^\n]*\n|[^\n]+/g) || [];
      const outLines = outNorm.match(/[^\n]*\n|[^\n]+/g) || [];
      const lineOps = myersDiffTokens(srcLines, outLines, 1600);
      if (!lineOps) {
        ops = [
          { type: "del", text: srcNorm },
          { type: "ins", text: outNorm },
        ];
      } else {
        ops = [];
        let i = 0;
        while (i < lineOps.length) {
          if (lineOps[i].type === "eq") {
            ops.push(lineOps[i]);
            i++;
          } else {
            let delBlock = "";
            let insBlock = "";
            while (i < lineOps.length && lineOps[i].type !== "eq") {
              if (lineOps[i].type === "del") delBlock += lineOps[i].text;
              else insBlock += lineOps[i].text;
              i++;
            }
            const subWordOps = myersDiffTokens(
              tokenizeWords(delBlock),
              tokenizeWords(insBlock),
              900
            );
            if (subWordOps) {
              for (let j = 0; j < subWordOps.length; j++) ops.push(subWordOps[j]);
            } else {
              if (delBlock) ops.push({ type: "del", text: delBlock });
              if (insBlock) ops.push({ type: "ins", text: insBlock });
            }
          }
        }
      }
    }

    // Group adjacent non-equal ops into unified hunks
    const rawSegments = [];
    let idx = 0;
    while (idx < ops.length) {
      if (ops[idx].type === "eq") {
        let eqText = "";
        while (idx < ops.length && ops[idx].type === "eq") {
          eqText += ops[idx].text;
          idx++;
        }
        rawSegments.push({ kind: "eq", text: eqText });
      } else {
        let delText = "";
        let insText = "";
        while (idx < ops.length && ops[idx].type !== "eq") {
          if (ops[idx].type === "del") delText += ops[idx].text;
          else insText += ops[idx].text;
          idx++;
        }
        if (delText === insText) {
          if (delText) rawSegments.push({ kind: "eq", text: delText });
        } else {
          rawSegments.push({
            kind: "hunk",
            delText: delText,
            insText: insText,
          });
        }
      }
    }

    // Coalesce split word/phrase hunks separated only by horizontal spaces
    // (e.g. "alot" -> "a lot", "web site" -> "website", "assumes" -> "assume that")
    const WORD_CHAR_RE = /[A-Za-z0-9\u00C0-\u024F]/;
    const END_PUNCT_RE = /[,.;:!?]$/;
    let mergedChanged = true;
    while (mergedChanged) {
      mergedChanged = false;
      for (let i = 0; i + 2 < rawSegments.length; i++) {
        const left = rawSegments[i];
        const mid = rawSegments[i + 1];
        const right = rawSegments[i + 2];
        if (
          left.kind === "hunk" &&
          mid.kind === "eq" &&
          /^[ \t]+$/.test(mid.text) &&
          right.kind === "hunk"
        ) {
          const hasPureSide =
            !left.delText || !left.insText || !right.delText || !right.insText;
          const leftHasWord = WORD_CHAR_RE.test(left.delText + left.insText);
          const rightHasWord = WORD_CHAR_RE.test(right.delText + right.insText);
          const leftEndsClause =
            END_PUNCT_RE.test(left.delText.trim()) ||
            END_PUNCT_RE.test(left.insText.trim());
          if (hasPureSide && leftHasWord && rightHasWord && !leftEndsClause) {
            rawSegments.splice(i, 3, {
              kind: "hunk",
              delText: left.delText + mid.text + right.delText,
              insText: left.insText + mid.text + right.insText,
            });
            mergedChanged = true;
            break;
          }
        }
      }
    }

    // Move common leading/trailing whitespace shared by delText & insText into adjacent eq segments
    const trimmedSegments = [];
    for (let i = 0; i < rawSegments.length; i++) {
      const seg = rawSegments[i];
      if (seg.kind !== "hunk") {
        trimmedSegments.push(seg);
        continue;
      }
      let d = seg.delText;
      let s = seg.insText;
      let leadEq = "";
      let trailEq = "";
      while (d.length > 0 && s.length > 0 && d[0] === s[0] && /\s/.test(d[0])) {
        leadEq += d[0];
        d = d.slice(1);
        s = s.slice(1);
      }
      while (
        d.length > 0 &&
        s.length > 0 &&
        d[d.length - 1] === s[s.length - 1] &&
        /\s/.test(d[d.length - 1])
      ) {
        trailEq = d[d.length - 1] + trailEq;
        d = d.slice(0, -1);
        s = s.slice(0, -1);
      }
      if (leadEq) trimmedSegments.push({ kind: "eq", text: leadEq });
      if (d === s) {
        if (d) trimmedSegments.push({ kind: "eq", text: d });
      } else {
        trimmedSegments.push({ kind: "hunk", delText: d, insText: s });
      }
      if (trailEq) trimmedSegments.push({ kind: "eq", text: trailEq });
    }

    // Merge consecutive eq segments and assign final hunk IDs
    const segments = [];
    let hunkIndex = 0;
    for (let i = 0; i < trimmedSegments.length; i++) {
      const seg = trimmedSegments[i];
      if (seg.kind === "eq") {
        if (!seg.text) continue;
        if (segments.length && segments[segments.length - 1].kind === "eq") {
          segments[segments.length - 1].text += seg.text;
        } else {
          segments.push({ kind: "eq", text: seg.text });
        }
      } else {
        segments.push({
          kind: "hunk",
          id: hunkIndex++,
          delText: seg.delText,
          insText: seg.insText,
        });
      }
    }
    return segments;
  }

  function getAcceptedText() {
    if (!state.hunks.length) {
      return state.rawCorrected || "";
    }
    let out = "";
    for (let i = 0; i < state.hunks.length; i++) {
      const seg = state.hunks[i];
      if (seg.kind === "eq") {
        out += seg.text;
      } else if (state.revertedHunks.has(seg.id)) {
        out += seg.delText;
      } else {
        out += seg.insText;
      }
    }
    return out;
  }

  function countTotalHunks() {
    let total = 0;
    for (let i = 0; i < state.hunks.length; i++) {
      if (state.hunks[i].kind === "hunk") total++;
    }
    return total;
  }

  function countActiveHunks() {
    let active = 0;
    for (let i = 0; i < state.hunks.length; i++) {
      const seg = state.hunks[i];
      if (seg.kind === "hunk" && !state.revertedHunks.has(seg.id)) {
        active++;
      }
    }
    return active;
  }

  /* =====================================================================
   * Rendering & UI Sync
   * ===================================================================== */

  function syncWorkspaceVisibility() {
    if (els.setup) els.setup.hidden = state.aiReady;
    if (els.workspace) els.workspace.hidden = !state.aiReady;
  }

  function effectiveModelName() {
    return (
      state.options.model ||
      state.quickModel ||
      state.assistantModel ||
      "Default model"
    );
  }

  function syncModelButton() {
    if (!els.modelLabel) return;
    const label = state.options.model
      ? state.options.model
      : (state.quickModel || state.assistantModel || "Auto model");
    els.modelLabel.textContent = label;
  }

  function renderModelList() {
    if (!els.modelList) return;
    const filter = ((els.modelFilter && els.modelFilter.value) || "").trim().toLowerCase();
    const seen = new Set();
    const candidates = [];

    function pushModel(id, tag) {
      const clean = String(id || "").trim();
      if (!clean || seen.has(clean)) return;
      seen.add(clean);
      candidates.push({ id: clean, tag: tag || "" });
    }

    if (state.quickModel) pushModel(state.quickModel, "Quick Answer");
    if (state.assistantModel) pushModel(state.assistantModel, "Assistant");
    (state.pinnedModels || []).forEach(function (m) {
      pushModel(m, "Pinned");
    });
    (state.discoveredModels || []).forEach(function (m) {
      pushModel(m, "");
    });
    if (state.options.model) {
      pushModel(state.options.model, "Selected");
    }

    const filtered = candidates.filter(function (item) {
      return !filter || item.id.toLowerCase().indexOf(filter) !== -1;
    });

    let html = "";
    const autoSelected = !state.options.model;
    if (!filter) {
      html +=
        '<div class="tailor-asst-model-row' +
        (autoSelected ? " is-selected" : "") +
        '">' +
        '<button type="button" class="tailor-asst-model-option" data-select-model="">' +
        '<span class="tailor-asst-model-opt-name">Default (' +
        escapeHtml(state.quickModel || state.assistantModel || "Endpoint default") +
        ")</span>" +
        '<span class="tailor-asst-model-tag">Auto</span>' +
        "</button></div>";
    }

    const rawTyped = ((els.modelFilter && els.modelFilter.value) || "").trim();
    if (rawTyped && !seen.has(rawTyped)) {
      html +=
        '<button type="button" class="tailor-asst-model-option is-custom" data-select-model="' +
        escapeHtml(rawTyped) +
        '">' +
        '<span class="tailor-asst-model-opt-name">Use "' +
        escapeHtml(rawTyped) +
        '"</span>' +
        '<span class="tailor-asst-model-tag">Custom</span>' +
        "</button>";
    }

    if (!filtered.length && !rawTyped) {
      html += '<div class="tailor-asst-model-empty">No models discovered yet.</div>';
    } else {
      filtered.forEach(function (item) {
        const isSel = state.options.model === item.id;
        html +=
          '<div class="tailor-asst-model-row' +
          (isSel ? " is-selected" : "") +
          '">' +
          '<button type="button" class="tailor-asst-model-option" data-select-model="' +
          escapeHtml(item.id) +
          '">' +
          '<span class="tailor-asst-model-opt-name">' +
          escapeHtml(item.id) +
          "</span>" +
          (item.tag
            ? '<span class="tailor-asst-model-tag">' + escapeHtml(item.tag) + "</span>"
            : "") +
          "</button></div>";
      });
    }

    els.modelList.innerHTML = html;
  }

  async function fetchEndpointModels(force) {
    if (!state.aiReady) return;
    if (state.modelsLoaded && !force) {
      renderModelList();
      return;
    }
    try {
      const clientOverride = getClientOverride();
      const resp = await fetch(
        "/tailor/ai/models",
        clientOverride
          ? {
              method: "POST",
              headers: apiHeaders(),
              body: JSON.stringify({ client_config: clientOverride }),
            }
          : {
              method: "GET",
              headers: { Accept: "application/json" },
              cache: "no-store",
            }
      );
      if (!resp.ok) return;
      const data = await resp.json();
      if (data) {
        const list = Array.isArray(data.models)
          ? data.models
          : Array.isArray(data.remote_models)
          ? data.remote_models
          : [];
        state.discoveredModels = list;
        if (data.qa_model && !state.quickModel) state.quickModel = data.qa_model;
        if (data.default_model && !state.assistantModel) state.assistantModel = data.default_model;
        state.modelsLoaded = true;
      }
    } catch (_err) {
      // Ignore transient model list errors
    }
    renderModelList();
  }

  function isOptionsCustomized() {
    if (state.activePresetId) return true;
    return (
      state.options.formality !== DEFAULT_OPTIONS.formality ||
      state.options.writing_style !== DEFAULT_OPTIONS.writing_style ||
      state.options.correction_level !== DEFAULT_OPTIONS.correction_level ||
      state.options.reading_level !== DEFAULT_OPTIONS.reading_level ||
      Boolean((state.options.context || "").trim())
    );
  }

  function findActivePreset() {
    if (!state.activePresetId) return null;
    for (let i = 0; i < state.presets.length; i++) {
      if (state.presets[i].id === state.activePresetId) return state.presets[i];
    }
    return null;
  }

  function activePresetHasUnsavedDiff() {
    const p = findActivePreset();
    if (!p) return false;
    return (
      (p.formality || "standard") !== state.options.formality ||
      (p.writing_style || "general") !== state.options.writing_style ||
      (p.correction_level || "standard") !== state.options.correction_level ||
      (p.reading_level || "standard") !== state.options.reading_level ||
      (p.language || "auto") !== state.options.language ||
      (p.context || "") !== (state.options.context || "")
    );
  }

  function syncOptionsUI() {
    if (els.langSelect) {
      els.langSelect.value = state.options.language || "auto";
    }

    document
      .querySelectorAll('[data-opt-group="formality"] [data-val]')
      .forEach(function (btn) {
        btn.classList.toggle("is-selected", btn.dataset.val === state.options.formality);
      });

    document
      .querySelectorAll('[data-opt-group="writing_style"] [data-val]')
      .forEach(function (btn) {
        btn.classList.toggle("is-selected", btn.dataset.val === state.options.writing_style);
      });

    document
      .querySelectorAll('[data-opt-group="correction_level"] [data-val]')
      .forEach(function (btn) {
        btn.classList.toggle(
          "is-selected",
          btn.dataset.val === state.options.correction_level
        );
      });

    let rIdx = READING_LEVELS.findIndex(function (r) {
      return r.value === state.options.reading_level;
    });
    if (rIdx < 0) rIdx = 0;
    const rMeta = READING_LEVELS[rIdx];
    if (els.readingRange) els.readingRange.value = String(rIdx);
    if (els.readingTitle) els.readingTitle.textContent = rMeta.title;
    if (els.readingDesc) els.readingDesc.textContent = rMeta.desc;

    if (els.contextBox && document.activeElement !== els.contextBox) {
      els.contextBox.value = state.options.context || "";
    }
    const ctxLen = (state.options.context || "").length;
    if (els.contextCount) {
      els.contextCount.textContent = ctxLen + "/2000";
    }

    if (els.presetSelect) {
      let optsHtml = '<option value="">Custom settings</option>';
      state.presets.forEach(function (p) {
        const sel = p.id === state.activePresetId ? " selected" : "";
        optsHtml +=
          '<option value="' +
          escapeHtml(p.id) +
          '"' +
          sel +
          ">" +
          escapeHtml(p.name) +
          "</option>";
      });
      els.presetSelect.innerHTML = optsHtml;
      els.presetSelect.value = state.activePresetId || "";
    }

    const activePreset = findActivePreset();
    if (els.presetDeleteBtn) {
      els.presetDeleteBtn.hidden = !activePreset;
    }
    if (els.presetUpdateBtn) {
      els.presetUpdateBtn.hidden = !activePresetHasUnsavedDiff();
    }

    const customized = isOptionsCustomized();
    if (els.optionsBtn) {
      els.optionsBtn.classList.toggle("is-customized", customized);
    }
    if (els.optionsBadge) {
      els.optionsBadge.hidden = !customized;
    }

    syncModelButton();
  }

  function updateInputStats() {
    const val = (els.input && els.input.value) || "";
    const trimmed = val.trim();
    if (els.clearBtn) {
      els.clearBtn.hidden = !val.length;
    }
    if (!els.stats) return;
    if (!trimmed) {
      els.stats.textContent = "";
      return;
    }
    const words = trimmed.split(/\s+/).filter(Boolean).length;
    els.stats.textContent = words + (words === 1 ? " word" : " words");
  }

  function setStatusHtml(html) {
    if (els.status) {
      els.status.innerHTML = html;
    }
  }

  function renderStatusAfterDone() {
    const total = countTotalHunks();
    const active = countActiveHunks();
    if (total === 0) {
      setStatusHtml(
        '<span class="tailor-pr-ok">✓</span> <strong>No corrections needed</strong>'
      );
      return;
    }
    const reverted = total - active;
    let label =
      '<span class="tailor-pr-pencil">✎</span> <strong>' +
      active +
      (active === 1 ? " correction" : " corrections") +
      "</strong>";
    if (reverted > 0) {
      label +=
        ' <span class="tailor-pr-muted">(' + reverted + " reverted)</span>";
    } else if (state.viewMode === "diff") {
      label +=
        ' <span class="tailor-pr-hint">· click any highlight to revert</span>';
    }
    setStatusHtml(label);
  }

  function syncActionButtons() {
    const hasOutput = Boolean(state.rawCorrected && !state.streaming);
    if (els.copyBtn) els.copyBtn.disabled = !hasOutput;
    if (els.applyBtn) {
      if (state.undoInputSnapshot !== null && !hasOutput) {
        els.applyBtn.disabled = false;
        els.applyBtn.innerHTML = "<span>↶ Undo apply</span>";
      } else {
        const accepted = hasOutput ? getAcceptedText() : "";
        const currentInput = ((els.input && els.input.value) || "").replace(/\r\n/g, "\n");
        els.applyBtn.innerHTML = "<span>← Apply</span>";
        els.applyBtn.disabled = !hasOutput || accepted === currentInput;
      }
    }
    if (els.runBtn) {
      if (state.streaming) {
        els.runBtn.classList.add("is-stop");
        els.runBtn.innerHTML = "<span>Stop</span>";
      } else {
        els.runBtn.classList.remove("is-stop");
        els.runBtn.innerHTML = "<span>Proofread</span>";
      }
    }
    if (els.viewDiffBtn) {
      els.viewDiffBtn.classList.toggle("is-active", state.viewMode === "diff");
    }
    if (els.viewCleanBtn) {
      els.viewCleanBtn.classList.toggle("is-active", state.viewMode === "clean");
    }
  }

  function renderOutputPane() {
    if (!els.output) return;
    if (!state.rawCorrected && !state.streaming) {
      els.output.className = "tailor-pr-output is-empty";
      els.output.innerHTML =
        "Start typing or paste a draft on the left—grammar, spelling, punctuation, and custom <code>[blank]</code> fill-ins will stream here with inline diff highlights.";
      syncActionButtons();
      return;
    }

    els.output.className = "tailor-pr-output";
    if (state.streaming) {
      els.output.classList.add("is-streaming");
      els.output.textContent = state.rawCorrected || "";
      syncActionButtons();
      return;
    }

    if (state.viewMode === "clean") {
      els.output.textContent = getAcceptedText();
      renderStatusAfterDone();
      syncActionButtons();
      return;
    }

    let html = "";
    for (let i = 0; i < state.hunks.length; i++) {
      const seg = state.hunks[i];
      if (seg.kind === "eq") {
        html += escapeHtml(seg.text);
      } else {
        const reverted = state.revertedHunks.has(seg.id);
        const title = reverted
          ? "Reverted to original — click to re-apply correction"
          : "Click to revert this correction";
        html +=
          '<span class="tailor-pr-hunk' +
          (reverted ? " is-reverted" : "") +
          '" data-hunk-id="' +
          seg.id +
          '" role="button" tabindex="0" title="' +
          title +
          '">';
        if (seg.delText) {
          const delMatch = seg.delText.match(/^([ \t]*)([\s\S]*?)([ \t]*)$/);
          const delCore = delMatch ? delMatch[2] : seg.delText;
          if (delCore) {
            if (reverted && delMatch[1]) html += escapeHtml(delMatch[1]);
            html += '<del class="tailor-pr-del">' + escapeHtml(delCore) + "</del>";
            if (reverted && delMatch[3]) html += escapeHtml(delMatch[3]);
          } else {
            html += '<del class="tailor-pr-del">' + escapeHtml(seg.delText) + "</del>";
          }
        } else if (reverted && seg.insText) {
          html += '<span class="tailor-pr-reverted-ins" aria-hidden="true">↶</span>';
        }
        if (seg.insText && !reverted) {
          const insMatch = seg.insText.match(/^([ \t]*)([\s\S]*?)([ \t]*)$/);
          const insCore = insMatch ? insMatch[2] : seg.insText;
          if (insCore) {
            if (insMatch[1]) html += escapeHtml(insMatch[1]);
            html += '<ins class="tailor-pr-ins">' + escapeHtml(insCore) + "</ins>";
            if (insMatch[3]) html += escapeHtml(insMatch[3]);
          } else {
            html += '<ins class="tailor-pr-ins">' + escapeHtml(seg.insText) + "</ins>";
          }
        }
        html += "</span>";
      }
    }
    els.output.innerHTML = html;
    renderStatusAfterDone();
    syncActionButtons();
  }

  /* =====================================================================
   * Persistence (/tailor/proofread/prefs & local draft)
   * ===================================================================== */

  async function loadPrefs() {
    try {
      const resp = await fetch("/tailor/proofread/prefs", {
        method: "GET",
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (!data || !data.ok) return;
      const clientOverride = getClientOverride();
      state.aiReady = Boolean(data.ai_ready || clientOverride);
      state.quickModel =
        data.quick_model || (clientOverride && clientOverride.model) || "";
      state.assistantModel =
        data.assistant_model ||
        (clientOverride && (clientOverride.assistant_model || clientOverride.model)) ||
        "";
      state.pinnedModels = Array.isArray(data.pinned_models) ? data.pinned_models : [];
      const incomingOpts =
        (data.options && typeof data.options === "object" && data.options) ||
        (data.prefs && typeof data.prefs === "object" && data.prefs) ||
        null;
      if (incomingOpts) {
        state.options = Object.assign({}, DEFAULT_OPTIONS, {
          model: incomingOpts.model || "",
          formality: incomingOpts.formality || "standard",
          writing_style: incomingOpts.writing_style || "general",
          correction_level: incomingOpts.correction_level || "standard",
          reading_level: incomingOpts.reading_level || "standard",
          language: incomingOpts.language || "auto",
          context: incomingOpts.context || "",
        });
      }
      state.presets = Array.isArray(data.presets)
        ? data.presets
        : data.prefs && Array.isArray(data.prefs.presets)
        ? data.prefs.presets
        : [];
      state.activePresetId =
        data.active_preset_id || (data.prefs && data.prefs.active_preset_id) || "";
    } catch (_err) {
      // Keep defaults on offline/error
    }
    syncWorkspaceVisibility();
    syncOptionsUI();
  }

  async function savePrefsNow() {
    if (state.saveTimer) {
      clearTimeout(state.saveTimer);
      state.saveTimer = null;
    }
    try {
      const resp = await fetch("/tailor/proofread/prefs", {
        method: "POST",
        headers: apiHeaders(),
        body: JSON.stringify({
          options: state.options,
          presets: state.presets,
          active_preset_id: state.activePresetId,
        }),
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (data && data.ok) {
        if (data.options) {
          state.options = Object.assign({}, DEFAULT_OPTIONS, data.options);
        }
        if (Array.isArray(data.presets)) {
          state.presets = data.presets;
        }
        state.activePresetId = data.active_preset_id || "";
        syncOptionsUI();
      }
    } catch (_err) {
      // Ignore transient network failures
    }
  }

  function scheduleSavePrefs() {
    syncOptionsUI();
    if (state.saveTimer) clearTimeout(state.saveTimer);
    state.saveTimer = setTimeout(savePrefsNow, 420);
  }

  function saveDraftLocally() {
    try {
      const val = (els.input && els.input.value) || "";
      if (val) {
        sessionStorage.setItem(DRAFT_STORAGE_KEY, val);
      } else {
        sessionStorage.removeItem(DRAFT_STORAGE_KEY);
      }
    } catch (_err) {
      // Ignore storage quota / privacy mode
    }
  }

  function restoreDraftLocally() {
    try {
      const saved = sessionStorage.getItem(DRAFT_STORAGE_KEY);
      if (saved && els.input && !els.input.value) {
        els.input.value = saved;
        updateInputStats();
      }
    } catch (_err) {
      // Ignore
    }
  }

  /* =====================================================================
   * Streaming Proofread Execution (/tailor/proofread/stream)
   * ===================================================================== */

  function scheduleAutoProofread(delayMs) {
    if (state.autoRunTimer) {
      clearTimeout(state.autoRunTimer);
      state.autoRunTimer = null;
    }
    const text = (els.input && els.input.value) || "";
    const trimmed = text.trim();
    if (!trimmed || !state.aiReady) return;

    if (text.length > AUTO_DEBOUNCE_MAX_CHARS) {
      if (!state.streaming && text !== state.sourceSnapshot) {
        setStatusHtml(
          '<span class="tailor-pr-muted">Draft updated · press <strong>Proofread</strong> (Ctrl+Enter)</span>'
        );
      }
      return;
    }

    state.autoRunTimer = setTimeout(function () {
      state.autoRunTimer = null;
      runProofread();
    }, delayMs || 900);
  }

  async function runProofread() {
    if (state.autoRunTimer) {
      clearTimeout(state.autoRunTimer);
      state.autoRunTimer = null;
    }
    if (!state.aiReady) {
      syncWorkspaceVisibility();
      return;
    }
    const sourceText = (els.input && els.input.value) || "";
    if (!sourceText.trim()) {
      stopStreaming();
      state.sourceSnapshot = "";
      state.rawCorrected = "";
      state.hunks = [];
      state.revertedHunks.clear();
      setStatusHtml('<span class="tailor-pr-muted">Corrections appear here</span>');
      renderOutputPane();
      return;
    }

    stopStreaming();
    const ctrl = new AbortController();
    state.abortCtrl = ctrl;
    state.streaming = true;
    state.undoInputSnapshot = null;
    state.sourceSnapshot = sourceText;
    state.rawCorrected = "";
    state.hunks = [];
    state.revertedHunks.clear();

    setStatusHtml(
      '<span class="tailor-qa-spinner" aria-hidden="true"></span> <span>Getting corrections…</span>'
    );
    renderOutputPane();

    try {
      const reqBody = {
        text: sourceText,
        options: state.options,
      };
      const clientOverride = getClientOverride();
      if (clientOverride) {
        reqBody.client_config = clientOverride;
      }
      const resp = await fetch("/tailor/proofread/stream", {
        method: "POST",
        headers: apiHeaders(),
        signal: ctrl.signal,
        body: JSON.stringify(reqBody),
      });

      if (!resp.ok) {
        let msg = "Proofread request failed (" + resp.status + ").";
        try {
          const errJson = await resp.json();
          if (errJson && errJson.error) msg = errJson.error;
        } catch (_e) {
          // Ignore
        }
        throw new Error(msg);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, { stream: true });

        let boundary;
        while ((boundary = buffer.indexOf("\n\n")) !== -1) {
          const rawEvent = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          handleSseBlock(rawEvent);
        }
      }
      if (buffer.trim()) {
        handleSseBlock(buffer);
      }

      state.streaming = false;
      state.abortCtrl = null;
      state.hunks = computeDiffSegments(state.sourceSnapshot, state.rawCorrected);
      renderOutputPane();
    } catch (err) {
      if (ctrl.signal.aborted) {
        state.streaming = false;
        state.abortCtrl = null;
        if (state.rawCorrected) {
          state.hunks = computeDiffSegments(state.sourceSnapshot, state.rawCorrected);
        }
        setStatusHtml('<span class="tailor-pr-muted">Stopped</span>');
        renderOutputPane();
        return;
      }
      state.streaming = false;
      state.abortCtrl = null;
      const errMsg = (err && err.message) || "Failed to reach AI endpoint.";
      setStatusHtml(
        '<span class="tailor-pr-err">⚠ ' + escapeHtml(errMsg) + "</span>"
      );
      if (els.output) {
        els.output.className = "tailor-pr-output is-error";
        els.output.textContent = errMsg;
      }
      syncActionButtons();
    }
  }

  function handleSseBlock(block) {
    let eventName = "";
    const dataLines = [];
    const lines = block.split(/\r?\n/);
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (line.indexOf("event:") === 0) {
        eventName = line.slice(6).trim();
      } else if (line.indexOf("data:") === 0) {
        dataLines.push(line.slice(5).trim());
      }
    }
    if (!dataLines.length) return;
    const joined = dataLines.join("\n");
    if (joined === "[DONE]") return;
    let payload;
    try {
      payload = JSON.parse(joined);
    } catch (_err) {
      return;
    }

    const kind = (payload && payload.type) || eventName;
    if (kind === "reasoning") {
      if (!state.rawCorrected) {
        setStatusHtml(
          '<span class="tailor-qa-spinner" aria-hidden="true"></span> <span>Thinking…</span>'
        );
      }
    } else if (kind === "delta" && payload && typeof payload.text === "string") {
      if (!state.rawCorrected) {
        setStatusHtml(
          '<span class="tailor-qa-spinner" aria-hidden="true"></span> <span>Getting corrections…</span>'
        );
      }
      state.rawCorrected += payload.text;
      if (els.output) {
        els.output.className = "tailor-pr-output is-streaming";
        els.output.textContent = state.rawCorrected;
      }
    } else if (kind === "done" && payload) {
      const finalTxt =
        typeof payload.corrected === "string"
          ? payload.corrected
          : typeof payload.text === "string"
          ? payload.text
          : null;
      if (finalTxt !== null && finalTxt.length > 0) {
        state.rawCorrected = finalTxt;
      }
    } else if (kind === "error" && payload) {
      throw new Error(payload.error || payload.message || "AI endpoint error.");
    }
  }

  function stopStreaming() {
    if (state.abortCtrl) {
      try {
        state.abortCtrl.abort();
      } catch (_err) {
        // Ignore
      }
      state.abortCtrl = null;
    }
    state.streaming = false;
  }

  /* =====================================================================
   * Popovers, Presets & Event Handlers
   * ===================================================================== */

  function setOptionsPopoverOpen(open) {
    if (!els.popover || !els.optionsBtn) return;
    els.popover.hidden = !open;
    els.optionsBtn.setAttribute("aria-expanded", open ? "true" : "false");
    if (els.popoverBackdrop) {
      els.popoverBackdrop.hidden = !open;
    }
    if (!open && els.presetCreateWrap) {
      els.presetCreateWrap.hidden = true;
    }
  }

  function setModelMenuOpen(open) {
    if (!els.modelMenu || !els.modelBtn) return;
    els.modelMenu.hidden = !open;
    els.modelBtn.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      setOptionsPopoverOpen(false);
      renderModelList();
      fetchEndpointModels(false);
      if (els.modelFilter) {
        setTimeout(function () {
          els.modelFilter.focus();
        }, 20);
      }
    }
  }

  function triggerOptionRefreshIfActive() {
    const val = (els.input && els.input.value) || "";
    if (val.trim() && val.length <= 6000 && state.aiReady) {
      scheduleAutoProofread(520);
    }
  }

  function makePresetId(name) {
    const slug = String(name || "preset")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 28);
    return (slug || "preset") + "-" + Math.random().toString(36).slice(2, 7);
  }

  function bindEvents() {
    if (els.input) {
      els.input.addEventListener("input", function () {
        state.undoInputSnapshot = null;
        updateInputStats();
        saveDraftLocally();
        syncActionButtons();
        scheduleAutoProofread(920);
      });

      els.input.addEventListener("paste", function () {
        setTimeout(function () {
          updateInputStats();
          saveDraftLocally();
          if (state.aiReady && els.input.value.trim()) {
            scheduleAutoProofread(320);
          }
        }, 25);
      });

      els.input.addEventListener("keydown", function (ev) {
        if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
          ev.preventDefault();
          runProofread();
        }
      });
    }

    if (els.runBtn) {
      els.runBtn.addEventListener("click", function () {
        if (state.streaming) {
          stopStreaming();
          syncActionButtons();
        } else {
          runProofread();
        }
      });
    }

    if (els.clearBtn) {
      els.clearBtn.addEventListener("click", function () {
        stopStreaming();
        if (els.input) {
          els.input.value = "";
          els.input.focus();
        }
        state.sourceSnapshot = "";
        state.rawCorrected = "";
        state.hunks = [];
        state.revertedHunks.clear();
        state.undoInputSnapshot = null;
        saveDraftLocally();
        updateInputStats();
        setStatusHtml('<span class="tailor-pr-muted">Corrections appear here</span>');
        renderOutputPane();
      });
    }

    if (els.pasteBtn) {
      els.pasteBtn.addEventListener("click", async function () {
        if (!navigator.clipboard || !navigator.clipboard.readText) {
          if (els.input) els.input.focus();
          return;
        }
        try {
          const clip = await navigator.clipboard.readText();
          if (!clip || !els.input) return;
          els.input.value = clip;
          els.input.focus();
          updateInputStats();
          saveDraftLocally();
          runProofread();
        } catch (_err) {
          if (els.input) els.input.focus();
        }
      });
    }

    if (els.langSelect) {
      els.langSelect.addEventListener("change", function () {
        state.options.language = els.langSelect.value || "auto";
        scheduleSavePrefs();
        triggerOptionRefreshIfActive();
      });
    }

    if (els.optionsBtn) {
      els.optionsBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        setModelMenuOpen(false);
        setOptionsPopoverOpen(els.popover.hidden);
      });
    }

    if (els.popoverBackdrop) {
      els.popoverBackdrop.addEventListener("click", function () {
        setOptionsPopoverOpen(false);
      });
    }

    // Segmented & list option groups inside popover
    ["formality", "writing_style", "correction_level"].forEach(function (group) {
      const container = document.querySelector('[data-opt-group="' + group + '"]');
      if (!container) return;
      container.addEventListener("click", function (ev) {
        const btn = ev.target.closest("[data-val]");
        if (!btn) return;
        state.options[group] = btn.dataset.val;
        scheduleSavePrefs();
        triggerOptionRefreshIfActive();
      });
    });

    if (els.readingRange) {
      els.readingRange.addEventListener("input", function () {
        const idx = Math.max(
          0,
          Math.min(READING_LEVELS.length - 1, parseInt(els.readingRange.value, 10) || 0)
        );
        state.options.reading_level = READING_LEVELS[idx].value;
        scheduleSavePrefs();
        triggerOptionRefreshIfActive();
      });
    }

    if (els.contextBox) {
      els.contextBox.addEventListener("input", function () {
        state.options.context = els.contextBox.value.slice(0, 2000);
        if (els.contextCount) {
          els.contextCount.textContent = state.options.context.length + "/2000";
        }
        scheduleSavePrefs();
      });
      els.contextBox.addEventListener("change", function () {
        triggerOptionRefreshIfActive();
      });
    }

    // Presets controls
    if (els.presetSelect) {
      els.presetSelect.addEventListener("change", function () {
        const id = els.presetSelect.value || "";
        state.activePresetId = id;
        const p = findActivePreset();
        if (p) {
          state.options.formality = p.formality || "standard";
          state.options.writing_style = p.writing_style || "general";
          state.options.correction_level = p.correction_level || "standard";
          state.options.reading_level = p.reading_level || "standard";
          state.options.language = p.language || state.options.language || "auto";
          state.options.context = p.context || "";
        }
        scheduleSavePrefs();
        triggerOptionRefreshIfActive();
      });
    }

    if (els.presetNewToggle) {
      els.presetNewToggle.addEventListener("click", function () {
        if (!els.presetCreateWrap) return;
        els.presetCreateWrap.hidden = !els.presetCreateWrap.hidden;
        if (!els.presetCreateWrap.hidden && els.presetNameInput) {
          els.presetNameInput.value = "";
          els.presetNameInput.focus();
        }
      });
    }

    function createPresetFromCurrent() {
      if (!els.presetNameInput) return;
      const name = els.presetNameInput.value.trim();
      if (!name) {
        els.presetNameInput.focus();
        return;
      }
      const id = makePresetId(name);
      const entry = {
        id: id,
        name: name,
        formality: state.options.formality,
        writing_style: state.options.writing_style,
        correction_level: state.options.correction_level,
        reading_level: state.options.reading_level,
        language: state.options.language,
        context: state.options.context,
      };
      state.presets.push(entry);
      state.activePresetId = id;
      if (els.presetCreateWrap) els.presetCreateWrap.hidden = true;
      savePrefsNow();
    }

    if (els.presetSaveBtn) {
      els.presetSaveBtn.addEventListener("click", createPresetFromCurrent);
    }
    if (els.presetNameInput) {
      els.presetNameInput.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") {
          ev.preventDefault();
          createPresetFromCurrent();
        }
      });
    }

    if (els.presetUpdateBtn) {
      els.presetUpdateBtn.addEventListener("click", function () {
        const p = findActivePreset();
        if (!p) return;
        p.formality = state.options.formality;
        p.writing_style = state.options.writing_style;
        p.correction_level = state.options.correction_level;
        p.reading_level = state.options.reading_level;
        p.language = state.options.language;
        p.context = state.options.context;
        savePrefsNow();
      });
    }

    if (els.presetDeleteBtn) {
      els.presetDeleteBtn.addEventListener("click", function () {
        if (!state.activePresetId) return;
        state.presets = state.presets.filter(function (p) {
          return p.id !== state.activePresetId;
        });
        state.activePresetId = "";
        savePrefsNow();
      });
    }

    if (els.resetBtn) {
      els.resetBtn.addEventListener("click", function () {
        const keepModel = state.options.model;
        state.activePresetId = "";
        state.options = Object.assign({}, DEFAULT_OPTIONS, { model: keepModel });
        if (els.contextBox) els.contextBox.value = "";
        scheduleSavePrefs();
        triggerOptionRefreshIfActive();
      });
    }

    // Model picker
    if (els.modelBtn) {
      els.modelBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        setModelMenuOpen(els.modelMenu.hidden);
      });
    }
    if (els.modelFilter) {
      els.modelFilter.addEventListener("input", renderModelList);
      els.modelFilter.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") {
          ev.preventDefault();
          const val = els.modelFilter.value.trim();
          if (val) {
            state.options.model = val;
            setModelMenuOpen(false);
            scheduleSavePrefs();
            triggerOptionRefreshIfActive();
          }
        }
      });
    }
    if (els.modelRefresh) {
      els.modelRefresh.addEventListener("click", function (ev) {
        ev.stopPropagation();
        fetchEndpointModels(true);
      });
    }
    if (els.modelList) {
      els.modelList.addEventListener("click", function (ev) {
        const opt = ev.target.closest("[data-select-model]");
        if (!opt) return;
        state.options.model = opt.dataset.selectModel || "";
        setModelMenuOpen(false);
        scheduleSavePrefs();
        triggerOptionRefreshIfActive();
      });
    }

    // Output controls: Diff / Clean, Click-to-revert hunks, Apply, Copy
    if (els.viewDiffBtn) {
      els.viewDiffBtn.addEventListener("click", function () {
        state.viewMode = "diff";
        renderOutputPane();
      });
    }
    if (els.viewCleanBtn) {
      els.viewCleanBtn.addEventListener("click", function () {
        state.viewMode = "clean";
        renderOutputPane();
      });
    }

    if (els.output) {
      els.output.addEventListener("click", function (ev) {
        const hunkEl = ev.target.closest(".tailor-pr-hunk");
        if (!hunkEl) return;
        // Don't toggle if user is dragging a text selection
        const sel = window.getSelection && window.getSelection();
        if (sel && !sel.isCollapsed) return;
        const id = parseInt(hunkEl.dataset.hunkId, 10);
        if (isNaN(id)) return;
        if (state.revertedHunks.has(id)) {
          state.revertedHunks.delete(id);
        } else {
          state.revertedHunks.add(id);
        }
        renderOutputPane();
      });

      els.output.addEventListener("keydown", function (ev) {
        if (ev.key !== "Enter" && ev.key !== " ") return;
        const hunkEl = ev.target.closest(".tailor-pr-hunk");
        if (!hunkEl) return;
        ev.preventDefault();
        hunkEl.click();
      });
    }

    if (els.applyBtn) {
      els.applyBtn.addEventListener("click", function () {
        if (!els.input) return;
        if (state.undoInputSnapshot !== null && !state.rawCorrected) {
          els.input.value = state.undoInputSnapshot;
          state.undoInputSnapshot = null;
          updateInputStats();
          saveDraftLocally();
          syncActionButtons();
          return;
        }
        const accepted = getAcceptedText();
        if (!accepted) return;
        state.undoInputSnapshot = els.input.value;
        els.input.value = accepted;
        state.sourceSnapshot = accepted;
        state.rawCorrected = "";
        state.hunks = [];
        state.revertedHunks.clear();
        updateInputStats();
        saveDraftLocally();
        setStatusHtml(
          '<span class="tailor-pr-ok">✓</span> <strong>Applied to editor</strong>'
        );
        renderOutputPane();
      });
    }

    if (els.copyBtn) {
      els.copyBtn.addEventListener("click", async function () {
        const cleanText = getAcceptedText();
        if (!cleanText) return;
        let copied = false;
        if (navigator.clipboard && navigator.clipboard.writeText) {
          try {
            await navigator.clipboard.writeText(cleanText);
            copied = true;
          } catch (_err) {
            copied = false;
          }
        }
        if (!copied) {
          const ta = document.createElement("textarea");
          ta.value = cleanText;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.select();
          try {
            document.execCommand("copy");
            copied = true;
          } catch (_e) {
            // Ignore
          }
          document.body.removeChild(ta);
        }
        if (copied && els.copyLabel) {
          els.copyLabel.textContent = "Copied";
          els.copyBtn.classList.add("is-copied");
          setTimeout(function () {
            if (els.copyLabel) els.copyLabel.textContent = "Copy";
            if (els.copyBtn) els.copyBtn.classList.remove("is-copied");
          }, 1600);
        }
      });
    }

    // Close open popovers on outside click / Escape
    document.addEventListener("click", function (ev) {
      if (
        els.popover &&
        !els.popover.hidden &&
        !els.popover.contains(ev.target) &&
        !els.optionsBtn.contains(ev.target)
      ) {
        setOptionsPopoverOpen(false);
      }
      if (
        els.modelMenu &&
        !els.modelMenu.hidden &&
        !els.modelMenu.contains(ev.target) &&
        !els.modelBtn.contains(ev.target)
      ) {
        setModelMenuOpen(false);
      }
    });

    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") {
        setOptionsPopoverOpen(false);
        setModelMenuOpen(false);
      }
    });

    window.addEventListener("tailor:ai-status-changed", function (ev) {
      if (ev && ev.detail && typeof ev.detail.ready === "boolean") {
        state.aiReady = ev.detail.ready;
        syncWorkspaceVisibility();
        loadPrefs();
      }
    });
  }

  restoreDraftLocally();
  updateInputStats();
  syncWorkspaceVisibility();
  syncOptionsUI();
  bindEvents();
  loadPrefs();
})();
