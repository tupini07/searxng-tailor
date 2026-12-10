# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tailor Assistant — multi-turn AI chat with SearXNG web_search tool calling, synced threads, and Quick Answer handoff."""

from contextlib import closing
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import typing as t
from urllib.parse import urlparse

import flask

from searx.plugins.tailor import ai as tailor_ai

if t.TYPE_CHECKING:
    from searx.extended_types import SXNG_Request

DB_PATH = os.environ.get("SEARXNG_TAILOR_ACCOUNTS_DB") or os.environ.get("TAILOR_ACCOUNTS_DB", "/etc/searxng/accounts.db")
ANON_COOKIE = "sxng_asst_anon"
ANON_TTL_SECONDS = 180 * 86400
MAX_TOOL_ROUNDS = 4
MAX_CALLS_PER_ROUND = 4
MAX_HISTORY_MESSAGES = 36
MAX_IMAGES_PER_MESSAGE = 4
MAX_IMAGE_DATA_URL_CHARS = 2_400_000
ASSISTANT_TIMEOUT_SECONDS = 90

_DB_LOCK = threading.Lock()
_DB_READY = False
_LAST_CLEANUP_TS = 0.0

_DATA_IMAGE_RE = re.compile(r"^data:image/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=\s]+$", re.ASCII)

WEB_SEARCH_TOOL: dict[str, t.Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Search the live web via SearXNG for up-to-date facts, documentation, code APIs, "
            "releases, news, or verification. Call this tool one or more times with focused keyword queries."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Concise, focused search engine query.",
                },
                "time_range": {
                    "type": "string",
                    "enum": ["", "day", "week", "month", "year"],
                    "description": "Optional recency filter when searching for recent events or releases.",
                },
            },
            "required": ["query"],
        },
    },
}


