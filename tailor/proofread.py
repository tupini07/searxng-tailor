# SPDX-License-Identifier: AGPL-3.0-or-later
"""Proofread workspace, synced style/context presets, and SSE streaming corrections for SearXNG Tailor."""

import json
import re
import secrets
import time
import typing as t

import flask

from searx.plugins.tailor import ai as tailor_ai
from searx.plugins.tailor.assistant import (
    ANON_TTL_SECONDS,
    _attach_anon_cookie,
    _connect,
    _ensure_assistant_db,
    _iter_completion_round,
    _resolve_owner_key,
)

if t.TYPE_CHECKING:
    from searx.extended_types import SXNG_Request

MAX_PROOFREAD_CHARS = 60000
MAX_CONTEXT_CHARS = 2000
MAX_PRESETS = 24
PROOFREAD_TIMEOUT_SECONDS = 120

VALID_FORMALITY = ("standard", "formal", "informal")
VALID_WRITING_STYLES = ("general", "blog", "academic", "business", "casual", "creative", "email")
VALID_CORRECTION_LEVELS = ("light", "standard", "comprehensive")
VALID_READING_LEVELS = ("standard", "A1", "A2", "B1", "B2", "C1", "C2")
VALID_LANGUAGES = (
    "auto",
    "en-US",
    "en-GB",
    "es",
    "fr",
    "de",
    "it",
    "pt",
    "nl",
    "pl",
    "ja",
    "zh",
)

LANGUAGE_LABELS: dict[str, str] = {
    "auto": "Auto-detect (preserve input language)",
    "en-US": "US English",
    "en-GB": "British English",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "nl": "Dutch",
    "pl": "Polish",
    "ja": "Japanese",
    "zh": "Chinese",
}

CORRECTION_GUIDELINES: dict[str, str] = {
    "light": (
        "Light — Fix only clear, objective errors in spelling, grammar, capitalization, and punctuation. "
        "Keep every valid word choice, sentence structure, and stylistic quirk untouched."
    ),
    "standard": (
        "Standard — Fix grammar, spelling, and punctuation errors, and gently smooth awkward phrasing or unclear "
        "clauses while preserving the author's natural voice and rhythm."
    ),
    "comprehensive": (
        "Comprehensive — Perform thorough editing for grammar, clarity, conciseness, flow, and tone consistency "
        "while preserving the author's core meaning and structure."
    ),
}

FORMALITY_GUIDELINES: dict[str, str] = {
    "standard": "Standard — Maintain natural, context-appropriate formality matching the author's intent.",
    "formal": "Formal — Use polished, professional phrasing and avoid overly colloquial contractions or slang.",
    "informal": "Informal — Keep a warm, conversational, approachable tone.",
}

STYLE_GUIDELINES: dict[str, str] = {
    "general": "General writing",
    "blog": "Blog post / essay (engaging, clear, authentic personal voice)",
    "academic": "Academic / research prose (precise, rigorous, objective)",
    "business": "Business / professional communication (clear, direct, actionable)",
    "casual": "Casual / everyday message",
    "creative": "Creative / narrative writing (preserve literary imagery and deliberate stylistic choices)",
    "email": "Email / correspondence (courteous, scannable, natural)",
}

READING_LEVEL_GUIDELINES: dict[str, str] = {
    "standard": "Natural, context-appropriate vocabulary with no artificial simplification.",
    "A1": "CEFR A1 (beginner) — very simple everyday words and short, direct sentences.",
    "A2": "CEFR A2 (elementary) — high-frequency vocabulary and straightforward clauses.",
    "B1": "CEFR B1 (intermediate) — clear standard language without obscure idioms.",
    "B2": "CEFR B2 (upper-intermediate) — fluent, clear prose accessible to broad readers.",
    "C1": "CEFR C1 (advanced) — nuanced, articulate expression with smooth transitions.",
    "C2": "CEFR C2 (mastery) — rich, precise, publication-grade vocabulary where fitting.",
}

_PR_DB_READY = False


