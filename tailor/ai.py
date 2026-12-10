# SPDX-License-Identifier: AGPL-3.0-or-later
"""Quick Answer (AI) plugin for SearXNG — streams grounded LLM answers with inline citations."""

from contextlib import closing
import contextlib
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
import sqlite3
import ssl
import threading
import time
import typing as t
import urllib.error
import urllib.request
from urllib.parse import urlparse, urlunparse

import flask
from flask_babel import gettext

from searx.plugins import Plugin, PluginInfo

try:
    import curl_cffi.requests as _curl_requests
except ImportError:
    _curl_requests = None  # type: ignore[assignment]

if t.TYPE_CHECKING:
    from searx.extended_types import SXNG_Request
    from searx.plugins import PluginCfg

AI_CONFIG_PATH = os.environ.get("SEARXNG_TAILOR_AI_CONFIG") or os.environ.get(
    "TAILOR_AI_CONFIG", "/etc/searxng/ai_config.json"
)
ACCOUNTS_DB_PATH = os.environ.get("SEARXNG_TAILOR_ACCOUNTS_DB") or os.environ.get(
    "TAILOR_ACCOUNTS_DB", "/etc/searxng/accounts.db"
)
QA_CACHE_TTL_SECONDS = max(0, int(os.environ.get("SEARXNG_TAILOR_QA_CACHE_TTL", str(36 * 3600))))
ENV_BASE_URL = (os.environ.get("SEARXNG_TAILOR_AI_BASE_URL") or "").strip()
ENV_API_KEY = (os.environ.get("SEARXNG_TAILOR_AI_API_KEY") or "").strip()
ENV_MODEL = (os.environ.get("SEARXNG_TAILOR_AI_MODEL") or "").strip()
ALLOW_PRIVATE_URLS = os.environ.get("SEARXNG_TAILOR_AI_ALLOW_PRIVATE_URLS", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

DEFAULT_MAX_RESULTS = 8
MAX_ALLOWED_RESULTS = 12
REQUEST_TIMEOUT_SECONDS = 45
TEST_TOKEN_TTL_SERVER = 900
TEST_TOKEN_TTL_BROWSER = 86400 * 365

_FILE_LOCK = threading.Lock()
_QA_CACHE_LOCK = threading.Lock()
_QA_DB_READY_PATH = ""
_QA_LAST_PRUNE_TS = 0.0
_FALLBACK_SECRET = os.urandom(32)
_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "100.100.100.200",
        "metadata.google.internal",
        "metadata",
    }
)


def _mask_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "••••••••"
    return f"{k[:4]}…{k[-4:]}"


def _cred_fingerprint(base_url: str, model: str, api_key: str) -> str:
    b = (base_url or "").strip().rstrip("/")
    m = (model or "").strip()
    k = (api_key or "").strip()
    if not b or not m:
        return ""
    return hashlib.sha256(f"{b}|{m}|{k}".encode("utf-8")).hexdigest()[:24]


def _is_cfg_verified(cfg: dict[str, t.Any]) -> bool:
    sig = _cred_fingerprint(cfg.get("base_url", ""), cfg.get("model", ""), cfg.get("api_key", ""))
    return bool(sig and cfg.get("verified_sig") == sig)


def _hmac_key(app: "flask.Flask") -> bytes:
    sk = getattr(app, "secret_key", None)
    if isinstance(sk, bytes) and sk:
        return sk + b"|tailor-ai-test"
    if isinstance(sk, str) and sk:
        return (sk + "|tailor-ai-test").encode("utf-8")
    return _FALLBACK_SECRET


@contextlib.contextmanager
def _connect_qa_db():
    conn = sqlite3.connect(ACCOUNTS_DB_PATH, timeout=4.0)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _ensure_qa_cache_db() -> bool:
    global _QA_DB_READY_PATH
    if QA_CACHE_TTL_SECONDS <= 0:
        return False
    parent = os.path.dirname(ACCOUNTS_DB_PATH) or "."
    if not os.path.isdir(parent):
        return False
    if _QA_DB_READY_PATH == ACCOUNTS_DB_PATH and os.path.exists(ACCOUNTS_DB_PATH):
        return True
    with _QA_CACHE_LOCK:
        if _QA_DB_READY_PATH == ACCOUNTS_DB_PATH and os.path.exists(ACCOUNTS_DB_PATH):
            return True
        try:
            with _connect_qa_db() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS quick_answer_cache (
                        cache_key TEXT PRIMARY KEY,
                        query TEXT NOT NULL,
                        model TEXT NOT NULL,
                        answer_md TEXT NOT NULL,
                        sources_json TEXT NOT NULL,
                        created_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_qa_cache_created ON quick_answer_cache(created_at)")
            _QA_DB_READY_PATH = ACCOUNTS_DB_PATH
            return True
        except Exception:
            return False


def _make_qa_cache_key(query: str, model: str, cred_sig: str) -> str:
    norm_q = re.sub(r"\s+", " ", (query or "").strip().lower())
    norm_m = (model or "").strip().lower()
    return hashlib.sha256(f"{cred_sig}|{norm_m}|{norm_q}".encode("utf-8")).hexdigest()


def _lookup_qa_cache(cache_key: str) -> tuple[str, str, list[dict[str, t.Any]]] | None:
    if not cache_key or not _ensure_qa_cache_db():
        return None
    cutoff = int(time.time()) - QA_CACHE_TTL_SECONDS
    with contextlib.suppress(Exception):
        with _connect_qa_db() as conn:
            row = conn.execute(
                "SELECT model, answer_md, sources_json FROM quick_answer_cache WHERE cache_key = ? AND created_at >= ?",
                (cache_key, cutoff),
            ).fetchone()
            if not row:
                return None
            ans = str(row[1] or "").strip()
            if not ans:
                return None
            raw_srcs = json.loads(str(row[2] or "[]"))
            srcs = [dict(s) for s in raw_srcs if isinstance(s, dict)] if isinstance(raw_srcs, list) else []
            return str(row[0] or ""), ans, srcs
    return None


def _store_qa_cache(
    cache_key: str,
    *,
    query: str,
    model: str,
    answer_md: str,
    sources: list[dict[str, t.Any]],
) -> None:
    global _QA_LAST_PRUNE_TS
    if not cache_key or len((answer_md or "").strip()) < 16 or not _ensure_qa_cache_db():
        return
    now = int(time.time())
    with contextlib.suppress(Exception):
        with _connect_qa_db() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO quick_answer_cache (cache_key, query, model, answer_md, sources_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (cache_key, query[:600], model[:128], answer_md, json.dumps(sources), now),
            )
            if now - _QA_LAST_PRUNE_TS > 600:
                _QA_LAST_PRUNE_TS = float(now)
                conn.execute("DELETE FROM quick_answer_cache WHERE created_at < ?", (now - QA_CACHE_TTL_SECONDS,))


def _qa_title_match_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())[:48]


