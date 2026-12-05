(() => {
  const state = {
    account: null,
    blocked: new Set(),
    boosted: new Set(),
    lowered: new Set(),
    bangs: {},
    authMode: "login",
    loaded: false,
  };

  const normHost = (h) => {
    let s = String(h || "").trim().toLowerCase().split("/")[0].split(":")[0].replace(/\.+$/, "");
    if (s.startsWith("www.")) s = s.slice(4);
    return s;
  };

  const matchedRule = (host, set) => {
    if (!host || !set.size) return null;
    if (set.has(host)) return host;
    const parts = host.split(".");
    for (let i = 1; i < parts.length - 1; i++) {
      const sub = parts.slice(i).join(".");
      if (set.has(sub)) return sub;
    }
    return null;
  };

  const getStatus = (host) => {
    if (matchedRule(host, state.blocked)) return "block";
    if (matchedRule(host, state.boosted)) return "boost";
    if (matchedRule(host, state.lowered)) return "lower";
    return "normal";
  };

  const applyResultBadges = () => {
    document.querySelectorAll("article.result[data-domain]").forEach((el) => {
      const host = normHost(el.getAttribute("data-domain"));
      const st = getStatus(host);
      el.classList.toggle("is-boosted", st === "boost");
      el.classList.toggle("is-lowered", st === "lower");
    });
  };

  const updateDomainSummary = () => {
    const subEl = document.getElementById("tailor-domains-sub");
    if (subEl) {
      subEl.textContent = state.account
        ? `Synced to account "${state.account}" across all your signed-in devices.`
        : "Global instance rules (sign in to customize per account).";
    }
    const metaEl = document.getElementById("tailor-sync-dom-meta");
    if (metaEl) {
      metaEl.textContent = `${state.boosted.size} raised · ${state.lowered.size} lowered · ${state.blocked.size} blocked`;
    }
  };

  const syncDomainState = (data) => {
    if ("account" in data) state.account = data.account || null;
    state.blocked = new Set((data.blocked || []).map(normHost));
    state.boosted = new Set((data.boosted || []).map(normHost));
    state.lowered = new Set((data.lowered || []).map(normHost));
    state.loaded = true;
    applyResultBadges();
    renderModalLists();
    updateDomainSummary();
  };

  const fetchRules = async () => {
    try {
      const res = await fetch("/tailor/domains", { headers: { Accept: "application/json" }, cache: "no-store" });
      if (res.ok) syncDomainState(await res.json());
    } catch (_) {}
  };

  const setDomainAction = async (domain, action) => {
    const clean = normHost(domain);
    if (!clean) return null;
    const res = await fetch("/tailor/domains", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Tailor-Domain": "1",
      },
      body: JSON.stringify({ domain: clean, action }),
    });
    if (!res.ok) return null;
    const data = await res.json();
    syncDomainState(data);
    return data;
  };

  /* Domain Popover */
  const popover = document.getElementById("tailor-domain-popover");
  let activeBtn = null;

  const closePopover = () => {
    if (!popover) return;
    popover.hidden = true;
    if (activeBtn) {
      activeBtn.classList.remove("is-open");
      activeBtn = null;
    }
  };

  const openPopover = (btn) => {
    if (!popover) return;
    const host = normHost(btn.getAttribute("data-domain"));
    if (!host) return;
    if (activeBtn === btn && !popover.hidden) {
      closePopover();
      return;
    }
    closePopover();
    activeBtn = btn;
    btn.classList.add("is-open");
    const cur = getStatus(host);
    const items = [
      { action: "boost", label: "▲ Raise domain" },
      { action: "normal", label: "● Normal" },
      { action: "lower", label: "▼ Lower domain" },
      { action: "block", label: "⊘ Block domain" },
    ];
    popover.innerHTML = "";
    const head = document.createElement("div");
    head.className = "tailor-popover-domain";
    head.textContent = host;
    popover.appendChild(head);

    items.forEach((it) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "tailor-popover-item" + (cur === it.action ? " is-active" : "");
      b.setAttribute("data-action", it.action);
      const l = document.createElement("span");
      l.textContent = it.label;
      b.appendChild(l);
      b.addEventListener("click", async () => {
        closePopover();
        const targetRule =
          matchedRule(host, state.boosted) ||
          matchedRule(host, state.lowered) ||
          matchedRule(host, state.blocked) ||
          host;
        const ruleHost = it.action === "normal" ? targetRule : host;
        await setDomainAction(ruleHost, it.action);
        if (it.action === "block") {
          document.querySelectorAll(`article.result[data-domain="${CSS.escape(host)}"]`).forEach((art, idx) => {
            if (idx === 0) {
              const notice = document.createElement("div");
              notice.className = "tailor-blocked-notice";
              const msg = document.createElement("span");
              msg.textContent = `Blocked ${host}`;
              const undo = document.createElement("button");
              undo.type = "button";
              undo.textContent = "Undo";
              undo.addEventListener("click", async () => {
                await setDomainAction(host, "normal");
                notice.remove();
                document.querySelectorAll(`article.result[data-domain="${CSS.escape(host)}"]`).forEach((r) => {
                  r.hidden = false;
                });
              });
              notice.appendChild(msg);
              notice.appendChild(undo);
              art.parentNode.insertBefore(notice, art);
            }
            art.hidden = true;
          });
        }
      });
      popover.appendChild(b);
    });

    popover.hidden = false;
    const rect = btn.getBoundingClientRect();
    const popW = 224;
    let left = rect.right + window.scrollX - popW;
    if (left < 10) left = 10;
    popover.style.left = `${left}px`;
    popover.style.top = `${rect.bottom + window.scrollY + 6}px`;
  };

  /* Domains Modal */
  const domainsModal = document.getElementById("tailor-domains-modal");
  const listsEl = document.getElementById("tailor-domains-lists");

  const renderModalLists = () => {
    if (!listsEl) return;
    listsEl.innerHTML = "";
    const groups = [
      { title: "▲ Raised (Ranked Higher)", items: Array.from(state.boosted).sort() },
      { title: "▼ Lowered", items: Array.from(state.lowered).sort() },
      { title: "⊘ Blocked (Hidden)", items: Array.from(state.blocked).sort() },
    ];
    groups.forEach((g) => {
      const wrap = document.createElement("div");
      wrap.className = "tailor-domain-group";
      const h3 = document.createElement("h3");
      h3.textContent = `${g.title} (${g.items.length})`;
      wrap.appendChild(h3);
      const chips = document.createElement("div");
      chips.className = "tailor-domain-chips";
      if (!g.items.length) {
        const empty = document.createElement("span");
        empty.style.fontSize = "0.8rem";
        empty.style.color = "var(--tailor-crumb)";
        empty.textContent = "None";
        chips.appendChild(empty);
      } else {
        g.items.forEach((dom) => {
          const chip = document.createElement("span");
          chip.className = "tailor-domain-chip";
          const txt = document.createElement("span");
          txt.textContent = dom;
          const rm = document.createElement("button");
          rm.type = "button";
          rm.title = `Reset ${dom}`;
          rm.textContent = "×";
          rm.addEventListener("click", () => setDomainAction(dom, "normal"));
          chip.appendChild(txt);
          chip.appendChild(rm);
          chips.appendChild(chip);
        });
      }
      wrap.appendChild(chips);
      listsEl.appendChild(wrap);
    });
  };

  /* Account & Custom Bangs Modal */
  const accountModal = document.getElementById("tailor-account-modal");
  const guestPane = document.getElementById("tailor-acct-guest");
  const authedPane = document.getElementById("tailor-acct-authed");
  const authError = document.getElementById("tailor-acct-error");
  const bangError = document.getElementById("tailor-bang-error");
  const bangsListEl = document.getElementById("tailor-bangs-list");

  const showError = (el, msg) => {
    if (!el) return;
    if (!msg) {
      el.hidden = true;
      el.textContent = "";
    } else {
      el.textContent = msg;
      el.hidden = false;
    }
  };

  const setAuthMode = (mode) => {
    state.authMode = mode;
    document.querySelectorAll(".tailor-auth-tab").forEach((b) => {
      b.classList.toggle("is-active", b.getAttribute("data-auth-mode") === mode);
    });
    const impRow = document.getElementById("tailor-import-row");
    const subBtn = document.getElementById("tailor-auth-submit");
    const passInp = document.getElementById("tailor-auth-pass");
    if (impRow) impRow.hidden = mode !== "register";
    if (subBtn) subBtn.textContent = mode === "register" ? "Create Account" : "Sign In";
    if (passInp) passInp.setAttribute("autocomplete", mode === "register" ? "new-password" : "current-password");
    showError(authError, "");
  };

  const renderBangsList = () => {
    if (!bangsListEl) return;
    bangsListEl.innerHTML = "";
    const keys = Object.keys(state.bangs || {}).sort();
    if (!keys.length) {
      const empty = document.createElement("div");
      empty.className = "tailor-bang-empty";
      empty.textContent = "No custom !bangs saved yet. Add a URL or inline search shortcut above.";
      bangsListEl.appendChild(empty);
      return;
    }
    keys.forEach((trig) => {
      const row = document.createElement("div");
      row.className = "tailor-bang-row";
      const left = document.createElement("div");
      left.className = "tailor-bang-info";
      const badge = document.createElement("code");
      badge.className = "tailor-bang-code";
      badge.textContent = `!${trig}`;
      const tgt = document.createElement("span");
      tgt.className = "tailor-bang-tgt";
      tgt.textContent = state.bangs[trig];
      left.appendChild(badge);
      left.appendChild(tgt);

      const del = document.createElement("button");
      del.type = "button";
      del.className = "tailor-bang-del";
      del.title = `Remove !${trig}`;
      del.textContent = "×";
      del.addEventListener("click", () => saveBang(trig, "", "delete"));
      row.appendChild(left);
      row.appendChild(del);
      bangsListEl.appendChild(row);
    });
  };

  const fetchAccount = async () => {
    try {
      const res = await fetch("/tailor/account", { headers: { Accept: "application/json" }, cache: "no-store" });
      if (!res.ok) return;
      const data = await res.json();
      if (data.logged_in) {
        state.account = data.username;
        state.bangs = data.bangs || {};
        if (guestPane) guestPane.hidden = true;
        if (authedPane) authedPane.hidden = false;
        const av = document.getElementById("tailor-profile-avatar");
        const nm = document.getElementById("tailor-profile-name");
        if (av) av.textContent = (data.username[0] || "").toUpperCase();
        if (nm) nm.textContent = data.username;
        renderBangsList();
        updateDomainSummary();
      } else {
        state.account = null;
        state.bangs = {};
        if (guestPane) guestPane.hidden = false;
        if (authedPane) authedPane.hidden = true;
        updateDomainSummary();
      }
    } catch (_) {}
  };

  const saveBang = async (trigger, target, action = "set") => {
    showError(bangError, "");
    const res = await fetch("/tailor/bangs", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Tailor-Sync": "1",
      },
      body: JSON.stringify({ action, trigger, target }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showError(bangError, data.error || "Could not save bang");
      return false;
    }
    state.bangs = data.bangs || {};
    renderBangsList();
    return true;
  };

  const openAccountModal = () => {
    if (!accountModal) return;
    closePopover();
    if (domainsModal) domainsModal.hidden = true;
    accountModal.hidden = false;
    fetchAccount();
    fetchRules();
  };

  document.addEventListener("click", (e) => {
    const domBtn = e.target.closest(".tailor-domain-btn");
    if (domBtn) {
      e.preventDefault();
      e.stopPropagation();
      openPopover(domBtn);
      return;
    }
    if (popover && !popover.hidden && !e.target.closest("#tailor-domain-popover")) {
      closePopover();
    }
    if (e.target.closest("[data-open-domains]")) {
      e.preventDefault();
      if (accountModal) accountModal.hidden = true;
      if (domainsModal) {
        domainsModal.hidden = false;
        fetchRules();
      }
      return;
    }
    if (e.target.closest("[data-switch-to-domains]")) {
      e.preventDefault();
      if (accountModal) accountModal.hidden = true;
      if (domainsModal) {
        domainsModal.hidden = false;
        fetchRules();
      }
      return;
    }
    if (e.target.closest("[data-close-domains]") || e.target === domainsModal) {
      if (domainsModal) domainsModal.hidden = true;
      return;
    }
    if (e.target.closest("[data-open-account]")) {
      e.preventDefault();
      openAccountModal();
      return;
    }
    if (e.target.closest("[data-close-account]") || e.target === accountModal) {
      if (accountModal) accountModal.hidden = true;
      return;
    }
    const modeBtn = e.target.closest("[data-auth-mode]");
    if (modeBtn) {
      e.preventDefault();
      setAuthMode(modeBtn.getAttribute("data-auth-mode"));
      return;
    }
    const presetBtn = e.target.closest("[data-preset-trig]");
    if (presetBtn) {
      e.preventDefault();
      saveBang(presetBtn.getAttribute("data-preset-trig"), presetBtn.getAttribute("data-preset-url"), "set");
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closePopover();
      if (domainsModal) domainsModal.hidden = true;
      if (accountModal) accountModal.hidden = true;
    }
  });

  const addDomainForm = document.getElementById("tailor-add-domain-form");
  if (addDomainForm) {
    addDomainForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const inp = document.getElementById("tailor-domain-input");
      const sel = document.getElementById("tailor-domain-action");
      const raw = (inp.value || "").replace(/^https?:\/\//i, "");
      const dom = normHost(raw);
      if (!dom || !dom.includes(".")) return;
      const ok = await setDomainAction(dom, sel.value);
      if (ok) inp.value = "";
    });
  }

  const authForm = document.getElementById("tailor-auth-form");
  if (authForm) {
    authForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      showError(authError, "");
      const username = (document.getElementById("tailor-auth-user").value || "").trim();
      const password = document.getElementById("tailor-auth-pass").value || "";
      const importCurrent = Boolean(document.getElementById("tailor-auth-import")?.checked);
      const endpoint = state.authMode === "register" ? "/tailor/account/register" : "/tailor/account/login";
      const res = await fetch(endpoint, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Tailor-Sync": "1",
        },
        body: JSON.stringify({ username, password, import_current: importCurrent }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showError(authError, data.error || "Authentication failed");
        return;
      }
      window.location.reload();
    });
  }

  const logoutBtn = document.getElementById("tailor-logout-btn");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      await fetch("/tailor/account/logout", {
        method: "POST",
        headers: { "X-Tailor-Sync": "1" },
      });
      window.location.reload();
    });
  }

  const addBangForm = document.getElementById("tailor-add-bang-form");
  if (addBangForm) {
    addBangForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const trigInp = document.getElementById("tailor-bang-trigger");
      const tgtInp = document.getElementById("tailor-bang-target");
      const trig = (trigInp.value || "").trim().replace(/^!+/, "");
      const tgt = (tgtInp.value || "").trim();
      const ok = await saveBang(trig, tgt, "set");
      if (ok) {
        trigInp.value = "";
        tgtInp.value = "";
      }
    });
  }

  document.querySelectorAll(".search_filters select").forEach((sel) => {
    sel.addEventListener("change", () => {
      const form = sel.closest("form");
      if (form) form.submit();
    });
  });


  /* Tailor Autocomplete Enhancer (search icon + tap-to-complete arrow without altering li.textContent) */
  const acList = document.querySelector(".autocomplete ul");
  const qInput = document.getElementById("q");
  if (acList && qInput) {
    const decorateAutocomplete = () => {
      acList.querySelectorAll("li:not(.no-item-found):not([data-tailor-ac])").forEach((li) => {
        const raw = li.textContent || "";
        li.setAttribute("data-tailor-ac", "1");
        li.textContent = "";

        const icon = document.createElement("span");
        icon.className = "tailor-ac-icon";
        icon.setAttribute("aria-hidden", "true");
        icon.innerHTML =
          '<svg viewBox="0 0 20 20" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="8.8" cy="8.8" r="5.6"/><path d="M13.2 13.2L17 17"/></svg>';

        const txt = document.createElement("span");
        txt.className = "tailor-ac-text";
        txt.textContent = raw;

        const fillBtn = document.createElement("button");
        fillBtn.type = "button";
        fillBtn.className = "tailor-ac-fill";
        fillBtn.tabIndex = -1;
        fillBtn.setAttribute("aria-label", "Fill query");
        fillBtn.innerHTML =
          '<svg viewBox="0 0 20 20" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 14.5L5.5 5.5"/><path d="M5.5 13V5.5H13"/></svg>';
        fillBtn.addEventListener("mousedown", (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          qInput.value = raw + " ";
          qInput.focus();
          qInput.dispatchEvent(new Event("input", { bubbles: true }));
        });

        li.appendChild(icon);
        li.appendChild(txt);
        li.appendChild(fillBtn);
      });
    };
    new MutationObserver(decorateAutocomplete).observe(acList, { childList: true });
  }

  if (domainsModal) fetchRules();
})();
