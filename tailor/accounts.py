# SPDX-License-Identifier: AGPL-3.0-or-later
"""Multi-device accounts & live sync plugin for SearXNG (preferences, domain rules, custom !bangs)."""

import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
from http.cookies import SimpleCookie
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import typing as t
from urllib.parse import quote_plus, urlparse
from zoneinfo import ZoneInfo

import flask
from flask_babel import gettext
from werkzeug.security import check_password_hash, generate_password_hash

import searx
import searx.plugins
from searx.plugins import Plugin, PluginInfo
from searx.preferences import ClientPref, Preferences

if t.TYPE_CHECKING:
    from searx.extended_types import SXNG_Request
    from searx.plugins import PluginCfg

DB_PATH = os.environ.get("SEARXNG_TAILOR_ACCOUNTS_DB") or os.environ.get("TAILOR_ACCOUNTS_DB", "/etc/searxng/accounts.db")
DEFAULT_DOMAINS_PATH = os.environ.get("SEARXNG_TAILOR_DOMAIN_RULES") or os.environ.get(
    "TAILOR_DOMAINS_PATH", "/etc/searxng/domain_rules.json"
)
ALLOW_REGISTRATION = os.environ.get("SEARXNG_TAILOR_ALLOW_REGISTRATION", "true").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
SESSION_COOKIE = "sxng_acct_session"
PREFS_REV_COOKIE = "sxng_prefs_rev"
SESSION_TTL = max(1, int(os.environ.get("SEARXNG_TAILOR_SESSION_DAYS", "365"))) * 24 * 3600

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,32}$")
BANG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
SKIP_ENDPOINTS = frozenset(
    {
        "static",
        "health",
        "image_proxy",
        "favicon_proxy",
        "client_token",
        "tailor_theme_css",
        "tailor_theme_js",
        "tailor_assistant_js",
        "tailor_proofread_js",
        "tailor_pwa_icon",
        "tailor_pwa_sw",
    }
)

_DB_INIT_LOCK = threading.Lock()
_DB_INITIALIZED = False
_RATE_LOCK = threading.Lock()
_FAILED_LOGINS: dict[str, list[float]] = {}


def _norm_host(host: str) -> str:
    h = (host or "").strip().lower().split("/")[0].split(":")[0].rstrip(".")
    if h.startswith("www."):
        h = h[4:]
    return h