def _ensure_proofread_db() -> None:
    global _PR_DB_READY
    if _PR_DB_READY:
        return
    _ensure_assistant_db()
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS proofread_prefs (
                owner_key TEXT PRIMARY KEY,
                prefs_json TEXT NOT NULL DEFAULT '{}',
                updated_at INTEGER NOT NULL
            );
            """
        )
    _PR_DB_READY = True


def _clean_single_options(raw: t.Any) -> dict[str, str]:
    d = raw if isinstance(raw, dict) else {}
    formality = str(d.get("formality") or "standard").strip().lower()
    if formality not in VALID_FORMALITY:
        formality = "standard"

    writing_style = str(d.get("writing_style") or "general").strip().lower()
    if writing_style not in VALID_WRITING_STYLES:
        writing_style = "general"

    correction_level = str(d.get("correction_level") or "standard").strip().lower()
    if correction_level not in VALID_CORRECTION_LEVELS:
        correction_level = "standard"

    reading_level_raw = str(d.get("reading_level") or "standard").strip()
    reading_level = reading_level_raw.upper() if reading_level_raw.upper() in VALID_READING_LEVELS[1:] else "standard"

    lang_raw = str(d.get("language") or "auto").strip()
    language = lang_raw if lang_raw in VALID_LANGUAGES else "auto"

    context = str(d.get("context") or "").replace("\r\n", "\n").strip()[:MAX_CONTEXT_CHARS]
    return {
        "formality": formality,
        "writing_style": writing_style,
        "correction_level": correction_level,
        "reading_level": reading_level,
        "language": language,
        "context": context,
    }


def _clean_presets(raw_presets: t.Any) -> list[dict[str, str]]:
    if not isinstance(raw_presets, list):
        return []
    out: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for item in raw_presets[:MAX_PRESETS]:
        if not isinstance(item, dict):
            continue
        name = re.sub(r"\s+", " ", str(item.get("name") or "").strip())[:60]
        if not name:
            continue
        pid = re.sub(r"[^a-zA-Z0-9_-]", "", str(item.get("id") or ""))[:40] or secrets.token_urlsafe(6)
        if pid in seen_ids:
            continue
        seen_ids.add(pid)
        opts = _clean_single_options(item)
        out.append({"id": pid, "name": name, **opts})
    return out


def _clean_proofread_prefs(raw: t.Any) -> dict[str, t.Any]:
    d = raw if isinstance(raw, dict) else {}
    opts_src = d.get("options") if isinstance(d.get("options"), dict) else d
    opts = _clean_single_options(opts_src)
    presets = _clean_presets(d.get("presets"))
    preset_ids = {p["id"] for p in presets}
    active_preset_id = str(d.get("active_preset_id") or "").strip()[:40]
    if active_preset_id not in preset_ids:
        active_preset_id = ""
    model = str(opts_src.get("model") or d.get("model") or "").strip()[:128]
    return {
        "model": model,
        **opts,
        "active_preset_id": active_preset_id,
        "presets": presets,
    }


def _build_prefs_payload(app: "flask.Flask", prefs: dict[str, t.Any]) -> dict[str, t.Any]:
    cfg, _scope, _user = tailor_ai._resolve_server_cfg(app)
    server_ready = bool(cfg["base_url"] and cfg["model"] and tailor_ai._is_cfg_verified(cfg))
    return {
        "ok": True,
        "ai_ready": server_ready,
        "quick_model": cfg["model"],
        "assistant_model": cfg["assistant_model"] or cfg["model"],
        "pinned_models": cfg["assistant_models"],
        "prefs": prefs,
        "options": {
            "model": prefs["model"],
            "formality": prefs["formality"],
            "writing_style": prefs["writing_style"],
            "correction_level": prefs["correction_level"],
            "reading_level": prefs["reading_level"],
            "language": prefs["language"],
            "context": prefs["context"],
        },
        "presets": prefs["presets"],
        "active_preset_id": prefs["active_preset_id"],
    }


def _load_owner_prefs(owner_key: str) -> dict[str, t.Any]:
    if not owner_key:
        return _clean_proofread_prefs({})
    _ensure_proofread_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT prefs_json FROM proofread_prefs WHERE owner_key = ?",
            (owner_key,),
        ).fetchone()
    if not row:
        return _clean_proofread_prefs({})
    try:
        parsed = json.loads(row["prefs_json"] or "{}")
    except Exception:
        parsed = {}
    return _clean_proofread_prefs(parsed)


def _save_owner_prefs(owner_key: str, prefs: dict[str, t.Any]) -> dict[str, t.Any]:
    cleaned = _clean_proofread_prefs(prefs)
    now = int(time.time())
    _ensure_proofread_db()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO proofread_prefs (owner_key, prefs_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(owner_key) DO UPDATE SET
                prefs_json = excluded.prefs_json,
                updated_at = excluded.updated_at
            """,
            (owner_key, json.dumps(cleaned), now),
        )
        if owner_key.startswith("anon:"):
            conn.execute(
                "DELETE FROM proofread_prefs WHERE owner_key LIKE 'anon:%' AND updated_at < ?",
                (now - ANON_TTL_SECONDS,),
            )
    return cleaned


