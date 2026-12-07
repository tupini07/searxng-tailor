# SPDX-License-Identifier: AGPL-3.0-or-later
"""Multi-device accounts & live sync plugin for SearXNG (preferences, domain rules, custom !bangs)."""

import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
from http.cookies import SimpleCookie
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import typing as t
from urllib.parse import quote, quote_plus, urlencode, urlparse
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
REQUIRE_AUTH = os.environ.get("SEARXNG_TAILOR_REQUIRE_AUTH", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
ADMIN_USERNAMES = frozenset(
    u.strip().lower()
    for u in os.environ.get("SEARXNG_TAILOR_ADMINS", "").split(",")
    if u.strip()
)
MIN_PASSWORD_LEN = max(
    4,
    int(os.environ.get("SEARXNG_TAILOR_MIN_PASSWORD_LEN", "8" if REQUIRE_AUTH else "4")),
)
SESSION_COOKIE = "sxng_acct_session"
PREFS_REV_COOKIE = "sxng_prefs_rev"
SESSION_TTL = max(1, int(os.environ.get("SEARXNG_TAILOR_SESSION_DAYS", "365"))) * 24 * 3600
RATE_WINDOW_SEC = 900
MAX_FAILURES_PER_IP = 8
MAX_FAILURES_PER_USER = 10

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,32}$")
BANG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")

# Endpoints safe to serve without session hydration (and public shell assets when REQUIRE_AUTH=true)
PUBLIC_SHELL_ENDPOINTS = frozenset(
    {
        "static",
        "health",
        "favicon",
        "manifest",
        "manifest_logo",
        "opensearch",
        "tailor_theme_css",
        "tailor_pwa_icon",
        "tailor_pwa_manifest",
        "tailor_pwa_sw",
    }
)
# Endpoints that skip full preference/JSON hydration, but STILL require a valid session when REQUIRE_AUTH=true
LIGHTWEIGHT_GATED_ENDPOINTS = frozenset(
    {
        "image_proxy",
        "favicon_proxy",
        "client_token",
        "tailor_theme_js",
        "tailor_assistant_js",
        "tailor_proofread_js",
    }
)
# Endpoints part of the login/status lifecycle itself
AUTH_FLOW_ENDPOINTS = frozenset(
    {
        "tailor_login_page",
        "tailor_account_login",
        "tailor_account_logout",
        "tailor_account_status",
        "tailor_account_register",
    }
)

_DB_INIT_LOCK = threading.Lock()
_DB_INITIALIZED = False
_SESSION_CACHE_LOCK = threading.Lock()
_VERIFIED_SESSION_CACHE: dict[str, tuple[int, float]] = {}
_DUMMY_PW_HASH = generate_password_hash("tailor-timing-guard-placeholder", method="scrypt")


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
                    is_admin INTEGER NOT NULL DEFAULT 0,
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
                CREATE TABLE IF NOT EXISTS auth_failures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ip TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    ts INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_auth_failures_ts ON auth_failures(ts);
                CREATE INDEX IF NOT EXISTS idx_auth_failures_ip ON auth_failures(ip, ts);
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "ai_json" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN ai_json TEXT NOT NULL DEFAULT '{}'")
            if "is_admin" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
        _DB_INITIALIZED = True


def _is_user_admin(username: str, db_flag: int | bool = 0) -> bool:
    return bool(db_flag) or (str(username or "").strip().lower() in ADMIN_USERNAMES)


def _list_admin_users(conn: sqlite3.Connection, current_user_id: int) -> list[dict[str, t.Any]]:
    now = int(time.time())
    rows = conn.execute(
        """
        SELECT
            u.id,
            u.username,
            u.is_admin,
            u.created_at,
            (SELECT COUNT(*) FROM sessions s WHERE s.user_id = u.id AND s.expires_at > ?) AS active_sessions,
            (SELECT COALESCE(SUM(h.count), 0) FROM user_search_hourly h WHERE h.user_id = u.id) AS total_searches
        FROM users u
        ORDER BY u.id ASC
        """,
        (now,),
    ).fetchall()
    out: list[dict[str, t.Any]] = []
    for r in rows:
        uname = str(r["username"])
        env_admin = uname.strip().lower() in ADMIN_USERNAMES
        out.append(
            {
                "id": int(r["id"]),
                "username": uname,
                "is_admin": bool(r["is_admin"]) or env_admin,
                "env_admin": env_admin,
                "is_self": int(r["id"]) == int(current_user_id),
                "created_at": int(r["created_at"]),
                "active_sessions": int(r["active_sessions"]),
                "total_searches": int(r["total_searches"]),
            }
        )
    return out


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_trusted_proxy_peer(addr_str: str) -> bool:
    if not addr_str:
        return False
    try:
        ip_obj = ipaddress.ip_address(addr_str.strip())
        return bool(ip_obj.is_loopback or ip_obj.is_private or ip_obj.is_link_local)
    except ValueError:
        return False