@contextlib.contextmanager
def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=6.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _ensure_assistant_db() -> None:
    global _DB_READY
    if _DB_READY and os.path.exists(DB_PATH):
        return
    with _DB_LOCK:
        if _DB_READY and os.path.exists(DB_PATH):
            return
        parent = os.path.dirname(DB_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with _connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS assistant_threads (
                    id TEXT PRIMARY KEY,
                    owner_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    title_manual INTEGER NOT NULL DEFAULT 0,
                    title_derived INTEGER NOT NULL DEFAULT 0,
                    model TEXT NOT NULL DEFAULT '',
                    web_search INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_asst_threads_owner_updated
                    ON assistant_threads(owner_key, updated_at DESC);

                CREATE TABLE IF NOT EXISTS assistant_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    thread_id TEXT NOT NULL REFERENCES assistant_threads(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_asst_messages_thread
                    ON assistant_messages(thread_id, id ASC);
                """
            )
        _DB_READY = True


def _maybe_cleanup_expired_anon() -> None:
    global _LAST_CLEANUP_TS
    now = time.time()
    if now - _LAST_CLEANUP_TS < 3600:
        return
    _LAST_CLEANUP_TS = now
    cutoff = int(now) - ANON_TTL_SECONDS
    try:
        with _connect() as conn:
            conn.execute(
                "DELETE FROM assistant_threads WHERE owner_key LIKE 'anon:%' AND updated_at < ?",
                (cutoff,),
            )
    except Exception:
        pass


def _resolve_owner_key(app: "flask.Flask", *, create_anon: bool) -> tuple[str, str | None]:
    """Return (owner_key, new_anon_cookie_value_or_none)."""
    user = getattr(flask.g, "tailor_user", None) if flask.has_request_context() else None
    if user is not None:
        return f"user:{int(user['id'])}", None

    has_accounts = "tailor_account_status" in app.view_functions
    if not has_accounts:
        return "inst:0", None

    raw_tok = (flask.request.cookies.get(ANON_COOKIE) or "").strip()
    if len(raw_tok) >= 20:
        digest = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()[:32]
        return f"anon:{digest}", None

    if not create_anon:
        return "", None

    new_tok = secrets.token_urlsafe(24)
    digest = hashlib.sha256(new_tok.encode("utf-8")).hexdigest()[:32]
    return f"anon:{digest}", new_tok


def _attach_anon_cookie(resp: flask.Response, new_tok: str | None) -> flask.Response:
    if new_tok:
        resp.set_cookie(
            ANON_COOKIE,
            new_tok,
            max_age=ANON_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            path="/",
        )
    return resp


def _fallback_title(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return "New chat"
    if len(cleaned) <= 52:
        return cleaned
    cut = cleaned[:52].rsplit(" ", 1)[0]
    return (cut or cleaned[:52]).rstrip(".,;:!?-") + "…"


def _clean_derived_title(raw: str) -> str:
    line = (raw or "").strip().splitlines()[0] if (raw or "").strip() else ""
    line = re.sub(r"^(?:title\s*:\s*|#+\s*|\*+)", "", line, flags=re.IGNORECASE).strip()
    line = re.sub(r"[*`]+", "", line)
    line = line.strip("\"'`“”‘’*# ")
    line = re.sub(r"[.!;:,]+$", "", line).strip()
    line = re.sub(r"\s+", " ", line)
    if len(line) > 72:
        line = (line[:72].rsplit(" ", 1)[0] or line[:72]).strip()
    return line


def _sanitize_images(raw_images: t.Any) -> list[str]:
    if not isinstance(raw_images, list):
        return []
    out: list[str] = []
    for item in raw_images[:MAX_IMAGES_PER_MESSAGE]:
        if not isinstance(item, str):
            continue
        s = re.sub(r"\s+", "", item.strip())
        if len(s) <= MAX_IMAGE_DATA_URL_CHARS and _DATA_IMAGE_RE.match(s):
            out.append(s)
    return out


def _serialize_thread_row(row: sqlite3.Row) -> dict[str, t.Any]:
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "title_manual": bool(row["title_manual"]),
        "title_derived": bool(row["title_derived"]),
        "model": str(row["model"] or ""),
        "web_search": bool(row["web_search"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _serialize_message_row(row: sqlite3.Row) -> dict[str, t.Any]:
    try:
        meta = json.loads(row["meta_json"] or "{}")
        if not isinstance(meta, dict):
            meta = {}
    except Exception:
        meta = {}
    images = meta.get("images") if isinstance(meta.get("images"), list) else []
    sources = meta.get("sources") if isinstance(meta.get("sources"), list) else []
    steps = meta.get("steps") if isinstance(meta.get("steps"), list) else []
    return {
        "id": int(row["id"]),
        "thread_id": str(row["thread_id"]),
        "role": str(row["role"]),
        "content": str(row["content"] or ""),
        "model": str(row["model"] or ""),
        "images": images,
        "sources": sources,
        "trace": steps,
        "from_quick_answer": bool(meta.get("from_quick_answer")),
        "meta": meta,
        "created_at": int(row["created_at"]),
    }


def _run_searxng_search(
    req_obj: "SXNG_Request",
    query: str,
    *,
    time_range: str = "",
    limit: int = 8,
) -> list[dict[str, str]]:
    """Run an internal SearXNG metasearch respecting user preferences and Tailor domain rules."""
    from searx import favicons, webadapter
    from searx.plugins.tailor import domains as tailor_domains
    from searx.search import SearchWithPlugins

    q_clean = re.sub(r"\s+", " ", (query or "").strip())[:300]
    if not q_clean:
        return []

    form_dict: dict[str, str] = {"q": q_clean, "category_general": "1"}
    if time_range in ("day", "week", "month", "year"):
        form_dict["time_range"] = time_range

    rules, _ = tailor_domains._effective_rules()
    blocked_set = rules["blocked"]
    boosted_set = rules["boosted"]
    lowered_set = rules["lowered"]

    try:
        search_query, _, _, _, _ = webadapter.get_search_query_from_webapp(req_obj.preferences, form_dict)
        user_plugins = list(getattr(req_obj, "user_plugins", None) or [])
        search_obj = SearchWithPlugins(search_query, req_obj, user_plugins)
        rc = search_obj.search()
        ordered = rc.get_ordered_results()
        infoboxes = list(getattr(rc, "infoboxes", None) or [])
    except Exception:
        return []

    def _safe_favicon(netloc: str) -> str:
        if not netloc:
            return ""
        try:
            return str(favicons.favicon_url(netloc) or "")
        except Exception:
            return ""

    boosted_items: list[dict[str, str]] = []
    normal_items: list[dict[str, str]] = []
    lowered_items: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for ib in infoboxes:
        if not isinstance(ib, dict):
            continue
        ib_copy = dict(ib)
        if not tailor_domains._filter_infobox(ib_copy, blocked_set):
            continue
        ib_title = str(ib_copy.get("infobox") or "").strip()
        ib_content = str(ib_copy.get("content") or "").strip()
        ib_url = ""
        for u_entry in ib_copy.get("urls") or []:
            if isinstance(u_entry, dict) and str(u_entry.get("url") or "").startswith(("http://", "https://")):
                ib_url = str(u_entry["url"]).strip()
                break
        if not ib_url and str(ib_copy.get("id") or "").startswith(("http://", "https://")):
            ib_url = str(ib_copy["id"]).strip()
        if ib_title and ib_content and ib_url and ib_url not in seen_urls:
            parsed_ib = urlparse(ib_url)
            host_ib = tailor_domains._norm_host(parsed_ib.netloc)
            if not tailor_domains._matches(host_ib, blocked_set):
                seen_urls.add(ib_url)
                normal_items.append(
                    {
                        "title": ib_title[:220],
                        "url": ib_url[:1000],
                        "domain": host_ib[:120],
                        "snippet": re.sub(r"\s+", " ", ib_content)[:600],
                        "published": "",
                        "favicon": _safe_favicon(parsed_ib.netloc),
                    }
                )

    for res in ordered:
        raw_url = str(getattr(res, "url", "") or "").strip()
        title = str(getattr(res, "title", "") or "").strip()
        is_goto = raw_url.startswith("/tailor/goto?")
        if (not raw_url.startswith(("http://", "https://")) and not is_goto) or not title or raw_url in seen_urls:
            continue
        parsed = getattr(res, "parsed_url", None) or urlparse(raw_url)
        host = tailor_domains._norm_host(parsed.netloc)
        if not host or tailor_domains._matches(host, blocked_set):
            continue
        seen_urls.add(raw_url)

        raw_snippet = str(getattr(res, "content", "") or "").strip()
        snippet = re.sub(r"\s+", " ", raw_snippet)[:600]
        pub = ""
        pub_dt = getattr(res, "publishedDate", None)
        if pub_dt is not None:
            try:
                pub = pub_dt.strftime("%Y-%m-%d")
            except Exception:
                pub = str(getattr(res, "pubdate", "") or "")[:40]
        elif getattr(res, "pubdate", None):
            pub = str(getattr(res, "pubdate", ""))[:40]

        entry = {
            "title": title[:220],
            "url": raw_url[:2048],
            "display_url": (parsed.geturl() if is_goto and parsed.netloc else raw_url)[:500],
            "domain": host[:120],
            "snippet": snippet,
            "published": pub,
            "favicon": _safe_favicon(parsed.netloc),
        }
        if tailor_domains._matches(host, boosted_set):
            boosted_items.append(entry)
        elif tailor_domains._matches(host, lowered_set):
            lowered_items.append(entry)
        else:
            normal_items.append(entry)

        if len(boosted_items) + len(normal_items) >= limit + 4:
            break

    merged = (boosted_items + normal_items + lowered_items)[:limit]
    return merged


def _extract_reasoning_delta(obj: dict[str, t.Any]) -> str:
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    delta = first.get("delta")
    if isinstance(delta, dict):
        for key in ("reasoning_content", "reasoning"):
            val = delta.get(key)
            if isinstance(val, str) and val:
                return val
    msg = first.get("message")
    if isinstance(msg, dict):
        for key in ("reasoning_content", "reasoning"):
            val = msg.get(key)
            if isinstance(val, str) and val:
                return val
    return ""


def _iter_completion_round(
    endpoint_url: str,
    payload: dict[str, t.Any],
    headers: dict[str, str],
    *,
    timeout: int,
    allow_redirects: bool,
) -> t.Iterator[tuple[str, t.Any]]:
    """Stream one completion round to natural EOF, yielding ('reasoning'|'delta'|'tool_calls'|'error', value)."""
    tc_acc: dict[int, dict[str, str]] = {}
    gen = tailor_ai._iter_upstream_events(
        endpoint_url,
        payload,
        headers,
        timeout=timeout,
        allow_redirects=allow_redirects,
    )
    with closing(gen) as events:
        for kind, item in events:
            if kind == "error":
                yield ("error", str(item))
                return
            raw_bytes = item if isinstance(item, bytes) else str(item).encode("utf-8")
            if kind == "json":
                try:
                    obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                except Exception:
                    yield ("error", "Unexpected non-JSON response from endpoint")
                    return
                if not isinstance(obj, dict):
                    yield ("error", "Invalid JSON response from endpoint")
                    return
                if obj.get("error"):
                    yield ("error", tailor_ai._extract_upstream_error(raw_bytes, 502))
                    return
                r_txt = _extract_reasoning_delta(obj)
                if r_txt:
                    yield ("reasoning", r_txt)
                c_txt = tailor_ai._extract_delta_text(obj)
                if c_txt:
                    yield ("delta", c_txt)
                choices = obj.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    raw_tcs = msg.get("tool_calls") if isinstance(msg, dict) else None
                    if isinstance(raw_tcs, list) and raw_tcs:
                        parsed_tcs = []
                        for idx, tc in enumerate(raw_tcs):
                            if not isinstance(tc, dict):
                                continue
                            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                            parsed_tcs.append(
                                {
                                    "id": str(tc.get("id") or f"call_{idx}"),
                                    "name": str(fn.get("name") or ""),
                                    "arguments": str(fn.get("arguments") or "{}"),
                                }
                            )
                        if parsed_tcs:
                            yield ("tool_calls", parsed_tcs)
                return

            line = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":") or not line.startswith("data:"):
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
                msg_str = err.get("message") if isinstance(err, dict) else str(err)
                yield ("error", msg_str or "Upstream stream error")
                return

            r_piece = _extract_reasoning_delta(chunk_obj)
            if r_piece:
                yield ("reasoning", r_piece)
            c_piece = tailor_ai._extract_delta_text(chunk_obj)
            if c_piece:
                yield ("delta", c_piece)

            choices = chunk_obj.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                delta = choices[0].get("delta")
                if isinstance(delta, dict):
                    tcs = delta.get("tool_calls")
                    if isinstance(tcs, list):
                        for tc in tcs:
                            if not isinstance(tc, dict):
                                continue
                            try:
                                idx = int(tc.get("index", 0))
                            except (TypeError, ValueError):
                                idx = 0
                            slot = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                            if tc.get("id"):
                                slot["id"] = str(tc["id"])
                            fn = tc.get("function")
                            if isinstance(fn, dict):
                                if fn.get("name"):
                                    fn_name_part = str(fn["name"])
                                    if not slot["name"]:
                                        slot["name"] = fn_name_part
                                    elif fn_name_part != slot["name"]:
                                        slot["name"] += fn_name_part
                                if fn.get("arguments"):
                                    slot["arguments"] += str(fn["arguments"])
                    elif isinstance(delta.get("function_call"), dict):
                        fn = delta["function_call"]
                        slot = tc_acc.setdefault(0, {"id": "call_0", "name": "", "arguments": ""})
                        if fn.get("name"):
                            slot["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["arguments"] += str(fn["arguments"])

    if tc_acc:
        ordered_tcs = []
        for idx in sorted(tc_acc):
            slot = tc_acc[idx]
            if slot["name"]:
                ordered_tcs.append(
                    {
                        "id": slot["id"] or f"call_{idx}",
                        "name": slot["name"],
                        "arguments": slot["arguments"] or "{}",
                    }
                )
        if ordered_tcs:
            yield ("tool_calls", ordered_tcs)


def _derive_title_with_qa_model(
    endpoint_url: str,
    api_key: str,
    qa_model: str,
    user_prompt: str,
    assistant_reply: str,
    *,
    allow_redirects: bool,
) -> str:
    """Derive a concise 3-6 word session title using the configured Quick Answer model."""
    u_snip = re.sub(r"\s+", " ", (user_prompt or "").strip())[:360]
    a_snip = re.sub(r"\s+", " ", (assistant_reply or "").strip())[:420]
    if not u_snip:
        return ""
    prompt = (
        "Reply with ONLY a concise, specific 3 to 6 word title (Title Case, no quotes, no trailing period) "
        f"for this conversation.\n\nUser: {u_snip}\nAssistant: {a_snip}"
    )
    headers = tailor_ai._build_headers(endpoint_url, api_key)
    buf: list[str] = []
    try:
        for ev_kind, ev_val in _iter_completion_round(
            endpoint_url,
            {
                "model": qa_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": True,
            },
            headers,
            timeout=14,
            allow_redirects=allow_redirects,
        ):
            if ev_kind == "delta" and isinstance(ev_val, str):
                buf.append(ev_val)
            elif ev_kind == "error":
                return ""
    except Exception:
        return ""
    return _clean_derived_title("".join(buf))


def _build_assistant_llm_messages(
    history: list[dict[str, t.Any]],
    *,
    web_search_enabled: bool,
) -> list[dict[str, t.Any]]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if web_search_enabled:
        sys_prompt = (
            f"You are Assistant, a knowledgeable, direct, and accurate AI research & coding partner. Today's date (UTC) is {today}.\n"
            "You have access to the `web_search` tool powered by SearXNG.\n"
            "Guidelines:\n"
            "- Call `web_search` whenever up-to-date facts, documentation, APIs, prices, releases, or source verification would improve accuracy. You may issue multiple focused search queries.\n"
            "- For pure coding, math, creative writing, or follow-up questions already answered by prior context, answer directly without unnecessary searches.\n"
            "- When using information from search results, cite sources inline using ONLY their bracketed reference numbers like [1] or [1][2] (do not write raw URLs or named Markdown links for search citations). Never fabricate URLs or citation numbers.\n"
            "- Format code in fenced Markdown blocks with language tags (e.g. ```python)."
        )
    else:
        sys_prompt = (
            f"You are Assistant, a knowledgeable, direct, and accurate AI partner. Today's date (UTC) is {today}.\n"
            "Web search is turned off for this message—answer clearly from conversation context and your knowledge, "
            "and note briefly if live web verification would be needed. Format code in fenced Markdown blocks with language tags."
        )

    out: list[dict[str, t.Any]] = [{"role": "system", "content": sys_prompt}]
    trimmed = history[-MAX_HISTORY_MESSAGES:]
    for msg in trimmed:
        role = msg["role"]
        content = msg["content"]
        meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else {}
        if role == "user":
            images = meta.get("images") if isinstance(meta.get("images"), list) else []
            if images:
                parts: list[dict[str, t.Any]] = []
                if content:
                    parts.append({"type": "text", "text": content})
                for img_url in images[:MAX_IMAGES_PER_MESSAGE]:
                    if isinstance(img_url, str) and img_url.startswith("data:image/"):
                        parts.append({"type": "image_url", "image_url": {"url": img_url}})
                out.append({"role": "user", "content": parts or content})
            else:
                out.append({"role": "user", "content": content})
        elif role == "assistant":
            sources = meta.get("sources") if isinstance(meta.get("sources"), list) else []
            if sources:
                ref_lines = []
                for idx, s in enumerate(sources[:12], start=1):
                    if not isinstance(s, dict) or not s.get("url"):
                        continue
                    clean_u = _clean_source_url_for_llm(s)
                    ref_lines.append(
                        f"[{idx}] {s.get('title', '')} ({clean_u})" if clean_u else f"[{idx}] {s.get('title', '')}"
                    )
                if ref_lines:
                    content = f"{content}\n\n[References cited above:\n" + "\n".join(ref_lines) + "]"
            out.append({"role": "assistant", "content": content})
    return out


def _clean_source_url_for_llm(src: dict[str, t.Any]) -> str:
    disp = str(src.get("display_url") or "").strip()
    if disp.startswith(("http://", "https://")) and "/tailor/goto?" not in disp:
        return disp
    raw = str(src.get("url") or "").strip()
    if raw.startswith(("http://", "https://")) and "/tailor/goto?" not in raw:
        return raw
    dom = str(src.get("domain") or "").strip()
    return f"https://{dom}/" if dom else ""


_CITE_INDEX_RE = re.compile(r"\[(\d{1,2})\]")


def _extract_priority_goto_urls(
    answer_text: str,
    sources: list[dict[str, t.Any]],
    *,
    max_resolve: int = 5,
) -> list[str]:
    if not sources:
        return []
    cited_indices: list[int] = []
    seen_idx: set[int] = set()
    for m in _CITE_INDEX_RE.finditer(answer_text or ""):
        idx = int(m.group(1))
        if 1 <= idx <= len(sources) and idx not in seen_idx:
            seen_idx.add(idx)
            cited_indices.append(idx)
    if not cited_indices:
        cited_indices = list(range(1, min(3, len(sources)) + 1))

    targets: list[str] = []
    seen_urls: set[str] = set()
    for idx in cited_indices:
        u = str(sources[idx - 1].get("url") or "").strip()
        if "/tailor/goto?" in u and u not in seen_urls:
            seen_urls.add(u)
            targets.append(u)
            if len(targets) >= max_resolve:
                break
    return targets


def _uncloak_message_sources_sync(
    msg_id: int,
    answer_text: str,
    sources: list[dict[str, t.Any]],
    *,
    max_resolve: int = 5,
    pause_seconds: float = 0.2,
) -> int:
    targets = _extract_priority_goto_urls(answer_text, sources, max_resolve=max_resolve)
    if not targets:
        return 0
    try:
        from searx.plugins.tailor import browser_search as tailor_browser_search
    except ImportError:  # pragma: no cover
        import tailor.browser_search as tailor_browser_search  # type: ignore[no-redef]

    resolved_map: dict[str, str] = {}
    for i, goto_url in enumerate(targets):
        if i > 0 and pause_seconds > 0:
            time.sleep(pause_seconds)
        real_url = tailor_browser_search.resolve_goto_url(goto_url)
        if real_url:
            resolved_map[goto_url] = real_url

    if not resolved_map:
        return 0

    with contextlib.suppress(Exception):
        with _connect() as conn:
            row = conn.execute(
                "SELECT meta_json FROM assistant_messages WHERE id = ?",
                (msg_id,),
            ).fetchone()
            if not row:
                return 0
            meta = json.loads(row["meta_json"] or "{}")
            if not isinstance(meta, dict):
                return 0
            changed = False
            for src in meta.get("sources") or []:
                if isinstance(src, dict):
                    cur_u = str(src.get("url") or "")
                    if cur_u in resolved_map:
                        src["url"] = resolved_map[cur_u]
                        src["display_url"] = resolved_map[cur_u][:500]
                        changed = True
            for step in meta.get("steps") or []:
                if isinstance(step, dict):
                    for res in step.get("results") or []:
                        if isinstance(res, dict):
                            cur_u = str(res.get("url") or "")
                            if cur_u in resolved_map:
                                res["url"] = resolved_map[cur_u]
                                res["display_url"] = resolved_map[cur_u][:500]
                                changed = True
            if changed:
                conn.execute(
                    "UPDATE assistant_messages SET meta_json = ? WHERE id = ?",
                    (json.dumps(meta), msg_id),
                )
    return len(resolved_map)


def _schedule_uncloak_assistant_message(
    msg_id: int,
    answer_text: str,
    sources: list[dict[str, t.Any]],
) -> None:
    if not msg_id or not any("/tailor/goto?" in str(s.get("url") or "") for s in (sources or []) if isinstance(s, dict)):
        return
    snap = [dict(s) for s in sources if isinstance(s, dict)]
    threading.Thread(
        target=_uncloak_message_sources_sync,
        args=(msg_id, answer_text, snap),
        daemon=True,
    ).start()


def _format_tool_results_for_llm(
    query: str,
    step_results: list[dict[str, t.Any]],
) -> str:
    if not step_results:
        return f"No web search results found for query: {query!r}. Try a broader or alternative query if needed."
    blocks = []
    for item in step_results:
        idx = item.get("cite_index", "")
        prefix = f"[{idx}] " if idx else ""
        shown_url = item.get("display_url") or item["url"]
        line = f"{prefix}{item['title']}\nURL: {shown_url}"
        if item.get("published"):
            line += f"\nPublished: {item['published']}"
        if item.get("snippet"):
            line += f"\nSnippet: {item['snippet']}"
        blocks.append(line)
    return f"Search results for {query!r}:\n\n" + "\n\n".join(blocks)


def register_assistant_routes(app: "flask.Flask", *, plugin_id: str) -> None:
    if "tailor_assistant_page" in app.view_functions:
        return

    _ensure_assistant_db()

    @app.route("/assistant", methods=["GET"], endpoint="tailor_assistant_page")
    def tailor_assistant_page():
        from searx import webapp
        from searx.extended_types import sxng_request

        cur_theme = "tailor"
        if hasattr(sxng_request, "preferences"):
            pref_theme = str(sxng_request.preferences.get_value("theme") or "tailor")
            if pref_theme in ("tailor", "catppuccin"):
                cur_theme = pref_theme
        initial_thread = (flask.request.args.get("thread") or "").strip()[:64]
        return webapp.render(
            "assistant.html",
            theme=cur_theme,
            tailor_assistant_page=True,
            assistant_initial_thread=initial_thread,
        )

    @app.route("/tailor/assistant/threads", methods=["GET"], endpoint="tailor_assistant_threads_list")
    def tailor_assistant_threads_list():
        _ensure_assistant_db()
        owner_key, _ = _resolve_owner_key(app, create_anon=False)
        if not owner_key:
            resp = flask.jsonify({"threads": []})
            resp.headers["Cache-Control"] = "no-store"
            return resp

        q = (flask.request.args.get("q") or "").strip()
        with _connect() as conn:
            if q:
                like_pat = f"%{q}%"
                rows = conn.execute(
                    """
                    SELECT DISTINCT t.*
                    FROM assistant_threads t
                    LEFT JOIN assistant_messages m ON m.thread_id = t.id
                    WHERE t.owner_key = ?
                      AND (t.title LIKE ? COLLATE NOCASE OR m.content LIKE ? COLLATE NOCASE)
                    ORDER BY t.updated_at DESC
                    LIMIT 100
                    """,
                    (owner_key, like_pat, like_pat),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM assistant_threads
                    WHERE owner_key = ?
                    ORDER BY updated_at DESC
                    LIMIT 100
                    """,
                    (owner_key,),
                ).fetchall()

        resp = flask.jsonify({"threads": [_serialize_thread_row(r) for r in rows]})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/tailor/assistant/threads", methods=["POST"], endpoint="tailor_assistant_threads_create")
    def tailor_assistant_threads_create():
        if not tailor_ai._require_csrf():
            return flask.jsonify({"error": "Missing security header"}), 403
        _ensure_assistant_db()
        _maybe_cleanup_expired_anon()

        owner_key, new_anon = _resolve_owner_key(app, create_anon=True)
        data = flask.request.get_json(silent=True) or {}
        seed = data.get("seed") if isinstance(data.get("seed"), dict) else None

        seed_query = str(seed.get("query") or "").strip()[:1000] if seed else ""
        seed_answer = str(seed.get("answer") or "").strip()[:30000] if seed else ""
        seed_model = str(seed.get("answer_model") or seed.get("model") or "").strip()[:128] if seed else ""
        seed_sources = tailor_ai._sanitize_sources(seed.get("sources"), 12) if seed else []
        seeded_asst_id = 0

        raw_title = str(data.get("title") or "").strip()[:80]
        title_manual = 1 if raw_title else 0
        initial_title = raw_title or _fallback_title(seed_query or "New chat")
        model = str(data.get("model") or "").strip()[:128]
        web_search = 1 if bool(data.get("web_search", True)) else 0
        now = int(time.time())
        thread_id = secrets.token_urlsafe(10)

        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO assistant_threads (id, owner_key, title, title_manual, title_derived, model, web_search, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (thread_id, owner_key, initial_title, title_manual, model, web_search, now, now),
            )
            if seed_query and seed_answer:
                conn.execute(
                    """
                    INSERT INTO assistant_messages (thread_id, role, content, model, meta_json, created_at)
                    VALUES (?, 'user', ?, '', ?, ?)
                    """,
                    (thread_id, seed_query, json.dumps({"from_quick_answer": True}), now),
                )
                numbered_sources = [
                    {**src, "cite_index": idx} for idx, src in enumerate(seed_sources, start=1)
                ]
                asst_meta = {
                    "from_quick_answer": True,
                    "sources": seed_sources,
                    "steps": (
                        [
                            {
                                "type": "search",
                                "query": seed_query,
                                "time_range": "",
                                "results": numbered_sources,
                            }
                        ]
                        if numbered_sources
                        else []
                    ),
                }
                cur_seed = conn.execute(
                    """
                    INSERT INTO assistant_messages (thread_id, role, content, model, meta_json, created_at)
                    VALUES (?, 'assistant', ?, ?, ?, ?)
                    """,
                    (thread_id, seed_answer, seed_model or model, json.dumps(asst_meta), now),
                )
                seeded_asst_id = int(cur_seed.lastrowid or 0)

            t_row = conn.execute("SELECT * FROM assistant_threads WHERE id = ?", (thread_id,)).fetchone()
            m_rows = conn.execute(
                "SELECT * FROM assistant_messages WHERE thread_id = ? ORDER BY id ASC",
                (thread_id,),
            ).fetchall()

        if seeded_asst_id and seed_sources:
            _schedule_uncloak_assistant_message(seeded_asst_id, seed_answer, seed_sources)

        resp = flask.jsonify(
            {
                "ok": True,
                "thread": _serialize_thread_row(t_row),
                "messages": [_serialize_message_row(r) for r in m_rows],
            }
        )
        resp.headers["Cache-Control"] = "no-store"
        return _attach_anon_cookie(resp, new_anon)

    @app.route("/tailor/assistant/threads/<thread_id>", methods=["GET"], endpoint="tailor_assistant_thread_get")
    def tailor_assistant_thread_get(thread_id: str):
        _ensure_assistant_db()
        owner_key, _ = _resolve_owner_key(app, create_anon=False)
        if not owner_key:
            return flask.jsonify({"error": "Thread not found"}), 404
        with _connect() as conn:
            t_row = conn.execute(
                "SELECT * FROM assistant_threads WHERE id = ? AND owner_key = ?",
                (thread_id, owner_key),
            ).fetchone()
            if not t_row:
                return flask.jsonify({"error": "Thread not found"}), 404
            m_rows = conn.execute(
                "SELECT * FROM assistant_messages WHERE thread_id = ? ORDER BY id ASC",
                (thread_id,),
            ).fetchall()
        resp = flask.jsonify(
            {
                "thread": _serialize_thread_row(t_row),
                "messages": [_serialize_message_row(r) for r in m_rows],
            }
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/tailor/assistant/threads/<thread_id>", methods=["PATCH"], endpoint="tailor_assistant_thread_patch")
    def tailor_assistant_thread_patch(thread_id: str):
        if not tailor_ai._require_csrf():
            return flask.jsonify({"error": "Missing security header"}), 403
        _ensure_assistant_db()
        owner_key, _ = _resolve_owner_key(app, create_anon=False)
        if not owner_key:
            return flask.jsonify({"error": "Thread not found"}), 404

        data = flask.request.get_json(silent=True) or {}
        with _connect() as conn:
            t_row = conn.execute(
                "SELECT * FROM assistant_threads WHERE id = ? AND owner_key = ?",
                (thread_id, owner_key),
            ).fetchone()
            if not t_row:
                return flask.jsonify({"error": "Thread not found"}), 404

            next_title = str(t_row["title"])
            next_manual = int(t_row["title_manual"])
            next_model = str(t_row["model"] or "")
            next_ws = int(t_row["web_search"])

            if "title" in data:
                cand = re.sub(r"\s+", " ", str(data.get("title") or "").strip())[:80]
                if cand:
                    next_title = cand
                    next_manual = 1
            if "model" in data:
                next_model = str(data.get("model") or "").strip()[:128]
            if "web_search" in data:
                next_ws = 1 if bool(data.get("web_search")) else 0

            conn.execute(
                """
                UPDATE assistant_threads
                SET title = ?, title_manual = ?, model = ?, web_search = ?
                WHERE id = ? AND owner_key = ?
                """,
                (next_title, next_manual, next_model, next_ws, thread_id, owner_key),
            )
            updated_row = conn.execute("SELECT * FROM assistant_threads WHERE id = ?", (thread_id,)).fetchone()

        resp = flask.jsonify({"ok": True, "thread": _serialize_thread_row(updated_row)})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/tailor/assistant/threads/<thread_id>", methods=["DELETE"], endpoint="tailor_assistant_thread_delete")
    def tailor_assistant_thread_delete(thread_id: str):
        if not tailor_ai._require_csrf():
            return flask.jsonify({"error": "Missing security header"}), 403
        _ensure_assistant_db()
        owner_key, _ = _resolve_owner_key(app, create_anon=False)
        if not owner_key:
            return flask.jsonify({"ok": True})
        with _connect() as conn:
            conn.execute(
                "DELETE FROM assistant_threads WHERE id = ? AND owner_key = ?",
                (thread_id, owner_key),
            )
        resp = flask.jsonify({"ok": True})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route(
        "/tailor/assistant/threads/<thread_id>/autotitle",
        methods=["POST"],
        endpoint="tailor_assistant_thread_autotitle",
    )
    def tailor_assistant_thread_autotitle(thread_id: str):
        if not tailor_ai._require_csrf():
            return flask.jsonify({"error": "Missing security header"}), 403
        _ensure_assistant_db()
        owner_key, _ = _resolve_owner_key(app, create_anon=False)
        if not owner_key:
            return flask.jsonify({"error": "Thread not found"}), 404

        data = flask.request.get_json(silent=True) or {}
        try:
            rt = tailor_ai.resolve_runtime_ai(app, data, require_verified=True)
        except ValueError as exc:
            return flask.jsonify({"error": str(exc)}), 400

        with _connect() as conn:
            t_row = conn.execute(
                "SELECT * FROM assistant_threads WHERE id = ? AND owner_key = ?",
                (thread_id, owner_key),
            ).fetchone()
            if not t_row:
                return flask.jsonify({"error": "Thread not found"}), 404
            if t_row["title_manual"] or t_row["title_derived"]:
                return flask.jsonify({"ok": True, "thread": _serialize_thread_row(t_row)})
            msgs = conn.execute(
                "SELECT role, content FROM assistant_messages WHERE thread_id = ? ORDER BY id ASC LIMIT 4",
                (thread_id,),
            ).fetchall()

        first_u = next((str(m["content"]) for m in msgs if m["role"] == "user"), "")
        first_a = next((str(m["content"]) for m in msgs if m["role"] == "assistant"), "")
        derived = _derive_title_with_qa_model(
            rt["endpoint_url"],
            rt["api_key"],
            rt["qa_model"],
            first_u,
            first_a,
            allow_redirects=rt["allow_private"],
        )
        with _connect() as conn:
            if derived:
                conn.execute(
                    "UPDATE assistant_threads SET title = ?, title_derived = 1 WHERE id = ? AND owner_key = ? AND title_manual = 0",
                    (derived, thread_id, owner_key),
                )
            else:
                conn.execute(
                    "UPDATE assistant_threads SET title_derived = 1 WHERE id = ? AND owner_key = ?",
                    (thread_id, owner_key),
                )
            updated_row = conn.execute("SELECT * FROM assistant_threads WHERE id = ?", (thread_id,)).fetchone()
        serialized_thread = _serialize_thread_row(updated_row)
        resp = flask.jsonify({"ok": True, "title": serialized_thread["title"], "thread": serialized_thread})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/tailor/assistant/chat", methods=["POST"], endpoint="tailor_assistant_chat")
    def tailor_assistant_chat():
        if not tailor_ai._require_csrf():
            return flask.jsonify({"error": "Missing security header"}), 403

        req_obj = t.cast("SXNG_Request", flask.request)
        user_plugins = getattr(req_obj, "user_plugins", None)
        if user_plugins is not None and plugin_id not in user_plugins:
            return flask.jsonify({"error": "Tailor AI plugin is disabled in your Preferences."}), 403

        data = flask.request.get_json(silent=True) or {}
        try:
            rt = tailor_ai.resolve_runtime_ai(app, data, require_verified=True)
        except ValueError as exc:
            return flask.jsonify({"error": str(exc), "needs_config": True}), 400

        _ensure_assistant_db()
        _maybe_cleanup_expired_anon()
        owner_key, new_anon = _resolve_owner_key(app, create_anon=True)

        requested_thread_id = str(data.get("thread_id") or "").strip()
        regenerate = bool(data.get("regenerate"))
        user_text = str(data.get("message") or data.get("content") or "").strip()[:32000]
        images = _sanitize_images(data.get("images"))
        web_search_on = bool(data.get("web_search", True))
        requested_model = str(data.get("model") or "").strip()[:128]
        active_model = requested_model or rt["assistant_model"] or rt["qa_model"]

        if not regenerate and not user_text and not images:
            return flask.jsonify({"error": "Enter a message or attach an image."}), 400

        now = int(time.time())
        with _connect() as conn:
            if requested_thread_id:
                t_row = conn.execute(
                    "SELECT * FROM assistant_threads WHERE id = ? AND owner_key = ?",
                    (requested_thread_id, owner_key),
                ).fetchone()
                if not t_row:
                    return flask.jsonify({"error": "Thread not found"}), 404
                thread_id = str(t_row["id"])
                conn.execute(
                    "UPDATE assistant_threads SET model = ?, web_search = ?, updated_at = ? WHERE id = ?",
                    (active_model, 1 if web_search_on else 0, now, thread_id),
                )
            else:
                thread_id = secrets.token_urlsafe(10)
                init_title = _fallback_title(user_text or "Image conversation")
                conn.execute(
                    """
                    INSERT INTO assistant_threads (id, owner_key, title, title_manual, title_derived, model, web_search, created_at, updated_at)
                    VALUES (?, ?, ?, 0, 0, ?, ?, ?, ?)
                    """,
                    (thread_id, owner_key, init_title, active_model, 1 if web_search_on else 0, now, now),
                )

            if regenerate:
                last_msg = conn.execute(
                    "SELECT id, role FROM assistant_messages WHERE thread_id = ? ORDER BY id DESC LIMIT 1",
                    (thread_id,),
                ).fetchone()
                if last_msg and last_msg["role"] == "assistant":
                    conn.execute("DELETE FROM assistant_messages WHERE id = ?", (int(last_msg["id"]),))
                user_msg_id = None
            else:
                u_meta: dict[str, t.Any] = {}
                if images:
                    u_meta["images"] = images
                cur = conn.execute(
                    """
                    INSERT INTO assistant_messages (thread_id, role, content, model, meta_json, created_at)
                    VALUES (?, 'user', ?, '', ?, ?)
                    """,
                    (thread_id, user_text, json.dumps(u_meta), now),
                )
                user_msg_id = int(cur.lastrowid)

            t_row = conn.execute("SELECT * FROM assistant_threads WHERE id = ?", (thread_id,)).fetchone()
            m_rows = conn.execute(
                "SELECT * FROM assistant_messages WHERE thread_id = ? ORDER BY id ASC",
                (thread_id,),
            ).fetchall()

        thread_dict = _serialize_thread_row(t_row)
        history_msgs = [_serialize_message_row(r) for r in m_rows]
        if not any(m["role"] == "user" for m in history_msgs):
            return flask.jsonify({"error": "No user message in thread to answer."}), 400

        last_user_text = next((m["content"] for m in reversed(history_msgs) if m["role"] == "user"), "")
        llm_messages = _build_assistant_llm_messages(history_msgs, web_search_enabled=web_search_on)
        headers = tailor_ai._build_headers(rt["endpoint_url"], rt["api_key"])

        def _stream() -> t.Iterator[str]:
            yield tailor_ai._sse_pack(
                {
                    "type": "thread",
                    "thread": thread_dict,
                    "user_message_id": user_msg_id,
                    "model": active_model,
                }
            )

            full_answer_parts: list[str] = []
            steps_meta: list[dict[str, t.Any]] = []
            turn_sources: list[dict[str, str]] = []
            source_index_by_url: dict[str, int] = {}
            tools_enabled = web_search_on

            def _register_sources(raw_items: list[dict[str, str]]) -> list[dict[str, t.Any]]:
                enriched: list[dict[str, t.Any]] = []
                for item in raw_items:
                    u = item["url"]
                    if u not in source_index_by_url:
                        turn_sources.append(item)
                        source_index_by_url[u] = len(turn_sources)
                    enriched.append({**item, "cite_index": source_index_by_url[u]})
                return enriched

            try:
                for round_idx in range(MAX_TOOL_ROUNDS + 1):
                    use_tools = tools_enabled and (round_idx < MAX_TOOL_ROUNDS)
                    payload: dict[str, t.Any] = {
                        "model": active_model,
                        "messages": llm_messages,
                        "stream": True,
                    }
                    if use_tools:
                        payload["tools"] = [WEB_SEARCH_TOOL]

                    round_text_parts: list[str] = []
                    round_reason_parts: list[str] = []
                    round_tool_calls: list[dict[str, str]] = []
                    round_error: str | None = None

                    for ev_kind, ev_val in _iter_completion_round(
                        rt["endpoint_url"],
                        payload,
                        headers,
                        timeout=ASSISTANT_TIMEOUT_SECONDS,
                        allow_redirects=rt["allow_private"],
                    ):
                        if ev_kind == "error":
                            round_error = str(ev_val)
                            break
                        if ev_kind == "reasoning":
                            s_val = str(ev_val)
                            round_reason_parts.append(s_val)
                            yield tailor_ai._sse_pack({"type": "reasoning", "text": s_val})
                        elif ev_kind == "delta":
                            s_val = str(ev_val)
                            round_text_parts.append(s_val)
                            full_answer_parts.append(s_val)
                            yield tailor_ai._sse_pack({"type": "delta", "text": s_val})
                        elif ev_kind == "tool_calls":
                            round_tool_calls = list(ev_val)

                    if round_reason_parts:
                        steps_meta.append({"type": "reasoning", "text": "".join(round_reason_parts)})

                    # Fallback for models/endpoints that reject OpenAI `tools` parameter
                    if (
                        round_error
                        and round_idx == 0
                        and use_tools
                        and any(k in round_error.lower() for k in ("tool", "function"))
                    ):
                        tools_enabled = False
                        if last_user_text:
                            step_idx = len(steps_meta)
                            yield tailor_ai._sse_pack(
                                {
                                    "type": "search_start",
                                    "step_index": step_idx,
                                    "query": last_user_text[:200],
                                    "time_range": "",
                                }
                            )
                            raw_res = _run_searxng_search(
                                req_obj, last_user_text[:200], limit=rt["max_results"]
                            )
                            numbered = _register_sources(raw_res)
                            steps_meta.append(
                                {
                                    "type": "search",
                                    "query": last_user_text[:200],
                                    "time_range": "",
                                    "results": numbered,
                                }
                            )
                            yield tailor_ai._sse_pack(
                                {
                                    "type": "search_done",
                                    "step_index": step_idx,
                                    "query": last_user_text[:200],
                                    "time_range": "",
                                    "results": numbered,
                                    "sources": turn_sources,
                                }
                            )
                            if numbered:
                                ctx_text = _format_tool_results_for_llm(last_user_text[:200], numbered)
                                llm_messages.append(
                                    {
                                        "role": "system",
                                        "content": f"Live SearXNG web search context (cite inline with [1], [2], etc.):\n\n{ctx_text}",
                                    }
                                )
                        continue

                    if round_error:
                        yield tailor_ai._sse_pack({"type": "error", "error": round_error})
                        return

                    if not round_tool_calls or not use_tools:
                        break

                    # Execute up to MAX_CALLS_PER_ROUND web_search calls
                    capped_calls = round_tool_calls[:MAX_CALLS_PER_ROUND]
                    llm_messages.append(
                        {
                            "role": "assistant",
                            "content": "".join(round_text_parts) or "",
                            "tool_calls": [
                                {
                                    "id": tc["id"],
                                    "type": "function",
                                    "function": {
                                        "name": tc["name"],
                                        "arguments": tc["arguments"],
                                    },
                                }
                                for tc in capped_calls
                            ],
                        }
                    )

                    if round_text_parts:
                        full_answer_parts.append("\n\n")
                        yield tailor_ai._sse_pack({"type": "delta", "text": "\n\n"})

                    for tc in capped_calls:
                        fn_name = tc["name"]
                        try:
                            args_obj = json.loads(tc["arguments"] or "{}")
                            if not isinstance(args_obj, dict):
                                args_obj = {}
                        except Exception:
                            args_obj = {}

                        if fn_name != "web_search":
                            llm_messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc["id"],
                                    "content": f"Unsupported tool: {fn_name}",
                                }
                            )
                            continue

                        q_arg = str(args_obj.get("query") or "").strip()[:260] or last_user_text[:200]
                        tr_arg = str(args_obj.get("time_range") or "").strip().lower()
                        if tr_arg not in ("day", "week", "month", "year"):
                            tr_arg = ""

                        step_idx = len(steps_meta)
                        yield tailor_ai._sse_pack(
                            {
                                "type": "search_start",
                                "step_index": step_idx,
                                "query": q_arg,
                                "time_range": tr_arg,
                            }
                        )
                        raw_res = _run_searxng_search(
                            req_obj,
                            q_arg,
                            time_range=tr_arg,
                            limit=rt["max_results"],
                        )
                        numbered = _register_sources(raw_res)
                        steps_meta.append(
                            {
                                "type": "search",
                                "query": q_arg,
                                "time_range": tr_arg,
                                "results": numbered,
                            }
                        )
                        yield tailor_ai._sse_pack(
                            {
                                "type": "search_done",
                                "step_index": step_idx,
                                "query": q_arg,
                                "time_range": tr_arg,
                                "results": numbered,
                                "sources": turn_sources,
                            }
                        )
                        llm_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "content": _format_tool_results_for_llm(q_arg, numbered),
                            }
                        )

                final_answer = "".join(full_answer_parts).strip()
                saved_ts = int(time.time())
                asst_meta = {
                    "steps": steps_meta,
                    "sources": turn_sources,
                }
                with _connect() as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO assistant_messages (thread_id, role, content, model, meta_json, created_at)
                        VALUES (?, 'assistant', ?, ?, ?, ?)
                        """,
                        (thread_id, final_answer, active_model, json.dumps(asst_meta), saved_ts),
                    )
                    asst_msg_id = int(cur.lastrowid)
                    conn.execute(
                        "UPDATE assistant_threads SET updated_at = ?, model = ? WHERE id = ?",
                        (saved_ts, active_model, thread_id),
                    )
                    cur_thread = conn.execute(
                        "SELECT title_manual, title_derived FROM assistant_threads WHERE id = ?",
                        (thread_id,),
                    ).fetchone()

                _schedule_uncloak_assistant_message(asst_msg_id, final_answer, turn_sources)

                yield tailor_ai._sse_pack(
                    {
                        "type": "saved",
                        "message_id": asst_msg_id,
                        "model": active_model,
                        "sources": turn_sources,
                        "steps": steps_meta,
                        "trace": steps_meta,
                    }
                )

                # Derive session title automatically via the Quick Answer model on the first turn
                if cur_thread and not cur_thread["title_manual"] and not cur_thread["title_derived"] and final_answer:
                    first_user = next((m["content"] for m in history_msgs if m["role"] == "user"), last_user_text)
                    derived = _derive_title_with_qa_model(
                        rt["endpoint_url"],
                        rt["api_key"],
                        rt["qa_model"],
                        first_user,
                        final_answer,
                        allow_redirects=rt["allow_private"],
                    )
                    with _connect() as conn:
                        if derived:
                            conn.execute(
                                "UPDATE assistant_threads SET title = ?, title_derived = 1 WHERE id = ? AND title_manual = 0",
                                (derived, thread_id),
                            )
                            new_row = conn.execute(
                                "SELECT title FROM assistant_threads WHERE id = ?",
                                (thread_id,),
                            ).fetchone()
                            if new_row:
                                yield tailor_ai._sse_pack(
                                    {
                                        "type": "title",
                                        "thread_id": thread_id,
                                        "title": str(new_row["title"]),
                                    }
                                )
                        else:
                            conn.execute(
                                "UPDATE assistant_threads SET title_derived = 1 WHERE id = ?",
                                (thread_id,),
                            )

                yield tailor_ai._sse_pack({"type": "done"})
            except Exception as exc:
                yield tailor_ai._sse_pack({"type": "error", "error": f"Assistant stream failed: {exc}"})

        resp = flask.Response(
            flask.stream_with_context(_stream()),
            mimetype="text/event-stream",
        )
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["X-Accel-Buffering"] = "no"
        return _attach_anon_cookie(resp, new_anon)