def _refresh_cached_qa_sources(
    cached_sources: list[dict[str, t.Any]],
    fresh_sources: list[dict[str, t.Any]],
) -> list[dict[str, t.Any]]:
    """Refresh /tailor/goto tokens in cached Quick Answer sources using goto_cache or current page results."""
    fresh_by_key: dict[tuple[str, str], dict[str, t.Any]] = {}
    for fs in fresh_sources or []:
        if not isinstance(fs, dict):
            continue
        dom = str(fs.get("domain") or "").lower()
        tk = _qa_title_match_key(str(fs.get("title") or ""))
        if dom and tk:
            fresh_by_key.setdefault((dom, tk), fs)

    try:
        from searx.plugins.tailor import browser_search as _bs_mod
    except ImportError:  # pragma: no cover
        try:
            import tailor.browser_search as _bs_mod  # type: ignore[no-redef]
        except ImportError:
            _bs_mod = None  # type: ignore[assignment]

    refreshed: list[dict[str, t.Any]] = []
    for src in cached_sources or []:
        if not isinstance(src, dict):
            continue
        item = dict(src)
        cur_u = str(item.get("url") or "")
        dom = str(item.get("domain") or "").lower()
        tk = _qa_title_match_key(str(item.get("title") or ""))
        matched_fresh = fresh_by_key.get((dom, tk)) if (dom and tk) else None

        if cur_u.startswith("/tailor/goto?"):
            cached_real = _bs_mod.peek_cached_goto_url(cur_u) if _bs_mod is not None else None
            if cached_real:
                item["url"] = cached_real
                item["display_url"] = cached_real[:500]
            elif matched_fresh and matched_fresh.get("url"):
                item["url"] = str(matched_fresh["url"])
                if matched_fresh.get("display_url"):
                    item["display_url"] = str(matched_fresh["display_url"])
        if not item.get("favicon") and matched_fresh and matched_fresh.get("favicon"):
            item["favicon"] = str(matched_fresh["favicon"])
        refreshed.append(item)
    return refreshed


def _make_test_token(app: "flask.Flask", scope_key: str, cred_sig: str) -> str:
    ts = str(int(time.time()))
    msg = f"{scope_key}|{cred_sig}|{ts}".encode("utf-8")
    mac = hmac.new(_hmac_key(app), msg, hashlib.sha256).hexdigest()[:32]
    return f"{ts}.{mac}"


def _verify_test_token(app: "flask.Flask", token: str, scope_key: str, cred_sig: str, *, ttl: int) -> bool:
    if not token or "." not in token or not cred_sig:
        return False
    ts_str, mac = token.split(".", 1)
    try:
        ts = int(ts_str)
    except ValueError:
        return False
    if abs(int(time.time()) - ts) > ttl:
        return False
    msg = f"{scope_key}|{cred_sig}|{ts_str}".encode("utf-8")
    expected = hmac.new(_hmac_key(app), msg, hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(mac, expected)


def _clean_model_list(raw: t.Any) -> list[str]:
    items: list[str] = []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace("\n", ",").split(",")]
    elif isinstance(raw, list):
        parts = [str(p or "").strip() for p in raw]
    else:
        parts = []
    seen: set[str] = set()
    for p in parts:
        val = p[:128]
        if val and val not in seen:
            seen.add(val)
            items.append(val)
        if len(items) >= 32:
            break
    return items


def _clean_cfg(raw: dict[str, t.Any] | None) -> dict[str, t.Any]:
    d = raw if isinstance(raw, dict) else {}
    try:
        max_res = int(d.get("max_results", DEFAULT_MAX_RESULTS))
    except (TypeError, ValueError):
        max_res = DEFAULT_MAX_RESULTS
    max_res = max(3, min(MAX_ALLOWED_RESULTS, max_res))
    try:
        verified_at = int(d.get("verified_at") or 0)
    except (TypeError, ValueError):
        verified_at = 0
    return {
        "base_url": str(d.get("base_url") or "").strip(),
        "api_key": str(d.get("api_key") or "").strip(),
        "model": str(d.get("model") or "").strip()[:128],
        "assistant_model": str(d.get("assistant_model") or "").strip()[:128],
        "assistant_models": _clean_model_list(d.get("assistant_models")),
        "auto_question": bool(d.get("auto_question", True)),
        "max_results": max_res,
        "verified_sig": str(d.get("verified_sig") or "").strip()[:64],
        "verified_at": verified_at,
    }


