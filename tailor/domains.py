# SPDX-License-Identifier: AGPL-3.0-or-later
"""Domain blocking and priority ranking plugin for SearXNG (per-account & global)."""

import json
import os
import re
import threading
import typing as t
import urllib.parse

import flask
from flask_babel import gettext

from searx.plugins import Plugin, PluginInfo
from searx.result_types._base import LegacyResult, MainResult

if t.TYPE_CHECKING:
    from searx.extended_types import SXNG_Request
    from searx.plugins import PluginCfg
    from searx.result_types import Result
    from searx.search import SearchWithPlugins

RULES_PATH = os.environ.get("SEARXNG_TAILOR_DOMAIN_RULES") or os.environ.get(
    "TAILOR_DOMAINS_PATH", "/etc/searxng/domain_rules.json"
)
DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")

_LOCK = threading.Lock()
_CACHE: dict[str, t.Any] = {
    "mtime_ns": -1,
    "blocked": set(),
    "boosted": set(),
    "lowered": set(),
}


def _norm_host(host: str) -> str:
    h = (host or "").strip().lower().split(":")[0].rstrip(".")
    if h.startswith("www."):
        h = h[4:]
    return h


def _load_global_rules() -> dict[str, set[str]]:
    with _LOCK:
        try:
            st = os.stat(RULES_PATH)
            if st.st_mtime_ns != _CACHE["mtime_ns"]:
                with open(RULES_PATH, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                _CACHE["blocked"] = {_norm_host(d) for d in raw.get("blocked", []) if _norm_host(d)}
                _CACHE["boosted"] = {_norm_host(d) for d in raw.get("boosted", []) if _norm_host(d)}
                _CACHE["lowered"] = {_norm_host(d) for d in raw.get("lowered", []) if _norm_host(d)}
                _CACHE["mtime_ns"] = st.st_mtime_ns
        except FileNotFoundError:
            _CACHE["blocked"] = set()
            _CACHE["boosted"] = set()
            _CACHE["lowered"] = set()
            _CACHE["mtime_ns"] = -1
        except Exception:
            pass
        return {
            "blocked": set(_CACHE["blocked"]),
            "boosted": set(_CACHE["boosted"]),
            "lowered": set(_CACHE["lowered"]),
        }


def _save_global_rules(rules: dict[str, set[str]]) -> dict[str, list[str]]:
    payload = {
        "blocked": sorted(rules["blocked"]),
        "boosted": sorted(rules["boosted"]),
        "lowered": sorted(rules["lowered"]),
    }
    parent = os.path.dirname(RULES_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = RULES_PATH + ".tmp"
    with _LOCK:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, RULES_PATH)
        _CACHE["mtime_ns"] = -1
    _load_global_rules()
    return payload


def _effective_rules() -> tuple[dict[str, set[str]], dict[str, t.Any] | None]:
    user = getattr(flask.g, "tailor_user", None) if flask.has_request_context() else None
    if user and "domains" in user:
        dom = user["domains"]
        return (
            {
                "blocked": set(dom["blocked"]),
                "boosted": set(dom["boosted"]),
                "lowered": set(dom["lowered"]),
            },
            user,
        )
    return _load_global_rules(), None


def _matches(host: str, domain_set: set[str]) -> bool:
    if not host or not domain_set:
        return False
    if host in domain_set:
        return True
    parts = host.split(".")
    for i in range(1, len(parts) - 1):
        if ".".join(parts[i:]) in domain_set:
            return True
    return False


def _host_from_url(raw_url: t.Any) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return ""
    try:
        return _norm_host(urllib.parse.urlparse(raw_url.strip()).netloc)
    except Exception:
        return ""


def _filter_infobox(infobox: dict[str, t.Any], blocked: set[str]) -> bool:
    """Strip blocked URLs from an infobox in-place; return False if the whole infobox should be dropped."""
    if not blocked:
        return True

    raw_urls = infobox.get("urls")
    had_urls = bool(raw_urls)
    if isinstance(raw_urls, list):
        infobox["urls"] = [
            item
            for item in raw_urls
            if not (isinstance(item, dict) and _matches(_host_from_url(item.get("url")), blocked))
        ]

    related = infobox.get("relatedTopics")
    if isinstance(related, list):
        cleaned_topics = []
        for topic in related:
            if not isinstance(topic, dict):
                continue
            t_urls = topic.get("urls")
            if isinstance(t_urls, list):
                topic["urls"] = [
                    u for u in t_urls if not (isinstance(u, dict) and _matches(_host_from_url(u.get("url")), blocked))
                ]
                if not topic["urls"] and not topic.get("suggestions"):
                    continue
            cleaned_topics.append(topic)
        infobox["relatedTopics"] = cleaned_topics

    id_host = _host_from_url(infobox.get("id")) or _host_from_url(infobox.get("url"))
    remaining_urls = infobox.get("urls") or []
    if id_host and _matches(id_host, blocked) and not remaining_urls:
        return False
    if had_urls and not remaining_urls and not infobox.get("attributes") and not infobox.get("content"):
        return False
    return True


class SXNGPlugin(Plugin):
    """Block, lower, or boost domains in search results."""

    id = "tailor_domains"

    def __init__(self, plg_cfg: "PluginCfg") -> None:
        super().__init__(plg_cfg)
        self.info = PluginInfo(
            id=self.id,
            name=gettext("Tailor domain ranking & blocker"),
            description=gettext("Block unwanted domains and raise or lower domain priority in search results"),
            preference_section="general",
        )

    def init(self, app: "flask.Flask") -> bool:
        _load_global_rules()

        if "tailor_domains_get" not in app.view_functions:

            @app.route("/tailor/domains", methods=["GET"], endpoint="tailor_domains_get")
            def tailor_domains_get():
                rules, user = _effective_rules()
                resp = flask.jsonify(
                    {
                        "account": user["username"] if user else None,
                        "blocked": sorted(rules["blocked"]),
                        "boosted": sorted(rules["boosted"]),
                        "lowered": sorted(rules["lowered"]),
                    }
                )
                resp.headers["Cache-Control"] = "no-store"
                return resp

            @app.route("/tailor/domains", methods=["POST"], endpoint="tailor_domains_post")
            def tailor_domains_post():
                if flask.request.headers.get("X-Tailor-Domain") != "1":
                    return flask.jsonify({"error": "missing header"}), 403
                data = flask.request.get_json(silent=True) or {}
                domain = _norm_host(str(data.get("domain", "")))
                action = str(data.get("action", "")).strip().lower()
                if not domain or not DOMAIN_RE.match(domain):
                    return flask.jsonify({"error": "invalid domain"}), 400
                if action not in ("block", "boost", "lower", "normal"):
                    return flask.jsonify({"error": "invalid action"}), 400

                rules, user = _effective_rules()
                for key in ("blocked", "boosted", "lowered"):
                    rules[key].discard(domain)
                if action == "block":
                    rules["blocked"].add(domain)
                elif action == "boost":
                    rules["boosted"].add(domain)
                elif action == "lower":
                    rules["lowered"].add(domain)

                if user:
                    from searx.plugins.tailor.accounts import save_user_domains

                    saved = save_user_domains(user["id"], rules)
                else:
                    saved = _save_global_rules(rules)

                resp = flask.jsonify(
                    {
                        "ok": True,
                        "account": user["username"] if user else None,
                        "domain": domain,
                        "action": action,
                        **saved,
                    }
                )
                resp.headers["Cache-Control"] = "no-store"
                return resp

        return True

    def on_result(self, request: "SXNG_Request", search: "SearchWithPlugins", result: "Result") -> bool:
        rules, _ = _effective_rules()

        if isinstance(result, dict) and "infobox" in result:
            return _filter_infobox(result, rules["blocked"])

        parsed = getattr(result, "parsed_url", None)
        if not parsed or not parsed.netloc:
            if isinstance(result, MainResult) and getattr(result, "url", ""):
                return False
            return True
        host = _norm_host(parsed.netloc)

        if _matches(host, rules["blocked"]):
            return False

        if isinstance(result, (MainResult, LegacyResult)):
            if _matches(host, rules["boosted"]):
                result.priority = "high"
            elif _matches(host, rules["lowered"]):
                result.priority = "low"

        return True

    def post_search(self, request: "SXNG_Request", search: "SearchWithPlugins") -> None:
        rules, _ = _effective_rules()
        if not rules["blocked"]:
            return None
        rc = getattr(search, "result_container", None)
        if rc is not None and getattr(rc, "infoboxes", None):
            rc.infoboxes = [ib for ib in rc.infoboxes if _filter_infobox(ib, rules["blocked"])]
        return None