def _get_client_ip() -> str:
    remote = (flask.request.remote_addr or "").strip()
    if _is_trusted_proxy_peer(remote):
        real_ip = (flask.request.headers.get("X-Real-IP") or "").strip()
        if real_ip:
            try:
                return str(ipaddress.ip_address(real_ip))
            except ValueError:
                pass
        xff = (flask.request.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            first = xff.split(",")[0].strip()
            try:
                return str(ipaddress.ip_address(first))
            except ValueError:
                pass
    return remote or "local"


def _is_https_request() -> bool:
    if flask.request.is_secure:
        return True
    remote = (flask.request.remote_addr or "").strip()
    if _is_trusted_proxy_peer(remote):
        proto = (flask.request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            return True
    return False


def _check_rate_limit(ip: str, username: str = "") -> bool:
    _ensure_db()
    now = int(time.time())
    cutoff = now - RATE_WINDOW_SEC
    norm_user = (username or "").strip().lower()[:64]
    with _connect() as conn:
        conn.execute("DELETE FROM auth_failures WHERE ts < ?", (now - 3600,))
        ip_count = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM auth_failures WHERE ip = ? AND ts >= ?",
                (ip, cutoff),
            ).fetchone()["c"]
        )
        if ip_count >= MAX_FAILURES_PER_IP:
            return False
        if norm_user:
            user_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM auth_failures WHERE username = ? AND ts >= ?",
                    (norm_user, cutoff),
                ).fetchone()["c"]
            )
            if user_count >= MAX_FAILURES_PER_USER:
                return False
    return True


def _record_failed_login(ip: str, username: str = "") -> None:
    _ensure_db()
    now = int(time.time())
    norm_user = (username or "").strip().lower()[:64]
    with _connect() as conn:
        conn.execute(
            "INSERT INTO auth_failures (ip, username, ts) VALUES (?, ?, ?)",
            (ip, norm_user, now),
        )


def _clear_failed_logins(ip: str) -> None:
    _ensure_db()
    with _connect() as conn:
        conn.execute("DELETE FROM auth_failures WHERE ip = ?", (ip,))


def _cache_verified_token(token_hash: str, user_id: int) -> None:
    exp = time.monotonic() + 60.0
    with _SESSION_CACHE_LOCK:
        if len(_VERIFIED_SESSION_CACHE) > 512:
            now_m = time.monotonic()
            stale = [k for k, (_, t_exp) in _VERIFIED_SESSION_CACHE.items() if t_exp <= now_m]
            for k in stale:
                _VERIFIED_SESSION_CACHE.pop(k, None)
            if len(_VERIFIED_SESSION_CACHE) > 512:
                _VERIFIED_SESSION_CACHE.clear()
        _VERIFIED_SESSION_CACHE[token_hash] = (user_id, exp)


def _invalidate_cached_tokens(token_hash: str | None = None) -> None:
    with _SESSION_CACHE_LOCK:
        if token_hash is None:
            _VERIFIED_SESSION_CACHE.clear()
        else:
            _VERIFIED_SESSION_CACHE.pop(token_hash, None)


def _is_valid_session_token(token: str) -> bool:
    if not token or len(token) < 16:
        return False
    th = _token_hash(token)
    now_m = time.monotonic()
    with _SESSION_CACHE_LOCK:
        cached = _VERIFIED_SESSION_CACHE.get(th)
        if cached and cached[1] > now_m:
            return True
    _ensure_db()
    now = int(time.time())
    with _connect() as conn:
        row = conn.execute(
            "SELECT user_id FROM sessions WHERE token_hash = ? AND expires_at > ?",
            (th, now),
        ).fetchone()
    if not row:
        return False
    _cache_verified_token(th, int(row["user_id"]))
    return True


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
            SELECT u.id, u.username, u.is_admin, u.prefs_json, u.prefs_rev, u.domains_json, u.bangs_json, u.ai_json, s.expires_at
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

    _cache_verified_token(th, int(row["id"]))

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
        "is_admin": _is_user_admin(str(row["username"]), row["is_admin"]),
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