def _default_domain_rules() -> dict[str, list[str]]:
    try:
        with open(DEFAULT_DOMAINS_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return {
            "blocked": sorted({_norm_host(d) for d in raw.get("blocked", []) if _norm_host(d)}),
            "boosted": sorted({_norm_host(d) for d in raw.get("boosted", []) if _norm_host(d)}),
            "lowered": sorted({_norm_host(d) for d in raw.get("lowered", []) if _norm_host(d)}),
        }
    except Exception:
        return {
            "blocked": [],
            "boosted": [],
            "lowered": [],
        }


@contextlib.contextmanager
def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _ensure_db() -> None:
    global _DB_INITIALIZED
    if _DB_INITIALIZED and os.path.exists(DB_PATH):
        return
    with _DB_INIT_LOCK:
        if _DB_INITIALIZED and os.path.exists(DB_PATH):
            return
        parent = os.path.dirname(DB_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with _connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    prefs_json TEXT,
                    prefs_rev INTEGER NOT NULL DEFAULT 1,
                    domains_json TEXT NOT NULL,
                    bangs_json TEXT NOT NULL DEFAULT '{}',
                    ai_json TEXT NOT NULL DEFAULT '{}',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    user_agent TEXT,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
                CREATE INDEX IF NOT EXISTS idx_sessions_exp ON sessions(expires_at);
                CREATE TABLE IF NOT EXISTS user_search_hourly (
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    hour_ts INTEGER NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (user_id, hour_ts)
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "ai_json" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN ai_json TEXT NOT NULL DEFAULT '{}'")
        _DB_INITIALIZED = True


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _check_rate_limit(ip: str) -> bool:
    now = time.time()
    with _RATE_LOCK:
        attempts = [t0 for t0 in _FAILED_LOGINS.get(ip, []) if now - t0 < 300]
        _FAILED_LOGINS[ip] = attempts
        return len(attempts) < 12


def _record_failed_login(ip: str) -> None:
    now = time.time()
    with _RATE_LOCK:
        attempts = [t0 for t0 in _FAILED_LOGINS.get(ip, []) if now - t0 < 300]
        attempts.append(now)
        _FAILED_LOGINS[ip] = attempts


def _serialize_preferences(prefs: Preferences) -> dict[str, str]:
    dummy = flask.Response()
    prefs.save(dummy)
    out: dict[str, str] = {}
    for hdr in dummy.headers.getlist("Set-Cookie"):
        sc = SimpleCookie()
        sc.load(hdr)
        for k, morsel in sc.items():
            if k not in (SESSION_COOKIE, PREFS_REV_COOKIE):
                out[k] = morsel.value
    return out


def _apply_saved_prefs_to_request(req: "SXNG_Request", saved_prefs: dict[str, str]) -> None:
    from searx import webapp

    client_pref = ClientPref.from_http_request(req)
    prefs = Preferences(
        webapp.themes,
        list(webapp.categories.keys()),
        webapp.engines,
        searx.plugins.STORAGE,
        client_pref,
    )
    ua = req.headers.get("User-Agent", "").lower()
    if "webkit" in ua and "android" in ua:
        prefs.key_value_settings["method"].value = "GET"

    locked = set(searx.get_setting("preferences.lock") or [])
    unlocked = {k: v for k, v in saved_prefs.items() if k not in locked}
    if unlocked.get("theme") and unlocked["theme"] not in webapp.themes and "tailor" in webapp.themes:
        unlocked["theme"] = "tailor"

    try:
        prefs.parse_dict(unlocked)
    except Exception:
        pass

    # Preserve one-off query/form overrides on non-POST /preferences requests
    if not (req.endpoint == "preferences" and req.method == "POST"):
        try:
            if req.form.get("preferences"):
                prefs.parse_encoded_data(req.form["preferences"])
            else:
                prefs.parse_dict(req.form)
        except Exception:
            pass

    if not prefs.get_value("language"):
        lang = webapp._get_browser_language(req, webapp.settings["search"]["languages"])
        prefs.parse_dict({"language": lang})
    if not prefs.get_value("locale"):
        loc = webapp._get_browser_language(req, webapp.LOCALE_NAMES.keys())
        prefs.parse_dict({"locale": loc})

    user_plugins = []
    allowed_plugins = prefs.plugins.get_enabled()
    disabled_plugins = prefs.plugins.get_disabled()
    for plg in searx.plugins.STORAGE:
        if (plg.id not in disabled_plugins) or plg.id in allowed_plugins:
            user_plugins.append(plg.id)

    req.preferences = prefs
    req.user_plugins = user_plugins


def _load_session_user(token: str) -> dict[str, t.Any] | None:
    if not token or len(token) < 16:
        return None
    _ensure_db()
    now = int(time.time())
    th = _token_hash(token)
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.username, u.prefs_json, u.prefs_rev, u.domains_json, u.bangs_json, u.ai_json, s.expires_at
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ? AND s.expires_at > ?
            """,
            (th, now),
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] - now < 300 * 86400:
            conn.execute("UPDATE sessions SET expires_at = ? WHERE token_hash = ?", (now + SESSION_TTL, th))

    try:
        raw_dom = json.loads(row["domains_json"] or "{}")
    except Exception:
        raw_dom = {}
    domains = {
        "blocked": {_norm_host(d) for d in raw_dom.get("blocked", []) if _norm_host(d)},
        "boosted": {_norm_host(d) for d in raw_dom.get("boosted", []) if _norm_host(d)},
        "lowered": {_norm_host(d) for d in raw_dom.get("lowered", []) if _norm_host(d)},
    }

    try:
        bangs = json.loads(row["bangs_json"] or "{}")
        if not isinstance(bangs, dict):
            bangs = {}
    except Exception:
        bangs = {}

    try:
        ai_cfg = json.loads(row["ai_json"] or "{}")
        if not isinstance(ai_cfg, dict):
            ai_cfg = {}
    except Exception:
        ai_cfg = {}

    prefs_dict = None
    if row["prefs_json"]:
        try:
            prefs_dict = json.loads(row["prefs_json"])
        except Exception:
            prefs_dict = None

    return {
        "id": int(row["id"]),
        "username": str(row["username"]),
        "prefs_dict": prefs_dict,
        "prefs_rev": int(row["prefs_rev"]),
        "domains": domains,
        "bangs": {str(k).lower(): str(v) for k, v in bangs.items()},
        "ai": ai_cfg,
        "session_token": token,
    }


def get_active_user() -> dict[str, t.Any] | None:
    if not flask.has_request_context():
        return None
    return getattr(flask.g, "tailor_user", None)


def save_user_ai(user_id: int, ai_cfg: dict[str, t.Any]) -> dict[str, t.Any]:
    now = int(time.time())
    _ensure_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE users SET ai_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(ai_cfg), now, user_id),
        )
    user = get_active_user()
    if user and user["id"] == user_id:
        user["ai"] = dict(ai_cfg)
    return ai_cfg


def save_user_domains(user_id: int, rules: dict[str, set[str]]) -> dict[str, list[str]]:
    payload = {
        "blocked": sorted(rules["blocked"]),
        "boosted": sorted(rules["boosted"]),
        "lowered": sorted(rules["lowered"]),
    }
    now = int(time.time())
    _ensure_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE users SET domains_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(payload), now, user_id),
        )
    user = get_active_user()
    if user and user["id"] == user_id:
        user["domains"] = {
            "blocked": set(payload["blocked"]),
            "boosted": set(payload["boosted"]),
            "lowered": set(payload["lowered"]),
        }
    return payload


def record_user_search(user_id: int, ts: int | None = None) -> None:
    """Increment privacy-preserving hourly search counter (never stores query text)."""
    now_ts = int(time.time()) if ts is None else int(ts)
    hour_ts = (now_ts // 3600) * 3600
    _ensure_db()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO user_search_hourly (user_id, hour_ts, count)
            VALUES (?, ?, 1)
            ON CONFLICT(user_id, hour_ts) DO UPDATE SET count = count + 1
            """,
            (user_id, hour_ts),
        )


def _resolve_user_tz(tz_name: str = "", tz_offset_min: int | None = None) -> timezone | ZoneInfo:
    clean_tz = (tz_name or "").strip()
    if clean_tz and len(clean_tz) <= 64:
        with contextlib.suppress(Exception):
            return ZoneInfo(clean_tz)
    if tz_offset_min is not None and -840 <= tz_offset_min <= 840:
        return timezone(timedelta(minutes=-tz_offset_min))
    return timezone.utc


def get_user_search_stats(
    user_id: int,
    tz_name: str = "",
    tz_offset_min: int | None = None,
    days: int = 30,
) -> dict[str, t.Any]:
    days = max(7, min(90, int(days or 30)))
    user_tz = _resolve_user_tz(tz_name, tz_offset_min)
    now_utc = datetime.now(timezone.utc)
    today_local = now_utc.astimezone(user_tz).date()
    start_local = today_local - timedelta(days=days - 1)
    cutoff_ts = int(now_utc.timestamp()) - (days + 2) * 86400

    _ensure_db()
    with _connect() as conn:
        agg = conn.execute(
            "SELECT COALESCE(SUM(count), 0) AS total, MIN(hour_ts) AS first_ts FROM user_search_hourly WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        rows = conn.execute(
            "SELECT hour_ts, count FROM user_search_hourly WHERE user_id = ? AND hour_ts >= ?",
            (user_id, cutoff_ts),
        ).fetchall()

    all_time = int(agg["total"] or 0) if agg else 0
    first_ts = agg["first_ts"] if agg else None

    by_day: dict[str, int] = {}
    for r in rows:
        d_local = datetime.fromtimestamp(int(r["hour_ts"]), tz=timezone.utc).astimezone(user_tz).date()
        if start_local <= d_local <= today_local:
            key = d_local.isoformat()
            by_day[key] = by_day.get(key, 0) + int(r["count"])

    series: list[dict[str, t.Any]] = []
    for i in range(days):
        d = start_local + timedelta(days=i)
        key = d.isoformat()
        series.append({"date": key, "count": by_day.get(key, 0)})

    today_count = by_day.get(today_local.isoformat(), 0)
    window_total = sum(item["count"] for item in series)

    if first_ts is not None:
        first_local = datetime.fromtimestamp(int(first_ts), tz=timezone.utc).astimezone(user_tz).date()
        tracked_days = max(1, min(days, (today_local - first_local).days + 1))
    else:
        tracked_days = 1

    daily_avg = round(window_total / tracked_days, 1) if window_total > 0 else 0.0
    peak_item = (
        max(series, key=lambda x: (x["count"], x["date"]))
        if series
        else {"date": today_local.isoformat(), "count": 0}
    )

    return {
        "today": today_count,
        "last_30d": window_total,
        "all_time": all_time,
        "daily_avg": daily_avg,
        "tracked_days": tracked_days,
        "peak_day": peak_item,
        "days": series,
    }


def _set_session_cookie(resp: flask.Response, token: str) -> None:
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL,
        httponly=True,
        samesite="Lax",
        path="/",
    )


def _create_session(conn: sqlite3.Connection, user_id: int, ua: str) -> str:
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, user_agent, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (_token_hash(token), user_id, (ua or "")[:200], now, now + SESSION_TTL),
    )
    return token


