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

BROWSER_ENGINES: tuple[str, ...] = tuple(
    e.strip().lower() for e in _BROWSER_ENGINES_RAW.split(",") if e.strip().lower() in ("google", "brave")
) or ("google", "brave")
FALLBACK_WEB_ENGINES: frozenset[str] = frozenset(
    e.strip().lower() for e in _FALLBACK_ENGINES_RAW.split(",") if e.strip()
)

_EXPLICIT_BANG_MAP: dict[str, list[str]] = {
    "!google": ["google"],
    "!go": ["google"],
    "!g": ["google"],
    "!brave": ["brave"],
    "!br": ["brave"],
}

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
    return resolve_cloaked_url(
        engine=str(payload.get("e") or ""),
        cloaked_url=str(payload.get("u") or ""),
        route=str(payload.get("r") or "direct"),
        timeout=timeout,
    )


def handle_goto_request() -> "flask.Response":
    token = str(flask.request.args.get("t") or "").strip()
    payload, status = verify_goto_token(token)
    if status == "invalid" or payload is None:
        return flask.Response("Invalid or tampered redirect link.", status=400, mimetype="text/plain")

    display_fallback = str(payload.get("d") or "").strip()
    title_hint = str(payload.get("q") or "").strip()

    resolved = resolve_cloaked_url(
        engine=str(payload.get("e") or ""),
        cloaked_url=str(payload.get("u") or ""),
        route=str(payload.get("r") or "direct"),
    )
    target = resolved if (resolved and _is_safe_redirect_destination(resolved)) else ""
    if not target:
        if _is_safe_redirect_destination(display_fallback) and not _looks_like_synthetic_display_url(
            display_fallback, title_hint
        ):
            target = display_fallback
        elif title_hint:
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


def _select_plan_for_query(search_query: t.Any) -> tuple[bool, list[str], list[t.Any], list[t.Any]]:
    """Return (should_run, wanted_browser_engines, keep_enginerefs, fallback_enginerefs)."""
    if not _WORKER_URL:
        return False, [], [], []

    q_text = str(getattr(search_query, "query", "") or "").strip()
    if not q_text:
        return False, [], [], []

    # Check explicit !google / !brave bang typed in the query
    parts = q_text.split(None, 1)
    first_tok = parts[0].lower() if parts else ""
    if first_tok in _EXPLICIT_BANG_MAP and len(parts) == 2 and parts[1].strip():
        search_query.query = parts[1].strip()
        return True, list(_EXPLICIT_BANG_MAP[first_tok]), [], []

    enginerefs = list(getattr(search_query, "engineref_list", None) or [])
    categories = set(getattr(search_query, "categories", None) or [])

    # Check if SearXNG already parsed an explicit !go / !br EngineRef
    if enginerefs and all(getattr(r, "name", "").lower() in ("google", "brave") for r in enginerefs):
        wanted = [r.name.lower() for r in enginerefs if r.name.lower() in ("google", "brave")]
        return True, list(dict.fromkeys(wanted)), [], []

    if "general" not in categories:
        return False, [], enginerefs, []

    # Do not hijack explicit single-engine bangs like !ddg, !yh, !wp, !wb, !osrs
    if len(enginerefs) == 1 and getattr(enginerefs[0], "name", "").lower() not in ("google", "brave"):
        return False, [], enginerefs, []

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

    return True, list(BROWSER_ENGINES), keep_refs, fallback_refs


def on_pre_search(request: t.Any, search: t.Any) -> bool:
    search_query = getattr(search, "search_query", None)
    if search_query is None:
        return True

    should_run, wanted_engines, keep_refs, fallback_refs = _select_plan_for_query(search_query)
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
            with contextlib.suppress(Exception):
                rc.add_unresponsive_engine(eng_name, str(info.get("error") or st))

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
        info = engines_payload.get(eng_name) or {}
        elapsed_s = float(info.get("elapsed_ms") or 0.0) / 1000.0
        if Timing is not None and elapsed_s > 0:
            with contextlib.suppress(Exception):
                rc.timings.append(Timing(engine=eng_name, total=elapsed_s, load=elapsed_s))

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
                "category": "general",
            }
            pub_dt = _parse_published_date(str(item.get("published") or ""))
            if pub_dt is not None:
                entry["publishedDate"] = pub_dt
            batch.append(entry)

        if batch:
            rc.extend(eng_name, batch)
            total_added += len(batch)

    if any_ok:
        rc.paging = True
        route_summary = "proxy" if routes_used == {"proxy"} else ("mixed" if "proxy" in routes_used else "direct")
        with _STATE_LOCK:
            _STATE["healthy"] = True
            _STATE["route"] = route_summary
            _STATE["last_checked_at"] = time.time()
            _STATE["last_error"] = ""

    # Fallback to HTTP web engines if Camoufox failed or errored out with zero usable results
    if (not any_ok) or (total_added == 0 and any_failed):
        with _STATE_LOCK:
            if not any_ok:
                _STATE["healthy"] = False
                _STATE["route"] = "fallback"
                _STATE["last_checked_at"] = time.time()
                _STATE["last_error"] = "engines challenged"
            _STATE["fallback_count"] = int(_STATE["fallback_count"]) + 1
        log.warning("Browser search yielded %d results (any_ok=%s); running fallback HTTP engines.", total_added, any_ok)
        _execute_fallback_engines(search, fallback_refs)
        return

    # Rewrite cloaked URLs to /tailor/goto?t=... while keeping parsed_url intact for favicons & breadcrumbs
    browser_set = set(BROWSER_ENGINES)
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
        # If a non-browser engine (e.g. wikipedia or wiby) also matched and supplied a direct URL, keep it direct!
        if res_engines and not res_engines.issubset(browser_set):
            continue
        res.url = build_goto_path(
            engine=cinfo["engine"],
            cloaked_url=cinfo["url"],
            display_url=cur_url if _norm_host(cur_url) != "web.search.local" else "",
            title=cur_title,
            route=cinfo["route"],
        )