def _build_proofread_messages(source_text: str, opts: dict[str, str]) -> list[dict[str, str]]:
    level_desc = CORRECTION_GUIDELINES.get(opts["correction_level"], CORRECTION_GUIDELINES["standard"])
    formality_desc = FORMALITY_GUIDELINES.get(opts["formality"], FORMALITY_GUIDELINES["standard"])
    style_desc = STYLE_GUIDELINES.get(opts["writing_style"], STYLE_GUIDELINES["general"])
    reading_desc = READING_LEVEL_GUIDELINES.get(opts["reading_level"], READING_LEVEL_GUIDELINES["standard"])
    lang_desc = LANGUAGE_LABELS.get(opts["language"], LANGUAGE_LABELS["auto"])
    user_context = opts.get("context", "").strip()

    rules = [
        "You are an expert editor and proofreader.",
        "Proofread the text enclosed in <source_text>...</source_text> and return ONLY the revised text.",
        "",
        "Strict output rules:",
        "- Output ONLY the corrected text itself, starting immediately with its first character.",
        "- NEVER include greetings, explanations, change summaries, quotation wrappers, or <source_text>/<corrected_text> tags.",
        "- Do NOT wrap your entire output in Markdown triple-backtick fences unless the input inside <source_text> itself starts and ends with triple-backtick fences.",
        "- Preserve exact paragraph breaks, line breaks, blank lines, and indentation.",
        "- Preserve all Markdown syntax (headings, *italics*, **bold**, blockquotes, lists, links, URLs, frontmatter, inline code, and fenced code blocks). Never alter code inside fenced ``` blocks.",
        "- If an Author Context instruction asks to fill in a placeholder token (such as `[blank]` or [blank]), replace the placeholder token (including surrounding backticks if written as `[blank]`) with the most natural word or short phrase that fits the sentence.",
        "- If the input already satisfies all criteria with zero issues, output the original text verbatim.",
        "",
        "Editing parameters:",
        f"- Correction level: {level_desc}",
        f"- Formality: {formality_desc}",
        f"- Writing style: {style_desc}",
        f"- Reading level: {reading_desc}",
        f"- Target language / spelling: {lang_desc} (note: any explicit spelling preference in Author Context overrides this).",
    ]
    if user_context:
        rules.extend(
            [
                "",
                "Author Context & Custom Instructions (highest priority — follow carefully):",
                user_context,
            ]
        )

    return [
        {"role": "system", "content": "\n".join(rules)},
        {"role": "user", "content": f"<source_text>\n{source_text}\n</source_text>"},
    ]


def _unwrap_accidental_tags(source_text: str, output_text: str) -> str:
    """Strip accidental XML wrapper tags or outer fences if the model added them when the source had none."""
    cleaned = output_text
    # Strip inline <think>...</think> if emitted inside delta content
    cleaned = re.sub(r"^\s*<think>[\s\S]*?</think>\s*", "", cleaned, flags=re.IGNORECASE)

    for tag in ("source_text", "corrected_text", "output_text", "proofread_text"):
        open_tag = f"<{tag}>"
        close_tag = f"</{tag}>"
        if open_tag not in source_text and cleaned.strip().startswith(open_tag) and cleaned.strip().endswith(close_tag):
            inner = cleaned.strip()[len(open_tag) : -len(close_tag)]
            if inner.startswith("\n"):
                inner = inner[1:]
            if inner.endswith("\n") and not source_text.endswith("\n"):
                inner = inner[:-1]
            cleaned = inner

    if not source_text.lstrip().startswith("```"):
        m = re.match(r"^\s*```(?:markdown|md|text|txt)?\r?\n([\s\S]*?)\r?\n```\s*$", cleaned, flags=re.IGNORECASE)
        if m:
            cleaned = m.group(1)

    if source_text.endswith("\n") and not cleaned.endswith("\n") and cleaned:
        cleaned += "\n"
    elif not source_text.endswith("\n"):
        cleaned = cleaned.rstrip("\r\n")
    return cleaned