def _resolve_custom_bang(q: str, bangs: dict[str, str]) -> tuple[str | None, str | None]:
    """Return (redirect_url, rewritten_q)."""
    if not q or not bangs or "!" not in q:
        return None, None
    tokens = q.strip().split()
    if not tokens:
        return None, None

    trigger = None
    rest = ""
    if tokens[0].startswith("!") and not tokens[0].startswith("!!") and len(tokens[0]) > 1:
        cand = tokens[0][1:].lower()
        if cand in bangs:
            trigger = cand
            rest = " ".join(tokens[1:]).strip()
    if (
        trigger is None
        and len(tokens) > 1
        and tokens[-1].startswith("!")
        and not tokens[-1].startswith("!!")
        and len(tokens[-1]) > 1
    ):
        cand = tokens[-1][1:].lower()
        if cand in bangs:
            trigger = cand
            rest = " ".join(tokens[:-1]).strip()

    if trigger is None:
        return None, None

    tmpl = bangs[trigger].strip()
    if tmpl.startswith(("http://", "https://")):
        if not rest:
            parsed = urlparse(tmpl)
            return f"{parsed.scheme}://{parsed.netloc}/", None
        enc = quote_plus(rest)
        if any(ph in tmpl for ph in ("{query}", "%s", "{{{s}}}")):
            url = tmpl.replace("{{{s}}}", enc).replace("{query}", enc).replace("%s", enc)
        else:
            url = tmpl + enc
        return url, None

    if any(ph in tmpl for ph in ("{query}", "%s", "{{{s}}}")):
        rewritten = tmpl.replace("{{{s}}}", rest).replace("{query}", rest).replace("%s", rest).strip()
    else:
        rewritten = f"{tmpl} {rest}".strip()
    return None, rewritten or None


