# SPDX-License-Identifier: AGPL-3.0-or-later
"""Browser-backed Google & Brave search orchestration, fallback routing, and on-click uncloaking."""

from __future__ import annotations

import base64
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
from timeit import default_timer
import time
import typing as t
import urllib.error
import urllib.parse
import urllib.request
import zlib

try:
    import flask
except ImportError:  # pragma: no cover
    flask = None  # type: ignore[assignment]

log = logging.getLogger("searx.plugins.tailor.browser_search")

DB_PATH = os.environ.get("SEARXNG_TAILOR_ACCOUNTS_DB") or os.environ.get("TAILOR_ACCOUNTS_DB", "/etc/searxng/accounts.db")
_WORKER_URL = os.environ.get("SEARXNG_TAILOR_BROWSER_SEARCH_URL", "").strip().rstrip("/")
_WORKER_SECRET = os.environ.get("SEARXNG_TAILOR_BROWSER_SEARCH_SECRET", "").strip()
_BROWSER_ENGINES_RAW = os.environ.get("SEARXNG_TAILOR_BROWSER_SEARCH_ENGINES", "google,brave")
_FALLBACK_ENGINES_RAW = os.environ.get(
    "SEARXNG_TAILOR_BROWSER_FALLBACK_ENGINES",
    "duckduckgo,yahoo,google cse,bing,qwant,startpage",
)
_SEARCH_TIMEOUT = max(3.0, float(os.environ.get("SEARXNG_TAILOR_BROWSER_TIMEOUT", "16.5")))
_RESOLVE_TIMEOUT = max(2.0, float(os.environ.get("SEARXNG_TAILOR_GOTO_TIMEOUT", "6.0")))
_GOTO_TTL_SECONDS = max(300, int(os.environ.get("SEARXNG_TAILOR_GOTO_TTL", str(7 * 86400))))
_GOTO_CACHE_TTL_SECONDS = max(86400, int(os.environ.get("SEARXNG_TAILOR_GOTO_CACHE_TTL", str(90 * 86400))))

BROWSER_ENGINES: tuple[str, ...] = tuple(
    e.strip().lower() for e in _BROWSER_ENGINES_RAW.split(",") if e.strip().lower() in ("google", "brave")
) or ("google", "brave")
FALLBACK_WEB_ENGINES: frozenset[str] = frozenset(
    e.strip().lower() for e in _FALLBACK_ENGINES_RAW.split(",") if e.strip()
)

_EXPLICIT_BANG_MAP: dict[str, tuple[str, list[str]]] = {
    "!google": ("general", ["google"]),
    "!go": ("general", ["google"]),
    "!g": ("general", ["google"]),
    "!brave": ("general", ["brave"]),
    "!br": ("general", ["brave"]),
    "!gv": ("videos", ["google"]),
    "!gvi": ("videos", ["google"]),
    "!brv": ("videos", ["brave"]),
}

_VIDEO_BROWSER_ENGINE_NAMES = frozenset({"google", "brave", "google videos", "brave.videos"})

_GOTO_DB_LOCK = threading.Lock()
_GOTO_DB_READY_PATH = ""
_LAST_GOTO_PRUNE_TS = 0.0

_STATE_LOCK = threading.Lock()
_STATE: dict[str, t.Any] = {
    "enabled": bool(_WORKER_URL),
    "healthy": True,
    "route": "direct",
    "rss_mb": None,
    "last_checked_at": 0.0,
    "last_error": "",
    "fallback_count": 0,
}

_REL_AGO_RE = re.compile(r"^(\d+)\s+(minute|hour|day|week|month|year)s?\s+ago$", re.IGNORECASE)
_CORE_TITLE_SPLIT_RE = re.compile(r"\s+(?:\||—|–|-|:)\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_YT_VIDEO_ID_RE = re.compile(
    r"(?:youtube(?:-nocookie)?\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|embed/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})",
    re.IGNORECASE,
)


def is_browser_search_enabled() -> bool:
    return bool(_WORKER_URL)


def _signing_key_bytes(secret_override: str | None = None) -> bytes:
    if secret_override:
        return secret_override.encode("utf-8")
    with contextlib.suppress(Exception):
        from searx import settings

        sk = str(settings.get("server", {}).get("secret_key") or "")
        if sk:
            return hashlib.sha256(f"tailor-goto:{sk}".encode("utf-8")).digest()
    fallback = _WORKER_SECRET or os.environ.get("SEARXNG_SECRET", "") or "tailor-local-dev-goto-key"
    return hashlib.sha256(f"tailor-goto:{fallback}".encode("utf-8")).digest()


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(txt: str) -> bytes:
    pad = "=" * ((4 - (len(txt) % 4)) % 4)
    return base64.urlsafe_b64decode((txt + pad).encode("ascii"))