def _load_instance_cfg() -> dict[str, t.Any]:
    file_data: dict[str, t.Any] = {}
    with _FILE_LOCK:
        try:
            with open(AI_CONFIG_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                file_data = loaded
        except FileNotFoundError:
            pass
        except Exception:
            pass
    cleaned = _clean_cfg(file_data)
    if not cleaned["base_url"] and ENV_BASE_URL:
        cleaned["base_url"] = ENV_BASE_URL
    if not cleaned["api_key"] and ENV_API_KEY:
        cleaned["api_key"] = ENV_API_KEY
    if not cleaned["model"] and ENV_MODEL:
        cleaned["model"] = ENV_MODEL
    return cleaned


def _save_instance_cfg(cfg: dict[str, t.Any]) -> dict[str, t.Any]:
    cleaned = _clean_cfg(cfg)
    parent = os.path.dirname(AI_CONFIG_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = AI_CONFIG_PATH + ".tmp"
    with _FILE_LOCK:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cleaned, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, AI_CONFIG_PATH)
    return cleaned


def _resolve_server_cfg(app: "flask.Flask") -> tuple[dict[str, t.Any], str, dict[str, t.Any] | None]:
    """Return (effective_cfg, scope, user_dict)."""
    inst = _load_instance_cfg()
    has_accounts = "tailor_account_status" in app.view_functions
    user = getattr(flask.g, "tailor_user", None) if flask.has_request_context() else None

    if user is not None:
        u_raw = user.get("ai") if isinstance(user.get("ai"), dict) else {}
        u_cfg = _clean_cfg(u_raw)
        has_own_creds = bool(u_cfg["base_url"] or u_cfg["model"] or u_cfg["api_key"])
        merged = {
            "base_url": u_cfg["base_url"] if has_own_creds else inst["base_url"],
            "api_key": u_cfg["api_key"] if has_own_creds else inst["api_key"],
            "model": u_cfg["model"] if has_own_creds else inst["model"],
            "assistant_model": u_cfg["assistant_model"]
            if ("assistant_model" in u_raw or has_own_creds)
            else inst["assistant_model"],
            "assistant_models": u_cfg["assistant_models"]
            if ("assistant_models" in u_raw or has_own_creds)
            else inst["assistant_models"],
            "auto_question": u_raw.get("auto_question", inst["auto_question"])
            if "auto_question" in u_raw
            else inst["auto_question"],
            "max_results": u_cfg["max_results"] if "max_results" in u_raw else inst["max_results"],
            "verified_sig": u_cfg["verified_sig"] if has_own_creds else inst["verified_sig"],
            "verified_at": u_cfg["verified_at"] if has_own_creds else inst["verified_at"],
        }
        return merged, "account", user

    if has_accounts:
        return inst, "browser", None
    return inst, "instance", None


def is_ai_ready_for_request(app: "flask.Flask") -> bool:
    """Return True if the active user/instance has a configured AND verified AI endpoint."""
    cfg, scope, _ = _resolve_server_cfg(app)
    if scope == "browser":
        return False
    return _is_cfg_verified(cfg)


def _build_chat_completions_url(base_url: str, *, allow_private: bool) -> str:
    raw = (base_url or "").strip()
    if not raw:
        raise ValueError("Missing endpoint URL")

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("Endpoint URL must start with https:// or http://")
    if not allow_private and scheme != "https":
        raise ValueError("Sign in to use non-HTTPS endpoints, or use an https:// URL")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Invalid endpoint hostname")
    if host in _BLOCKED_METADATA_HOSTS:
        raise ValueError("Blocked endpoint address")

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve host '{host}'") from exc

    for info in infos:
        addr_str = info[4][0].split("%")[0]
        try:
            ip = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if ip.is_link_local or str(ip) in _BLOCKED_METADATA_HOSTS:
            raise ValueError("Link-local and metadata addresses are not allowed")
        if not allow_private and (ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_multicast):
            raise ValueError("Private/local network endpoints require signing in or server configuration")

    path = parsed.path or ""
    if path.rstrip("/").endswith("/chat/completions"):
        final_path = path
    elif path in ("", "/"):
        final_path = "/v1/chat/completions"
    else:
        final_path = path.rstrip("/") + "/chat/completions"

    return urlunparse((scheme, parsed.netloc, final_path, parsed.params, parsed.query, ""))


def _build_models_url(base_url: str, *, allow_private: bool) -> str:
    chat_url = _build_chat_completions_url(base_url, allow_private=allow_private)
    parsed = urlparse(chat_url)
    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        prefix = path[: -len("/chat/completions")] or "/v1"
        models_path = prefix.rstrip("/") + "/models"
    else:
        models_path = "/v1/models"
    return urlunparse((parsed.scheme, parsed.netloc, models_path, "", "", ""))


def _fetch_upstream_models(base_url: str, api_key: str, *, allow_private: bool, timeout: int = 12) -> list[str]:
    models_url = _build_models_url(base_url, allow_private=allow_private)
    headers = _build_headers(models_url, api_key)
    headers["Accept"] = "application/json"

    raw_bytes = b""
    if _curl_requests is not None:
        resp = _curl_requests.get(
            models_url,
            headers=headers,
            timeout=timeout,
            allow_redirects=allow_private,
        )
        try:
            if resp.status_code >= 400:
                raise ValueError(_extract_upstream_error(resp.content[:8192], int(resp.status_code)))
            raw_bytes = resp.content[:1048576]
        finally:
            resp.close()
    else:
        req = urllib.request.Request(models_url, headers=headers, method="GET")
        ctx = ssl.create_default_context()
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                raw_bytes = resp.read(1048576)
        except urllib.error.HTTPError as exc:
            raise ValueError(_extract_upstream_error(exc.read(8192), int(exc.code))) from exc

    obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    candidates: list[str] = []
    items = obj.get("data") if isinstance(obj, dict) else (obj if isinstance(obj, list) else [])
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("id"):
                candidates.append(str(item["id"]).strip()[:128])
            elif isinstance(item, str) and item.strip():
                candidates.append(item.strip()[:128])
    seen: set[str] = set()
    out: list[str] = []
    for m in candidates:
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out


def _extract_upstream_error(body_bytes: bytes, status: int) -> str:
    text = body_bytes.decode("utf-8", errors="replace").strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            err = obj.get("error")
            if isinstance(err, dict) and err.get("message"):
                return f"HTTP {status}: {err['message']}"
            if isinstance(err, str) and err:
                return f"HTTP {status}: {err}"
            if obj.get("message"):
                return f"HTTP {status}: {obj['message']}"
    except Exception:
        pass
    snippet = text[:240] if text else "Upstream error"
    return f"HTTP {status}: {snippet}"


def _extract_delta_text(obj: dict[str, t.Any]) -> str:
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    delta = first.get("delta")
    if isinstance(delta, dict):
        content = delta.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") in ("text", "output_text", None):
                    if isinstance(item.get("text"), str):
                        parts.append(item["text"])
            return "".join(parts)
    message = first.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        return message["content"]
    return ""


def _build_messages(query: str, sources: list[dict[str, str]]) -> list[dict[str, str]]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    system_prompt = (
        f"You are Quick Answer, a concise, accurate search assistant. Today's date (UTC) is {today}.\n"
        "Answer the user's query directly using the numbered web search results provided.\n"
        "Rules:\n"
        "- Lead with the direct answer in 1–3 short paragraphs or clean Markdown bullet points.\n"
        "- Cite supporting search results inline using bracketed numbers like [1] or [2][4] right after the relevant claim.\n"
        "- Never invent citations or URLs outside the numbered results.\n"
        "- Use fenced code blocks for code/commands when helpful.\n"
        "- Do not add a 'Sources:' bibliography at the end (the UI renders clickable source chips automatically).\n"
        "- If the search results are insufficient or conflicting, state that briefly.\n"
        "- At the very end of your response, add a line containing only `---FOLLOWUPS---` followed by 3 short, natural follow-up questions on separate lines starting with `- ` (do not put citation numbers in follow-up questions)."
    )

    if sources:
        ctx_blocks = []
        for idx, src in enumerate(sources, start=1):
            shown_url = src["url"]
            if "/tailor/goto?" in shown_url and src.get("domain"):
                shown_url = f"https://{src['domain']}/"
            line = f"[{idx}] {src['title']}\nURL: {shown_url}"
            if src.get("published"):
                line += f"\nPublished: {src['published']}"
            if src.get("snippet"):
                line += f"\nSnippet: {src['snippet']}"
            ctx_blocks.append(line)
        user_prompt = f"Query: {query}\n\nSearch Results:\n\n" + "\n\n".join(ctx_blocks)
    else:
        user_prompt = f"Query: {query}\n\n(No web search snippets were returned; answer concisely from general knowledge and note if live verification is needed.)"

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _sanitize_sources(raw_results: t.Any, limit: int) -> list[dict[str, str]]:
    if not isinstance(raw_results, list):
        return []
    out: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if not url.startswith(("http://", "https://", "/tailor/goto?")) or not title:
            continue
        parsed_u = urlparse(url)
        if parsed_u.path == "/tailor/goto" and parsed_u.query:
            url = f"/tailor/goto?{parsed_u.query}"
        if url in seen_urls:
            continue
        seen_urls.add(url)
        explicit_dom = str(item.get("domain") or "").strip().lower()
        if explicit_dom.startswith("www."):
            explicit_dom = explicit_dom[4:]
        if explicit_dom and re.match(r"^[a-z0-9.-]{2,120}$", explicit_dom):
            domain = explicit_dom
        else:
            domain = (parsed_u.hostname or "").lower()
            if domain.startswith("www."):
                domain = domain[4:]
        entry: dict[str, str] = {
            "title": title[:220],
            "url": url[:2048],
            "domain": domain[:120],
            "snippet": str(item.get("snippet") or "").strip()[:600],
            "published": str(item.get("published") or "").strip()[:64],
        }
        disp = str(item.get("display_url") or "").strip()
        if disp.startswith(("http://", "https://")) and "/tailor/goto?" not in disp:
            entry["display_url"] = disp[:500]
        fav = str(item.get("favicon") or "").strip()
        if fav.startswith(("/favicon_proxy?", "data:image/")) and len(fav) <= 2048:
            entry["favicon"] = fav
        out.append(entry)
        if len(out) >= limit:
            break
    return out


def _require_csrf() -> bool:
    return flask.request.headers.get("X-Tailor-AI") == "1"


def _build_headers(url: str, api_key: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "User-Agent": "SearXNG-Tailor/0.1",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        host = (urlparse(url).hostname or "").lower()
        if "azure.com" in host:
            headers["api-key"] = api_key
    return headers


def _sse_pack(payload: dict[str, t.Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _iter_upstream_events(
    url: str,
    payload: dict[str, t.Any],
    headers: dict[str, str],
    *,
    timeout: int,
    allow_redirects: bool,
) -> t.Iterator[tuple[str, bytes | str]]:
    """Yield ('line', bytes), ('json', bytes), or ('error', str) from upstream chat/completions."""
    body = json.dumps(payload).encode("utf-8")
    if _curl_requests is not None:
        resp = _curl_requests.post(
            url,
            data=body,
            headers=headers,
            stream=True,
            timeout=timeout,
            allow_redirects=allow_redirects,
        )
        try:
            if resp.status_code >= 400:
                buf = bytearray()
                for chunk in resp.iter_content():
                    buf.extend(chunk)
                    if len(buf) >= 16384:
                        break
                yield ("error", _extract_upstream_error(bytes(buf), int(resp.status_code)))
                return
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                buf = bytearray()
                for chunk in resp.iter_content():
                    buf.extend(chunk)
                    if len(buf) >= 524288:
                        break
                yield ("json", bytes(buf))
                return
            for raw_line in resp.iter_lines():
                yield ("line", raw_line if isinstance(raw_line, bytes) else str(raw_line).encode("utf-8"))
        finally:
            resp.close()
        return

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in ctype:
                yield ("json", resp.read(524288))
                return
            for raw_line in resp:
                yield ("line", raw_line)
    except urllib.error.HTTPError as exc:
        yield ("error", _extract_upstream_error(exc.read(16384), int(exc.code)))


def resolve_runtime_ai(
    app: "flask.Flask", data: dict[str, t.Any] | None, *, require_verified: bool
) -> dict[str, t.Any]:
    """Return resolved runtime AI credentials & model config for Quick Answer and Assistant."""
    payload = data if isinstance(data, dict) else {}
    server_cfg, scope, user = _resolve_server_cfg(app)
    scope_key = f"{scope}:{user['id'] if user else ('anon' if scope == 'browser' else 'instance')}"
    client_cfg = payload.get("client_config") if isinstance(payload.get("client_config"), dict) else {}

    base_url = str(client_cfg.get("base_url") or "").strip() or server_cfg["base_url"]
    qa_model = str(client_cfg.get("model") or "").strip() or server_cfg["model"]
    asst_model = (
        str(client_cfg.get("assistant_model") or "").strip()
        or server_cfg["assistant_model"]
        or qa_model
    )
    asst_models = _clean_model_list(
        client_cfg.get("assistant_models")
        if "assistant_models" in client_cfg
        else server_cfg["assistant_models"]
    )
    clear_key = bool(client_cfg.get("clear_api_key"))
    typed_key = str(client_cfg.get("api_key") or "").strip()
    api_key = "" if clear_key else (typed_key if typed_key else server_cfg["api_key"])
    max_results = server_cfg["max_results"]
    if "max_results" in client_cfg:
        try:
            max_results = max(3, min(MAX_ALLOWED_RESULTS, int(client_cfg["max_results"])))
        except (TypeError, ValueError):
            pass

    if not base_url or not qa_model:
        raise ValueError("Configure and test your OpenAI-compatible Endpoint URL and Model first.")

    cred_sig = _cred_fingerprint(base_url, qa_model, api_key)
    if require_verified:
        if scope in ("account", "instance") and not client_cfg:
            if not _is_cfg_verified(server_cfg):
                raise ValueError("Test and save your AI endpoint before using Quick Answer or Assistant.")
        else:
            ttl = TEST_TOKEN_TTL_BROWSER if scope == "browser" else TEST_TOKEN_TTL_SERVER
            tok = str(client_cfg.get("test_token") or "").strip()
            server_matches = scope in ("account", "instance") and server_cfg.get("verified_sig") == cred_sig
            if not server_matches and not _verify_test_token(app, tok, scope_key, cred_sig, ttl=ttl):
                raise ValueError("Test and save your AI endpoint before using Quick Answer or Assistant.")

    allow_private = ALLOW_PRIVATE_URLS or scope in ("account", "instance")
    endpoint_url = _build_chat_completions_url(base_url, allow_private=allow_private)
    return {
        "endpoint_url": endpoint_url,
        "base_url": base_url,
        "api_key": api_key,
        "qa_model": qa_model,
        "assistant_model": asst_model,
        "assistant_models": asst_models,
        "max_results": max_results,
        "allow_private": allow_private,
        "scope": scope,
        "scope_key": scope_key,
        "cred_sig": cred_sig,
        "user": user,
    }


class SXNGPlugin(Plugin):
    """Stream grounded OpenAI-compatible Quick Answers on `?` queries or button click."""

    id = "tailor_ai"

    def __init__(self, plg_cfg: "PluginCfg") -> None:
        super().__init__(plg_cfg)
        self.info = PluginInfo(
            id=self.id,
            name=gettext("Tailor Quick Answer (AI)"),
            description=gettext("Stream cited LLM answers when ending a query with '?' or clicking Quick Answer"),
            preference_section="general",
        )

    def init(self, app: "flask.Flask") -> bool:
        if "tailor_ai_config" in app.view_functions:
            return True

        @app.route("/tailor/ai/config", methods=["GET"], endpoint="tailor_ai_config")
        def tailor_ai_config():
            cfg, scope, user = _resolve_server_cfg(app)
            configured = bool(cfg["base_url"] and cfg["model"])
            verified = _is_cfg_verified(cfg)
            resp = flask.jsonify(
                {
                    "scope": scope,
                    "username": user["username"] if user else None,
                    "configured": configured,
                    "verified": verified,
                    "ready": bool(configured and verified),
                    "base_url": cfg["base_url"],
                    "model": cfg["model"],
                    "assistant_model": cfg["assistant_model"],
                    "assistant_models": cfg["assistant_models"],
                    "has_api_key": bool(cfg["api_key"]),
                    "api_key_hint": _mask_key(cfg["api_key"]),
                    "auto_question": bool(cfg["auto_question"]),
                    "max_results": int(cfg["max_results"]),
                }
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/ai/config", methods=["POST"], endpoint="tailor_ai_config_save")
        def tailor_ai_config_save():
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403
            data = flask.request.get_json(silent=True) or {}
            current, scope, user = _resolve_server_cfg(app)

            if scope == "browser":
                return (
                    flask.jsonify(
                        {
                            "error": "Sign in first to sync AI settings on the server, or save locally in this browser.",
                            "scope": "browser",
                        }
                    ),
                    401,
                )

            scope_key = f"{scope}:{user['id'] if user else 'instance'}"
            if data.get("clear"):
                updated = _clean_cfg({})
            else:
                base_url = str(data.get("base_url") or "").strip()
                model = str(data.get("model") or "").strip()
                raw_key = str(data.get("api_key") or "").strip()
                clear_key = bool(data.get("clear_api_key"))
                api_key = "" if clear_key else (raw_key if raw_key else current["api_key"])

                if not base_url or not model:
                    return flask.jsonify({"error": "Enter both Endpoint Base URL and Model."}), 400

                try:
                    _build_chat_completions_url(base_url, allow_private=True)
                except ValueError as exc:
                    return flask.jsonify({"error": str(exc)}), 400

                cred_sig = _cred_fingerprint(base_url, model, api_key)
                already_verified = bool(cred_sig and current.get("verified_sig") == cred_sig)
                test_token = str(data.get("test_token") or "").strip()
                token_ok = _verify_test_token(app, test_token, scope_key, cred_sig, ttl=TEST_TOKEN_TTL_SERVER)

                if not already_verified and not token_ok:
                    return (
                        flask.jsonify(
                            {
                                "error": "Please click 'Test connection' and make sure it succeeds before saving.",
                                "needs_test": True,
                            }
                        ),
                        400,
                    )

                updated = _clean_cfg(
                    {
                        "base_url": base_url,
                        "api_key": api_key,
                        "model": model,
                        "assistant_model": data.get("assistant_model", current["assistant_model"]),
                        "assistant_models": data.get("assistant_models", current["assistant_models"]),
                        "auto_question": data.get("auto_question", current["auto_question"]),
                        "max_results": data.get("max_results", current["max_results"]),
                        "verified_sig": cred_sig,
                        "verified_at": int(time.time()) if token_ok else current.get("verified_at", int(time.time())),
                    }
                )

            if scope == "account" and user is not None:
                from searx.plugins.tailor import accounts as tailor_accounts

                tailor_accounts.save_user_ai(user["id"], updated)
            else:
                _save_instance_cfg(updated)

            configured = bool(updated["base_url"] and updated["model"])
            verified = _is_cfg_verified(updated)
            resp = flask.jsonify(
                {
                    "ok": True,
                    "scope": scope,
                    "configured": configured,
                    "verified": verified,
                    "ready": bool(configured and verified),
                    "base_url": updated["base_url"],
                    "model": updated["model"],
                    "assistant_model": updated["assistant_model"],
                    "assistant_models": updated["assistant_models"],
                    "has_api_key": bool(updated["api_key"]),
                    "api_key_hint": _mask_key(updated["api_key"]),
                    "auto_question": bool(updated["auto_question"]),
                    "max_results": int(updated["max_results"]),
                }
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/ai/assistant-prefs", methods=["POST"], endpoint="tailor_ai_assistant_prefs")
        def tailor_ai_assistant_prefs():
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403
            current, scope, user = _resolve_server_cfg(app)
            if scope == "browser":
                return flask.jsonify({"ok": True, "scope": "browser"})
            data = flask.request.get_json(silent=True) or {}
            next_cfg = dict(current)
            if "assistant_model" in data:
                next_cfg["assistant_model"] = str(data.get("assistant_model") or "").strip()[:128]
            if "assistant_models" in data:
                next_cfg["assistant_models"] = _clean_model_list(data.get("assistant_models"))
            updated = _clean_cfg(next_cfg)
            if scope == "account" and user is not None:
                from searx.plugins.tailor import accounts as tailor_accounts

                tailor_accounts.save_user_ai(user["id"], updated)
            else:
                _save_instance_cfg(updated)
            resp = flask.jsonify(
                {
                    "ok": True,
                    "assistant_model": updated["assistant_model"],
                    "assistant_models": updated["assistant_models"],
                }
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/tailor/ai/models", methods=["GET", "POST"], endpoint="tailor_ai_models")
        def tailor_ai_models():
            data = (flask.request.get_json(silent=True) or {}) if flask.request.method == "POST" else {}
            if flask.request.method == "POST" and not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403
            server_cfg, scope, _ = _resolve_server_cfg(app)
            client_cfg = data.get("client_config") if isinstance(data.get("client_config"), dict) else {}
            base_url = str(client_cfg.get("base_url") or "").strip() or server_cfg["base_url"]
            typed_key = str(client_cfg.get("api_key") or "").strip()
            api_key = typed_key if typed_key else server_cfg["api_key"]
            allow_private = ALLOW_PRIVATE_URLS or scope in ("account", "instance")
            try:
                if not base_url:
                    raise ValueError("Enter Endpoint Base URL first.")
                models = _fetch_upstream_models(
                    base_url,
                    api_key,
                    allow_private=allow_private,
                    timeout=12,
                )
                resp = flask.jsonify(
                    {
                        "ok": True,
                        "models": models,
                        "remote_models": models,
                        "qa_model": server_cfg["model"],
                        "default_model": server_cfg["assistant_model"] or server_cfg["model"],
                        "saved_models": server_cfg["assistant_models"],
                    }
                )
            except Exception as exc:
                resp = flask.jsonify(
                    {
                        "ok": False,
                        "models": [],
                        "remote_models": [],
                        "qa_model": server_cfg["model"],
                        "default_model": server_cfg["assistant_model"] or server_cfg["model"],
                        "saved_models": server_cfg["assistant_models"],
                        "error": str(exc),
                    }
                )
            resp.headers["Cache-Control"] = "no-store"
            return resp

        def _resolve_runtime_credentials(
            data: dict[str, t.Any], *, require_verified: bool
        ) -> tuple[str, str, str, int, bool, str, str]:
            """Return (endpoint_url, api_key, model, max_results, allow_private, scope_key, cred_sig)."""
            server_cfg, scope, user = _resolve_server_cfg(app)
            scope_key = f"{scope}:{user['id'] if user else ('anon' if scope == 'browser' else 'instance')}"
            client_cfg = data.get("client_config") if isinstance(data.get("client_config"), dict) else {}

            base_url = str(client_cfg.get("base_url") or "").strip() or server_cfg["base_url"]
            model = str(client_cfg.get("model") or "").strip() or server_cfg["model"]
            clear_key = bool(client_cfg.get("clear_api_key"))
            typed_key = str(client_cfg.get("api_key") or "").strip()
            api_key = "" if clear_key else (typed_key if typed_key else server_cfg["api_key"])
            max_results = server_cfg["max_results"]
            if "max_results" in client_cfg:
                try:
                    max_results = max(3, min(MAX_ALLOWED_RESULTS, int(client_cfg["max_results"])))
                except (TypeError, ValueError):
                    pass

            if not base_url or not model:
                raise ValueError("Configure and test your OpenAI-compatible Endpoint URL and Model first.")

            cred_sig = _cred_fingerprint(base_url, model, api_key)
            if require_verified:
                if scope in ("account", "instance") and not client_cfg:
                    if not _is_cfg_verified(server_cfg):
                        raise ValueError("Test and save your Quick Answer endpoint before using Quick Answer.")
                else:
                    ttl = TEST_TOKEN_TTL_BROWSER if scope == "browser" else TEST_TOKEN_TTL_SERVER
                    tok = str(client_cfg.get("test_token") or "").strip()
                    server_matches = scope in ("account", "instance") and server_cfg.get("verified_sig") == cred_sig
                    if not server_matches and not _verify_test_token(app, tok, scope_key, cred_sig, ttl=ttl):
                        raise ValueError("Test and save your Quick Answer endpoint before using Quick Answer.")

            allow_private = ALLOW_PRIVATE_URLS or scope in ("account", "instance")
            endpoint_url = _build_chat_completions_url(base_url, allow_private=allow_private)
            return endpoint_url, api_key, model, max_results, allow_private, scope_key, cred_sig

        @app.route("/tailor/ai/test", methods=["POST"], endpoint="tailor_ai_test")
        def tailor_ai_test():
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403
            data = flask.request.get_json(silent=True) or {}
            t0 = time.monotonic()
            try:
                endpoint_url, api_key, model, _, allow_private, scope_key, cred_sig = _resolve_runtime_credentials(
                    data, require_verified=False
                )
            except ValueError as exc:
                return flask.jsonify({"error": str(exc)}), 400

            headers = _build_headers(endpoint_url, api_key)
            returned_model = model
            got_valid_response = False
            try:
                gen = _iter_upstream_events(
                    endpoint_url,
                    {
                        "model": model,
                        "messages": [{"role": "user", "content": "Reply with only OK."}],
                        "stream": True,
                    },
                    headers,
                    timeout=20,
                    allow_redirects=allow_private,
                )
                chunk_count = 0
                with closing(gen) as events:
                    for kind, item in events:
                        if kind == "error":
                            return flask.jsonify({"error": str(item)}), 502
                        raw_bytes = item if isinstance(item, bytes) else str(item).encode("utf-8")
                        if kind == "json":
                            parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                            if isinstance(parsed, dict):
                                if parsed.get("error"):
                                    return flask.jsonify({"error": _extract_upstream_error(raw_bytes, 502)}), 502
                                if parsed.get("model"):
                                    returned_model = str(parsed["model"])
                                got_valid_response = True
                            break
                        line = raw_bytes.decode("utf-8", errors="replace").strip()
                        if not line or line.startswith(":") or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            got_valid_response = True
                            continue
                        chunk_count += 1
                        try:
                            chunk_obj = json.loads(data_str)
                        except Exception:
                            if chunk_count > 250:
                                break
                            continue
                        if isinstance(chunk_obj, dict):
                            if chunk_obj.get("error"):
                                err = chunk_obj["error"]
                                msg = err.get("message") if isinstance(err, dict) else str(err)
                                return flask.jsonify({"error": msg or "Upstream stream error"}), 502
                            if chunk_obj.get("model"):
                                returned_model = str(chunk_obj["model"])
                            if "choices" in chunk_obj or _extract_delta_text(chunk_obj):
                                got_valid_response = True
                        if chunk_count > 250:
                            break
            except Exception as exc:
                return flask.jsonify({"error": f"Connection failed: {exc}"}), 502

            if not got_valid_response:
                return flask.jsonify({"error": "Endpoint closed connection without returning a valid completion."}), 502

            latency_ms = int((time.monotonic() - t0) * 1000)
            test_token = _make_test_token(app, scope_key, cred_sig)
            return flask.jsonify(
                {
                    "ok": True,
                    "model": returned_model,
                    "latency_ms": latency_ms,
                    "test_token": test_token,
                }
            )

        @app.route("/tailor/ai/answer", methods=["POST"], endpoint="tailor_ai_answer")
        def tailor_ai_answer():
            if not _require_csrf():
                return flask.jsonify({"error": "Missing security header"}), 403

            req_obj = t.cast("SXNG_Request", flask.request)
            user_plugins = getattr(req_obj, "user_plugins", None)
            if user_plugins is not None and self.id not in user_plugins:
                return flask.jsonify({"error": "Quick Answer plugin is disabled in your Preferences."}), 403

            data = flask.request.get_json(silent=True) or {}
            query = str(data.get("query") or "").strip()[:600]
            if not query:
                return flask.jsonify({"error": "Empty query"}), 400
            bypass_cache = bool(data.get("bypass_cache"))

            try:
                endpoint_url, api_key, model, max_results, allow_private, _, cred_sig = _resolve_runtime_credentials(
                    data, require_verified=True
                )
            except ValueError as exc:
                return flask.jsonify({"error": str(exc), "needs_config": True}), 400

            sources = _sanitize_sources(data.get("results"), max_results)
            cache_key = _make_qa_cache_key(query, model, cred_sig)
            if not bypass_cache:
                cached_hit = _lookup_qa_cache(cache_key)
                if cached_hit is not None:
                    cached_model, cached_answer, cached_sources = cached_hit
                    live_sources = _refresh_cached_qa_sources(cached_sources, sources)

                    def _cached_stream() -> t.Iterator[str]:
                        yield _sse_pack(
                            {
                                "type": "meta",
                                "model": cached_model or model,
                                "sources": live_sources,
                                "cached": True,
                            }
                        )
                        yield _sse_pack({"type": "delta", "text": cached_answer})
                        yield _sse_pack({"type": "done", "cached": True})

                    c_resp = flask.Response(
                        flask.stream_with_context(_cached_stream()),
                        mimetype="text/event-stream",
                    )
                    c_resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
                    c_resp.headers["X-Accel-Buffering"] = "no"
                    return c_resp

            messages = _build_messages(query, sources)
            headers = _build_headers(endpoint_url, api_key)
            req_payload = {
                "model": model,
                "messages": messages,
                "stream": True,
            }

            def _stream() -> t.Iterator[str]:
                yield _sse_pack({"type": "meta", "model": model, "sources": sources, "cached": False})
                answer_chunks: list[str] = []
                try:
                    for kind, item in _iter_upstream_events(
                        endpoint_url,
                        req_payload,
                        headers,
                        timeout=REQUEST_TIMEOUT_SECONDS,
                        allow_redirects=allow_private,
                    ):
                        if kind == "error":
                            yield _sse_pack({"type": "error", "error": str(item)})
                            return
                        if kind == "json":
                            raw_bytes = item if isinstance(item, bytes) else str(item).encode("utf-8")
                            try:
                                obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                            except Exception:
                                yield _sse_pack({"type": "error", "error": "Unexpected non-JSON response from endpoint"})
                                return
                            txt = _extract_delta_text(obj) if isinstance(obj, dict) else ""
                            if txt:
                                answer_chunks.append(txt)
                                yield _sse_pack({"type": "delta", "text": txt})
                            full_txt = "".join(answer_chunks).strip()
                            if full_txt:
                                _store_qa_cache(
                                    cache_key,
                                    query=query,
                                    model=model,
                                    answer_md=full_txt,
                                    sources=sources,
                                )
                            yield _sse_pack({"type": "done", "cached": False})
                            return

                        raw_bytes = item if isinstance(item, bytes) else str(item).encode("utf-8")
                        line = raw_bytes.decode("utf-8", errors="replace").strip()
                        if not line or line.startswith(":"):
                            continue
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            continue
                        try:
                            chunk_obj = json.loads(data_str)
                        except Exception:
                            continue
                        if not isinstance(chunk_obj, dict):
                            continue
                        if chunk_obj.get("error"):
                            err = chunk_obj["error"]
                            msg = err.get("message") if isinstance(err, dict) else str(err)
                            yield _sse_pack({"type": "error", "error": msg or "Upstream stream error"})
                            return
                        piece = _extract_delta_text(chunk_obj)
                        if piece:
                            answer_chunks.append(piece)
                            yield _sse_pack({"type": "delta", "text": piece})

                    full_txt = "".join(answer_chunks).strip()
                    if full_txt:
                        _store_qa_cache(
                            cache_key,
                            query=query,
                            model=model,
                            answer_md=full_txt,
                            sources=sources,
                        )
                    yield _sse_pack({"type": "done", "cached": False})
                except Exception as exc:
                    yield _sse_pack({"type": "error", "error": f"Request failed: {exc}"})

            resp = flask.Response(
                flask.stream_with_context(_stream()),
                mimetype="text/event-stream",
            )
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["X-Accel-Buffering"] = "no"
            return resp

        from searx.plugins.tailor.assistant import register_assistant_routes
        from searx.plugins.tailor.proofread import register_proofread_routes

        register_assistant_routes(app, plugin_id=self.id)
        register_proofread_routes(app, plugin_id=self.id)

        return True