def _require_csrf() -> bool:
    return flask.request.headers.get("X-Tailor-Sync") == "1" or flask.request.headers.get("X-Tailor-Domain") == "1"


ACCOUNT_FALLBACK_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Account — SearXNG</title>
<style>
body{background:#19191b;color:#e4e4e7;font-family:system-ui,-apple-system,sans-serif;margin:0;padding:32px 16px;display:flex;justify-content:center}
.card{width:100%;max-width:440px;background:#222226;border:1px solid #36363c;border-radius:14px;padding:24px}
h1{margin:0 0 8px;font-size:1.2rem}p{color:#9e9ea8;font-size:.9rem;line-height:1.5}
a.btn,button{display:inline-block;background:#ffb340;color:#151517;font-weight:600;border:none;border-radius:8px;padding:8px 14px;text-decoration:none;cursor:pointer;font-size:.88rem;margin-top:10px}
</style>
</head>
<body><div class="card">
<h1>Account Sync</h1>
<p id="status">Checking session...</p>
<p><a class="btn" href="/">← Back to Search</a> <a class="btn" style="background:#323238;color:#e4e4e7" href="/preferences">Preferences</a></p>
</div>
<script>
fetch('/tailor/account',{cache:'no-store'}).then(r=>r.json()).then(d=>{
  const el=document.getElementById('status');
  if(d.logged_in){el.textContent='Signed in as '+d.username+' ('+Object.keys(d.bangs||{}).length+' custom bangs). Open the header account badge in the Tailor or Catppuccin theme to manage your account.';}
  else{el.textContent='Not signed in. Switch to the tailor or catppuccin theme (or click Back to Search) and tap Sign in at the top right.';}
});
</script></body></html>"""


class SXNGPlugin(Plugin):
    """Multi-device accounts syncing SearXNG preferences, domain rules, and custom bangs."""

    id = "tailor_accounts"

    def __init__(self, plg_cfg: "PluginCfg") -> None:
        super().__init__(plg_cfg)
        self.info = PluginInfo(
            id=self.id,
            name=gettext("Tailor accounts & multi-device sync"),
            description=gettext("Sync preferences, domain rankings/blocks, and custom !bangs across devices"),
            preference_section="general",
        )

    def init(self, app: "flask.Flask") -> bool:
        _ensure_db()

        if "tailor_account_status" in app.view_functions:
            return True

        @app.before_request
        def _tailor_accounts_before_request():
            flask.g.tailor_user = None
            ep = flask.request.endpoint or ""
            if ep in SKIP_ENDPOINTS:
                return None

            token = flask.request.cookies.get(SESSION_COOKIE, "")
            if not token:
                return None

            user = _load_session_user(token)
            if not user:
                return None

            flask.g.tailor_user = user

            req = t.cast("SXNG_Request", flask.request)
            if hasattr(req, "preferences"):
                if getattr(req, "errors", None):
                    req.errors.clear()
                _apply_saved_prefs_to_request(req, user["prefs_dict"] or {})

            if ep == "search" and user["bangs"] and hasattr(req, "form"):
                q = (req.form.get("q") or "").strip()
                redirect_url, rewritten_q = _resolve_custom_bang(q, user["bangs"])
                if redirect_url:
                    return flask.redirect(redirect_url, code=302)
                if rewritten_q:
                    req.form["q"] = rewritten_q

            return None

        @app.after_request
        def _tailor_accounts_after_request(response: flask.Response):
            user = getattr(flask.g, "tailor_user", None)
            if not user:
                return response

            ep = flask.request.endpoint or ""
            req = t.cast("SXNG_Request", flask.request)

            if ep == "search" and response.status_code < 400:
                purpose = (
                    flask.request.headers.get("Sec-Purpose")
                    or flask.request.headers.get("Purpose")
                    or flask.request.headers.get("X-Moz")
                    or ""
                ).lower()
                if "prefetch" not in purpose and "preview" not in purpose:
                    q_val = (
                        (req.form.get("q") if hasattr(req, "form") else "")
                        or flask.request.args.get("q")
                        or ""
                    ).strip()
                    fmt_val = (
                        (req.form.get("format") if hasattr(req, "form") else "")
                        or flask.request.args.get("format")
                        or "html"
                    ).strip().lower()
                    if q_val and fmt_val in ("", "html"):
                        with contextlib.suppress(Exception):
                            record_user_search(user["id"])

            if ep == "preferences" and not getattr(req, "errors", None):
                saved_via_post = req.method == "POST"
                saved_via_link = bool(req.args.get("preferences") or req.form.get("preferences")) and (
                    req.args.get("preferences_preview_only") != "true"
                )
                if (saved_via_post or saved_via_link) and hasattr(req, "preferences"):
                    prefs_dict = _serialize_preferences(req.preferences)
                    now = int(time.time())
                    with _connect() as conn:
                        cur = conn.execute(
                            "UPDATE users SET prefs_json = ?, prefs_rev = prefs_rev + 1, updated_at = ? WHERE id = ? RETURNING prefs_rev",
                            (json.dumps(prefs_dict), now, user["id"]),
                        )
                        row = cur.fetchone()
                        new_rev = int(row["prefs_rev"]) if row else user["prefs_rev"] + 1
                    response.set_cookie(PREFS_REV_COOKIE, str(new_rev), max_age=SESSION_TTL, samesite="Lax", path="/")
                    return response

            if ep == "clear_cookies":
                now = int(time.time())
                with _connect() as conn:
                    conn.execute(
                        "UPDATE users SET prefs_json = NULL, prefs_rev = prefs_rev + 1, updated_at = ? WHERE id = ?",
                        (now, user["id"]),
                    )
                _set_session_cookie(response, user["session_token"])
                response.delete_cookie(PREFS_REV_COOKIE)
                return response

            if hasattr(req, "preferences") and ep in (
                "index",
                "search",
                "preferences",
                "tailor_assistant_page",
                "tailor_proofread_page",
            ):
                browser_rev = flask.request.cookies.get(PREFS_REV_COOKIE)
                if browser_rev != str(user["prefs_rev"]):
                    if user["prefs_dict"] is not None:
                        req.preferences.save(response)
                    else:
                        for cname in flask.request.cookies:
                            if cname not in (SESSION_COOKIE, PREFS_REV_COOKIE):
                                response.delete_cookie(cname, path="/")
                    response.set_cookie(
                        PREFS_REV_COOKIE,
                        str(user["prefs_rev"]),
                        max_age=SESSION_TTL,
                        samesite="Lax",
                        path="/",
                    )

            return response

        @app.context_processor
        def _tailor_accounts_ctx():
            user = getattr(flask.g, "tailor_user", None)
            if not user:
                return {"tailor_account": None}
            return {
                "tailor_account": {
                    "username": user["username"],
                    "initial": user["username"][0].upper(),
                    "bang_count": len(user["bangs"]),
                }
            }

        @app.route("/account", methods=["GET"], endpoint="tailor_account_page")
        def tailor_account_page():
            return flask.Response(ACCOUNT_FALLBACK_HTML, mimetype="text/html")

        @app.route("/tailor/account", methods=["GET"], endpoint="tailor_account_status")
        def tailor_account_status():
            user = get_active_user()
            if not user:
                resp = flask.jsonify({"logged_in": False})
                resp.headers["Cache-Control"] = "no-store"
                return resp
            tz_name = str(flask.request.args.get("tz") or "").strip()
            tz_offset: int | None = None
            raw_off = flask.request.args.get("tz_offset")
            if raw_off is not None:
                with contextlib.suppress(ValueError):
                    tz_offset = int(raw_off)
            dom = user["domains"]
            resp = flask.jsonify(
                {
                    "logged_in": True,
                    "username": user["username"],
                    "prefs_synced": user["prefs_dict"] is not None,
                    "prefs_rev": user["prefs_rev"],
                    "bangs": user["bangs"],
                    "domain_counts": {
                        "boosted": len(dom["boosted"]),
                        "lowered": len(dom["lowered"]),
                        "blocked": len(dom["blocked"]),
                    },
                    "search_stats": get_user_search_stats(user["id"], tz_name=tz_name, tz_offset_min=tz_offset),
                }
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/account/register", methods=["POST"], endpoint="tailor_account_register")
        def tailor_account_register():
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403
            if not ALLOW_REGISTRATION:
                return flask.jsonify({"error": "Account registration is disabled on this instance"}), 403
            data = flask.request.get_json(silent=True) or {}
            username = str(data.get("username", "")).strip()
            password = str(data.get("password", ""))
            import_current = bool(data.get("import_current", True))

            if not USERNAME_RE.match(username):
                return flask.jsonify({"error": "Username must be 2–32 letters, numbers, _, ., or -"}), 400
            if len(password) < 4 or len(password) > 128:
                return flask.jsonify({"error": "Password/PIN must be at least 4 characters"}), 400

            req = t.cast("SXNG_Request", flask.request)
            prefs_json = None
            if import_current and hasattr(req, "preferences"):
                prefs_json = json.dumps(_serialize_preferences(req.preferences))

            domains_json = json.dumps(_default_domain_rules())
            pw_hash = generate_password_hash(password, method="scrypt")
            now = int(time.time())

            _ensure_db()
            try:
                with _connect() as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO users (username, password_hash, prefs_json, prefs_rev, domains_json, bangs_json, created_at, updated_at)
                        VALUES (?, ?, ?, 1, ?, '{}', ?, ?)
                        """,
                        (username, pw_hash, prefs_json, domains_json, now, now),
                    )
                    user_id = int(cur.lastrowid)
                    token = _create_session(conn, user_id, flask.request.headers.get("User-Agent", ""))
            except sqlite3.IntegrityError:
                return flask.jsonify({"error": "That username is already taken"}), 409

            resp = flask.jsonify({"ok": True, "username": username})
            _set_session_cookie(resp, token)
            resp.set_cookie(PREFS_REV_COOKIE, "1", max_age=SESSION_TTL, samesite="Lax", path="/")
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/account/login", methods=["POST"], endpoint="tailor_account_login")
        def tailor_account_login():
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403
            ip = flask.request.remote_addr or "local"
            if not _check_rate_limit(ip):
                return flask.jsonify({"error": "Too many failed attempts. Try again in a few minutes."}), 429

            data = flask.request.get_json(silent=True) or {}
            username = str(data.get("username", "")).strip()
            password = str(data.get("password", ""))
            if not username or not password:
                return flask.jsonify({"error": "Enter username and password"}), 400

            _ensure_db()
            with _connect() as conn:
                row = conn.execute(
                    "SELECT id, username, password_hash, prefs_json, prefs_rev FROM users WHERE username = ?",
                    (username,),
                ).fetchone()
                if not row or not check_password_hash(row["password_hash"], password):
                    _record_failed_login(ip)
                    return flask.jsonify({"error": "Invalid username or password"}), 401
                token = _create_session(conn, int(row["id"]), flask.request.headers.get("User-Agent", ""))

            resp = flask.jsonify({"ok": True, "username": row["username"]})
            _set_session_cookie(resp, token)
            resp.delete_cookie(PREFS_REV_COOKIE, path="/")
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/account/logout", methods=["POST"], endpoint="tailor_account_logout")
        def tailor_account_logout():
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403
            token = flask.request.cookies.get(SESSION_COOKIE, "")
            if token:
                _ensure_db()
                with _connect() as conn:
                    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
            resp = flask.jsonify({"ok": True})
            resp.delete_cookie(SESSION_COOKIE, path="/")
            resp.delete_cookie(PREFS_REV_COOKIE, path="/")
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/bangs", methods=["GET", "POST"], endpoint="tailor_bangs")
        def tailor_bangs():
            user = get_active_user()
            if not user:
                return flask.jsonify({"error": "Sign in to save custom !bangs"}), 401

            if flask.request.method == "GET":
                resp = flask.jsonify({"bangs": user["bangs"]})
                resp.headers["Cache-Control"] = "no-store"
                return resp

            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403

            data = flask.request.get_json(silent=True) or {}
            action = str(data.get("action", "set")).strip().lower()
            raw_trigger = str(data.get("trigger", "")).strip().lstrip("!").lower()
            if not BANG_RE.match(raw_trigger):
                return flask.jsonify({"error": "Bang trigger must be 1–24 letters/numbers (e.g. yt, gh, r)"}), 400

            bangs = dict(user["bangs"])
            if action == "delete":
                bangs.pop(raw_trigger, None)
            else:
                target = str(data.get("target", "")).strip()
                if not target or len(target) > 500:
                    return flask.jsonify({"error": "Enter a target URL or search query template"}), 400
                low = target.lower()
                if ":" in low.split("/")[0] and not low.startswith(("http://", "https://", "site:")):
                    scheme = low.split(":", 1)[0]
                    if re.match(r"^[a-z][a-z0-9+.-]*$", scheme):
                        return flask.jsonify({"error": "URL bangs must start with https:// or http://"}), 400
                bangs[raw_trigger] = target

            now = int(time.time())
            with _connect() as conn:
                conn.execute(
                    "UPDATE users SET bangs_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(bangs, sort_keys=True), now, user["id"]),
                )
            user["bangs"] = bangs
            resp = flask.jsonify({"ok": True, "bangs": bangs})
            resp.headers["Cache-Control"] = "no-store"
            return resp

        return True