def register_proofread_routes(app: "flask.Flask", *, plugin_id: str) -> None:
    if "tailor_proofread_page" in app.view_functions:
        return

    _ensure_proofread_db()

    @app.route("/proofread", methods=["GET"], endpoint="tailor_proofread_page")
    def tailor_proofread_page():
        from searx import webapp
        from searx.extended_types import sxng_request

        cur_theme = "tailor"
        if hasattr(sxng_request, "preferences"):
            pref_theme = str(sxng_request.preferences.get_value("theme") or "tailor")
            if pref_theme in webapp.themes:
                cur_theme = pref_theme
        return webapp.render(
            "proofread.html",
            theme=cur_theme,
            tailor_proofread_page=True,
        )

    @app.route("/tailor/proofread/prefs", methods=["GET", "POST"], endpoint="tailor_proofread_prefs")
    def tailor_proofread_prefs():
        _ensure_proofread_db()
        if flask.request.method == "GET":
            owner_key, _ = _resolve_owner_key(app, create_anon=False)
            prefs = _load_owner_prefs(owner_key)
            resp = flask.jsonify(_build_prefs_payload(app, prefs))
            resp.headers["Cache-Control"] = "no-store"
            return resp

        if not tailor_ai._require_csrf():
            return flask.jsonify({"error": "Missing security header"}), 403
        owner_key, new_anon = _resolve_owner_key(app, create_anon=True)
        data = flask.request.get_json(silent=True) or {}
        incoming = data.get("prefs") if isinstance(data.get("prefs"), dict) else data
        saved = _save_owner_prefs(owner_key, incoming)
        resp = flask.jsonify(_build_prefs_payload(app, saved))
        resp.headers["Cache-Control"] = "no-store"
        return _attach_anon_cookie(resp, new_anon)

    @app.route("/tailor/proofread/stream", methods=["POST"], endpoint="tailor_proofread_stream")
    def tailor_proofread_stream():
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

        raw_text = str(data.get("text") or "").replace("\r\n", "\n")
        if not raw_text.strip():
            return flask.jsonify({"error": "Enter text to proofread."}), 400
        if len(raw_text) > MAX_PROOFREAD_CHARS:
            return flask.jsonify({"error": f"Text exceeds {MAX_PROOFREAD_CHARS:,} character limit."}), 400

        opts_src = data.get("options") if isinstance(data.get("options"), dict) else data
        opts = _clean_single_options(opts_src)
        requested_model = str(opts_src.get("model") or data.get("model") or "").strip()[:128]
        active_model = requested_model or rt["qa_model"] or rt["assistant_model"]

        llm_messages = _build_proofread_messages(raw_text, opts)
        headers = tailor_ai._build_headers(rt["endpoint_url"], rt["api_key"])
        payload: dict[str, t.Any] = {
            "model": active_model,
            "messages": llm_messages,
            "stream": True,
        }

        def _stream() -> t.Iterator[str]:
            yield tailor_ai._sse_pack({"type": "meta", "model": active_model})
            chunks: list[str] = []
            try:
                for ev_kind, ev_val in _iter_completion_round(
                    rt["endpoint_url"],
                    payload,
                    headers,
                    timeout=PROOFREAD_TIMEOUT_SECONDS,
                    allow_redirects=rt["allow_private"],
                ):
                    if ev_kind == "error":
                        msg = str(ev_val)
                        yield tailor_ai._sse_pack({"type": "error", "error": msg, "message": msg})
                        return
                    if ev_kind == "reasoning" and ev_val:
                        yield tailor_ai._sse_pack({"type": "reasoning"})
                    elif ev_kind == "delta" and ev_val:
                        piece = str(ev_val)
                        chunks.append(piece)
                        yield tailor_ai._sse_pack({"type": "delta", "text": piece})

                final_text = _unwrap_accidental_tags(raw_text, "".join(chunks))
                yield tailor_ai._sse_pack(
                    {
                        "type": "done",
                        "model": active_model,
                        "corrected": final_text,
                        "text": final_text,
                    }
                )
            except Exception as exc:
                msg = f"Proofread failed: {exc}"
                yield tailor_ai._sse_pack({"type": "error", "error": msg, "message": msg})

        resp = flask.Response(
            flask.stream_with_context(_stream()),
            mimetype="text/event-stream",
        )
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["X-Accel-Buffering"] = "no"
        return resp