def sign_goto_token(
    *,
    engine: str,
    cloaked_url: str,
    display_url: str = "",
    title: str = "",
    route: str = "direct",
    ttl_seconds: int = _GOTO_TTL_SECONDS,
    secret: str | None = None,
) -> str:
    payload: dict[str, t.Any] = {
        "v": 1,
        "e": str(engine or "").lower(),
        "u": str(cloaked_url or ""),
        "d": str(display_url or ""),
        "r": "proxy" if route == "proxy" else "direct",
        "exp": int(time.time()) + int(ttl_seconds),
    }
    clean_title = str(title or "").strip()[:140]
    if clean_title:
        payload["q"] = clean_title
    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    compressed = zlib.compress(raw_json, level=9)
    body_b64 = _b64u_encode(compressed)
    sig = hmac.new(_signing_key_bytes(secret), body_b64.encode("ascii"), hashlib.sha256).digest()[:20]
    return f"{body_b64}.{_b64u_encode(sig)}"


def verify_goto_token(
    token: str,
    *,
    secret: str | None = None,
) -> tuple[dict[str, t.Any] | None, str]:
    """Verify an HMAC-signed goto token. Returns (payload_or_none, 'ok'|'expired'|'invalid')."""
    if not token or "." not in token or len(token) > 4096:
        return None, "invalid"
    body_b64, sig_b64 = token.split(".", 1)
    if not body_b64 or not sig_b64:
        return None, "invalid"
    try:
        got_sig = _b64u_decode(sig_b64)
    except Exception:
        return None, "invalid"
    expected_sig = hmac.new(_signing_key_bytes(secret), body_b64.encode("ascii"), hashlib.sha256).digest()[:20]
    if not hmac.compare_digest(got_sig, expected_sig):
        return None, "invalid"
    try:
        decomp = zlib.decompressobj()
        raw_json = decomp.decompress(_b64u_decode(body_b64), 16384)
        if decomp.unconsumed_tail or not decomp.eof:
            return None, "invalid"
        data = json.loads(raw_json.decode("utf-8"))
    except Exception:
        return None, "invalid"
    if not isinstance(data, dict) or data.get("v") != 1:
        return None, "invalid"
    u = str(data.get("u") or "")
    if not u.startswith(("http://", "https://")):
        return None, "invalid"
    exp = int(data.get("exp") or 0)
    if exp < int(time.time()):
        return data, "expired"
    return data, "ok"


def build_goto_path(
    *,
    engine: str,
    cloaked_url: str,
    display_url: str = "",
    title: str = "",
    route: str = "direct",
    secret: str | None = None,
) -> str:
    tok = sign_goto_token(
        engine=engine,
        cloaked_url=cloaked_url,
        display_url=display_url,
        title=title,
        route=route,
        secret=secret,
    )
    return f"/tailor/goto?{urllib.parse.urlencode({'t': tok})}"


def _worker_headers() -> dict[str, str]:
    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    if _WORKER_SECRET:
        hdrs["X-Browser-Worker-Secret"] = _WORKER_SECRET
    return hdrs


