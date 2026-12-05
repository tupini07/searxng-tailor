# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tailor theme loader plugin for SearXNG.

Synthesizes the ``tailor`` and ``catppuccin`` themes at startup by overlaying
Tailor's templates onto the running SearXNG instance's built-in ``simple``
templates, and serves Tailor's CSS palettes and client script directly.
"""

import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import typing as t

import flask
from flask_babel import gettext

from searx.plugins import Plugin, PluginInfo

if t.TYPE_CHECKING:
    from searx.plugins import PluginCfg

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_OVERLAY_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"
PALETTES_DIR = STATIC_DIR / "palettes"

TEXT_SUFFIXES = frozenset({".html", ".xsl", ".svg", ".json", ".txt"})
SIMPLE_REF_RE = re.compile(r'(?<!themes/)(["\'])simple/')


def _discover_palettes() -> dict[str, bytes]:
    palettes: dict[str, bytes] = {}
    if PALETTES_DIR.is_dir():
        for p in sorted(PALETTES_DIR.glob("*.css")):
            palettes[p.stem] = p.read_bytes()
    # Keep "tailor" first when present
    ordered: dict[str, bytes] = {}
    if "tailor" in palettes:
        ordered["tailor"] = palettes.pop("tailor")
    ordered.update(palettes)
    return ordered


def _compute_source_fingerprint(upstream_simple: Path, palettes: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for p in sorted(upstream_simple.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(upstream_simple)).encode("utf-8"))
            h.update(p.read_bytes())
    for name, data in palettes.items():
        h.update(name.encode("utf-8"))
        h.update(data)
    for root in (TEMPLATES_OVERLAY_DIR, STATIC_DIR):
        if root.is_dir():
            for p in sorted(root.rglob("*")):
                if p.is_file():
                    h.update(str(p.relative_to(PACKAGE_DIR)).encode("utf-8"))
                    h.update(p.read_bytes())
    return h.hexdigest()[:16]


def _rewrite_simple_template(content: str, theme_name: str) -> str:
    out = SIMPLE_REF_RE.sub(rf"\1{theme_name}/", content)
    out = out.replace("get_result_template('simple'", f"get_result_template('{theme_name}'")
    out = out.replace('get_result_template("simple"', f'get_result_template("{theme_name}"')
    return out


def _materialize_themes(
    upstream_simple: Path,
    cache_root: Path,
    theme_names: t.Sequence[str],
    fingerprint: str,
) -> Path:
    cache_root.mkdir(parents=True, exist_ok=True)
    lock_path = cache_root / ".build.lock"
    stamp_path = cache_root / ".fingerprint"
    templates_out = cache_root / "templates"

    with open(lock_path, "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        if (
            stamp_path.is_file()
            and stamp_path.read_text(encoding="utf-8").strip() == fingerprint
            and all((templates_out / name / "base.html").is_file() for name in theme_names)
        ):
            return templates_out

        staging = cache_root / f"templates.tmp.{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)

        for theme_name in theme_names:
            dest_theme = staging / theme_name
            for src in upstream_simple.rglob("*"):
                rel = src.relative_to(upstream_simple)
                target = dest_theme / rel
                if src.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if src.suffix.lower() in TEXT_SUFFIXES:
                    txt = src.read_text(encoding="utf-8")
                    target.write_text(_rewrite_simple_template(txt, theme_name), encoding="utf-8")
                else:
                    shutil.copy2(src, target)

            for src in TEMPLATES_OVERLAY_DIR.rglob("*"):
                if not src.is_file():
                    continue
                rel = src.relative_to(TEMPLATES_OVERLAY_DIR)
                target = dest_theme / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                txt = src.read_text(encoding="utf-8").replace("__TAILOR_THEME__", theme_name)
                target.write_text(txt, encoding="utf-8")

        if templates_out.exists():
            shutil.rmtree(templates_out)
        staging.rename(templates_out)
        stamp_path.write_text(fingerprint + "\n", encoding="utf-8")

    return templates_out


class SXNGPlugin(Plugin):
    """Registers the Tailor and Catppuccin UI themes with zero upstream file duplication."""

    id = "tailor_theme"

    def __init__(self, plg_cfg: "PluginCfg") -> None:
        super().__init__(plg_cfg)
        self.info = PluginInfo(
            id=self.id,
            name=gettext("Tailor themes"),
            description=gettext("Clean, responsive desktop & mobile themes (Tailor & Catppuccin)"),
            preference_section=None,
        )

    def init(self, app: "flask.Flask") -> bool:
        from searx import webapp, webutils
        from searx.extended_types import sxng_request

        palettes = _discover_palettes()
        if not palettes:
            self.log.error("No Tailor CSS palettes found in %s", PALETTES_DIR)
            return False

        theme_names = tuple(palettes.keys())
        upstream_simple = Path(webapp.templates_path) / "simple"
        if not upstream_simple.is_dir():
            self.log.error("Upstream simple templates not found at %s", upstream_simple)
            return False

        default_cache = f"/tmp/searxng-tailor-{os.getuid()}"
        cache_root = Path(os.environ.get("TAILOR_CACHE_DIR", default_cache))
        fingerprint = _compute_source_fingerprint(upstream_simple, palettes)
        templates_dir = _materialize_themes(upstream_simple, cache_root, theme_names, fingerprint)

        loader = app.jinja_loader
        if loader is not None and hasattr(loader, "searchpath"):
            sp: list[str] = loader.searchpath  # type: ignore[assignment]
            t_str = str(templates_dir)
            if t_str not in sp:
                sp.insert(0, t_str)

        for name in theme_names:
            if name not in webapp.themes:
                webapp.themes.append(name)

        webapp.result_templates.update(webutils.get_result_templates(str(templates_dir)))

        base_css = (STATIC_DIR / "base.css").read_bytes()
        js_bytes = (STATIC_DIR / "tailor.js").read_bytes()
        js_etag = hashlib.sha256(js_bytes).hexdigest()[:10]

        css_bundles: dict[str, bytes] = {}
        css_etags: dict[str, str] = {}
        for name, pal_bytes in palettes.items():
            merged = pal_bytes + b"\n" + base_css
            css_bundles[name] = merged
            css_etags[name] = hashlib.sha256(merged).hexdigest()[:10]

        if "tailor_theme_css" not in app.view_functions:

            @app.route("/tailor/static/<theme_name>/tailor.css", methods=["GET"], endpoint="tailor_theme_css")
            def tailor_theme_css(theme_name: str):
                body = css_bundles.get(theme_name)
                if body is None:
                    flask.abort(404)
                etag = css_etags[theme_name]
                if flask.request.if_none_match and etag in flask.request.if_none_match:
                    return flask.Response(status=304)
                resp = flask.Response(body, mimetype="text/css")
                resp.set_etag(etag)
                resp.headers["Cache-Control"] = "public, max-age=86400"
                return resp

            @app.route("/tailor/static/tailor.js", methods=["GET"], endpoint="tailor_theme_js")
            def tailor_theme_js():
                if flask.request.if_none_match and js_etag in flask.request.if_none_match:
                    return flask.Response(status=304)
                resp = flask.Response(js_bytes, mimetype="application/javascript")
                resp.set_etag(js_etag)
                resp.headers["Cache-Control"] = "public, max-age=86400"
                return resp

            orig_custom_url_for = webapp.custom_url_for
            theme_set = frozenset(theme_names)

            try:
                from searx.favicons import proxy as favicon_proxy_mod

                cfg_cls = type(favicon_proxy_mod.CFG)
                orig_cls_favicon = cfg_cls.favicon

                def _tailor_cls_favicon(cfg_self: t.Any, **replacements: t.Any):
                    path, mime = orig_cls_favicon(cfg_self, **replacements)
                    if not path.is_file() and replacements.get("theme") in theme_set:
                        return orig_cls_favicon(cfg_self, **{**replacements, "theme": "simple"})
                    return path, mime

                cfg_cls.favicon = _tailor_cls_favicon  # type: ignore[method-assign]
            except Exception:
                self.log.warning("Favicon fallback hook failed", exc_info=True)

            def _tailor_custom_url_for(endpoint: str, **values: t.Any) -> str:
                if endpoint == "static" and values.get("filename"):
                    theme_name = ""
                    if hasattr(sxng_request, "preferences"):
                        theme_name = sxng_request.preferences.get_value("theme")
                    if theme_name in theme_set:
                        arg_filename = str(values["filename"])
                        app_prefix = flask.url_for("index")
                        if arg_filename == "tailor.css":
                            return f"{app_prefix}tailor/static/{theme_name}/tailor.css?v={css_etags[theme_name]}"
                        if arg_filename == "tailor.js":
                            return f"{app_prefix}tailor/static/tailor.js?v={js_etag}"
                        if not webapp._STATIC_FILES:
                            webapp._STATIC_FILES = webutils.get_static_file_list()
                        if (
                            arg_filename not in webapp._STATIC_FILES
                            and f"themes/{theme_name}/{arg_filename}" not in webapp._STATIC_FILES
                            and f"themes/simple/{arg_filename}" in webapp._STATIC_FILES
                        ):
                            values["filename"] = f"themes/simple/{arg_filename}"
                return orig_custom_url_for(endpoint, **values)

            webapp.custom_url_for = _tailor_custom_url_for

            simple_img_dir = os.path.join(app.root_path, webapp.settings["ui"]["static_path"], "themes", "simple", "img")

            @app.before_request
            def _tailor_theme_static_fallbacks():
                cookie_theme = flask.request.cookies.get("theme")
                if cookie_theme and cookie_theme not in webapp.themes and hasattr(sxng_request, "preferences"):
                    cleaned = {k: v for k, v in flask.request.cookies.items() if k != "theme"}
                    sxng_request.errors.clear()
                    try:
                        sxng_request.preferences.parse_dict(cleaned)
                    except Exception:
                        pass

                ep = flask.request.endpoint
                if ep not in ("favicon", "manifest_logo"):
                    return None
                if not hasattr(sxng_request, "preferences"):
                    return None
                if sxng_request.preferences.get_value("theme") not in theme_set:
                    return None
                if ep == "favicon":
                    return flask.send_from_directory(simple_img_dir, "favicon.png", mimetype="image/vnd.microsoft.icon")
                resolution = (flask.request.view_args or {}).get("resolution", "")
                return flask.send_from_directory(
                    os.path.join(simple_img_dir, "logos"),
                    str(resolution),
                    mimetype="image/vnd.microsoft.icon",
                )

            @app.after_request
            def _tailor_theme_heal_cookie(response: flask.Response):
                cookie_theme = flask.request.cookies.get("theme")
                if cookie_theme and cookie_theme not in webapp.themes:
                    response.set_cookie("theme", webapp.settings["ui"]["default_theme"], samesite="Lax", path="/")
                return response

            @app.context_processor
            def _tailor_theme_ctx():
                req = flask.request
                user_plugins = getattr(req, "user_plugins", None)
                ai_registered = "tailor_ai_config" in app.view_functions
                ai_active = ai_registered and (user_plugins is None or "tailor_ai" in user_plugins)
                ai_ready = False
                if ai_active:
                    try:
                        from searx.plugins.tailor.ai import is_ai_ready_for_request

                        ai_ready = is_ai_ready_for_request(app)
                    except Exception:
                        ai_ready = False
                return {
                    "tailor_themes": list(theme_names),
                    "tailor_has_domains": "tailor_domains_get" in app.view_functions,
                    "tailor_has_accounts": "tailor_account_status" in app.view_functions,
                    "tailor_has_ai": ai_registered,
                    "tailor_ai_enabled": ai_active,
                    "tailor_ai_ready": ai_ready,
                }

        return True