def save_user_preferences(user_id: int, prefs: Preferences, response: flask.Response) -> dict[str, str]:
    prefs_dict = _serialize_preferences(prefs)
    now = int(time.time())
    _ensure_db()
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE users SET prefs_json = ?, prefs_rev = prefs_rev + 1, updated_at = ? WHERE id = ? RETURNING prefs_rev",
            (json.dumps(prefs_dict), now, user_id),
        )
        row = cur.fetchone()
        new_rev = int(row["prefs_rev"]) if row else 1
    user = get_active_user()
    if user and user["id"] == user_id:
        user["prefs_dict"] = prefs_dict
        user["prefs_rev"] = new_rev
    _set_prefs_rev_cookie(response, new_rev)
    return prefs_dict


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
        secure=_is_https_request(),
        samesite="Lax",
        path="/",
    )


def _set_prefs_rev_cookie(resp: flask.Response, rev: int | str) -> None:
    resp.set_cookie(
        PREFS_REV_COOKIE,
        str(rev),
        max_age=SESSION_TTL,
        secure=_is_https_request(),
        samesite="Lax",
        path="/",
    )


def _create_session(conn: sqlite3.Connection, user_id: int, ua: str) -> str:
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    th = _token_hash(token)
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, user_agent, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (th, user_id, (ua or "")[:200], now, now + SESSION_TTL),
    )
    _cache_verified_token(th, user_id)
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