def _worker_json_request(
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, t.Any] | None = None,
    timeout: float = 5.0,
) -> dict[str, t.Any]:
    if not _WORKER_URL:
        raise RuntimeError("browser worker not configured")
    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{_WORKER_URL}{path}",
        data=data_bytes,
        headers=_worker_headers(),
        method=method,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read(524288)
    parsed = json.loads(body.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("unexpected worker response")
    return parsed


def probe_browser_worker(*, force: bool = False, timeout: float = 2.0) -> dict[str, t.Any]:
    if not _WORKER_URL:
        return get_browser_search_status()
    now = time.time()
    if not force:
        with _STATE_LOCK:
            if now - float(_STATE["last_checked_at"]) < 2.0:
                return get_browser_search_status()
    try:
        snap = _worker_json_request("/health", method="GET", timeout=timeout)
        ok = bool(snap.get("ok"))
        with _STATE_LOCK:
            _STATE["healthy"] = ok
            _STATE["route"] = str(snap.get("route") or "direct")
            _STATE["rss_mb"] = snap.get("rss_mb")
            _STATE["last_checked_at"] = time.time()
            _STATE["last_error"] = "" if ok else "worker unhealthy"
    except Exception as exc:
        with _STATE_LOCK:
            _STATE["healthy"] = False
            _STATE["route"] = "fallback"
            _STATE["last_checked_at"] = time.time()
            _STATE["last_error"] = "worker unreachable"
            log.debug("Browser worker health check failed: %s", exc)
    return get_browser_search_status()


def get_browser_search_status() -> dict[str, t.Any]:
    with _STATE_LOCK:
        snap = dict(_STATE)
    return {
        "enabled": bool(snap["enabled"]),
        "healthy": bool(snap["healthy"]),
        "route": str(snap["route"] or "direct"),
        "rss_mb": snap.get("rss_mb"),
        "last_checked_at": round(float(snap["last_checked_at"]), 1) if snap["last_checked_at"] else None,
        "error": str(snap["last_error"] or ""),
        "fallback_count": int(snap["fallback_count"]),
    }


def _is_safe_redirect_destination(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host or host in ("localhost", "127.0.0.1", "::1", "web.search.local", "cloak.invalid"):
        return False
    if (host == "google.com" or host.endswith(".google.com")) and parsed.path in ("/goto", "/url"):
        return False
    if host.endswith("brave.com") and parsed.path.startswith("/go/v1"):
        return False
    return True


def resolve_cloaked_url(
    *,
    engine: str,
    cloaked_url: str,
    route: str = "direct",
    timeout: float = _RESOLVE_TIMEOUT,
) -> str | None:
    if not _WORKER_URL:
        return None
    try:
        resp = _worker_json_request(
            "/resolve",
            method="POST",
            payload={"engine": engine, "url": cloaked_url, "route": route},
            timeout=timeout,
        )
        cand = str(resp.get("url") or "").strip()
        if resp.get("ok") and _is_safe_redirect_destination(cand):
            return cand
    except urllib.error.HTTPError as exc:
        log.debug("Worker /resolve returned HTTP %s for %s", exc.code, engine)
    except Exception as exc:
        log.warning("Worker /resolve failed for %s: %s", engine, exc)
    return None


def _slugify_title_hint(title: str, max_len: int = 48) -> str:
    slug = _NON_ALNUM_RE.sub("-", (title or "").lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rsplit("-", 1)[0] or slug[:max_len]
    return slug or "result"


def _looks_like_synthetic_display_url(display_url: str, title: str) -> bool:
    if not display_url:
        return False
    parsed = urllib.parse.urlparse(display_url)
    host = (parsed.hostname or "").lower()
    segs = [s for s in (parsed.path or "").strip("/").split("/") if s]
    if host.endswith("reddit.com") and "comments" not in segs:
        return True
    if title and segs:
        if segs[-1].lower() == _slugify_title_hint(title):
            return True
    return False


@contextlib.contextmanager
def _connect_goto_db():
    conn = sqlite3.connect(DB_PATH, timeout=4.0)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _ensure_goto_cache_db() -> bool:
    global _GOTO_DB_READY_PATH
    parent = os.path.dirname(DB_PATH) or "."
    if not os.path.isdir(parent):
        return False
    if _GOTO_DB_READY_PATH == DB_PATH and os.path.exists(DB_PATH):
        return True
    with _GOTO_DB_LOCK:
        if _GOTO_DB_READY_PATH == DB_PATH and os.path.exists(DB_PATH):
            return True
        try:
            with _connect_goto_db() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS goto_cache (
                        cloak_hash TEXT PRIMARY KEY,
                        resolved_url TEXT NOT NULL,
                        updated_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_goto_cache_updated ON goto_cache(updated_at)")
            _GOTO_DB_READY_PATH = DB_PATH
            return True
        except Exception as exc:
            log.debug("goto_cache init skipped: %s", exc)
            return False


def _cloak_cache_key(cloaked_url: str) -> str:
    return f"u:{hashlib.sha256(cloaked_url.encode('utf-8')).hexdigest()}"


def _host_title_cache_key(display_url: str, title: str) -> str:
    host = _norm_host(display_url)
    tnorm = _NON_ALNUM_RE.sub("", (title or "").lower())[:96]
    if not host or host == "web.search.local" or len(tnorm) < 12:
        return ""
    return f"ht:{host}:{tnorm}"


def lookup_cached_goto_url(
    cloaked_url: str,
    *,
    display_url: str = "",
    title: str = "",
    allow_host_title: bool = False,
) -> str | None:
    if not cloaked_url or not _ensure_goto_cache_db():
        return None
    keys = [_cloak_cache_key(cloaked_url)]
    if allow_host_title:
        ht_key = _host_title_cache_key(display_url, title)
        if ht_key:
            keys.append(ht_key)
    cutoff = int(time.time()) - _GOTO_CACHE_TTL_SECONDS
    with contextlib.suppress(Exception):
        with _connect_goto_db() as conn:
            for k in keys:
                row = conn.execute(
                    "SELECT resolved_url FROM goto_cache WHERE cloak_hash = ? AND updated_at >= ?",
                    (k, cutoff),
                ).fetchone()
                if row and _is_safe_redirect_destination(str(row[0] or "")):
                    return str(row[0])
    return None


def store_cached_goto_url(
    cloaked_url: str,
    resolved_url: str,
    *,
    display_url: str = "",
    title: str = "",
) -> None:
    global _LAST_GOTO_PRUNE_TS
    if not cloaked_url or not _is_safe_redirect_destination(resolved_url) or not _ensure_goto_cache_db():
        return
    now = int(time.time())
    rows_to_put = [(_cloak_cache_key(cloaked_url), resolved_url, now)]
    ht_key = _host_title_cache_key(display_url, title)
    if ht_key:
        rows_to_put.append((ht_key, resolved_url, now))
    with contextlib.suppress(Exception):
        with _connect_goto_db() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO goto_cache (cloak_hash, resolved_url, updated_at) VALUES (?, ?, ?)",
                rows_to_put,
            )
            if now - _LAST_GOTO_PRUNE_TS > 3600:
                _LAST_GOTO_PRUNE_TS = float(now)
                conn.execute("DELETE FROM goto_cache WHERE updated_at < ?", (now - _GOTO_CACHE_TTL_SECONDS,))


def peek_cached_goto_url(raw_url: str, *, secret: str | None = None) -> str | None:
    """Return an already-cached canonical URL for a /tailor/goto?t=... link without making upstream requests."""
    u = str(raw_url or "").strip()
    if not u:
        return None
    parsed = urllib.parse.urlparse(u)
    if parsed.path != "/tailor/goto" or not parsed.query:
        return None
    qs = urllib.parse.parse_qs(parsed.query)
    tok_list = qs.get("t")
    if not tok_list or not tok_list[0]:
        return None
    payload, status = verify_goto_token(tok_list[0].strip(), secret=secret)
    if status == "invalid" or payload is None:
        return None
    return lookup_cached_goto_url(
        str(payload.get("u") or ""),
        display_url=str(payload.get("d") or ""),
        title=str(payload.get("q") or ""),
        allow_host_title=True,
    )


def _recover_expired_goto_via_search(*, display_url: str, title: str) -> str | None:
    """Perform a single on-demand search to recover an expired synthetic citation on click."""
    if not _WORKER_URL or not title:
        return None
    host = _norm_host(display_url) if _is_safe_redirect_destination(display_url) else ""
    q = f"site:{host} {title[:90]}" if host else title[:90]
    try:
        resp = _worker_json_request(
            "/search",
            method="POST",
            payload={"query": q, "engines": ["brave", "google"], "pageno": 1, "category": "general"},
            timeout=min(_SEARCH_TIMEOUT, 7.5),
        )
    except Exception as exc:
        log.debug("Expired goto recovery search failed: %s", exc)
        return None

    engines_payload = resp.get("engines") if isinstance(resp, dict) else None
    if not isinstance(engines_payload, dict):
        return None

    want_tkey = _core_title_key(title)
    # Prefer uncloaked Brave match first, then fresh Google match
    candidates: list[tuple[int, str, dict[str, t.Any]]] = []
    for eng in ("brave", "google"):
        info = engines_payload.get(eng) or {}
        if info.get("status") != "ok":
            continue
        for idx, item in enumerate(info.get("results") or []):
            if not isinstance(item, dict):
                continue
            cand_disp = str(item.get("display_url") or item.get("url") or "")
            cand_host = _norm_host(cand_disp)
            if host and cand_host and cand_host != host and not cand_host.endswith(f".{host}"):
                continue
            cand_tkey = _core_title_key(str(item.get("title") or ""))
            title_bonus = 20 if (want_tkey and cand_tkey and want_tkey[:24] == cand_tkey[:24]) else 0
            uncloaked_bonus = 10 if not item.get("cloaked") else 0
            candidates.append((title_bonus + uncloaked_bonus - idx, eng, item))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    _, best_eng, best_item = candidates[0]
    raw_u = str(best_item.get("url") or "").strip()
    if not best_item.get("cloaked") and _is_safe_redirect_destination(raw_u):
        return raw_u
    if best_item.get("cloaked") and raw_u:
        fresh = resolve_cloaked_url(
            engine=best_eng,
            cloaked_url=raw_u,
            route=str(best_item.get("route") or "direct"),
        )
        if fresh and _is_safe_redirect_destination(fresh):
            return fresh
    return None


def resolve_goto_url(
    raw_url: str,
    *,
    secret: str | None = None,
    timeout: float = _RESOLVE_TIMEOUT,
) -> str | None:
    """Extract and resolve a /tailor/goto?t=... URL to its canonical destination URL."""
    u = str(raw_url or "").strip()
    if not u:
        return None
    parsed = urllib.parse.urlparse(u)
    if parsed.path != "/tailor/goto" or not parsed.query:
        return None
    qs = urllib.parse.parse_qs(parsed.query)
    tok_list = qs.get("t")
    if not tok_list or not tok_list[0]:
        return None
    payload, status = verify_goto_token(tok_list[0].strip(), secret=secret)
    if status == "invalid" or payload is None:
        return None
    cloaked_u = str(payload.get("u") or "")
    disp_u = str(payload.get("d") or "")
    title_h = str(payload.get("q") or "")
    cached = lookup_cached_goto_url(cloaked_u)
    if cached:
        return cached
    resolved = resolve_cloaked_url(
        engine=str(payload.get("e") or ""),
        cloaked_url=cloaked_u,
        route=str(payload.get("r") or "direct"),
        timeout=timeout,
    )
    if resolved:
        store_cached_goto_url(cloaked_u, resolved, display_url=disp_u, title=title_h)
        return resolved
    return lookup_cached_goto_url(cloaked_u, display_url=disp_u, title=title_h, allow_host_title=True)


def handle_goto_request() -> "flask.Response":
    token = str(flask.request.args.get("t") or "").strip()
    payload, status = verify_goto_token(token)
    if status == "invalid" or payload is None:
        return flask.Response("Invalid or tampered redirect link.", status=400, mimetype="text/plain")

    cloaked_u = str(payload.get("u") or "").strip()
    display_fallback = str(payload.get("d") or "").strip()
    title_hint = str(payload.get("q") or "").strip()

    resolved = lookup_cached_goto_url(cloaked_u)
    if not resolved:
        resolved = resolve_cloaked_url(
            engine=str(payload.get("e") or ""),
            cloaked_url=cloaked_u,
            route=str(payload.get("r") or "direct"),
        )
        if resolved and _is_safe_redirect_destination(resolved):
            store_cached_goto_url(cloaked_u, resolved, display_url=display_fallback, title=title_hint)

    if not resolved:
        resolved = lookup_cached_goto_url(
            cloaked_u,
            display_url=display_fallback,
            title=title_hint,
            allow_host_title=True,
        )

    target = resolved if (resolved and _is_safe_redirect_destination(resolved)) else ""
    if not target:
        if _is_safe_redirect_destination(display_fallback) and not _looks_like_synthetic_display_url(
            display_fallback, title_hint
        ):
            target = display_fallback
        elif title_hint:
            recovered = _recover_expired_goto_via_search(display_url=display_fallback, title=title_hint)
            if recovered and _is_safe_redirect_destination(recovered):
                store_cached_goto_url(cloaked_u, recovered, display_url=display_fallback, title=title_hint)
                resolved = recovered
                target = recovered
            else:
                host = _norm_host(display_fallback) if _is_safe_redirect_destination(display_fallback) else ""
                re_q = f"site:{host} {title_hint}" if host else title_hint
                target = f"/search?{urllib.parse.urlencode({'q': re_q})}"
        elif _is_safe_redirect_destination(display_fallback):
            target = display_fallback

    if not target:
        code = 410 if status == "expired" else 502
        msg = (
            "Search result link expired; please repeat your search."
            if status == "expired"
            else "Unable to resolve destination URL."
        )
        return flask.Response(msg, status=code, mimetype="text/plain")

    resp = flask.redirect(target, code=302)
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "private, max-age=3600" if resolved else "no-store"
    return resp


def _parse_published_date(raw_pub: str) -> datetime | None:
    txt = (raw_pub or "").strip()
    if not txt:
        return None
    now = datetime.now(timezone.utc)
    m = _REL_AGO_RE.match(txt)
    if m:
        qty = int(m.group(1))
        unit = m.group(2).lower()
        delta_map = {
            "minute": timedelta(minutes=qty),
            "hour": timedelta(hours=qty),
            "day": timedelta(days=qty),
            "week": timedelta(days=qty * 7),
            "month": timedelta(days=qty * 30),
            "year": timedelta(days=qty * 365),
        }
        return now - delta_map[unit]
    norm = re.sub(r"\bSept\.?\b", "Sep", txt, flags=re.IGNORECASE).replace(".", "")
    for fmt in ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y"):
        with contextlib.suppress(ValueError):
            return datetime.strptime(norm, fmt).replace(tzinfo=timezone.utc)
    return None


def _norm_host(raw_url: str) -> str:
    try:
        h = (urllib.parse.urlparse(raw_url).netloc or "").lower()
        return h[4:] if h.startswith("www.") else h
    except Exception:
        return ""


def _core_title_key(title: str) -> str:
    base = (title or "").strip()
    parts = _CORE_TITLE_SPLIT_RE.split(base)
    if len(parts) > 1 and len(parts[0]) >= 14:
        base = parts[0]
    return _NON_ALNUM_RE.sub("", base.lower())[:64]


def _url_lookup_key(raw_url: str) -> str:
    try:
        p = urllib.parse.urlparse(raw_url)
        host = (p.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = (p.path or "").rstrip("/")
        q = f"?{p.query}" if p.query else ""
        return f"{host}{path}{q}"
    except Exception:
        return raw_url


def _path_title_key(raw_url: str, title: str) -> str:
    try:
        path = (urllib.parse.urlparse(raw_url).path or "").rstrip("/").lower()
    except Exception:
        path = ""
    return f"pt:{path}#{_NON_ALNUM_RE.sub('', (title or '').lower())[:64]}"


def _align_cross_engine_display_urls(
    engine_items: dict[str, list[dict[str, t.Any]]],
) -> None:
    """When Google and Brave return the same page with slightly different breadcrumb paths,
    unify their display_url so SearXNG merges them into a single multi-engine result."""
    canonical_by_host_title: dict[tuple[str, str], tuple[int, str]] = {}
    all_rows: list[dict[str, t.Any]] = []
    for eng in ("brave", "google"):
        all_rows.extend(engine_items.get(eng) or [])

    for row in all_rows:
        disp = str(row.get("display_url") or "")
        host = _norm_host(disp)
        tkey = _core_title_key(str(row.get("title") or ""))
        if not host or host == "web.search.local" or len(tkey) < 10:
            continue
        parsed = urllib.parse.urlparse(disp)
        depth = len([s for s in (parsed.path or "").split("/") if s])
        rank = (100 if not row.get("cloaked") else 0) + depth
        cur = canonical_by_host_title.get((host, tkey))
        if cur is None or rank > cur[0]:
            canonical_by_host_title[(host, tkey)] = (rank, disp)

    for row in all_rows:
        if not row.get("cloaked"):
            continue
        disp = str(row.get("display_url") or "")
        host = _norm_host(disp)
        tkey = _core_title_key(str(row.get("title") or ""))
        best = canonical_by_host_title.get((host, tkey))
        if best is not None:
            row["display_url"] = best[1]


def _select_plan_with_category(
    search_query: t.Any,
) -> tuple[bool, str, list[str], list[t.Any], list[t.Any]]:
    """Return (should_run, category, wanted_browser_engines, keep_enginerefs, fallback_enginerefs)."""
    if not _WORKER_URL:
        return False, "general", [], [], []

    q_text = str(getattr(search_query, "query", "") or "").strip()
    if not q_text:
        return False, "general", [], [], []

    # Check explicit !google / !brave / !gv / !brv bang typed in the query
    parts = q_text.split(None, 1)
    first_tok = parts[0].lower() if parts else ""
    if first_tok in _EXPLICIT_BANG_MAP and len(parts) == 2 and parts[1].strip():
        b_cat, b_engines = _EXPLICIT_BANG_MAP[first_tok]
        search_query.query = parts[1].strip()
        return True, b_cat, list(b_engines), [], []

    enginerefs = list(getattr(search_query, "engineref_list", None) or [])
    categories = set(getattr(search_query, "categories", None) or [])

    # Check if SearXNG already parsed an explicit !go / !br / !gv / !brv EngineRef
    if enginerefs and all(getattr(r, "name", "").lower() in _VIDEO_BROWSER_ENGINE_NAMES for r in enginerefs):
        is_vid = "videos" in categories or any(
            getattr(r, "name", "").lower() in ("google videos", "brave.videos")
            or getattr(r, "category", "").lower() == "videos"
            for r in enginerefs
        )
        wanted: list[str] = []
        for r in enginerefs:
            rn = getattr(r, "name", "").lower()
            base = "google" if rn.startswith("google") else "brave"
            if base not in wanted:
                wanted.append(base)
        return True, ("videos" if is_vid else "general"), wanted, [], []

    if "videos" in categories and "general" not in categories:
        # Do not hijack explicit single-engine bangs like !yt, !vm, !dm
        if len(enginerefs) == 1 and getattr(enginerefs[0], "name", "").lower() not in _VIDEO_BROWSER_ENGINE_NAMES:
            return False, "videos", [], enginerefs, []

        keep_refs = []
        for ref in enginerefs:
            rname = str(getattr(ref, "name", "") or "").lower()
            if rname in _VIDEO_BROWSER_ENGINE_NAMES or rname == "duckduckgo videos":
                continue
            keep_refs.append(ref)
        return True, "videos", list(BROWSER_ENGINES), keep_refs, []

    if "general" not in categories:
        return False, "general", [], enginerefs, []

    # Do not hijack explicit single-engine bangs like !ddg, !yh, !wp, !wb, !osrs
    if len(enginerefs) == 1 and getattr(enginerefs[0], "name", "").lower() not in ("google", "brave"):
        return False, "general", [], enginerefs, []

    keep_refs = []
    fallback_refs = []
    for ref in enginerefs:
        rname = str(getattr(ref, "name", "") or "").lower()
        rcat = str(getattr(ref, "category", "") or "").lower()
        if rname in ("google", "brave"):
            continue
        if rname in FALLBACK_WEB_ENGINES and rcat in ("general", "web", ""):
            fallback_refs.append(ref)
        else:
            keep_refs.append(ref)

    return True, "general", list(BROWSER_ENGINES), keep_refs, fallback_refs


def _select_plan_for_query(search_query: t.Any) -> tuple[bool, list[str], list[t.Any], list[t.Any]]:
    """Return (should_run, wanted_browser_engines, keep_enginerefs, fallback_enginerefs)."""
    should_run, _cat, wanted, keep_refs, fallback_refs = _select_plan_with_category(search_query)
    return should_run, wanted, keep_refs, fallback_refs


def _enrich_video_entry(disp_url: str, item: dict[str, t.Any]) -> dict[str, str]:
    thumb = str(item.get("thumbnail") or "").strip()
    iframe_src = str(item.get("iframe_src") or "").strip()
    m = _YT_VIDEO_ID_RE.search(disp_url)
    if m:
        vid = m.group(1)
        if not thumb or thumb.startswith("data:image/"):
            thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        if not iframe_src:
            iframe_src = f"https://www.youtube-nocookie.com/embed/{vid}"
    return {
        "thumbnail": thumb,
        "iframe_src": iframe_src,
        "length": str(item.get("length") or "").strip(),
        "author": str(item.get("author") or "").strip(),
    }


def on_pre_search(request: t.Any, search: t.Any) -> bool:
    search_query = getattr(search, "search_query", None)
    if search_query is None:
        return True

    should_run, category, wanted_engines, keep_refs, fallback_refs = _select_plan_with_category(search_query)
    if not should_run:
        return True

    search_query.engineref_list = keep_refs
    req_payload = {
        "query": str(getattr(search_query, "query", "") or ""),
        "engines": wanted_engines,
        "pageno": int(getattr(search_query, "pageno", 1) or 1),
        "time_range": str(getattr(search_query, "time_range", "") or ""),
        "safesearch": int(getattr(search_query, "safesearch", 0) or 0),
        "lang": str(getattr(search_query, "lang", "all") or "all"),
        "category": category,
    }

    holder: dict[str, t.Any] = {"resp": None, "error": ""}

    def _run_worker() -> None:
        try:
            holder["resp"] = _worker_json_request(
                "/search",
                method="POST",
                payload=req_payload,
                timeout=_SEARCH_TIMEOUT,
            )
        except Exception as exc:
            holder["error"] = str(exc)

    worker_thread = threading.Thread(target=_run_worker, name="tailor-browser-search", daemon=True)
    worker_thread.start()
    search._tailor_browser_state = {
        "thread": worker_thread,
        "holder": holder,
        "category": category,
        "wanted_engines": wanted_engines,
        "fallback_refs": fallback_refs,
        "started_at": default_timer(),
    }
    return True


def _execute_fallback_engines(search: t.Any, fallback_refs: list[t.Any]) -> None:
    if not fallback_refs:
        return
    try:
        from searx.metrics import counter_inc
        from searx.search import PROCESSORS
    except Exception:
        return

    requests_to_run = []
    fallback_timeout = 5.5
    for ref in fallback_refs:
        proc = PROCESSORS.get(ref.name)
        if proc is None:
            continue
        if proc.extend_container_if_suspended(search.result_container):
            continue
        params = proc.get_params(search.search_query, ref.category)
        if params is None:
            continue
        with contextlib.suppress(Exception):
            counter_inc("engine", ref.name, "search", "count", "sent")
        requests_to_run.append((ref.name, search.search_query.query, params))
        eng_timeout = float(getattr(proc.engine, "timeout", 5.0) or 5.0)
        fallback_timeout = max(fallback_timeout, eng_timeout)

    if not requests_to_run:
        return

    search.start_time = default_timer()
    search.actual_timeout = min(fallback_timeout, 8.0)
    search.search_multiple_requests(requests_to_run)


def on_post_search(request: t.Any, search: t.Any) -> None:
    state = getattr(search, "_tailor_browser_state", None)
    if not isinstance(state, dict):
        return

    worker_thread: threading.Thread = state["thread"]
    elapsed_already = max(0.0, default_timer() - float(state["started_at"]))
    join_budget = max(0.2, _SEARCH_TIMEOUT - elapsed_already + 0.5)
    worker_thread.join(timeout=join_budget)

    holder = state["holder"]
    resp = holder.get("resp")
    category = str(state.get("category") or "general")
    is_videos = category == "videos"
    fallback_refs: list[t.Any] = state["fallback_refs"]
    rc = getattr(search, "result_container", None)
    if rc is None:
        return

    if not isinstance(resp, dict):
        with _STATE_LOCK:
            _STATE["healthy"] = False
            _STATE["route"] = "fallback"
            _STATE["last_checked_at"] = time.time()
            _STATE["last_error"] = "worker unreachable"
            _STATE["fallback_count"] = int(_STATE["fallback_count"]) + 1
        log.warning("Camoufox worker failed (%s); running fallback HTTP web engines.", holder.get("error") or "timeout")
        _execute_fallback_engines(search, fallback_refs)
        return

    engines_payload = resp.get("engines")
    if not isinstance(engines_payload, dict):
        engines_payload = {}

    def _sxng_label(eng: str) -> str:
        if not is_videos:
            return eng
        return "google videos" if eng == "google" else ("brave.videos" if eng == "brave" else eng)

    engine_items: dict[str, list[dict[str, t.Any]]] = {}
    any_failed = False
    any_ok = False
    routes_used: set[str] = set()

    for eng_name in state["wanted_engines"]:
        info = engines_payload.get(eng_name) or {}
        st = str(info.get("status") or "error")
        if st == "ok":
            any_ok = True
            routes_used.add(str(info.get("route") or "direct"))
            raw_list = info.get("results")
            engine_items[eng_name] = [r for r in raw_list if isinstance(r, dict)] if isinstance(raw_list, list) else []
        else:
            any_failed = True
            engine_items[eng_name] = []
            err_label = "CAPTCHA" if st == "blocked" else ("too many requests" if st == "throttled" else "access denied")
            with contextlib.suppress(Exception):
                rc.add_unresponsive_engine(_sxng_label(eng_name), err_label)

    _align_cross_engine_display_urls(engine_items)

    # Record cloaked targets keyed by normalized display_url (prefer direct uncloaked, then google's fast 46ms /goto)
    cloak_by_key: dict[str, dict[str, str]] = {}
    uncloaked_keys: set[str] = set()
    total_added = 0

    try:
        from searx.results import Timing
    except Exception:  # pragma: no cover
        Timing = None  # type: ignore[assignment]

    for eng_name in state["wanted_engines"]:
        sxng_eng = _sxng_label(eng_name)
        info = engines_payload.get(eng_name) or {}
        elapsed_s = float(info.get("elapsed_ms") or 0.0) / 1000.0
        if Timing is not None and elapsed_s > 0:
            with contextlib.suppress(Exception):
                rc.timings.append(Timing(engine=sxng_eng, total=elapsed_s, load=elapsed_s))

        batch: list[dict[str, t.Any]] = []
        for item in engine_items.get(eng_name) or []:
            title = str(item.get("title") or "").strip()
            disp_url = str(item.get("display_url") or item.get("url") or "").strip()
            raw_url = str(item.get("url") or "").strip()
            if not title or not disp_url.startswith(("http://", "https://")):
                continue
            key = _url_lookup_key(disp_url)
            pt_key = _path_title_key(disp_url, title)
            if item.get("cloaked"):
                cval = {
                    "engine": eng_name,
                    "url": raw_url,
                    "display_url": disp_url,
                    "route": str(item.get("route") or "direct"),
                }
                existing = cloak_by_key.get(key)
                if existing is None or (eng_name == "google" and existing.get("engine") != "google"):
                    cloak_by_key[key] = cval
                    cloak_by_key[pt_key] = cval
            else:
                uncloaked_keys.add(key)
                uncloaked_keys.add(pt_key)

            entry: dict[str, t.Any] = {
                "url": disp_url,
                "title": title,
                "content": str(item.get("content") or "").strip(),
                "category": "videos" if is_videos else "general",
            }
            if is_videos:
                entry["template"] = "videos.html"
                vmeta = _enrich_video_entry(disp_url, item)
                if vmeta["thumbnail"]:
                    entry["thumbnail"] = vmeta["thumbnail"]
                if vmeta["iframe_src"]:
                    entry["iframe_src"] = vmeta["iframe_src"]
                if vmeta["length"]:
                    entry["length"] = vmeta["length"]
                if vmeta["author"]:
                    entry["author"] = vmeta["author"]
            pub_dt = _parse_published_date(str(item.get("published") or ""))
            if pub_dt is not None:
                entry["publishedDate"] = pub_dt
            batch.append(entry)

        if batch:
            rc.extend(sxng_eng, batch)
            total_added += len(batch)

    if any_ok:
        rc.paging = True
        if not is_videos:
            route_summary = "proxy" if routes_used == {"proxy"} else ("mixed" if "proxy" in routes_used else "direct")
            with _STATE_LOCK:
                _STATE["healthy"] = True
                _STATE["route"] = route_summary
                _STATE["last_checked_at"] = time.time()
                _STATE["last_error"] = ""

    # Fallback to HTTP web engines if Camoufox failed or errored out with zero usable results
    if (not any_ok) or (total_added == 0 and any_failed):
        with _STATE_LOCK:
            if not any_ok and not is_videos:
                _STATE["healthy"] = False
                _STATE["route"] = "fallback"
                _STATE["last_checked_at"] = time.time()
                _STATE["last_error"] = "engines challenged"
            _STATE["fallback_count"] = int(_STATE["fallback_count"]) + 1
        log.warning("Browser search yielded %d results (any_ok=%s); running fallback HTTP engines.", total_added, any_ok)
        _execute_fallback_engines(search, fallback_refs)
        return

    # Rewrite cloaked URLs to /tailor/goto?t=... while keeping parsed_url intact for favicons & breadcrumbs
    browser_set = {"google videos", "brave.videos"} if is_videos else set(BROWSER_ENGINES)
    for res in list(getattr(rc, "main_results_map", {}).values()):
        cur_url = str(getattr(res, "url", "") or "")
        cur_title = str(getattr(res, "title", "") or "")
        key = _url_lookup_key(cur_url)
        pt_key = _path_title_key(cur_url, cur_title)
        if key in uncloaked_keys or pt_key in uncloaked_keys:
            continue
        cinfo = cloak_by_key.get(key) or cloak_by_key.get(pt_key)
        if cinfo is None:
            continue
        res_engines = set(getattr(res, "engines", None) or [])
        # If a non-browser engine (e.g. wikipedia or youtube) also matched and supplied a direct URL, keep it direct!
        if res_engines and not res_engines.issubset(browser_set):
            continue
        res.url = build_goto_path(
            engine=cinfo["engine"],
            cloaked_url=cinfo["url"],
            display_url=cur_url if _norm_host(cur_url) != "web.search.local" else "",
            title=cur_title,
            route=cinfo["route"],
        )
