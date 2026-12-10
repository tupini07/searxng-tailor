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
    document.querySelectorAll(".tailor-infobox-links").forEach((wrap) => {
      let visibleCount = 0;
      wrap.querySelectorAll("a[href]").forEach((a) => {
        let linkHost = "";
        try {
          linkHost = normHost(new URL(a.href, window.location.origin).hostname);
        } catch (_) {}
        const blocked = linkHost && getStatus(linkHost) === "block";
        a.hidden = Boolean(blocked);
        if (!blocked) visibleCount += 1;
      });
      wrap.hidden = visibleCount === 0;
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

  const getResultEngines = (btnEl) => {
    const rawAttr =
      btnEl.getAttribute("data-engines") ||
      btnEl.closest("article.result")?.getAttribute("data-engines") ||
      "";
    const seen = new Set();
    const out = [];
    const pushName = (val) => {
      const clean = String(val || "").trim();
      if (!clean || seen.has(clean)) return;
      seen.add(clean);
      out.push(clean);
    };
    if (rawAttr) {
      rawAttr.split(",").forEach(pushName);
    }
    if (!out.length) {
      const art = btnEl.closest("article.result");
      if (art) {
        art.querySelectorAll(".engines > span").forEach((sp) => pushName(sp.textContent));
      }
    }
    return out;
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
    const engines = getResultEngines(btn);
    const items = [
      { action: "boost", label: "▲ Raise domain" },
      { action: "normal", label: "● Normal" },
      { action: "lower", label: "▼ Lower domain" },
      { action: "block", label: "⊘ Block domain" },
    ];
    popover.innerHTML = "";
    const headWrap = document.createElement("div");
    headWrap.className = "tailor-popover-head";
    const head = document.createElement("div");
    head.className = "tailor-popover-domain";
    head.textContent = host;
    headWrap.appendChild(head);
    if (engines.length) {
      const engRow = document.createElement("div");
      engRow.className = "tailor-popover-engines";
      engRow.setAttribute("aria-label", "Source engines");
      const via = document.createElement("span");
      via.className = "tailor-popover-engines-label";
      via.textContent = "via";
      engRow.appendChild(via);
      engines.forEach((eng) => {
        const pill = document.createElement("span");
        pill.className = "tailor-popover-engine-pill";
        pill.textContent = eng;
        engRow.appendChild(pill);
      });
      headWrap.appendChild(engRow);
    }
    popover.appendChild(headWrap);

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
    const popW = popover.offsetWidth || 236;
    const maxLeft = window.scrollX + document.documentElement.clientWidth - popW - 10;
    let left = rect.right + window.scrollX - popW;
    if (left > maxLeft) left = maxLeft;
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

  const fmtStatDate = (isoDate) => {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(isoDate || ""));
    if (!m) return String(isoDate || "");
    const dt = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    return dt.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  };

  const renderSearchStats = (stats) => {
    const wrap = document.getElementById("tailor-search-stats");
    if (!wrap || !stats) return;
    const todayEl = document.getElementById("tailor-stat-today");
    const m30El = document.getElementById("tailor-stat-30d");
    const avgEl = document.getElementById("tailor-stat-avg");
    const totalEl = document.getElementById("tailor-stat-total");
    const readoutEl = document.getElementById("tailor-stats-hover-readout");
    const barsEl = document.getElementById("tailor-stats-bars");
    const axStart = document.getElementById("tailor-stats-axis-start");
    const axMid = document.getElementById("tailor-stats-axis-mid");

    const fmtInt = (n) => Number(n || 0).toLocaleString();
    if (todayEl) todayEl.textContent = fmtInt(stats.today);
    if (m30El) m30El.textContent = fmtInt(stats.last_30d);
    if (avgEl) {
      const avg = Number(stats.daily_avg || 0);
      avgEl.textContent = Number.isInteger(avg) ? fmtInt(avg) : avg.toFixed(1);
    }
    if (totalEl) totalEl.textContent = fmtInt(stats.all_time);

    const days = Array.isArray(stats.days) ? stats.days : [];
    if (!barsEl || !days.length) return;

    const maxCount = Math.max(1, ...days.map((d) => Number(d.count) || 0));
    const lastIdx = days.length - 1;
    const midIdx = Math.floor(days.length / 2);

    if (axStart) axStart.textContent = fmtStatDate(days[0].date);
    if (axMid) axMid.textContent = fmtStatDate(days[midIdx].date);

    const formatDayReadout = (idx, isDefault = false) => {
      const item = days[idx];
      if (!item) return "";
      const c = Number(item.count) || 0;
      const word = c === 1 ? "search" : "searches";
      const label = idx === lastIdx ? "Today" : fmtStatDate(item.date);
      if (isDefault && c === 0 && stats.peak_day && Number(stats.peak_day.count) > 0) {
        const pc = Number(stats.peak_day.count);
        return `Peak ${fmtStatDate(stats.peak_day.date)} · ${fmtInt(pc)}`;
      }
      return `${label} · ${fmtInt(c)} ${word}`;
    };

    barsEl.innerHTML = "";
    const cols = [];
    days.forEach((d, idx) => {
      const c = Number(d.count) || 0;
      const pct = c > 0 ? Math.max(10, Math.round((c / maxCount) * 100)) : 0;
      const col = document.createElement("div");
      col.className = "tailor-stat-col" + (idx === lastIdx ? " is-today" : "") + (c === 0 ? " is-zero" : "");
      col.setAttribute("data-idx", String(idx));
      col.title = `${fmtStatDate(d.date)}: ${fmtInt(c)} ${c === 1 ? "search" : "searches"}`;
      const fill = document.createElement("span");
      fill.className = "tailor-stat-bar";
      if (c > 0) {
        fill.style.height = `${pct}%`;
      }
      col.appendChild(fill);
      barsEl.appendChild(col);
      cols.push(col);
    });

    const setActiveCol = (activeIdx) => {
      cols.forEach((col, i) => col.classList.toggle("is-active", i === activeIdx));
      if (readoutEl) {
        readoutEl.textContent =
          activeIdx >= 0 && activeIdx < days.length
            ? formatDayReadout(activeIdx, false)
            : formatDayReadout(lastIdx, true);
      }
    };

    setActiveCol(-1);

    const idxFromClientX = (clientX) => {
      const rect = barsEl.getBoundingClientRect();
      if (!rect.width) return -1;
      const rel = Math.max(0, Math.min(0.9999, (clientX - rect.left) / rect.width));
      return Math.floor(rel * days.length);
    };

    barsEl.onpointermove = (ev) => {
      setActiveCol(idxFromClientX(ev.clientX));
    };
    barsEl.onpointerdown = (ev) => {
      setActiveCol(idxFromClientX(ev.clientX));
    };
    barsEl.onpointerleave = () => {
      setActiveCol(-1);
    };
  };

  let proxyHideTimer = null;
  const setProxyLabelText = (target, prefix, label, suffix) => {
    if (!target) return;
    target.replaceChildren();
    if (prefix) target.appendChild(document.createTextNode(prefix));
    const strong = document.createElement("strong");
    strong.textContent = label;
    target.appendChild(strong);
    if (suffix) target.appendChild(document.createTextNode(suffix));
  };

  const renderProxyStatus = (info, flashRecovered = false) => {
    if (!info || typeof info !== "object") return;
    const enabled = Boolean(info.enabled);
    const healthy = Boolean(info.healthy);
    const bs = info.browser_search && typeof info.browser_search === "object" ? info.browser_search : {};
    const bsEnabled = Boolean(bs.enabled);
    const bsHealthy = bs.healthy !== false;
    const bsRoute = String(bs.route || "direct");
    const label = String(info.label || "outbound proxy");
    const lat = typeof info.latency_ms === "number" && Number.isFinite(info.latency_ms)
      ? ` · ${Math.round(info.latency_ms)} ms`
      : "";
    const reason = info.error ? ` (${info.error})` : "";
    const bsReason = bs.error ? ` (${bs.error})` : "";
    const anyEnabled = enabled || bsEnabled;
    const isDegraded = (bsEnabled && !bsHealthy) || (enabled && !healthy);

    const card = document.getElementById("tailor-proxy-card");
    const cardText = document.getElementById("tailor-proxy-card-text");
    const cardBtn = document.getElementById("tailor-proxy-check-btn");
    if (card) {
      card.hidden = !anyEnabled;
      card.classList.toggle("is-degraded", isDegraded);
      if (anyEnabled && cardText) {
        if (bsEnabled) {
          if (!bsHealthy) {
            setProxyLabelText(cardText, "", "Browser search", ` degraded${bsReason} — using fallback engines`);
          } else if (enabled && !healthy) {
            setProxyLabelText(cardText, "", label, ` standby unreachable${reason} — direct browser search active`);
          } else if ((bsRoute === "proxy" || bsRoute === "mixed") && enabled) {
            setProxyLabelText(cardText, "Browser search via ", label, lat);
          } else if (enabled) {
            setProxyLabelText(cardText, "Browser search active (direct) · ", label, ` standby${lat}`);
          } else {
            setProxyLabelText(cardText, "", "Browser search", ` active (${bsRoute})`);
          }
        } else if (healthy) {
          setProxyLabelText(cardText, "Routing via ", label, lat);
        } else {
          setProxyLabelText(cardText, "", label, ` unreachable${reason} — using local fallback`);
        }
      }
      if (cardBtn) {
        cardBtn.textContent = !isDegraded ? "Check" : "Retry";
      }
    }

    if (proxyHideTimer) {
      clearTimeout(proxyHideTimer);
      proxyHideTimer = null;
    }

    document.querySelectorAll("[data-proxy-banner]").forEach((banner) => {
      const textEl = banner.querySelector("[data-proxy-banner-text]");
      const btnEl = banner.querySelector("[data-recheck-proxy]");
      if (!anyEnabled) {
        banner.hidden = true;
        banner.classList.remove("is-recovered");
        return;
      }
      if (!isDegraded) {
        if (flashRecovered && !banner.hidden) {
          banner.classList.add("is-recovered");
          if (bsEnabled && !enabled) {
            setProxyLabelText(textEl, "", "Browser search", " recovered — active");
          } else {
            setProxyLabelText(textEl, "", label, ` reconnected${lat} — routing healthy`);
          }
          if (btnEl) btnEl.hidden = true;
          proxyHideTimer = setTimeout(() => {
            document.querySelectorAll("[data-proxy-banner]").forEach((b) => {
              b.hidden = true;
              b.classList.remove("is-recovered");
              const bBtn = b.querySelector("[data-recheck-proxy]");
              if (bBtn) bBtn.hidden = false;
            });
          }, 2200);
        } else {
          banner.hidden = true;
          banner.classList.remove("is-recovered");
          if (btnEl) btnEl.hidden = false;
        }
      } else {
        banner.classList.remove("is-recovered");
        banner.hidden = false;
        if (bsEnabled && !bsHealthy) {
          setProxyLabelText(textEl, "", "Browser search", ` degraded${bsReason} — using fallback engines`);
        } else if (bsEnabled) {
          setProxyLabelText(textEl, "", label, ` standby unreachable${reason} — direct browser search active`);
        } else {
          setProxyLabelText(textEl, "", label, ` unreachable${reason} — using local fallback`);
        }
        if (btnEl) {
          btnEl.hidden = false;
          btnEl.textContent = "Retry";
        }
      }
    });
  };

  const recheckOutboundProxy = async () => {
    const btns = Array.from(document.querySelectorAll("[data-recheck-proxy]"));
    const hadVisibleBanner = Array.from(document.querySelectorAll("[data-proxy-banner]")).some((b) => !b.hidden);
    btns.forEach((b) => {
      b.disabled = true;
      b.textContent = "Checking…";
    });
    try {
      const res = await fetch("/tailor/proxy-status/check", {
        method: "POST",
        headers: { "X-Tailor-Sync": "1", Accept: "application/json" },
        cache: "no-store",
      });
      if (!res.ok) return;
      const data = await res.json();
      renderProxyStatus(data, hadVisibleBanner && Boolean(data.healthy));
    } catch (_) {
    } finally {
      btns.forEach((b) => {
        b.disabled = false;
      });
      const card = document.getElementById("tailor-proxy-card");
      const isDeg = card ? card.classList.contains("is-degraded") : hadVisibleBanner;
      btns.forEach((b) => {
        if (b.id === "tailor-proxy-check-btn") {
          b.textContent = isDeg ? "Retry" : "Check";
        } else if (!b.hidden) {
          b.textContent = "Retry";
        }
      });
    }
  };

  const fetchAccount = async () => {
    try {
      let tz = "";
      try {
        tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
      } catch (_) {}
      const tzOffset = new Date().getTimezoneOffset();
      const qs = new URLSearchParams({ tz_offset: String(tzOffset) });
      if (tz) qs.set("tz", tz);
      const res = await fetch(`/tailor/account?${qs.toString()}`, { headers: { Accept: "application/json" }, cache: "no-store" });
      if (!res.ok) return;
      const data = await res.json();
      if (data.allow_registration === false) {
        document.querySelectorAll('.tailor-auth-tabs, [data-auth-mode="register"]').forEach((el) => {
          el.hidden = true;
        });
        if (state.authMode === "register") setAuthMode("login");
      }
      if (data.logged_in) {
        state.account = data.username;
        state.isAdmin = Boolean(data.is_admin);
        state.minPasswordLen = Number(data.min_password_len) || 8;
        state.bangs = data.bangs || {};
        if (guestPane) guestPane.hidden = true;
        if (authedPane) authedPane.hidden = false;
        const av = document.getElementById("tailor-profile-avatar");
        const nm = document.getElementById("tailor-profile-name");
        const admBadge = document.getElementById("tailor-admin-badge");
        const admSec = document.getElementById("tailor-admin-section");
        const prefMeta = document.getElementById("tailor-sync-pref-meta");
        if (av) av.textContent = (data.username[0] || "").toUpperCase();
        if (nm) nm.textContent = data.username;
        if (admBadge) admBadge.hidden = !state.isAdmin;
        if (admSec) admSec.hidden = !state.isAdmin;
        if (prefMeta) {
          prefMeta.textContent = state.isAdmin
            ? "Personal settings & shared engines"
            : "Theme, language & layout auto-save";
        }
        if (data.outbound_proxy) {
          renderProxyStatus(data.outbound_proxy, false);
        }
        renderSearchStats(data.search_stats);
        renderBangsList();
        updateDomainSummary();
        if (state.isAdmin) fetchAdminUsers();
      } else {
        state.account = null;
        state.isAdmin = false;
        state.bangs = {};
        if (guestPane) guestPane.hidden = false;
        if (authedPane) authedPane.hidden = true;
        const admBadge = document.getElementById("tailor-admin-badge");
        const admSec = document.getElementById("tailor-admin-section");
        if (admBadge) admBadge.hidden = true;
        if (admSec) admSec.hidden = true;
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

  /* Top-right Hamburger Navigation Menu */
  const navMenu = document.getElementById("tailor-nav-menu");
  let activeNavTrigger = null;

  const closeNavMenu = () => {
    if (!navMenu || navMenu.hidden) return;
    navMenu.hidden = true;
    document.querySelectorAll("[data-toggle-nav-menu]").forEach((b) => {
      b.setAttribute("aria-expanded", "false");
      b.classList.remove("is-open");
    });
    activeNavTrigger = null;
  };

  const positionNavMenu = (btn) => {
    if (!navMenu || !btn) return;
    const isFixed = Boolean(btn.closest("#links_on_top"));
    navMenu.style.position = isFixed ? "fixed" : "absolute";
    const rect = btn.getBoundingClientRect();
    const vw = document.documentElement.clientWidth || window.innerWidth;
    const menuW = navMenu.offsetWidth || 244;
    const scrollX = isFixed ? 0 : window.scrollX;
    const scrollY = isFixed ? 0 : window.scrollY;
    let left = rect.right + scrollX - menuW;
    const maxLeft = scrollX + vw - menuW - 10;
    if (left > maxLeft) left = maxLeft;
    if (left < scrollX + 10) left = scrollX + 10;
    navMenu.style.left = `${Math.round(left)}px`;
    navMenu.style.top = `${Math.round(rect.bottom + scrollY + 8)}px`;
  };

  const toggleNavMenu = (btn) => {
    if (!navMenu || !btn) return;
    if (!navMenu.hidden && activeNavTrigger === btn) {
      closeNavMenu();
      return;
    }
    closePopover();
    activeNavTrigger = btn;
    navMenu.hidden = false;
    document.querySelectorAll("[data-toggle-nav-menu]").forEach((b) => {
      const open = b === btn;
      b.setAttribute("aria-expanded", open ? "true" : "false");
      b.classList.toggle("is-open", open);
    });
    positionNavMenu(btn);
  };

  window.addEventListener("resize", () => {
    if (navMenu && !navMenu.hidden && activeNavTrigger) {
      positionNavMenu(activeNavTrigger);
    }
  });

  const applyAppearanceDom = (style) => {
    const root = document.documentElement;
    ["theme-auto", "theme-light", "theme-dark", "theme-black"].forEach((cls) => root.classList.remove(cls));
    root.classList.add(`theme-${style}`);
    document.querySelectorAll("[data-set-theme-style]").forEach((btn) => {
      const btnStyle = btn.getAttribute("data-set-theme-style");
      const active = btnStyle === style || (style === "black" && btnStyle === "dark");
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
    const prefSelect = document.querySelector('select[name="simple_style"]');
    if (prefSelect && prefSelect.value !== style) {
      prefSelect.value = style;
    }
    if (navMenu && document.head) {
      const darkHex = navMenu.getAttribute("data-pwa-dark") || "#19191b";
      const lightHex = navMenu.getAttribute("data-pwa-light") || "#fcfcfa";
      document.head.querySelectorAll('meta[name="theme-color"]').forEach((m) => m.remove());
      if (style === "auto") {
        [
          ["(prefers-color-scheme: dark)", darkHex],
          ["(prefers-color-scheme: light)", lightHex],
        ].forEach(([media, color]) => {
          const m = document.createElement("meta");
          m.name = "theme-color";
          m.media = media;
          m.content = color;
          document.head.appendChild(m);
        });
      } else {
        const m = document.createElement("meta");
        m.name = "theme-color";
        m.content = style === "light" ? lightHex : darkHex;
        document.head.appendChild(m);
      }
      const statusMeta = document.head.querySelector('meta[name="apple-mobile-web-app-status-bar-style"]');
      if (statusMeta) {
        statusMeta.content = style === "light" ? "default" : "black-translucent";
      }
    }
  };

  const persistAppearance = async (style) => {
    applyAppearanceDom(style);
    try {
      await fetch("/tailor/appearance", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-Tailor-Sync": "1",
        },
        body: JSON.stringify({ style }),
      });
    } catch (_) {}
  };

  const prefStyleSelect = document.querySelector('select[name="simple_style"]');
  if (prefStyleSelect) {
    prefStyleSelect.addEventListener("change", () => {
      const val = prefStyleSelect.value;
      if (val) applyAppearanceDom(val);
    });
  }

  const openAccountModal = () => {
    if (!accountModal) return;
    closePopover();
    closeNavMenu();
    if (domainsModal) domainsModal.hidden = true;
    accountModal.hidden = false;
    fetchAccount();
    fetchRules();
  };

  document.addEventListener("click", (e) => {
    const navBtn = e.target.closest("[data-toggle-nav-menu]");
    if (navBtn) {
      e.preventDefault();
      e.stopPropagation();
      toggleNavMenu(navBtn);
      return;
    }
    const styleBtn = e.target.closest("[data-set-theme-style]");
    if (styleBtn) {
      e.preventDefault();
      e.stopPropagation();
      const chosen = styleBtn.getAttribute("data-set-theme-style");
      if (chosen) persistAppearance(chosen);
      return;
    }
    if (navMenu && !navMenu.hidden && !e.target.closest("#tailor-nav-menu")) {
      closeNavMenu();
    }
    const domBtn = e.target.closest(".tailor-domain-btn");
    if (domBtn) {
      e.preventDefault();
      e.stopPropagation();
      closeNavMenu();
      openPopover(domBtn);
      return;
    }
    if (popover && !popover.hidden && !e.target.closest("#tailor-domain-popover")) {
      closePopover();
    }
    if (e.target.closest("[data-open-domains]")) {
      e.preventDefault();
      closeNavMenu();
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
      return;
    }
    const proxyBtn = e.target.closest("[data-recheck-proxy]");
    if (proxyBtn) {
      e.preventDefault();
      recheckOutboundProxy();
    }
  });

  const closeVideoModal = () => {
    const vidModalEl = document.getElementById("tailor-video-modal");
    const vidIframeEl = document.getElementById("tailor-video-modal-iframe");
    if (vidIframeEl) vidIframeEl.removeAttribute("src");
    if (vidModalEl) vidModalEl.hidden = true;
  };

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closePopover();
      closeNavMenu();
      closeVideoModal();
      if (domainsModal) domainsModal.hidden = true;
      if (accountModal) accountModal.hidden = true;
      const aiModalEl = document.getElementById("tailor-ai-modal");
      if (aiModalEl) aiModalEl.hidden = true;
      const pwaModalEl = document.getElementById("tailor-pwa-modal");
      if (pwaModalEl) pwaModalEl.hidden = true;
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
      const res = await fetch("/tailor/account/logout", {
        method: "POST",
        headers: { "X-Tailor-Sync": "1" },
      });
      const data = await res.json().catch(() => ({}));
      if (data && data.login_url) {
        window.location.href = data.login_url;
      } else {
        window.location.reload();
      }
    });
  }

  const pwToggleBtn = document.getElementById("tailor-pw-toggle-btn");
  const pwPanel = document.getElementById("tailor-pw-panel");
  const pwCancelBtn = document.getElementById("tailor-pw-cancel");
  const pwForm = document.getElementById("tailor-pw-form");
  const pwMsgEl = document.getElementById("tailor-pw-msg");

  const setPwMsg = (msg, isOk = false) => {
    if (!pwMsgEl) return;
    if (!msg) {
      pwMsgEl.hidden = true;
      pwMsgEl.textContent = "";
      pwMsgEl.classList.remove("is-ok");
      return;
    }
    pwMsgEl.textContent = msg;
    pwMsgEl.classList.toggle("is-ok", Boolean(isOk));
    pwMsgEl.hidden = false;
  };

  if (pwToggleBtn && pwPanel) {
    pwToggleBtn.addEventListener("click", () => {
      const opening = pwPanel.hidden;
      pwPanel.hidden = !opening;
      pwToggleBtn.setAttribute("aria-expanded", opening ? "true" : "false");
      setPwMsg("");
      if (opening) {
        document.getElementById("tailor-pw-current")?.focus();
      }
    });
  }
  if (pwCancelBtn && pwPanel) {
    pwCancelBtn.addEventListener("click", () => {
      pwPanel.hidden = true;
      pwToggleBtn?.setAttribute("aria-expanded", "false");
      pwForm?.reset();
      setPwMsg("");
    });
  }
  if (pwForm) {
    pwForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      setPwMsg("");
      const curInp = document.getElementById("tailor-pw-current");
      const newInp = document.getElementById("tailor-pw-new");
      const revInp = document.getElementById("tailor-pw-revoke");
      const subBtn = document.getElementById("tailor-pw-submit");
      if (subBtn) subBtn.disabled = true;
      try {
        const res = await fetch("/tailor/account/password", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Tailor-Sync": "1",
          },
          body: JSON.stringify({
            current_password: curInp ? curInp.value : "",
            new_password: newInp ? newInp.value : "",
            revoke_others: revInp ? Boolean(revInp.checked) : true,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          setPwMsg(data.error || "Could not update password", false);
          return;
        }
        pwForm.reset();
        setPwMsg("Password updated.", true);
        setTimeout(() => {
          if (pwPanel && !pwPanel.hidden) {
            pwPanel.hidden = true;
            pwToggleBtn?.setAttribute("aria-expanded", "false");
            setPwMsg("");
          }
        }, 1200);
      } catch (_) {
        setPwMsg("Network error — please try again", false);
      } finally {
        if (subBtn) subBtn.disabled = false;
      }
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

  const adminMsgEl = document.getElementById("tailor-admin-msg");
  const adminListEl = document.getElementById("tailor-admin-users-list");
  const adminCountEl = document.getElementById("tailor-admin-count");
  const adminCreateForm = document.getElementById("tailor-admin-create-form");
  let adminMsgTimer = null;

  const setAdminMsg = (msg, isOk = false) => {
    if (!adminMsgEl) return;
    if (adminMsgTimer) {
      clearTimeout(adminMsgTimer);
      adminMsgTimer = null;
    }
    if (!msg) {
      adminMsgEl.hidden = true;
      adminMsgEl.textContent = "";
      adminMsgEl.classList.remove("is-ok");
      return;
    }
    adminMsgEl.textContent = msg;
    adminMsgEl.classList.toggle("is-ok", Boolean(isOk));
    adminMsgEl.hidden = false;
    if (isOk) {
      adminMsgTimer = setTimeout(() => setAdminMsg(""), 3200);
    }
  };

  const formatShortDate = (epochSec) => {
    if (!epochSec) return "";
    try {
      return new Date(epochSec * 1000).toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
        year: "numeric",
      });
    } catch (_) {
      return "";
    }
  };

  const postAdminAction = async (payload) => {
    setAdminMsg("");
    const res = await fetch("/tailor/admin/users", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Tailor-Sync": "1",
      },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setAdminMsg(data.error || "Admin action failed", false);
      return null;
    }
    if (Array.isArray(data.users)) {
      renderAdminUsers(data.users);
    }
    return data;
  };

  const renderAdminUsers = (users) => {
    if (!adminListEl) return;
    adminListEl.innerHTML = "";
    const items = Array.isArray(users) ? users : [];
    if (adminCountEl) {
      adminCountEl.textContent = items.length ? `(${items.length})` : "";
    }
    items.forEach((u) => {
      const card = document.createElement("div");
      card.className = "tailor-admin-user-card";
      card.dataset.userId = String(u.id);

      const top = document.createElement("div");
      top.className = "tailor-admin-user-top";

      const info = document.createElement("div");
      info.className = "tailor-admin-user-info";

      const av = document.createElement("span");
      av.className = "tailor-avatar-badge";
      av.textContent = ((u.username || "?")[0] || "?").toUpperCase();

      const textWrap = document.createElement("div");
      textWrap.className = "tailor-admin-user-text";

      const titleRow = document.createElement("div");
      titleRow.className = "tailor-admin-user-title";
      const nameSpan = document.createElement("span");
      nameSpan.className = "tailor-admin-username";
      nameSpan.textContent = u.username;
      titleRow.appendChild(nameSpan);

      if (u.is_self) {
        const youTag = document.createElement("span");
        youTag.className = "tailor-admin-pill";
        youTag.textContent = "You";
        titleRow.appendChild(youTag);
      }
      if (u.is_admin) {
        const admTag = document.createElement("span");
        admTag.className = "tailor-admin-pill is-accent";
        admTag.textContent = "Admin";
        titleRow.appendChild(admTag);
      }

      const meta = document.createElement("div");
      meta.className = "tailor-admin-user-meta";
      const sessLbl = u.active_sessions === 1 ? "1 session" : `${u.active_sessions || 0} sessions`;
      const srchLbl = u.total_searches === 1 ? "1 search" : `${u.total_searches || 0} searches`;
      const joined = formatShortDate(u.created_at);
      meta.textContent = joined ? `Joined ${joined} · ${srchLbl} · ${sessLbl}` : `${srchLbl} · ${sessLbl}`;

      textWrap.appendChild(titleRow);
      textWrap.appendChild(meta);
      info.appendChild(av);
      info.appendChild(textWrap);

      const actions = document.createElement("div");
      actions.className = "tailor-admin-user-actions";

      const resetBtn = document.createElement("button");
      resetBtn.type = "button";
      resetBtn.className = "tailor-ghost-btn tailor-admin-act-btn";
      resetBtn.textContent = "Reset password";

      const resetPane = document.createElement("form");
      resetPane.className = "tailor-admin-inline-panel";
      resetPane.hidden = true;
      const pwInp = document.createElement("input");
      pwInp.type = "password";
      pwInp.className = "tailor-admin-inline-input";
      pwInp.placeholder = `New password (${state.minPasswordLen || 8}+ chars)`;
      pwInp.minLength = state.minPasswordLen || 8;
      pwInp.autocomplete = "new-password";
      pwInp.required = true;
      const savePwBtn = document.createElement("button");
      savePwBtn.type = "submit";
      savePwBtn.className = "tailor-primary-btn tailor-admin-inline-save";
      savePwBtn.textContent = "Save";
      const cancelPwBtn = document.createElement("button");
      cancelPwBtn.type = "button";
      cancelPwBtn.className = "tailor-ghost-btn tailor-admin-act-btn";
      cancelPwBtn.textContent = "Cancel";
      resetPane.appendChild(pwInp);
      resetPane.appendChild(savePwBtn);
      resetPane.appendChild(cancelPwBtn);

      let delPane = null;
      resetBtn.addEventListener("click", () => {
        const opening = resetPane.hidden;
        if (delPane) delPane.hidden = true;
        resetPane.hidden = !opening;
        if (opening) pwInp.focus();
      });
      cancelPwBtn.addEventListener("click", () => {
        resetPane.hidden = true;
        pwInp.value = "";
      });
      resetPane.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        savePwBtn.disabled = true;
        try {
          const out = await postAdminAction({
            action: "reset_password",
            user_id: u.id,
            new_password: pwInp.value,
          });
          if (out) {
            setAdminMsg(`Updated password for ${u.username}.`, true);
          }
        } finally {
          savePwBtn.disabled = false;
        }
      });

      actions.appendChild(resetBtn);

      if (!u.is_self && !u.env_admin) {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "tailor-ghost-btn tailor-admin-act-btn is-danger";
        delBtn.textContent = "Delete";

        delPane = document.createElement("div");
        delPane.className = "tailor-admin-inline-panel is-confirm";
        delPane.hidden = true;
        const warnSpan = document.createElement("span");
        warnSpan.className = "tailor-admin-confirm-text";
        warnSpan.textContent = `Delete ${u.username} and their synced data?`;
        const confirmDelBtn = document.createElement("button");
        confirmDelBtn.type = "button";
        confirmDelBtn.className = "tailor-danger-btn";
        confirmDelBtn.textContent = "Delete user";
        const cancelDelBtn = document.createElement("button");
        cancelDelBtn.type = "button";
        cancelDelBtn.className = "tailor-ghost-btn tailor-admin-act-btn";
        cancelDelBtn.textContent = "Cancel";
        delPane.appendChild(warnSpan);
        delPane.appendChild(cancelDelBtn);
        delPane.appendChild(confirmDelBtn);

        delBtn.addEventListener("click", () => {
          const opening = delPane.hidden;
          resetPane.hidden = true;
          delPane.hidden = !opening;
        });
        cancelDelBtn.addEventListener("click", () => {
          delPane.hidden = true;
        });
        confirmDelBtn.addEventListener("click", async () => {
          confirmDelBtn.disabled = true;
          try {
            const out = await postAdminAction({
              action: "delete",
              user_id: u.id,
            });
            if (out) {
              setAdminMsg(`Deleted user ${u.username}.`, true);
            }
          } finally {
            confirmDelBtn.disabled = false;
          }
        });

        actions.appendChild(delBtn);
      }

      top.appendChild(info);
      top.appendChild(actions);
      card.appendChild(top);
      card.appendChild(resetPane);
      if (delPane) card.appendChild(delPane);
      adminListEl.appendChild(card);
    });
  };

  const fetchAdminUsers = async () => {
    if (!adminListEl) return;
    try {
      const res = await fetch("/tailor/admin/users", {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!res.ok) return;
      const data = await res.json();
      renderAdminUsers(data.users || []);
    } catch (_) {}
  };

  if (adminCreateForm) {
    adminCreateForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const uInp = document.getElementById("tailor-admin-new-user");
      const pInp = document.getElementById("tailor-admin-new-pass");
      const btn = document.getElementById("tailor-admin-create-btn");
      const uname = (uInp ? uInp.value : "").trim();
      const pw = pInp ? pInp.value : "";
      if (btn) btn.disabled = true;
      try {
        const out = await postAdminAction({
          action: "create",
          username: uname,
          password: pw,
        });
        if (out) {
          adminCreateForm.reset();
          setAdminMsg(`Created user ${uname}.`, true);
        }
      } catch (_) {
        setAdminMsg("Network error — please try again", false);
      } finally {
        if (btn) btn.disabled = false;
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
  const searchForm = document.getElementById("search");
  const acList = document.querySelector(".autocomplete ul");
  const qInput = document.getElementById("q");

  if (searchForm) {
    let searchPendingTimer = null;

    const clearSearchPending = () => {
      if (searchPendingTimer) {
        clearTimeout(searchPendingTimer);
        searchPendingTimer = null;
      }
      searchForm.classList.remove("is-searching");
      searchForm.removeAttribute("aria-busy");
    };

    const markSearchPending = () => {
      if (searchForm.target && searchForm.target !== "_self") return;
      searchForm.querySelectorAll(".autocomplete.open").forEach((el) => el.classList.remove("open"));
      searchForm.classList.add("is-searching");
      searchForm.setAttribute("aria-busy", "true");
      if (searchPendingTimer) clearTimeout(searchPendingTimer);
      searchPendingTimer = setTimeout(clearSearchPending, 20000);
    };

    const origSearchSubmit = HTMLFormElement.prototype.submit;
    searchForm.submit = function () {
      markSearchPending();
      return origSearchSubmit.call(this);
    };

    window.addEventListener("submit", (e) => {
      const form = e.target;
      if (!(form instanceof HTMLFormElement) || e.defaultPrevented) return;
      if (form.target && form.target !== "_self") return;
      if (form === searchForm || (form.getAttribute("action") || "").endsWith("/search")) {
        markSearchPending();
      }
    });

    if (qInput) {
      qInput.addEventListener("input", () => {
        if (searchForm.classList.contains("is-searching")) {
          clearSearchPending();
        }
      });
    }

    window.addEventListener("pageshow", () => {
      clearSearchPending();
    });
  }
  const acWrap = document.querySelector(".search_box .autocomplete");
  if (acList && qInput) {
    const clearAutocomplete = () => {
      acList.replaceChildren();
      acWrap?.classList.remove("open");
    };

    const decorateAutocomplete = () => {
      const emptyMarkers = acList.querySelectorAll("li.no-item-found");
      if (emptyMarkers.length) {
        emptyMarkers.forEach((li) => li.remove());
      }
      if (!acList.querySelector("li:not(.no-item-found)")) {
        acWrap?.classList.remove("open");
        return;
      }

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

    qInput.addEventListener("input", () => {
      if (qInput.value.trim().length < 2) {
        clearAutocomplete();
      }
    });
    document.getElementById("clear_search")?.addEventListener("click", clearAutocomplete);
  }

  if (domainsModal) fetchRules();

  /* === Quick Answer (AI) Streaming, Assistant Handoff & Settings === */
  const AI_LOCAL_KEY = "tailor_ai_browser_cfg_v1";
  const ASST_HANDOFF_KEY = "tailor_asst_pending_followup_v1";
  const aiModal = document.getElementById("tailor-ai-modal");
  const qaTrigger = document.getElementById("tailor-qa-trigger");
  const qaCard = document.getElementById("tailor-qa-card");
  const qaBody = document.getElementById("tailor-qa-body");
  const qaSources = document.getElementById("tailor-qa-sources");
  const qaAssistantBox = document.getElementById("tailor-qa-assistant");
  const qaFollowupsEl = document.getElementById("tailor-qa-followups");
  const qaFollowupForm = document.getElementById("tailor-qa-followup-form");
  const qaFollowupInput = document.getElementById("tailor-qa-followup-input");
  const qaContinueBtn = document.getElementById("tailor-qa-continue-btn");
  const qaModelBadge = document.getElementById("tailor-qa-model");
  const qaSpinner = document.getElementById("tailor-qa-spinner");
  const qaRegenBtn = document.getElementById("tailor-qa-regen");
  const qaCloseBtn = document.getElementById("tailor-qa-close");

  const parseModelsList = (raw) => {
    const items = Array.isArray(raw) ? raw : String(raw || "").split(/[\n,]+/);
    const out = [];
    const seen = new Set();
    for (const item of items) {
      const m = String(item || "").trim();
      if (!m || m.length > 160 || seen.has(m)) continue;
      seen.add(m);
      out.push(m);
    }
    return out;
  };

  const aiState = {
    loaded: false,
    scope: "instance",
    configured: false,
    verified: false,
    ready: false,
    base_url: "",
    model: "",
    assistant_model: "",
    assistant_models: [],
    has_api_key: false,
    api_key_hint: "",
    auto_question: true,
    max_results: 8,
    browserCfg: null,
    lastTest: { formKey: "", token: "" },
    pendingRunAfterSave: false,
    answered: false,
    streaming: false,
    abortCtrl: null,
    lastQaSeed: null,
    seededThreadId: "",
    handoffBusy: false,
  };

  const loadBrowserAiCfg = () => {
    try {
      const raw = localStorage.getItem(AI_LOCAL_KEY);
      if (!raw) return null;
      const d = JSON.parse(raw);
      return d && typeof d === "object" ? d : null;
    } catch (_) {
      return null;
    }
  };

  const saveBrowserAiCfg = (cfg) => {
    try {
      if (!cfg) localStorage.removeItem(AI_LOCAL_KEY);
      else localStorage.setItem(AI_LOCAL_KEY, JSON.stringify(cfg));
    } catch (_) {}
  };

  const syncAiButtonsVisibility = () => {
    const show = Boolean(aiState.ready);
    if (qaTrigger) qaTrigger.hidden = !show;
    document.querySelectorAll(".tailor-top-ai-trigger, [data-ai-ready-only]").forEach((btn) => {
      btn.hidden = !show;
    });
    if (!show && qaCard) {
      if (aiState.abortCtrl) aiState.abortCtrl.abort();
      qaCard.hidden = true;
      if (qaTrigger) qaTrigger.setAttribute("aria-expanded", "false");
    }
    try {
      window.dispatchEvent(new CustomEvent("tailor:ai-status-changed", { detail: { ...aiState } }));
    } catch (_) {}
  };

  const updateAiMetaBadges = () => {
    const metaEl = document.getElementById("tailor-sync-ai-meta");
    if (metaEl) {
      if (aiState.ready) {
        const asstLabel = aiState.assistant_model && aiState.assistant_model !== aiState.model
          ? ` · Assistant: ${aiState.assistant_model}`
          : "";
        metaEl.textContent = `${aiState.model}${asstLabel} · verified ✓`;
      } else if (aiState.configured) {
        metaEl.textContent = `${aiState.model} · test required`;
      } else {
        metaEl.textContent = "Configure Quick Answer, Assistant & Proofread models";
      }
    }
    syncAiButtonsVisibility();
  };

  const currentModalFormKey = () => {
    const u = (document.getElementById("tailor-ai-url")?.value || "").trim().replace(/\/+$/, "");
    const m = (document.getElementById("tailor-ai-model")?.value || "").trim();
    const k = (document.getElementById("tailor-ai-key")?.value || "").trim();
    return `${u}|${m}|${k}`;
  };

  const isModalReadyToSave = () => {
    const u = (document.getElementById("tailor-ai-url")?.value || "").trim().replace(/\/+$/, "");
    const m = (document.getElementById("tailor-ai-model")?.value || "").trim();
    const k = (document.getElementById("tailor-ai-key")?.value || "").trim();
    if (!u || !m) return false;
    const fk = `${u}|${m}|${k}`;
    if (aiState.lastTest.token && aiState.lastTest.formKey === fk) return true;
    const savedU = (aiState.base_url || "").trim().replace(/\/+$/, "");
    const savedM = (aiState.model || "").trim();
    if (aiState.ready && k === "" && u === savedU && m === savedM) return true;
    return false;
  };

  const syncSaveButtonState = () => {
    const saveBtn = document.getElementById("tailor-ai-save-btn");
    if (!saveBtn) return;
    const canSave = isModalReadyToSave();
    saveBtn.disabled = !canSave;
    saveBtn.title = canSave ? "" : "Click 'Test connection' first to verify and enable Quick Answer";
  };

  const fetchAiConfig = async () => {
    aiState.browserCfg = loadBrowserAiCfg();
    try {
      const res = await fetch("/tailor/ai/config", { headers: { Accept: "application/json" }, cache: "no-store" });
      if (res.ok) {
        const d = await res.json();
        aiState.scope = d.scope || "instance";
        aiState.base_url = d.base_url || "";
        aiState.model = d.model || "";
        aiState.assistant_model = d.assistant_model || d.model || "";
        aiState.assistant_models = parseModelsList(d.assistant_models || []);
        aiState.has_api_key = Boolean(d.has_api_key);
        aiState.api_key_hint = d.api_key_hint || "";
        aiState.auto_question = d.auto_question !== false;
        aiState.max_results = Number(d.max_results) || 8;
        aiState.configured = Boolean(d.configured);
        aiState.verified = Boolean(d.verified);
        aiState.ready = Boolean(d.ready);

        if (aiState.scope === "browser" && aiState.browserCfg?.base_url && aiState.browserCfg?.model) {
          aiState.base_url = aiState.browserCfg.base_url;
          aiState.model = aiState.browserCfg.model;
          aiState.assistant_model = aiState.browserCfg.assistant_model || aiState.browserCfg.model;
          aiState.assistant_models = parseModelsList(aiState.browserCfg.assistant_models || []);
          aiState.has_api_key = Boolean(aiState.browserCfg.api_key);
          aiState.api_key_hint = aiState.browserCfg.api_key ? "saved in browser" : "";
          aiState.auto_question = aiState.browserCfg.auto_question !== false;
          aiState.max_results = Number(aiState.browserCfg.max_results) || 8;
          aiState.configured = true;
          aiState.verified = Boolean(aiState.browserCfg.test_token);
          aiState.ready = Boolean(aiState.configured && aiState.verified);
        }
        aiState.loaded = true;
        updateAiMetaBadges();
      }
    } catch (_) {}
  };

  const showAiStatus = (msg, kind = "") => {
    const el = document.getElementById("tailor-ai-status");
    if (!el) return;
    if (!msg) {
      el.hidden = true;
      el.textContent = "";
      el.className = "tailor-ai-status";
      return;
    }
    el.className = `tailor-ai-status${kind ? ` is-${kind}` : ""}`;
    el.textContent = msg;
    el.hidden = false;
  };

  const populateAiModal = () => {
    const urlInp = document.getElementById("tailor-ai-url");
    const modelInp = document.getElementById("tailor-ai-model");
    const asstModelInp = document.getElementById("tailor-ai-assistant-model");
    const asstModelsInp = document.getElementById("tailor-ai-assistant-models");
    const keyInp = document.getElementById("tailor-ai-key");
    const keyBadge = document.getElementById("tailor-ai-key-badge");
    const keyHint = document.getElementById("tailor-ai-key-hint");
    const autoQ = document.getElementById("tailor-ai-auto-q");
    const maxSel = document.getElementById("tailor-ai-max-results");
    const clearBtn = document.getElementById("tailor-ai-clear-btn");
    const saveBtn = document.getElementById("tailor-ai-save-btn");
    const subEl = document.getElementById("tailor-ai-sub");

    if (urlInp) urlInp.value = aiState.base_url || "";
    if (modelInp) modelInp.value = aiState.model || "";
    if (asstModelInp) {
      asstModelInp.value =
        aiState.assistant_model && aiState.assistant_model !== aiState.model ? aiState.assistant_model : "";
    }
    if (asstModelsInp) {
      asstModelsInp.value = (aiState.assistant_models || []).join(", ");
    }
    if (keyInp) {
      keyInp.value = "";
      keyInp.placeholder = aiState.has_api_key ? "Leave blank to keep saved key" : "sk-...";
    }
    if (keyBadge) {
      if (aiState.has_api_key) {
        keyBadge.textContent = `Saved (${aiState.api_key_hint || "key set"})`;
        keyBadge.hidden = false;
      } else {
        keyBadge.hidden = true;
      }
    }
    if (keyHint) {
      keyHint.textContent =
        aiState.scope === "account"
          ? "Stored server-side on your SearXNG instance (never re-sent to browsers) & synced across signed-in devices."
          : aiState.scope === "browser"
            ? "Saved in this browser only (sign in at top right to sync across devices)."
            : "Stored on your SearXNG server (optional for local endpoints without auth).";
    }
    if (subEl && aiState.scope === "account" && state.account) {
      subEl.innerHTML = `Synced to account <strong>${escapeHtml(state.account)}</strong>. Powers <strong>Quick Answer</strong> (<code>?</code>) &amp; <strong>Assistant</strong>.`;
    }
    if (autoQ) autoQ.checked = aiState.auto_question !== false;
    if (maxSel) maxSel.value = String([5, 8, 12].includes(aiState.max_results) ? aiState.max_results : 8);
    if (clearBtn) clearBtn.hidden = !aiState.configured;
    if (saveBtn) saveBtn.textContent = aiState.pendingRunAfterSave ? "Save & Answer" : "Save";
    aiState.lastTest = { formKey: "", token: "" };
    syncSaveButtonState();
    if (aiState.configured && !aiState.ready) {
      showAiStatus("Click 'Test connection' to verify and enable Quick Answer & Assistant.");
    }
  };

  const openAiModal = async (runAfterSave = false) => {
    if (!aiModal) return;
    aiState.pendingRunAfterSave = Boolean(runAfterSave);
    closePopover();
    if (domainsModal) domainsModal.hidden = true;
    if (accountModal) accountModal.hidden = true;
    showAiStatus("");
    aiModal.hidden = false;
    if (!aiState.loaded) await fetchAiConfig();
    populateAiModal();
  };

  const escapeHtml = (s) =>
    String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const renderInlineMarkdown = (escaped, sources, citedSet) => {
    let out = escaped.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, "$1<em>$2</em>");
    out = out.replace(/\[(\d{1,2})\]/g, (full, numStr) => {
      const idx = parseInt(numStr, 10);
      if (!sources || idx < 1 || idx > sources.length) return full;
      citedSet.add(idx);
      const src = sources[idx - 1];
      const titleAttr = escapeHtml(`${src.title} — ${src.domain}`);
      const urlAttr = escapeHtml(src.url);
      return `<a class="tailor-cite-badge" href="${urlAttr}" target="_blank" rel="noopener noreferrer" title="${titleAttr}">${idx}</a>`;
    });
    return out;
  };

  const renderMarkdownWithCitations = (mdText, sources) => {
    const citedSet = new Set();
    const codeBlocks = [];
    const withPlaceholders = String(mdText || "").replace(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g, (_, _lang, code) => {
      const id = codeBlocks.length;
      codeBlocks.push(`<pre><code>${escapeHtml(code.replace(/\n$/, ""))}</code></pre>`);
      return `\n@@TAILOR_CODE_${id}@@\n`;
    });

    const lines = withPlaceholders.split(/\r?\n/);
    const htmlParts = [];
    let listType = null;
    let paraBuf = [];

    const flushPara = () => {
      if (!paraBuf.length) return;
      const joined = paraBuf.map((l) => renderInlineMarkdown(escapeHtml(l), sources, citedSet)).join("<br>");
      htmlParts.push(`<p>${joined}</p>`);
      paraBuf = [];
    };
    const closeList = () => {
      if (!listType) return;
      htmlParts.push(`</${listType}>`);
      listType = null;
    };

    for (const rawLine of lines) {
      const trimmed = rawLine.trim();
      if (!trimmed) {
        flushPara();
        closeList();
        continue;
      }
      const codeMatch = trimmed.match(/^@@TAILOR_CODE_(\d+)@@$/);
      if (codeMatch) {
        flushPara();
        closeList();
        htmlParts.push(codeBlocks[Number(codeMatch[1])] || "");
        continue;
      }
      const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (headingMatch) {
        flushPara();
        closeList();
        const tag = headingMatch[1].length <= 2 ? "h3" : "h4";
        htmlParts.push(`<${tag}>${renderInlineMarkdown(escapeHtml(headingMatch[2]), sources, citedSet)}</${tag}>`);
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
        htmlParts.push(`<li>${renderInlineMarkdown(escapeHtml(ulMatch[1]), sources, citedSet)}</li>`);
        continue;
      }
      const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
      if (olMatch) {
        flushPara();
        if (listType !== "ol") {
          closeList();
          listType = "ol";
          htmlParts.push("<ol>");
        }
        htmlParts.push(`<li>${renderInlineMarkdown(escapeHtml(olMatch[1]), sources, citedSet)}</li>`);
        continue;
      }
      closeList();
      paraBuf.push(trimmed);
    }
    flushPara();
    closeList();
    return { html: htmlParts.join(""), citedSet };
  };

  const collectPageResults = (limit = 8) => {
    const items = [];
    const favByUrl = new Map();

    const infobox = document.querySelector("#infoboxes .tailor-infobox");
    if (infobox) {
      const ibTitle = (infobox.querySelector("h2.title")?.textContent || "").trim();
      const ibDesc = (infobox.querySelector(".tailor-infobox-desc")?.textContent || "").trim();
      const ibLink = infobox.querySelector(".tailor-infobox-links a")?.href || "";
      if (ibTitle && ibDesc && ibLink.startsWith("http")) {
        items.push({
          title: ibTitle,
          url: ibLink,
          snippet: ibDesc,
          published: "",
        });
      }
    }

    document.querySelectorAll("#urls article.result").forEach((el) => {
      if (items.length >= limit) return;
      const linkEl = el.querySelector("h3 a") || el.querySelector("a.url_header");
      if (!linkEl || !linkEl.href || !linkEl.href.startsWith("http")) return;
      const title = (linkEl.textContent || "").trim();
      if (!title) return;
      const contentEl = el.querySelector("p.content");
      let published = "";
      let snippet = "";
      if (contentEl) {
        const clone = contentEl.cloneNode(true);
        const pubEl = clone.querySelector(".published_date");
        if (pubEl) {
          published = (pubEl.textContent || "").trim();
          pubEl.remove();
        }
        snippet = (clone.textContent || "").replace(/\s+/g, " ").trim();
      } else {
        snippet = (el.getAttribute("data-snippet") || "").replace(/\s+/g, " ").trim();
        const vidDateEl = el.querySelector(".tailor-vid-date, .tailor-vid-age");
        if (vidDateEl) published = (vidDateEl.textContent || "").trim();
      }
      const favImg = el.querySelector(".favicon img, img.tailor-vid-fav");
      const favAttr = favImg ? (favImg.getAttribute("src") || favImg.src || "").trim() : "";
      if (favImg && favImg.src) {
        favByUrl.set(linkEl.href, favImg.src);
      }
      const cardDom = (el.getAttribute("data-domain") || "").trim().toLowerCase();
      items.push({
        title,
        url: linkEl.href,
        domain: cardDom || normHost(linkEl.href),
        snippet,
        published,
        favicon: favAttr,
      });
    });
    return { items, favByUrl };
  };

  const splitFollowupsFromMarkdown = (rawText) => {
    const str = String(rawText || "");
    const fullMatch = str.match(/\n\s*---+\s*FOLLOWUPS\s*---+([\s\S]*)$/i);
    let cleanMd = str;
    const followups = [];
    if (fullMatch) {
      cleanMd = str.slice(0, fullMatch.index);
      const tail = fullMatch[1] || "";
      for (const rawLine of tail.split(/\r?\n/)) {
        const m = rawLine.match(/^\s*(?:[-*•↪↳]|\d+[.)])\s+(.+?)\s*$/);
        if (!m) continue;
        const q = m[1].replace(/^\*\*|\*\*$/g, "").replace(/^["“]|["”]$/g, "").trim();
        if (q.length >= 6 && q.length <= 180 && followups.length < 4) {
          followups.push(q);
        }
      }
    } else {
      cleanMd = str.replace(
        /\n\s*(?:---+\s*(?:F(?:O(?:L(?:L(?:O(?:W(?:U(?:P(?:S(?:\s*-*)?)?)?)?)?)?)?)?)?)?|--)\s*$/i,
        ""
      );
    }
    return { cleanMd: cleanMd.trimEnd(), followups };
  };

  const renderSourceStrip = (sources, citedSet, favByUrl) => {
    if (!qaSources) return;
    if (!sources || !sources.length) {
      qaSources.hidden = true;
      qaSources.innerHTML = "";
      return;
    }
    const indices = citedSet && citedSet.size
      ? Array.from(citedSet).sort((a, b) => a - b)
      : sources.slice(0, Math.min(4, sources.length)).map((_, i) => i + 1);

    qaSources.innerHTML = "";
    const label = document.createElement("div");
    label.className = "tailor-qa-refs-heading";
    label.textContent = "References";
    qaSources.appendChild(label);

    const list = document.createElement("div");
    list.className = "tailor-qa-refs-list";

    indices.forEach((idx) => {
      const src = sources[idx - 1];
      if (!src) return;
      const row = document.createElement("a");
      row.className = "tailor-qa-ref-row";
      row.href = src.url;
      row.target = "_blank";
      row.rel = "noopener noreferrer";

      const left = document.createElement("span");
      left.className = "tailor-qa-ref-left";

      const num = document.createElement("span");
      num.className = "tailor-qa-ref-num";
      num.textContent = `${idx}.`;
      left.appendChild(num);

      const titleSpan = document.createElement("span");
      titleSpan.className = "tailor-qa-ref-title";
      titleSpan.textContent = src.title || src.domain || normHost(src.url);
      left.appendChild(titleSpan);
      row.appendChild(left);

      const pill = document.createElement("span");
      pill.className = "tailor-qa-source-chip";
      const favSrc = (favByUrl && favByUrl.get(src.url)) || src.favicon || "";
      if (favSrc) {
        const img = document.createElement("img");
        img.className = "tailor-qa-source-fav";
        img.src = favSrc;
        img.alt = "";
        pill.appendChild(img);
      }
      const host = document.createElement("span");
      host.className = "tailor-qa-source-host";
      host.textContent = src.domain || normHost(src.url);
      pill.appendChild(host);
      row.appendChild(pill);

      list.appendChild(row);
    });
    qaSources.appendChild(list);
    qaSources.hidden = false;
  };

  const renderQaAssistantSection = (followups) => {
    if (!qaAssistantBox) return;
    if (qaFollowupsEl) {
      qaFollowupsEl.innerHTML = "";
      if (Array.isArray(followups) && followups.length) {
        followups.forEach((q) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "tailor-qa-followup-chip";
          btn.innerHTML = `<span class="tailor-qa-followup-arrow" aria-hidden="true">↳</span><span>${escapeHtml(q)}</span>`;
          btn.addEventListener("click", () => {
            handoffToAssistant(q);
          });
          qaFollowupsEl.appendChild(btn);
        });
        qaFollowupsEl.hidden = false;
      } else {
        qaFollowupsEl.hidden = true;
      }
    }
    qaAssistantBox.hidden = false;
  };

  const handoffToAssistant = async (followupText = "") => {
    if (aiState.handoffBusy || !aiState.lastQaSeed) return;
    aiState.handoffBusy = true;
    const trimmedFollowup = String(followupText || "").trim();
    if (qaContinueBtn) qaContinueBtn.disabled = true;
    try {
      let threadId = aiState.seededThreadId;
      let justCreated = false;
      if (!threadId) {
        const res = await fetch("/tailor/assistant/threads", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Tailor-AI": "1",
          },
          body: JSON.stringify({
            model: aiState.assistant_model || aiState.model || "",
            web_search: true,
            seed: aiState.lastQaSeed,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.thread?.id) {
          throw new Error(data.error || "Could not create Assistant session");
        }
        threadId = data.thread.id;
        aiState.seededThreadId = threadId;
        justCreated = true;
      }
      if (trimmedFollowup || justCreated) {
        try {
          sessionStorage.setItem(
            ASST_HANDOFF_KEY,
            JSON.stringify({
              thread_id: threadId,
              followup: trimmedFollowup,
              autotitle: justCreated,
              ts: Date.now(),
            })
          );
        } catch (_) {}
      }
      window.location.href = `/assistant?thread=${encodeURIComponent(threadId)}`;
    } catch (err) {
      alert(err?.message || "Could not open Assistant");
      aiState.handoffBusy = false;
      if (qaContinueBtn) qaContinueBtn.disabled = false;
    }
  };

  const buildClientOverridePayload = () => {
    if (aiState.scope === "browser" && aiState.browserCfg?.base_url && aiState.browserCfg?.model) {
      return {
        base_url: aiState.browserCfg.base_url,
        api_key: aiState.browserCfg.api_key || "",
        model: aiState.browserCfg.model,
        assistant_model: aiState.browserCfg.assistant_model || aiState.browserCfg.model,
        assistant_models: parseModelsList(aiState.browserCfg.assistant_models || []),
        max_results: aiState.browserCfg.max_results || 8,
        test_token: aiState.browserCfg.test_token || "",
      };
    }
    return null;
  };

  const showSetupPromptInCard = () => {
    if (!qaCard || !qaBody) return;
    qaCard.hidden = false;
    if (qaTrigger) qaTrigger.setAttribute("aria-expanded", "true");
    if (qaSpinner) qaSpinner.hidden = true;
    if (qaSources) qaSources.hidden = true;
    qaBody.innerHTML = "";
    const wrap = document.createElement("div");
    wrap.className = "tailor-qa-setup-prompt";
    const span = document.createElement("span");
    span.textContent = "Connect an OpenAI-compatible endpoint to stream grounded Quick Answers.";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tailor-primary-btn";
    btn.textContent = "Configure Quick Answer";
    btn.addEventListener("click", () => openAiModal(true));
    wrap.appendChild(span);
    wrap.appendChild(btn);
    qaBody.appendChild(wrap);
  };

  const runQuickAnswer = async ({ bypassCache = false } = {}) => {
    if (!qaCard || !qaBody) return;
    if (!aiState.loaded) await fetchAiConfig();
    if (!aiState.ready) return;

    const query = (qaCard.getAttribute("data-query") || document.getElementById("q")?.value || "").trim();
    if (!query) return;

    if (aiState.abortCtrl) aiState.abortCtrl.abort();
    const ctrl = new AbortController();
    aiState.abortCtrl = ctrl;
    aiState.streaming = true;

    aiState.lastQaSeed = null;
    aiState.seededThreadId = "";
    qaCard.hidden = false;
    if (qaTrigger) qaTrigger.setAttribute("aria-expanded", "true");
    if (qaSpinner) qaSpinner.hidden = false;
    if (qaRegenBtn) qaRegenBtn.hidden = true;
    if (qaSources) {
      qaSources.hidden = true;
      qaSources.innerHTML = "";
    }
    if (qaAssistantBox) qaAssistantBox.hidden = true;
    if (qaModelBadge && aiState.model) {
      qaModelBadge.textContent = aiState.model;
      qaModelBadge.hidden = false;
    }
    qaBody.innerHTML = '<span class="tailor-qa-placeholder">Synthesizing search results…</span>';

    const { items, favByUrl } = collectPageResults(aiState.max_results || 8);
    let fullText = "";
    let sources = items;
    let usedModel = aiState.model || "";
    let lastCited = new Set();

    try {
      const payload = { query, results: items };
      if (bypassCache) payload.bypass_cache = true;
      const clientOverride = buildClientOverridePayload();
      if (clientOverride) payload.client_config = clientOverride;

      const res = await fetch("/tailor/ai/answer", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Tailor-AI": "1",
        },
        body: JSON.stringify(payload),
        signal: ctrl.signal,
      });

      if (!res.ok) {
        const errObj = await res.json().catch(() => ({}));
        if (errObj.needs_config) {
          showSetupPromptInCard();
          return;
        }
        throw new Error(errObj.error || `HTTP ${res.status}`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const events = buf.split("\n\n");
        buf = events.pop() || "";

        for (const evt of events) {
          const line = evt
            .split("\n")
            .find((l) => l.startsWith("data:"));
          if (!line) continue;
          let msg;
          try {
            msg = JSON.parse(line.slice(5).trim());
          } catch (_) {
            continue;
          }
          if (msg.type === "meta") {
            if (msg.model) {
              usedModel = msg.model;
              if (qaModelBadge) {
                qaModelBadge.textContent = msg.model;
                qaModelBadge.hidden = false;
              }
            }
            if (Array.isArray(msg.sources) && msg.sources.length) {
              sources = msg.sources;
            }
          } else if (msg.type === "delta" && msg.text) {
            fullText += msg.text;
            const { cleanMd } = splitFollowupsFromMarkdown(fullText);
            const rendered = renderMarkdownWithCitations(cleanMd, sources);
            lastCited = rendered.citedSet;
            qaBody.innerHTML = rendered.html;
          } else if (msg.type === "error") {
            throw new Error(msg.error || "Quick Answer stream failed");
          }
        }
      }

      const { cleanMd, followups } = splitFollowupsFromMarkdown(fullText);
      aiState.answered = Boolean(cleanMd.trim());
      if (!cleanMd.trim()) {
        qaBody.innerHTML = '<span class="tailor-qa-placeholder">No answer text was returned by the model.</span>';
      } else {
        const finalRendered = renderMarkdownWithCitations(cleanMd, sources);
        lastCited = finalRendered.citedSet;
        qaBody.innerHTML = finalRendered.html;
        const enrichedSources = (sources || []).map((s) => ({
          ...s,
          favicon: (favByUrl && favByUrl.get(s.url)) || s.favicon || "",
        }));
        renderSourceStrip(enrichedSources, lastCited, favByUrl);
        aiState.lastQaSeed = {
          query,
          answer: cleanMd.trim(),
          model: usedModel || aiState.model || "",
          sources: enrichedSources,
        };
        renderQaAssistantSection(followups);
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      qaBody.innerHTML = `<div class="tailor-qa-error">${escapeHtml(err?.message || "Quick Answer failed")}</div>`;
    } finally {
      if (aiState.abortCtrl === ctrl) {
        aiState.streaming = false;
        aiState.abortCtrl = null;
        if (qaSpinner) qaSpinner.hidden = true;
        if (qaRegenBtn) qaRegenBtn.hidden = false;
      }
    }
  };

  if (qaTrigger && qaCard) {
    qaTrigger.addEventListener("click", async () => {
      if (!qaCard.hidden && aiState.answered && !aiState.streaming) {
        qaCard.hidden = true;
        qaTrigger.setAttribute("aria-expanded", "false");
        return;
      }
      if (!qaCard.hidden && aiState.answered) {
        return;
      }
      if (aiState.answered) {
        qaCard.hidden = false;
        qaTrigger.setAttribute("aria-expanded", "true");
        return;
      }
      if (!aiState.loaded) await fetchAiConfig();
      if (!aiState.ready) {
        openAiModal(true);
        return;
      }
      runQuickAnswer();
    });
  }

  if (qaRegenBtn) {
    qaRegenBtn.addEventListener("click", () => {
      aiState.answered = false;
      runQuickAnswer({ bypassCache: true });
    });
  }

  if (qaContinueBtn) {
    qaContinueBtn.addEventListener("click", () => {
      handoffToAssistant("");
    });
  }

  if (qaFollowupForm) {
    qaFollowupForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const q = (qaFollowupInput?.value || "").trim();
      if (!q) {
        qaFollowupInput?.focus();
        return;
      }
      handoffToAssistant(q);
    });
  }

  if (qaCloseBtn && qaCard) {
    qaCloseBtn.addEventListener("click", () => {
      if (aiState.abortCtrl) aiState.abortCtrl.abort();
      qaCard.hidden = true;
      if (qaTrigger) qaTrigger.setAttribute("aria-expanded", "false");
    });
  }

  document.addEventListener("click", (e) => {
    if (e.target.closest("[data-open-ai-settings]")) {
      e.preventDefault();
      closeNavMenu();
      openAiModal(false);
      return;
    }
    if (e.target.closest("[data-close-ai]") || e.target === aiModal) {
      if (aiModal) aiModal.hidden = true;
    }
  });

  ["tailor-ai-url", "tailor-ai-model", "tailor-ai-key"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.addEventListener("input", () => {
        syncSaveButtonState();
      });
    }
  });

  const aiForm = document.getElementById("tailor-ai-form");
  if (aiForm) {
    aiForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!isModalReadyToSave()) {
        showAiStatus("Please click 'Test connection' and make sure it succeeds before saving.", "error");
        syncSaveButtonState();
        return;
      }
      showAiStatus("");
      const base_url = (document.getElementById("tailor-ai-url").value || "").trim();
      const model = (document.getElementById("tailor-ai-model").value || "").trim();
      const assistant_model = (document.getElementById("tailor-ai-assistant-model")?.value || "").trim();
      const assistant_models = parseModelsList(document.getElementById("tailor-ai-assistant-models")?.value || "");
      const api_key = (document.getElementById("tailor-ai-key").value || "").trim();
      const auto_question = Boolean(document.getElementById("tailor-ai-auto-q")?.checked);
      const max_results = Number(document.getElementById("tailor-ai-max-results")?.value) || 8;
      const fk = currentModalFormKey();
      const test_token = aiState.lastTest.formKey === fk ? aiState.lastTest.token : "";

      if (aiState.scope === "browser") {
        const nextToken = test_token || aiState.browserCfg?.test_token || "";
        const nextBrowser = {
          base_url,
          api_key: api_key || aiState.browserCfg?.api_key || "",
          model,
          assistant_model,
          assistant_models,
          auto_question,
          max_results,
          test_token: nextToken,
        };
        saveBrowserAiCfg(nextBrowser);
        aiState.browserCfg = nextBrowser;
        aiState.base_url = base_url;
        aiState.model = model;
        aiState.assistant_model = assistant_model || model;
        aiState.assistant_models = assistant_models;
        aiState.has_api_key = Boolean(nextBrowser.api_key);
        aiState.api_key_hint = nextBrowser.api_key ? "saved in browser" : "";
        aiState.auto_question = auto_question;
        aiState.max_results = max_results;
        aiState.configured = Boolean(base_url && model);
        aiState.verified = Boolean(nextToken);
        aiState.ready = Boolean(aiState.configured && aiState.verified);
        updateAiMetaBadges();
        aiModal.hidden = true;
        if (aiState.pendingRunAfterSave && qaCard) {
          aiState.pendingRunAfterSave = false;
          runQuickAnswer();
        }
        return;
      }

      const res = await fetch("/tailor/ai/config", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Tailor-AI": "1",
        },
        body: JSON.stringify({
          base_url,
          model,
          assistant_model,
          assistant_models,
          api_key,
          auto_question,
          max_results,
          test_token,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (data.needs_test) {
          aiState.lastTest = { formKey: "", token: "" };
          syncSaveButtonState();
        }
        showAiStatus(data.error || "Could not save AI settings", "error");
        return;
      }
      aiState.base_url = data.base_url || "";
      aiState.model = data.model || "";
      aiState.assistant_model = data.assistant_model || data.model || "";
      aiState.assistant_models = parseModelsList(data.assistant_models || []);
      aiState.has_api_key = Boolean(data.has_api_key);
      aiState.api_key_hint = data.api_key_hint || "";
      aiState.auto_question = data.auto_question !== false;
      aiState.max_results = Number(data.max_results) || 8;
      aiState.configured = Boolean(data.configured);
      aiState.verified = Boolean(data.verified);
      aiState.ready = Boolean(data.ready);
      updateAiMetaBadges();
      aiModal.hidden = true;
      if (aiState.pendingRunAfterSave && qaCard) {
        aiState.pendingRunAfterSave = false;
        runQuickAnswer();
      }
    });
  }

  const aiTestBtn = document.getElementById("tailor-ai-test-btn");
  if (aiTestBtn) {
    aiTestBtn.addEventListener("click", async () => {
      const base_url = (document.getElementById("tailor-ai-url").value || "").trim();
      const model = (document.getElementById("tailor-ai-model").value || "").trim();
      const typedKey = (document.getElementById("tailor-ai-key").value || "").trim();
      if (!base_url || !model) {
        showAiStatus("Enter both Endpoint Base URL and Model first.", "error");
        return;
      }
      const fk = currentModalFormKey();
      showAiStatus("Testing connection…");
      aiTestBtn.disabled = true;
      try {
        const client_config = {
          base_url,
          model,
          api_key: typedKey || (aiState.scope === "browser" ? aiState.browserCfg?.api_key || "" : ""),
        };
        const res = await fetch("/tailor/ai/test", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Tailor-AI": "1",
          },
          body: JSON.stringify({ client_config }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          if (aiState.lastTest.formKey === fk) {
            aiState.lastTest = { formKey: "", token: "" };
          }
          syncSaveButtonState();
          showAiStatus(data.error || "Connection test failed", "error");
        } else {
          aiState.lastTest = { formKey: fk, token: data.test_token || "" };
          syncSaveButtonState();
          showAiStatus(`✓ Connected (${data.model} · ${data.latency_ms}ms) — you can now Save`, "ok");
        }
      } catch (err) {
        if (aiState.lastTest.formKey === fk) {
          aiState.lastTest = { formKey: "", token: "" };
        }
        syncSaveButtonState();
        showAiStatus(`Connection failed: ${err?.message || err}`, "error");
      } finally {
        aiTestBtn.disabled = false;
      }
    });
  }

  const aiClearBtn = document.getElementById("tailor-ai-clear-btn");
  if (aiClearBtn) {
    aiClearBtn.addEventListener("click", async () => {
      if (aiState.scope === "browser") {
        saveBrowserAiCfg(null);
        aiState.browserCfg = null;
      } else {
        await fetch("/tailor/ai/config", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Tailor-AI": "1",
          },
          body: JSON.stringify({ clear: true }),
        });
      }
      await fetchAiConfig();
      populateAiModal();
      showAiStatus("Cleared AI endpoint settings.");
    });
  }

  const aiFetchModelsBtn = document.getElementById("tailor-ai-fetch-models-btn");
  if (aiFetchModelsBtn) {
    aiFetchModelsBtn.addEventListener("click", async () => {
      const base_url = (document.getElementById("tailor-ai-url")?.value || "").trim();
      const typedKey = (document.getElementById("tailor-ai-key")?.value || "").trim();
      if (!base_url) {
        showAiStatus("Enter Endpoint Base URL first to fetch models.", "error");
        return;
      }
      aiFetchModelsBtn.disabled = true;
      showAiStatus("Fetching /models from endpoint…");
      try {
        const res = await fetch("/tailor/ai/models", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Tailor-AI": "1",
          },
          body: JSON.stringify({
            client_config: {
              base_url,
              api_key: typedKey || (aiState.scope === "browser" ? aiState.browserCfg?.api_key || "" : ""),
            },
          }),
        });
        const data = await res.json().catch(() => ({}));
        const remote = parseModelsList(data.remote_models || data.models || []);
        if (!remote.length) {
          showAiStatus(data.error || "Endpoint did not return a /models list — type model IDs manually.", "error");
          return;
        }
        const dl = document.getElementById("tailor-ai-models-datalist");
        if (dl) {
          dl.innerHTML = remote.map((m) => `<option value="${escapeHtml(m)}"></option>`).join("");
        }
        const listInp = document.getElementById("tailor-ai-assistant-models");
        if (listInp && !listInp.value.trim()) {
          listInp.value = remote.slice(0, 10).join(", ");
        }
        showAiStatus(`✓ Loaded ${remote.length} model${remote.length === 1 ? "" : "s"} from endpoint`, "ok");
      } catch (err) {
        showAiStatus(`Could not fetch /models: ${err?.message || err}`, "error");
      } finally {
        aiFetchModelsBtn.disabled = false;
      }
    });
  }

  window.TailorAI = {
    getState: () => aiState,
    getClientOverride: buildClientOverridePayload,
    openSettings: () => openAiModal(false),
    refreshConfig: fetchAiConfig,
    parseModelsList,
    updateBrowserAssistantPrefs: (assistant_model, assistant_models) => {
      if (aiState.scope === "browser" && aiState.browserCfg) {
        aiState.browserCfg = {
          ...aiState.browserCfg,
          assistant_model: assistant_model || aiState.browserCfg.assistant_model || aiState.browserCfg.model,
          assistant_models: parseModelsList(assistant_models || aiState.browserCfg.assistant_models || []),
        };
        saveBrowserAiCfg(aiState.browserCfg);
      }
      if (assistant_model !== undefined) aiState.assistant_model = assistant_model || aiState.model;
      if (assistant_models !== undefined) aiState.assistant_models = parseModelsList(assistant_models);
      updateAiMetaBadges();
    },
  };

  /* Inject handy "Configure Endpoint" button inside Preferences -> Tailor Quick Answer (AI) card */
  if (document.body.classList.contains("preferences_endpoint") && aiModal) {
    const plgInput = document.querySelector('input[name*="tailor_ai"]');
    const fieldset = plgInput?.closest("fieldset");
    const descEl = fieldset?.querySelector(".description");
    if (descEl) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tailor-pref-ai-cfg-btn";
      btn.setAttribute("data-open-ai-settings", "1");
      btn.innerHTML = "⚡ Configure endpoint, key &amp; model";
      descEl.appendChild(document.createElement("br"));
      descEl.appendChild(btn);
    }
  }

  /* Auto-trigger when query ends with ? on page 1 (only when AI is configured & verified) */
  if (qaCard && qaCard.getAttribute("data-auto-q") === "1") {
    fetchAiConfig().then(() => {
      if (!aiState.ready || !aiState.auto_question) return;
      runQuickAnswer();
    });
  } else if (aiModal) {
    fetchAiConfig();
  }

  /* === Progressive Web App (Service Worker, Standalone Detection & Install Helper) === */
  const isStandalonePwa = () =>
    Boolean(
      (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) ||
        window.navigator.standalone === true
    );

  if (isStandalonePwa()) {
    document.documentElement.classList.add("is-standalone");
  }

  const swUrl = document.body?.getAttribute("data-sw-url") || "";
  const swScope = document.body?.getAttribute("data-sw-scope") || "/";
  if (swUrl && "serviceWorker" in navigator && window.isSecureContext) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register(swUrl, { scope: swScope }).catch(() => {});
    });
  }

  let deferredInstallPrompt = null;
  const pwaModal = document.getElementById("tailor-pwa-modal");
  const pwaSteps = document.getElementById("tailor-pwa-steps");

  const syncPwaInstallUi = () => {
    const standalone = isStandalonePwa();
    document.querySelectorAll("[data-pwa-install-wrap]").forEach((el) => {
      el.hidden = standalone;
    });
    const metaEl = document.getElementById("tailor-sync-pwa-meta");
    if (metaEl) {
      metaEl.textContent = deferredInstallPrompt
        ? "One-tap install available"
        : "Add to Android, iPhone, or desktop";
    }
  };

  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault();
    deferredInstallPrompt = e;
    syncPwaInstallUi();
  });

  window.addEventListener("appinstalled", () => {
    deferredInstallPrompt = null;
    if (pwaModal) pwaModal.hidden = true;
    document.documentElement.classList.add("is-standalone");
    syncPwaInstallUi();
  });

  const renderPwaSteps = () => {
    if (!pwaSteps) return;
    const ua = navigator.userAgent || "";
    const isIos = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    const isAndroid = /Android/i.test(ua);
    const insecureHttp = window.location.protocol === "http:" && window.location.hostname !== "localhost" && window.location.hostname !== "127.0.0.1";

    const items = [
      {
        key: "ios",
        active: isIos,
        title: "iPhone & iPad (Safari)",
        steps: [
          "Tap the <strong>Share</strong> button (square with upward arrow) in Safari.",
          "Scroll down and tap <strong>Add to Home Screen</strong>, then <strong>Add</strong>.",
        ],
        note: "",
      },
      {
        key: "android",
        active: isAndroid,
        title: "Android (Chrome / Brave / Firefox)",
        steps: [
          "Tap the browser's <strong>⋮</strong> menu in the corner.",
          "Tap <strong>Install app</strong> or <strong>Add to Home screen</strong>.",
        ],
        note: insecureHttp
          ? "Tip: Accessed over plain HTTP — Android adds a home-screen shortcut. Serving over HTTPS (e.g. Tailscale HTTPS) unlocks full standalone app install without an address bar."
          : "",
      },
      {
        key: "desktop",
        active: !isIos && !isAndroid,
        title: "Desktop (Chrome, Edge, or Safari)",
        steps: [
          "Click the <strong>Install</strong> icon on the right side of the address bar (or <strong>File → Add to Dock</strong> in macOS Safari).",
        ],
        note: "",
      },
    ];

    items.sort((a, b) => Number(b.active) - Number(a.active));
    pwaSteps.innerHTML = items
      .map(
        (it) => `
      <div class="tailor-pwa-platform${it.active ? " is-current" : ""}">
        <div class="tailor-pwa-platform-head">
          <span>${it.title}</span>
          ${it.active ? '<span class="tailor-pwa-badge">This device</span>' : ""}
        </div>
        <ol>${it.steps.map((s) => `<li>${s}</li>`).join("")}</ol>
        ${it.note ? `<div class="tailor-pwa-note">${it.note}</div>` : ""}
      </div>`
      )
      .join("");
  };

  document.addEventListener("click", async (e) => {
    if (e.target.closest("[data-install-pwa]")) {
      e.preventDefault();
      if (deferredInstallPrompt) {
        const promptEvt = deferredInstallPrompt;
        deferredInstallPrompt = null;
        try {
          await promptEvt.prompt();
        } catch (_) {}
        syncPwaInstallUi();
        return;
      }
      closePopover();
      if (domainsModal) domainsModal.hidden = true;
      if (accountModal) accountModal.hidden = true;
      if (aiModal) aiModal.hidden = true;
      if (pwaModal) {
        renderPwaSteps();
        pwaModal.hidden = false;
      }
      return;
    }
    if (e.target.closest("[data-close-pwa]") || e.target === pwaModal) {
      if (pwaModal) pwaModal.hidden = true;
    }
  });

  if (document.body.classList.contains("preferences_endpoint") && !isStandalonePwa()) {
    const styleFieldset = document.querySelector('select[name="simple_style"]')?.closest("fieldset");
    if (styleFieldset && styleFieldset.parentNode) {
      const fs = document.createElement("fieldset");
      fs.setAttribute("data-pwa-install-wrap", "1");
      fs.innerHTML =
        "<legend>Web App</legend>" +
        '<div class="value"><button type="button" class="tailor-pref-ai-cfg-btn" data-install-pwa="1" style="margin-top:0">' +
        '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="vertical-align:-2px;margin-right:5px"><rect x="5" y="2" width="14" height="20" rx="2.5"/><path d="M12 18h.01M12 7v6m-2.5-2.5L12 13l2.5-2.5"/></svg>' +
        "Install App</button></div>" +
        '<div class="description">Add to your Android, iPhone, or desktop home screen</div>';
      styleFieldset.insertAdjacentElement("afterend", fs);
    }
  }

  syncPwaInstallUi();

  /* Inline Video Preview Lightbox */
  const videoModal = document.getElementById("tailor-video-modal");
  const videoIframe = document.getElementById("tailor-video-modal-iframe");
  const videoTitleEl = document.getElementById("tailor-video-modal-title");
  const videoChannelEl = document.getElementById("tailor-video-modal-channel");
  const videoExtEl = document.getElementById("tailor-video-modal-ext");

  document.addEventListener("click", (e) => {
    const previewBtn = e.target.closest(".tailor-vid-preview-btn");
    if (previewBtn && videoModal && videoIframe) {
      e.preventDefault();
      e.stopPropagation();
      const src = (previewBtn.getAttribute("data-iframe-src") || "").trim();
      if (!/^https?:\/\//i.test(src)) return;
      closePopover();
      closeNavMenu();
      const title = (previewBtn.getAttribute("data-video-title") || "Video preview").trim();
      const channel = (previewBtn.getAttribute("data-video-channel") || "").trim();
      const pageUrl = (previewBtn.getAttribute("data-video-url") || src).trim();
      if (videoTitleEl) videoTitleEl.textContent = title || "Video preview";
      if (videoChannelEl) {
        videoChannelEl.textContent = channel;
        videoChannelEl.hidden = !channel;
      }
      if (videoExtEl && /^https?:\/\//i.test(pageUrl)) {
        videoExtEl.href = pageUrl;
      }
      videoIframe.src = src;
      videoModal.hidden = false;
      return;
    }
    if (e.target.closest("[data-close-video]") || (videoModal && e.target === videoModal)) {
      closeVideoModal();
    }
  });

  /* Justified Image Gallery & Instant Detail Preloader */
  const clampImgAr = (w, h) => Math.min(2.75, Math.max(0.58, w / h)).toFixed(3);

  const syncThumbAspect = (img) => {
    if (!img || !(img.naturalWidth > 0 && img.naturalHeight > 0)) return;
    const art = img.closest("article.result-images");
    if (!art || art.getAttribute("data-has-ar") === "1") return;
    art.style.setProperty("--img-ar", clampImgAr(img.naturalWidth, img.naturalHeight));
    art.setAttribute("data-has-ar", "1");
  };

  window.addEventListener(
    "load",
    (e) => {
      const t = e.target;
      if (t instanceof HTMLImageElement && t.classList.contains("image_thumbnail")) {
        syncThumbAspect(t);
      }
    },
    true,
  );

  window.addEventListener(
    "error",
    (e) => {
      const t = e.target;
      if (!(t instanceof HTMLImageElement) || !t.classList.contains("image_thumbnail")) return;
      const art = t.closest("article.result-images");
      if (!art) return;
      const fb = t.getAttribute("data-fallback-src");
      if (fb && t.getAttribute("data-tried-fallback") !== "1") {
        e.stopImmediatePropagation();
        t.setAttribute("data-tried-fallback", "1");
        t.src = fb;
        return;
      }
      e.stopImmediatePropagation();
      art.hidden = true;
    },
    true,
  );

  document.querySelectorAll("article.result-images img.image_thumbnail").forEach((img) => {
    if (img.complete) {
      if (img.naturalWidth > 0) syncThumbAspect(img);
      else {
        const fb = img.getAttribute("data-fallback-src");
        if (fb && img.getAttribute("data-tried-fallback") !== "1") {
          img.setAttribute("data-tried-fallback", "1");
          img.src = fb;
        }
      }
    }
  });

  const preloadSelectedDetailImage = () => {
    const resultsEl = document.getElementById("results");
    if (!resultsEl || !resultsEl.classList.contains("image-detail-open")) return;
    const sel = resultsEl.querySelector("article.result-images[data-vim-selected]");
    if (!sel) return;
    const detailImg = sel.querySelector(".result-images-source img");
    if (!detailImg) return;
    const fullSrc = detailImg.getAttribute("data-src");
    if (!fullSrc) return;
    detailImg.removeAttribute("data-src");
    detailImg.closest(".result-images-source")?.classList.add("is-loading-hi");
    const hi = new Image();
    hi.onload = () => {
      detailImg.src = fullSrc;
      detailImg.closest(".result-images-source")?.classList.remove("is-loading-hi");
    };
    hi.onerror = () => {
      detailImg.closest(".result-images-source")?.classList.remove("is-loading-hi");
    };
    hi.src = fullSrc;
  };

  const imgGridEl = document.querySelector(".tailor-images-grid, .template_group_images");
  if (imgGridEl && typeof MutationObserver !== "undefined") {
    const obs = new MutationObserver(() => preloadSelectedDetailImage());
    obs.observe(imgGridEl, { subtree: true, attributes: true, attributeFilter: ["data-vim-selected"] });
    const resWrap = document.getElementById("results");
    if (resWrap) {
      obs.observe(resWrap, { attributes: true, attributeFilter: ["class"] });
    }
  }

  /* Preferences: Hash tab navigation, shared engine dirty tracking, and Admin API-Key Engines */
  if (document.body.classList.contains("preferences_endpoint")) {
    const applyPrefHash = () => {
      const rawHash = (window.location.hash || "").replace(/^#/, "").trim();
      if (!rawHash) return;
      if (rawHash === "tab-engines" || rawHash === "engine-keys") {
        const engTab = document.getElementById("tab-engines");
        if (engTab instanceof HTMLInputElement) engTab.checked = true;
        if (rawHash === "engine-keys") {
          const panel = document.getElementById("tailor-engine-keys-panel");
          const toggleBtn = document.getElementById("tailor-toggle-engine-keys");
          if (panel) panel.hidden = false;
          if (toggleBtn) toggleBtn.setAttribute("aria-expanded", "true");
        }
        return;
      }
      if (rawHash.startsWith("tab-")) {
        const targetTab = document.getElementById(rawHash);
        if (targetTab instanceof HTMLInputElement && targetTab.type === "radio") {
          targetTab.checked = true;
        }
      }
    };
    applyPrefHash();
    window.addEventListener("hashchange", applyPrefHash);

    const sharedDirtyInput = document.getElementById("tailor-shared-dirty");
    const markSharedEnginesDirty = () => {
      if (sharedDirtyInput instanceof HTMLInputElement) {
        sharedDirtyInput.value = "1";
      }
    };

    document.addEventListener("change", (e) => {
      const t = e.target;
      if (t instanceof HTMLInputElement && t.name && t.name.startsWith("engine_")) {
        markSharedEnginesDirty();
      }
    });

    const keysPanel = document.getElementById("tailor-engine-keys-panel");
    const keysToggleBtn = document.getElementById("tailor-toggle-engine-keys");
    const keysMsgEl = document.getElementById("tailor-engine-keys-msg");

    const showEngineKeyMsg = (text, isErr = false) => {
      if (!keysMsgEl) return;
      if (!text) {
        keysMsgEl.hidden = true;
        keysMsgEl.textContent = "";
        keysMsgEl.classList.remove("is-error", "is-ok");
        return;
      }
      keysMsgEl.textContent = text;
      keysMsgEl.classList.toggle("is-error", isErr);
      keysMsgEl.classList.toggle("is-ok", !isErr);
      keysMsgEl.hidden = false;
    };

    if (keysToggleBtn && keysPanel) {
      keysToggleBtn.addEventListener("click", () => {
        const nextHidden = !keysPanel.hidden;
        keysPanel.hidden = nextHidden;
        keysToggleBtn.setAttribute("aria-expanded", nextHidden ? "false" : "true");
      });
    }

    const submitEngineKeyAction = async (payload, triggerBtn) => {
      showEngineKeyMsg("");
      if (triggerBtn) triggerBtn.disabled = true;
      try {
        const res = await fetch("/tailor/admin/engines", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Tailor-Sync": "1" },
          body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showEngineKeyMsg(data.error || "Could not update engine configuration", true);
          if (triggerBtn) triggerBtn.disabled = false;
          return;
        }
        if (window.location.hash !== "#tab-engines") {
          window.history.replaceState(null, "", `${window.location.pathname}#tab-engines`);
        }
        window.location.reload();
      } catch (_) {
        showEngineKeyMsg("Network error — please try again", true);
        if (triggerBtn) triggerBtn.disabled = false;
      }
    };

    document.addEventListener("click", (e) => {
      if (e.target.closest(".enable-all-engines, .disable-all-engines")) {
        markSharedEnginesDirty();
        return;
      }

      const saveBtn = e.target.closest("[data-save-eng-key]");
      if (saveBtn) {
        e.preventDefault();
        const engName = saveBtn.getAttribute("data-save-eng-key") || "";
        const card = saveBtn.closest("[data-managed-engine]");
        const keyInp = card?.querySelector("[data-eng-key]");
        const filterInp = card?.querySelector("[data-eng-filter]");
        const apiKey = (keyInp?.value || "").trim();
        const payload = { action: "set_key", engine: engName, enable: true };
        if (apiKey) payload.api_key = apiKey;
        if (filterInp) payload.filter_name = (filterInp.value || "").trim();
        submitEngineKeyAction(payload, saveBtn);
        return;
      }

      const rmBtn = e.target.closest("[data-remove-eng-key]");
      if (rmBtn) {
        e.preventDefault();
        const engName = rmBtn.getAttribute("data-remove-eng-key") || "";
        if (!window.confirm(`Remove saved API key and deactivate ${engName}?`)) return;
        submitEngineKeyAction({ action: "remove_key", engine: engName }, rmBtn);
        return;
      }

      const resetBtn = e.target.closest("#tailor-reset-shared-engines");
      if (resetBtn) {
        e.preventDefault();
        if (!window.confirm("Reset shared instance engines to server settings.yml defaults for all users?")) return;
        submitEngineKeyAction({ action: "reset_defaults" }, resetBtn);
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key !== "Enter") return;
      const t = e.target;
      if (!(t instanceof HTMLInputElement)) return;
      if (!t.hasAttribute("data-eng-key") && !t.hasAttribute("data-eng-filter")) return;
      e.preventDefault();
      const card = t.closest("[data-managed-engine]");
      const saveBtn = card?.querySelector("[data-save-eng-key]");
      if (saveBtn instanceof HTMLButtonElement) saveBtn.click();
    });
  }
})();