def _is_same_origin_request() -> bool:
    sec_site = (flask.request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_site and sec_site not in ("same-origin", "none"):
        return False
    origin = (flask.request.headers.get("Origin") or "").strip()
    if origin:
        parsed = urlparse(origin)
        req_host = (flask.request.host or "").strip().lower()
        if not parsed.netloc or parsed.netloc.lower() != req_host:
            return False
    return True


def _require_csrf() -> bool:
    has_hdr = (
        flask.request.headers.get("X-Tailor-Sync") == "1"
        or flask.request.headers.get("X-Tailor-Domain") == "1"
    )
    return has_hdr and _is_same_origin_request()


def _sanitize_next_url(raw_next: str | None) -> str:
    val = (raw_next or "").strip()
    if not val or len(val) > 2048:
        return ""
    if not val.startswith("/") or val.startswith("//") or "\\" in val or "\r" in val or "\n" in val:
        return ""
    parsed = urlparse(val)
    if parsed.scheme or parsed.netloc:
        return ""
    if parsed.path in ("/login", "/tailor/account/login", "/tailor/account/logout"):
        return ""
    return val


def _compute_safe_next_from_request() -> str:
    path = flask.request.path or "/"
    if flask.request.method == "GET":
        if path in ("/", "/login", "/account"):
            return ""
        qs = flask.request.query_string.decode("utf-8", errors="ignore")
        return _sanitize_next_url(f"{path}?{qs}" if qs else path)
    if flask.request.method == "POST" and path == "/search":
        req = t.cast("SXNG_Request", flask.request)
        form_src = req.form if hasattr(req, "form") else flask.request.form
        q_val = str(form_src.get("q") or "").strip()
        if q_val:
            params: dict[str, str] = {"q": q_val}
            for extra_key in ("categories", "language", "time_range", "safesearch"):
                v = str(form_src.get(extra_key) or "").strip()
                if v:
                    params[extra_key] = v
            return _sanitize_next_url(f"/search?{urlencode(params)}")
    return ""


def _apply_no_index_headers(resp: flask.Response) -> flask.Response:
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["X-Frame-Options"] = "DENY"
    return resp


def _deny_unauthenticated() -> flask.Response:
    ep = flask.request.endpoint or ""
    path = flask.request.path or "/"
    fmt = (
        flask.request.args.get("format")
        or flask.request.form.get("format")
        or ""
    ).strip().lower()
    accept = (flask.request.headers.get("Accept") or "").lower()

    wants_json = (
        path.startswith("/tailor/")
        or ep in (
            "autocompleter",
            "config",
            "stats",
            "stats_errors",
            "stats_open_metrics",
            "engine_descriptions",
            "image_proxy",
            "favicon_proxy",
            "client_token",
        )
        or fmt not in ("", "html")
        or flask.request.method not in ("GET", "POST")
        or ("application/json" in accept and "text/html" not in accept)
    )
    if wants_json:
        resp = flask.jsonify({"error": "Authentication required", "login_url": "/login"})
        resp.status_code = 401
        return _apply_no_index_headers(resp)

    next_target = _compute_safe_next_from_request()
    login_dest = f"/login?next={quote(next_target, safe='')}" if next_target else "/login"
    resp = flask.redirect(login_dest, code=302)
    return _apply_no_index_headers(resp)


LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="robots" content="noindex, nofollow, noarchive">
  <meta name="referrer" content="no-referrer">
  <meta name="theme-color" media="(prefers-color-scheme: dark)" content="#19191b">
  <meta name="theme-color" media="(prefers-color-scheme: light)" content="#fcfcfa">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <link rel="icon" href="/tailor/static/icons/icon.svg" type="image/svg+xml" sizes="any">
  <link rel="apple-touch-icon" sizes="180x180" href="/tailor/static/icons/apple-touch-icon.png">
  <link rel="manifest" href="/tailor/manifest.webmanifest" crossorigin="use-credentials">
  <title>Sign In</title>
  <style>
    :root {
      --bg: #19191b;
      --surface: #222226;
      --input-bg: #18181b;
      --border: #323238;
      --border-focus: #ffb319;
      --fg: #ececf1;
      --muted: #9898a4;
      --accent: #ffb319;
      --accent-fg: #161618;
      --err-bg: rgba(239, 68, 68, 0.12);
      --err-border: rgba(239, 68, 68, 0.35);
      --err-fg: #fca5a5;
    }
    @media (prefers-color-scheme: light) {
      :root {
        --bg: #fcfcfa;
        --surface: #ffffff;
        --input-bg: #f6f5f2;
        --border: #e3e1db;
        --border-focus: #d89200;
        --fg: #1c1c1f;
        --muted: #68676f;
        --accent: #e59b00;
        --accent-fg: #161618;
        --err-bg: rgba(220, 38, 38, 0.08);
        --err-border: rgba(220, 38, 38, 0.28);
        --err-fg: #b91c1c;
      }
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      min-height: 100dvh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: calc(24px + env(safe-area-inset-top)) 18px calc(24px + env(safe-area-inset-bottom));
      background: var(--bg);
      color: var(--fg);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    .login-card {
      width: 100%;
      max-width: 380px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 28px 24px 24px;
      box-shadow: 0 18px 42px rgba(0, 0, 0, 0.22);
    }
    .brand {
      font-size: 1.65rem;
      font-weight: 750;
      letter-spacing: -0.03em;
      text-align: center;
      margin-bottom: 6px;
      user-select: none;
    }
    .brand span { color: var(--accent); }
    .sub {
      text-align: center;
      font-size: 0.86rem;
      color: var(--muted);
      margin-bottom: 20px;
      line-height: 1.45;
    }
    .err {
      background: var(--err-bg);
      border: 1px solid var(--err-border);
      color: var(--err-fg);
      border-radius: 10px;
      padding: 9px 12px;
      font-size: 0.83rem;
      margin-bottom: 14px;
      line-height: 1.4;
    }
    form { display: flex; flex-direction: column; gap: 11px; }
    input[type="text"], input[type="password"] {
      width: 100%;
      background: var(--input-bg);
      color: var(--fg);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 11px 13px;
      font-size: 16px;
      line-height: 1.35;
      outline: none;
      transition: border-color 0.15s ease;
    }
    input[type="text"]:focus, input[type="password"]:focus {
      border-color: var(--border-focus);
    }
    button[type="submit"] {
      margin-top: 4px;
      width: 100%;
      background: var(--accent);
      color: var(--accent-fg);
      border: none;
      border-radius: 10px;
      padding: 11px 16px;
      font-size: 0.94rem;
      font-weight: 650;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      transition: opacity 0.15s ease;
    }
    button[type="submit"]:disabled { opacity: 0.68; cursor: default; }
    .spin {
      width: 15px;
      height: 15px;
      border: 2px solid rgba(22, 22, 24, 0.28);
      border-top-color: var(--accent-fg);
      border-radius: 50%;
      animation: rot 0.65s linear infinite;
      display: none;
    }
    button.is-busy .spin { display: inline-block; }
    @keyframes rot { to { transform: rotate(360deg); } }
  </style>
</head>
<body>
  <main class="login-card">
    <div class="brand">searx<span>.</span></div>
    <p id="login-sub" class="sub">Sign in to search</p>
    <div id="login-err" class="err" __ERR_HIDDEN__>__ERR_TEXT__</div>
    <form id="login-form" method="post" action="/login">
      <input type="hidden" name="next" id="login-next" value="__NEXT_VAL__">
      <input type="text" name="username" id="login-user" placeholder="Username" autocomplete="username" autocapitalize="none" spellcheck="false" autofocus required>
      <input type="password" name="password" id="login-pass" placeholder="Password" autocomplete="current-password" required>
      <button type="submit" id="login-btn"><span class="spin" aria-hidden="true"></span><span id="login-btn-lbl">Sign In</span></button>
    </form>
  </main>
  <script>
    (() => {
      const form = document.getElementById("login-form");
      const errEl = document.getElementById("login-err");
      const btn = document.getElementById("login-btn");
      const nextInp = document.getElementById("login-next");
      const subEl = document.getElementById("login-sub");
      if (nextInp && nextInp.value && nextInp.value.startsWith("/search")) {
        subEl.textContent = "Sign in to continue your search";
      }
      form.addEventListener("submit", async (e) => {
        if (!window.fetch) return;
        e.preventDefault();
        errEl.hidden = true;
        errEl.textContent = "";
        btn.disabled = true;
        btn.classList.add("is-busy");
        try {
          const res = await fetch("/tailor/account/login", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Tailor-Sync": "1" },
            body: JSON.stringify({
              username: (document.getElementById("login-user").value || "").trim(),
              password: document.getElementById("login-pass").value || "",
              next: nextInp ? nextInp.value : ""
            })
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) {
            errEl.textContent = data.error || "Sign in failed";
            errEl.hidden = false;
            btn.disabled = false;
            btn.classList.remove("is-busy");
            return;
          }
          window.location.replace(data.redirect_url || "/");
        } catch (_) {
          errEl.textContent = "Network error — please try again";
          errEl.hidden = false;
          btn.disabled = false;
          btn.classList.remove("is-busy");
        }
      });
    })();
  </script>
</body>
</html>"""


def _render_login_page(next_url: str = "", error_msg: str = "", status: int = 200) -> flask.Response:
    from markupsafe import escape

    safe_next = _sanitize_next_url(next_url)
    html = (
        LOGIN_PAGE_HTML.replace("__NEXT_VAL__", str(escape(safe_next)))
        .replace("__ERR_HIDDEN__", "" if error_msg else "hidden")
        .replace("__ERR_TEXT__", str(escape(error_msg)))
    )
    resp = flask.Response(html, status=status, mimetype="text/html")
    return _apply_no_index_headers(resp)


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

            if REQUIRE_AUTH and ep == "robots":
                resp = flask.Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")
                return _apply_no_index_headers(resp)

            if ep in PUBLIC_SHELL_ENDPOINTS:
                return None

            token = flask.request.cookies.get(SESSION_COOKIE, "")

            if ep in LIGHTWEIGHT_GATED_ENDPOINTS:
                if REQUIRE_AUTH and not _is_valid_session_token(token):
                    return _deny_unauthenticated()
                return None

            user = _load_session_user(token) if token else None
            if not user:
                if REQUIRE_AUTH and ep not in AUTH_FLOW_ENDPOINTS:
                    return _deny_unauthenticated()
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
                    save_user_preferences(user["id"], req.preferences, response)
                    return response

            if ep == "clear_cookies":
                now = int(time.time())
                with _connect() as conn:
                    conn.execute(
                        "UPDATE users SET prefs_json = NULL, prefs_rev = prefs_rev + 1, updated_at = ? WHERE id = ?",
                        (now, user["id"]),
                    )
                _set_session_cookie(response, user["session_token"])
                response.delete_cookie(PREFS_REV_COOKIE, path="/")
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
                    _set_prefs_rev_cookie(response, user["prefs_rev"])

            return response

        @app.context_processor
        def _tailor_accounts_ctx():
            user = getattr(flask.g, "tailor_user", None)
            base_ctx: dict[str, t.Any] = {
                "tailor_allow_registration": ALLOW_REGISTRATION,
                "tailor_require_auth": REQUIRE_AUTH,
                "tailor_min_password_len": MIN_PASSWORD_LEN,
            }
            if not user:
                base_ctx["tailor_account"] = None
                return base_ctx
            base_ctx["tailor_account"] = {
                "username": user["username"],
                "initial": user["username"][0].upper(),
                "is_admin": bool(user.get("is_admin")),
                "bang_count": len(user["bangs"]),
            }
            return base_ctx

        @app.route("/login", methods=["GET", "POST"], endpoint="tailor_login_page")
        def tailor_login_page():
            req = t.cast("SXNG_Request", flask.request)
            form_src = req.form if hasattr(req, "form") else flask.request.form
            next_raw = flask.request.args.get("next") or form_src.get("next") or ""
            safe_next = _sanitize_next_url(str(next_raw))

            if get_active_user() is not None:
                return _apply_no_index_headers(flask.redirect(safe_next or "/", code=302))

            if flask.request.method == "POST":
                if not _is_same_origin_request():
                    return _render_login_page(safe_next, "Cross-site login blocked", status=403)
                ip = _get_client_ip()
                username = str(form_src.get("username") or "").strip()
                password = str(form_src.get("password") or "")
                if not _check_rate_limit(ip, username):
                    return _render_login_page(
                        safe_next,
                        "Too many failed attempts. Try again in a few minutes.",
                        status=429,
                    )
                if not username or not password:
                    return _render_login_page(safe_next, "Enter username and password", status=400)
                _ensure_db()
                with _connect() as conn:
                    row = conn.execute(
                        "SELECT id, username, password_hash FROM users WHERE username = ?",
                        (username,),
                    ).fetchone()
                    if not row:
                        check_password_hash(_DUMMY_PW_HASH, password)
                        _record_failed_login(ip, username)
                        return _render_login_page(safe_next, "Invalid username or password", status=401)
                    if not check_password_hash(row["password_hash"], password):
                        _record_failed_login(ip, username)
                        return _render_login_page(safe_next, "Invalid username or password", status=401)
                    token = _create_session(conn, int(row["id"]), flask.request.headers.get("User-Agent", ""))
                _clear_failed_logins(ip)
                resp = flask.redirect(safe_next or "/", code=302)
                _set_session_cookie(resp, token)
                resp.delete_cookie(PREFS_REV_COOKIE, path="/")
                return _apply_no_index_headers(resp)

            return _render_login_page(safe_next)

        @app.route("/account", methods=["GET"], endpoint="tailor_account_page")
        def tailor_account_page():
            return flask.Response(ACCOUNT_FALLBACK_HTML, mimetype="text/html")

        @app.route("/tailor/account", methods=["GET"], endpoint="tailor_account_status")
        def tailor_account_status():
            user = get_active_user()
            if not user:
                resp = flask.jsonify(
                    {
                        "logged_in": False,
                        "require_auth": REQUIRE_AUTH,
                        "allow_registration": ALLOW_REGISTRATION,
                        "min_password_len": MIN_PASSWORD_LEN,
                    }
                )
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
                    "is_admin": bool(user.get("is_admin")),
                    "require_auth": REQUIRE_AUTH,
                    "allow_registration": ALLOW_REGISTRATION,
                    "min_password_len": MIN_PASSWORD_LEN,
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
            ip = _get_client_ip()
            if not _check_rate_limit(ip):
                return flask.jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429
            data = flask.request.get_json(silent=True) or {}
            username = str(data.get("username", "")).strip()
            password = str(data.get("password", ""))
            import_current = bool(data.get("import_current", True))

            if not USERNAME_RE.match(username):
                return flask.jsonify({"error": "Username must be 2–32 letters, numbers, _, ., or -"}), 400
            if len(password) < MIN_PASSWORD_LEN or len(password) > 128:
                return flask.jsonify({"error": f"Password must be at least {MIN_PASSWORD_LEN} characters"}), 400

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
            _set_prefs_rev_cookie(resp, 1)
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/account/login", methods=["POST"], endpoint="tailor_account_login")
        def tailor_account_login():
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403
            data = flask.request.get_json(silent=True) or {}
            username = str(data.get("username", "")).strip()
            password = str(data.get("password", ""))
            safe_next = _sanitize_next_url(str(data.get("next") or ""))

            ip = _get_client_ip()
            if not _check_rate_limit(ip, username):
                return flask.jsonify({"error": "Too many failed attempts. Try again in a few minutes."}), 429

            if not username or not password:
                return flask.jsonify({"error": "Enter username and password"}), 400

            _ensure_db()
            with _connect() as conn:
                row = conn.execute(
                    "SELECT id, username, password_hash, prefs_json, prefs_rev FROM users WHERE username = ?",
                    (username,),
                ).fetchone()
                if not row:
                    check_password_hash(_DUMMY_PW_HASH, password)
                    _record_failed_login(ip, username)
                    return flask.jsonify({"error": "Invalid username or password"}), 401
                if not check_password_hash(row["password_hash"], password):
                    _record_failed_login(ip, username)
                    return flask.jsonify({"error": "Invalid username or password"}), 401
                token = _create_session(conn, int(row["id"]), flask.request.headers.get("User-Agent", ""))

            _clear_failed_logins(ip)
            resp = flask.jsonify({"ok": True, "username": row["username"], "redirect_url": safe_next or "/"})
            _set_session_cookie(resp, token)
            resp.delete_cookie(PREFS_REV_COOKIE, path="/")
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/account/password", methods=["POST"], endpoint="tailor_account_password")
        def tailor_account_password():
            user = get_active_user()
            if not user:
                return flask.jsonify({"error": "Sign in required"}), 401
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403

            ip = _get_client_ip()
            if not _check_rate_limit(ip, user["username"]):
                return flask.jsonify({"error": "Too many failed attempts. Try again in a few minutes."}), 429

            data = flask.request.get_json(silent=True) or {}
            current_pw = str(data.get("current_password") or "")
            new_pw = str(data.get("new_password") or "")
            revoke_others = bool(data.get("revoke_others", True))

            if not current_pw or not new_pw:
                return flask.jsonify({"error": "Enter current and new password"}), 400
            if len(new_pw) < MIN_PASSWORD_LEN or len(new_pw) > 128:
                return flask.jsonify({"error": f"New password must be at least {MIN_PASSWORD_LEN} characters"}), 400

            _ensure_db()
            now = int(time.time())
            cur_th = _token_hash(user["session_token"])
            with _connect() as conn:
                row = conn.execute(
                    "SELECT password_hash FROM users WHERE id = ?",
                    (user["id"],),
                ).fetchone()
                if not row or not check_password_hash(row["password_hash"], current_pw):
                    _record_failed_login(ip, user["username"])
                    return flask.jsonify({"error": "Current password is incorrect"}), 401

                new_hash = generate_password_hash(new_pw, method="scrypt")
                conn.execute(
                    "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                    (new_hash, now, user["id"]),
                )
                if revoke_others:
                    conn.execute(
                        "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                        (user["id"], cur_th),
                    )
                    _invalidate_cached_tokens()
                    _cache_verified_token(cur_th, user["id"])

            _clear_failed_logins(ip)
            resp = flask.jsonify({"ok": True})
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/account/logout", methods=["POST"], endpoint="tailor_account_logout")
        def tailor_account_logout():
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403
            token = flask.request.cookies.get(SESSION_COOKIE, "")
            if token:
                th = _token_hash(token)
                _invalidate_cached_tokens(th)
                _ensure_db()
                with _connect() as conn:
                    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (th,))
            payload: dict[str, t.Any] = {"ok": True}
            if REQUIRE_AUTH:
                payload["login_url"] = "/login"
            resp = flask.jsonify(payload)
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

        @app.route("/tailor/admin/users", methods=["GET", "POST"], endpoint="tailor_admin_users")
        def tailor_admin_users():
            user = get_active_user()
            if not user:
                return flask.jsonify({"error": "Sign in required"}), 401
            if not user.get("is_admin"):
                return flask.jsonify({"error": "Admin access required"}), 403

            _ensure_db()
            if flask.request.method == "GET":
                with _connect() as conn:
                    users_list = _list_admin_users(conn, user["id"])
                resp = flask.jsonify({"users": users_list})
                resp.headers["Cache-Control"] = "no-store"
                return resp

            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403

            data = flask.request.get_json(silent=True) or {}
            action = str(data.get("action") or "").strip().lower()
            now = int(time.time())

            if action == "create":
                username = str(data.get("username") or "").strip()
                password = str(data.get("password") or "")
                make_admin = 1 if bool(data.get("is_admin", False)) else 0
                if not USERNAME_RE.match(username):
                    return flask.jsonify({"error": "Username must be 2–32 letters, numbers, _, ., or -"}), 400
                if len(password) < MIN_PASSWORD_LEN or len(password) > 128:
                    return flask.jsonify({"error": f"Password must be at least {MIN_PASSWORD_LEN} characters"}), 400

                domains_json = json.dumps(_default_domain_rules())
                pw_hash = generate_password_hash(password, method="scrypt")
                try:
                    with _connect() as conn:
                        conn.execute(
                            """
                            INSERT INTO users (username, password_hash, prefs_json, prefs_rev, domains_json, bangs_json, is_admin, created_at, updated_at)
                            VALUES (?, ?, NULL, 1, ?, '{}', ?, ?, ?)
                            """,
                            (username, pw_hash, domains_json, make_admin, now, now),
                        )
                        users_list = _list_admin_users(conn, user["id"])
                except sqlite3.IntegrityError:
                    return flask.jsonify({"error": "That username is already taken"}), 409

                resp = flask.jsonify({"ok": True, "users": users_list})
                resp.headers["Cache-Control"] = "no-store"
                return resp

            raw_uid = data.get("user_id")
            try:
                target_id = int(raw_uid)
            except (TypeError, ValueError):
                return flask.jsonify({"error": "Invalid user ID"}), 400

            if action == "reset_password":
                new_pw = str(data.get("new_password") or "")
                if len(new_pw) < MIN_PASSWORD_LEN or len(new_pw) > 128:
                    return flask.jsonify({"error": f"Password must be at least {MIN_PASSWORD_LEN} characters"}), 400

                cur_th = _token_hash(user["session_token"])
                pw_hash = generate_password_hash(new_pw, method="scrypt")
                with _connect() as conn:
                    target = conn.execute(
                        "SELECT id, username FROM users WHERE id = ?",
                        (target_id,),
                    ).fetchone()
                    if not target:
                        return flask.jsonify({"error": "User not found"}), 404
                    conn.execute(
                        "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                        (pw_hash, now, target_id),
                    )
                    if target_id == user["id"]:
                        conn.execute(
                            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                            (target_id, cur_th),
                        )
                    else:
                        conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_id,))
                    norm_target = str(target["username"]).strip().lower()[:64]
                    conn.execute("DELETE FROM auth_failures WHERE username = ?", (norm_target,))
                    users_list = _list_admin_users(conn, user["id"])

                _invalidate_cached_tokens()
                _cache_verified_token(cur_th, user["id"])
                resp = flask.jsonify({"ok": True, "users": users_list})
                resp.headers["Cache-Control"] = "no-store"
                return resp

            if action == "set_admin":
                if target_id == user["id"]:
                    return flask.jsonify({"error": "Cannot modify your own admin role"}), 400
                grant = 1 if bool(data.get("is_admin", False)) else 0
                with _connect() as conn:
                    target = conn.execute(
                        "SELECT id, username FROM users WHERE id = ?",
                        (target_id,),
                    ).fetchone()
                    if not target:
                        return flask.jsonify({"error": "User not found"}), 404
                    if str(target["username"]).strip().lower() in ADMIN_USERNAMES and not grant:
                        return flask.jsonify({"error": "Configured via SEARXNG_TAILOR_ADMINS"}), 400
                    conn.execute(
                        "UPDATE users SET is_admin = ?, updated_at = ? WHERE id = ?",
                        (grant, now, target_id),
                    )
                    users_list = _list_admin_users(conn, user["id"])
                resp = flask.jsonify({"ok": True, "users": users_list})
                resp.headers["Cache-Control"] = "no-store"
                return resp

            if action == "delete":
                if target_id == user["id"]:
                    return flask.jsonify({"error": "Cannot delete your own active account"}), 400
                cur_th = _token_hash(user["session_token"])
                owner_key = f"user:{target_id}"
                with _connect() as conn:
                    target = conn.execute(
                        "SELECT id, username FROM users WHERE id = ?",
                        (target_id,),
                    ).fetchone()
                    if not target:
                        return flask.jsonify({"error": "User not found"}), 404
                    if str(target["username"]).strip().lower() in ADMIN_USERNAMES:
                        return flask.jsonify({"error": "Cannot delete an instance-configured admin"}), 400
                    conn.execute("DELETE FROM users WHERE id = ?", (target_id,))
                    norm_target = str(target["username"]).strip().lower()[:64]
                    conn.execute("DELETE FROM auth_failures WHERE username = ?", (norm_target,))
                    with contextlib.suppress(sqlite3.OperationalError):
                        conn.execute("DELETE FROM assistant_threads WHERE owner_key = ?", (owner_key,))
                    with contextlib.suppress(sqlite3.OperationalError):
                        conn.execute("DELETE FROM proofread_prefs WHERE owner_key = ?", (owner_key,))
                    users_list = _list_admin_users(conn, user["id"])

                _invalidate_cached_tokens()
                _cache_verified_token(cur_th, user["id"])
                resp = flask.jsonify({"ok": True, "users": users_list})
                resp.headers["Cache-Control"] = "no-store"
                return resp

            return flask.jsonify({"error": "Unknown admin action"}), 400

        return True
