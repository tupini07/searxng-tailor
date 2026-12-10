# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tailor theme loader plugin for SearXNG.

Synthesizes the ``tailor`` and ``catppuccin`` themes at startup by overlaying
Tailor's templates onto the running SearXNG instance's built-in ``simple``
templates, and serves Tailor's CSS palettes and client script directly.
"""

from collections import OrderedDict
import datetime
import fcntl
import functools
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import threading
import typing as t
from urllib.parse import parse_qs, urlencode, urlparse

import flask
from flask_babel import gettext
from markupsafe import Markup

from searx.plugins import Plugin, PluginInfo

if t.TYPE_CHECKING:
    from searx.plugins import PluginCfg

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_OVERLAY_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"
PALETTES_DIR = STATIC_DIR / "palettes"
ICONS_DIR = STATIC_DIR / "icons"

TEXT_SUFFIXES = frozenset({".html", ".xsl", ".svg", ".json", ".txt"})
SIMPLE_REF_RE = re.compile(r'(?<!themes/)(["\'])simple/')
_BG_VAR_RE = re.compile(r"--tailor-bg\s*:\s*(#[0-9a-fA-F]{3,8})")
_RULE_BLOCK_RE = re.compile(r"([^{}]+)\{([^{}]*)\}", re.DOTALL)

TAILOR_FAVICON_RESOLVER_FQN = "searx.plugins.tailor.theme.tailor_favicon_resolver"
TAILOR_FAVICON_CACHE_VER_KEY = "TAILOR_FAVICON_RESOLVER_V1"
_CC_SLD_PREFIXES = frozenset(
    {
        "ac",
        "co",
        "com",
        "edu",
        "go",
        "gob",
        "gov",
        "ltd",
        "me",
        "mil",
        "ne",
        "net",
        "nic",
        "or",
        "org",
        "plc",
        "res",
        "sch",
    }
)
_MULTI_TENANT_FAVICON_HOSTS = frozenset(
    {
        "angelfire.com",
        "appspot.com",
        "azurewebsites.net",
        "blogspot.com",
        "carrd.co",
        "cloudfront.net",
        "codeberg.page",
        "ctrl-c.club",
        "firebaseapp.com",
        "fly.dev",
        "geocities.ws",
        "github.io",
        "githubusercontent.com",
        "gitlab.io",
        "herokuapp.com",
        "itch.io",
        "medium.com",
        "neocities.org",
        "netlify.app",
        "notion.site",
        "onrender.com",
        "pages.dev",
        "s3.amazonaws.com",
        "sourceforge.io",
        "sourceforge.net",
        "substack.com",
        "tilde.club",
        "tilde.team",
        "tripod.com",
        "tumblr.com",
        "vercel.app",
        "web.app",
        "wordpress.com",
        "workers.dev",
    }
)


def _normalize_favicon_authority(authority: str) -> str:
    s = str(authority or "").strip().lower().rstrip(".")
    if not s or "/" in s or any(ch.isspace() for ch in s):
        return ""
    if ":" in s and not s.startswith("["):
        s = s.split(":", 1)[0]
    if s.startswith("www.") and "." in s[4:]:
        s = s[4:]
    return s


def _parent_favicon_domains(host: str) -> list[str]:
    out: list[str] = []
    cur = host
    for _ in range(2):
        if cur.count(".") < 2:
            break
        parent = cur.split(".", 1)[1]
        if "." not in parent or parent in _MULTI_TENANT_FAVICON_HOSTS:
            break
        parts = parent.split(".")
        if len(parts) == 2 and len(parts[1]) == 2 and parts[0] in _CC_SLD_PREFIXES:
            break
        out.append(parent)
        cur = parent
    return out


def _detect_favicon_mime(data: bytes) -> str | None:
    if not data or len(data) < 42 or len(data) > 65536:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")):
        return "image/x-icon"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    head = data[:512].lstrip().lower()
    if (head.startswith(b"<svg") or head.startswith(b"<?xml")) and b"<svg" in head:
        return "image/svg+xml"
    return None


def _fetch_favicon_candidate(url: str, hop_timeout: float) -> tuple[bytes | None, str | None]:
    from searx import network

    try:
        resp = network.get(url, raise_for_httperror=False, timeout=hop_timeout)
    except Exception:
        return (None, None)
    if not resp or resp.status_code != 200 or not resp.content:
        return (None, None)
    raw_ct = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if raw_ct and raw_ct.startswith(("text/html", "text/plain", "application/json")):
        return (None, None)
    mime = _detect_favicon_mime(resp.content)
    if mime is None:
        return (None, None)
    return (resp.content, mime)


def tailor_favicon_resolver(domain: str, timeout: int = 3) -> tuple[bytes | None, str | None]:
    """Multi-source favicon resolver (DuckDuckGo /ip3 -> Google faviconV2 -> org parent)."""
    bare = _normalize_favicon_authority(domain)
    if not bare:
        return (None, None)
    hop_timeout = min(max(float(timeout or 3), 1.5), 3.5)
    for cand in (bare, *_parent_favicon_domains(bare)):
        data, mime = _fetch_favicon_candidate(f"https://icons.duckduckgo.com/ip3/{cand}.ico", hop_timeout)
        if data is not None and mime is not None:
            return (data, mime)
        g_url = (
            "https://t1.gstatic.com/faviconV2?client=SOCIAL&type=FAVICON"
            f"&fallback_opts=TYPE,SIZE,URL&url=https://{cand}&size=32"
        )
        data, mime = _fetch_favicon_candidate(g_url, hop_timeout)
        if data is not None and mime is not None:
            return (data, mime)
    return (None, None)


def _extract_palette_bg_colors(css_bytes: bytes) -> dict[str, str]:
    text = re.sub(r"/\*.*?\*/", "", css_bytes.decode("utf-8", errors="replace"), flags=re.DOTALL)
    # Strip @media blocks so top-level theme-* rules win cleanly
    top_level = re.sub(r"@media[^{]+\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", text, flags=re.DOTALL)
    colors = {"dark": "#19191b", "black": "#0e0e10", "light": "#fcfcfa"}
    found_black = False
    for sel_raw, body in _RULE_BLOCK_RE.findall(top_level):
        m = _BG_VAR_RE.search(body)
        if not m:
            continue
        val = m.group(1).lower()
        sel = sel_raw.strip()
        if "theme-light" in sel:
            colors["light"] = val
        if "theme-dark" in sel or ":root" in sel:
            colors["dark"] = val
        if "theme-black" in sel:
            colors["black"] = val
            found_black = True
    if not found_black:
        colors["black"] = colors["dark"]
    return colors


_ISO_PT_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$", re.IGNORECASE)
_VIEW_NUM_RE = re.compile(r"^\s*([0-9][0-9,\.]*)\s*([kmbKMB])?\s*(?:views?|plays?)?\s*$", re.IGNORECASE)
_REL_UNIT_RE = re.compile(
    r"^\s*(\d+)\s*(sec(?:ond)?|min(?:ute)?|hr|hour|day|wk|week|mo|month|yr|year)s?(?:\s+ago)?\s*$",
    re.IGNORECASE,
)
_YT_SUFFIX_RE = re.compile(
    r"\s*(?:[-|–—]\s*)(?:<span[^>]*>\s*)?YouTube(?:\s*</span>)?\s*$",
    re.IGNORECASE,
)
_VIMEO_SUFFIX_RE = re.compile(
    r"\s+on\s+(?:<span[^>]*>\s*)?Vimeo(?:\s*</span>)?\s*$",
    re.IGNORECASE,
)
_VIDEO_PROVIDERS: dict[str, str] = {
    "youtube.com": "YouTube",
    "m.youtube.com": "YouTube",
    "youtu.be": "YouTube",
    "youtube-nocookie.com": "YouTube",
    "vimeo.com": "Vimeo",
    "twitch.tv": "Twitch",
    "m.twitch.tv": "Twitch",
    "clips.twitch.tv": "Twitch",
    "dailymotion.com": "Dailymotion",
    "dai.ly": "Dailymotion",
    "tiktok.com": "TikTok",
    "bilibili.com": "Bilibili",
    "nebula.tv": "Nebula",
    "odysee.com": "Odysee",
    "rumble.com": "Rumble",
}


def _parse_tailor_dt(val: t.Any) -> datetime.datetime | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime.datetime):
        if val.tzinfo is not None:
            return val.astimezone(datetime.timezone.utc)
        return val.replace(tzinfo=datetime.timezone.utc)
    if isinstance(val, datetime.date):
        return datetime.datetime(val.year, val.month, val.day, tzinfo=datetime.timezone.utc)
    s = str(val).strip()
    if not s:
        return None
    norm = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.datetime.fromisoformat(norm)
        return dt.astimezone(datetime.timezone.utc) if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        pass
    if len(s) >= 10 and s[4:5] == "-" and s[7:8] == "-":
        try:
            d = datetime.date.fromisoformat(s[:10])
            return datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc)
        except ValueError:
            pass
    return None


def _seconds_to_clock(total_seconds: int) -> str:
    if total_seconds <= 0:
        return ""
    h, rem = divmod(total_seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


def _format_tailor_duration(val: t.Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, datetime.timedelta):
        return _seconds_to_clock(int(val.total_seconds()))
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return _seconds_to_clock(int(round(val)))
    s = str(val).strip()
    if not s:
        return ""
    if s.isdigit():
        return _seconds_to_clock(int(s))
    m_iso = _ISO_PT_RE.match(s)
    if m_iso and any(m_iso.groups()):
        hrs = int(m_iso.group(1) or 0)
        mins = int(m_iso.group(2) or 0)
        secs = int(round(float(m_iso.group(3) or 0)))
        return _seconds_to_clock(hrs * 3600 + mins * 60 + secs)
    if ":" in s:
        parts = [p.strip() for p in s.split(":")]
        if 2 <= len(parts) <= 3 and all(p.isdigit() for p in parts):
            nums = [int(p) for p in parts]
            if len(nums) == 3:
                hrs, mins, secs = nums
                if hrs == 0 and mins == 0 and secs == 0:
                    return ""
                return f"{hrs}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins}:{secs:02d}"
            mins, secs = nums
            if mins == 0 and secs == 0:
                return ""
            return f"{mins}:{secs:02d}"
    return s


def _format_tailor_date(val: t.Any, now: datetime.datetime | None = None) -> str:
    dt = _parse_tailor_dt(val)
    if dt is not None:
        return f"{dt.strftime('%b')} {dt.day}, {dt.year}"
    if val is None:
        return ""
    s = re.sub(r"\s+00:00:00(?:\.0+)?(?:[+-]\d\d:\d\d|Z)?$", "", str(val).strip())
    return s


def _format_tailor_rel_date(val: t.Any, now: datetime.datetime | None = None) -> str:
    dt = _parse_tailor_dt(val)
    if dt is None:
        if val is None:
            return ""
        return re.sub(r"\s+00:00:00(?:\.0+)?(?:[+-]\d\d:\d\d|Z)?$", "", str(val).strip())
    ref = now or datetime.datetime.now(datetime.timezone.utc)
    delta_sec = max(0, int((ref - dt).total_seconds()))
    days = delta_sec // 86400
    if days == 0:
        if dt.hour == 0 and dt.minute == 0 and dt.second == 0 and dt.microsecond == 0:
            return "Today"
        if delta_sec < 3600:
            mins = max(1, delta_sec // 60)
            return f"{mins} min ago"
        hrs = max(1, delta_sec // 3600)
        return "1 hour ago" if hrs == 1 else f"{hrs} hours ago"
    if days < 14:
        return "1 day ago" if days == 1 else f"{days} days ago"
    if days < 30:
        wks = max(1, days // 7)
        return "1 week ago" if wks == 1 else f"{wks} weeks ago"
    if days < 365:
        mos = max(1, days // 30)
        return "1 month ago" if mos == 1 else f"{mos} months ago"
    yrs = max(1, days // 365)
    return "1 year ago" if yrs == 1 else f"{yrs} years ago"


def _format_tailor_short_age(val: t.Any, now: datetime.datetime | None = None) -> str:
    dt = _parse_tailor_dt(val)
    if dt is None:
        if val is None:
            return ""
        s = str(val).strip()
        if not s:
            return ""
        m = _REL_UNIT_RE.match(s)
        if m:
            num = m.group(1)
            u = m.group(2).lower()
            if u.startswith("sec"):
                return "now"
            if u.startswith("min"):
                return f"{num}m"
            if u in ("hr", "hour"):
                return f"{num}h"
            if u == "day":
                return f"{num}d"
            if u in ("wk", "week"):
                return f"{num}w"
            if u in ("mo", "month"):
                return f"{num}mo"
            return f"{num}y"
        return s if len(s) <= 8 else ""
    ref = now or datetime.datetime.now(datetime.timezone.utc)
    delta_sec = max(0, int((ref - dt).total_seconds()))
    days = delta_sec // 86400
    if days == 0:
        if dt.hour == 0 and dt.minute == 0 and dt.second == 0 and dt.microsecond == 0:
            return "today"
        if delta_sec < 3600:
            return f"{max(1, delta_sec // 60)}m"
        return f"{max(1, delta_sec // 3600)}h"
    if days < 7:
        return f"{days}d"
    if days < 30:
        return f"{max(1, days // 7)}w"
    if days < 365:
        return f"{max(1, days // 30)}mo"
    return f"{max(1, days // 365)}y"


def _format_tailor_views(val: t.Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        n = float(val)
    else:
        s = str(val).strip()
        if not s:
            return ""
        m = _VIEW_NUM_RE.match(s)
        if not m:
            low = s.lower()
            return s if ("view" in low or "play" in low) else f"{s} views"
        raw_num = m.group(1).replace(",", "")
        mult_ch = (m.group(2) or "").upper()
        try:
            n = float(raw_num)
        except ValueError:
            return s if "view" in s.lower() else f"{s} views"
        if mult_ch == "K":
            n *= 1_000
        elif mult_ch == "M":
            n *= 1_000_000
        elif mult_ch == "B":
            n *= 1_000_000_000
    n_int = max(0, int(round(n)))
    if n_int >= 1_000_000_000:
        num_str = f"{n_int / 1_000_000_000:.1f}".rstrip("0").rstrip(".") + "B"
    elif n_int >= 1_000_000:
        num_str = f"{n_int / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    elif n_int >= 10_000:
        num_str = f"{round(n_int / 1_000)}K"
    elif n_int >= 1_000:
        num_str = f"{n_int / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    elif n_int == 1:
        return "1 view"
    else:
        num_str = str(n_int)
    return f"{num_str} views"


def _format_tailor_video_provider(host: t.Any) -> str:
    h = str(host or "").strip().lower()
    if h.startswith("www."):
        h = h[4:]
    if not h:
        return "Video"
    if h in _VIDEO_PROVIDERS:
        return _VIDEO_PROVIDERS[h]
    for dom, label in _VIDEO_PROVIDERS.items():
        if h.endswith("." + dom):
            return label
    return h


def _format_tailor_video_title(title_html: t.Any, host: t.Any = "") -> Markup:
    raw = str(title_html or "")
    h = str(host or "").strip().lower()
    if h.startswith("www."):
        h = h[4:]
    cleaned = raw
    if h in ("youtube.com", "m.youtube.com", "youtu.be", "youtube-nocookie.com"):
        cand = _YT_SUFFIX_RE.sub("", cleaned)
        if re.sub(r"<[^>]+>", "", cand).strip():
            cleaned = cand
    elif h == "vimeo.com":
        cand = _VIMEO_SUFFIX_RE.sub("", cleaned)
        if re.sub(r"<[^>]+>", "", cand).strip():
            cleaned = cand
    return Markup(cleaned)


_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VIMEO_PATH_RE = re.compile(r"^/(\d{6,12})(?:/[0-9a-fA-F]+)?/?$")
_TWITCH_VOD_RE = re.compile(r"^/videos/(\d+)/?$")
_DM_ID_RE = re.compile(r"^[A-Za-z0-9]+$")
_IMG_DIM_RE = re.compile(r"(\d{2,5})\s*[x×X*]\s*(\d{2,5})")
_WIKIMEDIA_THUMB_RE = re.compile(
    r"^https?://(?:upload|thumb)\.wikimedia\.org/wikipedia/([^/]+)/thumb/([^/]+/[^/]+/[^/?#]+)/\d+px-[^/?#]+$",
    re.IGNORECASE,
)
_WIKIMEDIA_ORIG_RE = re.compile(
    r"^https?://(?:upload|thumb)\.wikimedia\.org/wikipedia/([^/]+)/([^/]+/[^/]+/[^/?#]+)$",
    re.IGNORECASE,
)
_SNIPPET_ABS_DATE_RE = re.compile(
    r"^\s*([A-Z][a-z]{2,8}\s+\d{1,2},\s+\d{4})\s*(?:\.\.\.|…|[-–—·])",
)


def _parse_image_dims(val: t.Any) -> tuple[int, int] | None:
    if not val:
        return None
    m = _IMG_DIM_RE.search(str(val))
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        return None
    return (w, h)


def _format_tailor_image_res(val: t.Any) -> str:
    dims = _parse_image_dims(val)
    if not dims:
        return ""
    return f"{dims[0]} × {dims[1]}"


def _format_tailor_image_ar(val: t.Any) -> str:
    dims = _parse_image_dims(val)
    if not dims:
        return ""
    ar = max(0.58, min(2.75, dims[0] / dims[1]))
    return f"{ar:.3f}"


def _canonical_image_key(img_src: str) -> str:
    raw = (img_src or "").strip()
    if not raw:
        return ""
    m_thumb = _WIKIMEDIA_THUMB_RE.match(raw)
    if m_thumb:
        return f"wikimedia:{m_thumb.group(1).lower()}:{m_thumb.group(2).lower()}"
    m_orig = _WIKIMEDIA_ORIG_RE.match(raw)
    if m_orig and "/thumb/" not in raw.lower():
        return f"wikimedia:{m_orig.group(1).lower()}:{m_orig.group(2).lower()}"
    try:
        p = urlparse(raw)
        host = (p.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host and p.path:
            return f"img:{host}{p.path}" + (f"?{p.query}" if p.query else "")
    except Exception:
        pass
    return raw


def _image_quality_score(r: t.Any) -> tuple[int, int]:
    dims = _parse_image_dims(_get_result_field(r, "resolution", ""))
    area = (dims[0] * dims[1]) if dims else 0
    img_src = str(_get_result_field(r, "img_src", "") or "")
    is_non_thumb = 0 if "/thumb/" in img_src.lower() else 1
    return (area, is_non_thumb)


def _dedupe_image_results(items: list[t.Any]) -> list[t.Any]:
    out: list[t.Any] = []
    key_to_out_idx: dict[str, int] = {}
    for r in items:
        tpl = str(_get_result_field(r, "template", "") or "")
        if tpl != "images.html":
            out.append(r)
            continue
        img_src = str(_get_result_field(r, "img_src", "") or _get_result_field(r, "url", "") or "")
        key = _canonical_image_key(img_src)
        if not key:
            out.append(r)
            continue
        prev_idx = key_to_out_idx.get(key)
        if prev_idx is None:
            key_to_out_idx[key] = len(out)
            out.append(r)
        elif _image_quality_score(r) > _image_quality_score(out[prev_idx]):
            out[prev_idx] = r
    return out
_SNIPPET_REL_DATE_RE = re.compile(
    r"^\s*(\d+\s+(?:sec(?:ond)?|min(?:ute)?|hr|hour|day|wk|week|mo|month|yr|year)s?\s+ago)\s*(?:\.\.\.|…|[-–—·])",
    re.IGNORECASE,
)


def _extract_watchable_video_info(url: str) -> dict[str, str] | None:
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    host = (parsed.netloc or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path or ""

    if host in ("youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"):
        vid = ""
        if host == "youtu.be":
            vid = path.strip("/").split("/")[0]
        elif path == "/watch":
            vid = (parse_qs(parsed.query).get("v") or [""])[0]
        elif path.startswith("/shorts/"):
            vid = path.split("/shorts/", 1)[1].split("/")[0]
        elif path.startswith("/live/"):
            vid = path.split("/live/", 1)[1].split("/")[0]
        if _YT_ID_RE.fullmatch(vid):
            return {
                "key": f"yt:{vid}",
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
                "iframe_src": f"https://www.youtube-nocookie.com/embed/{vid}",
                "upgrade_thumb": "1",
            }
        return None

    if host == "vimeo.com":
        m = _VIMEO_PATH_RE.fullmatch(path)
        if m:
            vid = m.group(1)
            return {
                "key": f"vimeo:{vid}",
                "thumbnail": "",
                "iframe_src": f"https://player.vimeo.com/video/{vid}",
                "upgrade_thumb": "",
            }
        return None

    if host == "dailymotion.com" and path.startswith("/video/"):
        vid = path.split("/video/", 1)[1].split("/")[0].split("_")[0]
        if _DM_ID_RE.fullmatch(vid):
            return {
                "key": f"dm:{vid}",
                "thumbnail": f"https://www.dailymotion.com/thumbnail/video/{vid}",
                "iframe_src": f"https://www.dailymotion.com/embed/video/{vid}",
                "upgrade_thumb": "",
            }
        return None

    if host in ("twitch.tv", "m.twitch.tv"):
        m = _TWITCH_VOD_RE.fullmatch(path)
        if m:
            return {
                "key": f"twitch:{m.group(1)}",
                "thumbnail": "",
                "iframe_src": "",
                "upgrade_thumb": "",
            }
        return None

    return None


def _extract_leading_snippet_date(content: t.Any) -> datetime.datetime | str | None:
    if not content:
        return None
    plain = html.unescape(re.sub(r"<[^>]+>", "", str(content))).replace("\xa0", " ").strip()
    if not plain:
        return None
    head = plain[:80]
    m_abs = _SNIPPET_ABS_DATE_RE.match(head)
    if m_abs:
        raw_d = re.sub(r"\s+", " ", m_abs.group(1).strip())
        for fmt in ("%b %d, %Y", "%B %d, %Y"):
            try:
                dt = datetime.datetime.strptime(raw_d, fmt)
                return dt.replace(tzinfo=datetime.timezone.utc)
            except ValueError:
                continue
    m_rel = _SNIPPET_REL_DATE_RE.match(head)
    if m_rel:
        return m_rel.group(1).strip()
    return None


def _set_result_field(r: t.Any, key: str, value: t.Any) -> None:
    try:
        r[key] = value
    except Exception:
        try:
            setattr(r, key, value)
        except Exception:
            pass


def _get_result_field(r: t.Any, key: str, default: t.Any = None) -> t.Any:
    try:
        val = getattr(r, key)
        return default if val is None else val
    except Exception:
        if isinstance(r, dict):
            return r.get(key, default)
        return default


_STASHED_VIDEO_THUMBS: "OrderedDict[str, str]" = OrderedDict()
_STASHED_VIDEO_THUMBS_LOCK = threading.Lock()
_NON_MAIN_LEGACY_KEYS = ("suggestion", "answer", "correction", "infobox", "engine_data")


def _stash_video_thumb(key: str, thumb: str) -> None:
    if not key or not thumb:
        return
    with _STASHED_VIDEO_THUMBS_LOCK:
        _STASHED_VIDEO_THUMBS[key] = thumb
        _STASHED_VIDEO_THUMBS.move_to_end(key)
        while len(_STASHED_VIDEO_THUMBS) > 256:
            _STASHED_VIDEO_THUMBS.popitem(last=False)


def _get_stashed_video_thumb(key: str) -> str:
    if not key:
        return ""
    with _STASHED_VIDEO_THUMBS_LOCK:
        return _STASHED_VIDEO_THUMBS.get(key, "")


def _enrich_video_result(r: t.Any, info: dict[str, str] | None = None) -> None:
    url = str(_get_result_field(r, "url", "") or "")
    vinfo = info if info is not None else _extract_watchable_video_info(url)
    if vinfo:
        if vinfo["iframe_src"] and not _get_result_field(r, "iframe_src", ""):
            _set_result_field(r, "iframe_src", vinfo["iframe_src"])
        cur_thumb = str(_get_result_field(r, "thumbnail", "") or "")
        if vinfo["thumbnail"] and (not cur_thumb or (vinfo["upgrade_thumb"] and "ytimg.com" not in cur_thumb)):
            _set_result_field(r, "thumbnail", vinfo["thumbnail"])
        elif not cur_thumb and vinfo["key"]:
            stashed = _get_stashed_video_thumb(vinfo["key"])
            if stashed:
                _set_result_field(r, "thumbnail", stashed)

    if not _get_result_field(r, "publishedDate", None):
        inferred = _extract_leading_snippet_date(_get_result_field(r, "content", ""))
        if inferred is not None:
            _set_result_field(r, "publishedDate", inferred)
            if isinstance(inferred, datetime.datetime) and not _get_result_field(r, "pubdate", ""):
                _set_result_field(r, "pubdate", inferred.strftime("%Y-%m-%d %H:%M:%S"))


def _recompute_template_groups(items: list[t.Any]) -> None:
    cur_tpl = None
    prev = None
    for item in items:
        _set_result_field(item, "open_group", False)
        _set_result_field(item, "close_group", False)
        tpl = _get_result_field(item, "template", "default.html") or "default.html"
        if cur_tpl != tpl:
            _set_result_field(item, "open_group", True)
            if prev is not None:
                _set_result_field(prev, "close_group", True)
        cur_tpl = tpl
        prev = item
    if prev is not None:
        _set_result_field(prev, "close_group", True)


def _prepare_tailor_results(
    results: t.Sequence[t.Any] | None,
    is_videos_tab: bool = False,
    selected_categories: t.Sequence[str] = (),
) -> list[t.Any]:
    items = list(results or [])
    if not items:
        return items

    if is_videos_tab:
        for r in items:
            _enrich_video_result(r)
        return items

    cats = list(selected_categories or [])
    if cats and "images" in cats and len(cats) == 1:
        return _dedupe_image_results(items)
    if cats and "general" not in cats:
        return items

    vid_indices: list[int] = []
    vid_infos: dict[int, dict[str, str] | None] = {}
    has_explicit_video = False

    for idx, r in enumerate(items):
        tpl = str(_get_result_field(r, "template", "default.html") or "default.html")
        if tpl == "videos.html":
            has_explicit_video = True
            vid_indices.append(idx)
            vid_infos[idx] = _extract_watchable_video_info(str(_get_result_field(r, "url", "") or ""))
        elif tpl in ("default.html", ""):
            info = _extract_watchable_video_info(str(_get_result_field(r, "url", "") or ""))
            if info is not None:
                vid_indices.append(idx)
                vid_infos[idx] = info

    if not vid_indices:
        return items

    first_vid_idx = vid_indices[0]
    if len(vid_indices) < 2 and not has_explicit_video and first_vid_idx >= 5:
        return items

    vid_idx_set = set(vid_indices)
    seen_keys: set[str] = set()
    shelf_items: list[t.Any] = []
    for idx in vid_indices:
        r = items[idx]
        info = vid_infos.get(idx)
        dedup_key = (info or {}).get("key") or str(_get_result_field(r, "url", "") or "")
        if dedup_key and dedup_key in seen_keys:
            continue
        if dedup_key:
            seen_keys.add(dedup_key)
        _set_result_field(r, "template", "videos.html")
        _enrich_video_result(r, info)
        shelf_items.append(r)
        if len(shelf_items) >= 8:
            break

    non_vid_before = [items[i] for i in range(first_vid_idx) if i not in vid_idx_set]
    non_vid_after = [items[i] for i in range(first_vid_idx, len(items)) if i not in vid_idx_set]
    reordered = non_vid_before + shelf_items + non_vid_after
    _recompute_template_groups(reordered)
    return reordered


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
        self._theme_set: frozenset[str] = frozenset()
        self.info = PluginInfo(
            id=self.id,
            name=gettext("Tailor themes"),
            description=gettext("Clean, responsive desktop & mobile themes (Tailor & Catppuccin)"),
            preference_section=None,
        )

    def on_result(self, request: t.Any, search: t.Any, result: t.Any) -> bool:
        if not self._theme_set:
            return True
        prefs = getattr(request, "preferences", None)
        if prefs is None:
            return True
        try:
            theme = str(prefs.get_value("theme") or "")
        except Exception:
            return True
        if theme not in self._theme_set:
            return True

        if isinstance(result, dict) and any(k in result for k in _NON_MAIN_LEGACY_KEYS):
            return True

        tpl = str(_get_result_field(result, "template", "default.html") or "default.html")
        if tpl != "default.html":
            return True

        cur_thumb = str(_get_result_field(result, "thumbnail", "") or "")
        cur_img = str(_get_result_field(result, "img_src", "") or "")
        if cur_thumb or cur_img:
            url = str(_get_result_field(result, "url", "") or "")
            vinfo = _extract_watchable_video_info(url)
            if vinfo is not None and not vinfo["thumbnail"]:
                _stash_video_thumb(vinfo["key"], cur_thumb or cur_img)
            if cur_thumb:
                _set_result_field(result, "thumbnail", "")
            if cur_img:
                _set_result_field(result, "img_src", "")
        return True

    def pre_search(self, request: "SXNG_Request", search: "SearchWithPlugins") -> bool:
        from searx.plugins.tailor.browser_search import on_pre_search

        return on_pre_search(request, search)

    def post_search(self, request: "SXNG_Request", search: "SearchWithPlugins") -> None:
        from searx.plugins.tailor.browser_search import on_post_search

        on_post_search(request, search)
        return None

    def init(self, app: "flask.Flask") -> bool:
        from searx import webapp, webutils
        from searx.extended_types import sxng_request
        from searx.plugins.tailor.proxy import get_proxy_status, install_outbound_proxy, probe_proxy

        install_outbound_proxy()

        palettes = _discover_palettes()
        if not palettes:
            self.log.error("No Tailor CSS palettes found in %s", PALETTES_DIR)
            return False

        theme_names = tuple(palettes.keys())
        self._theme_set = frozenset(theme_names)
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
        asst_js_path = STATIC_DIR / "assistant.js"
        asst_js_bytes = asst_js_path.read_bytes() if asst_js_path.is_file() else b""
        asst_js_etag = hashlib.sha256(asst_js_bytes).hexdigest()[:10] if asst_js_bytes else "0"
        pr_js_path = STATIC_DIR / "proofread.js"
        pr_js_bytes = pr_js_path.read_bytes() if pr_js_path.is_file() else b""
        pr_js_etag = hashlib.sha256(pr_js_bytes).hexdigest()[:10] if pr_js_bytes else "0"
        sw_template = (STATIC_DIR / "sw.js").read_text(encoding="utf-8") if (STATIC_DIR / "sw.js").is_file() else ""

        icon_blobs: dict[str, tuple[bytes, str, str]] = {}
        icon_mime_map = {
            ".png": "image/png",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
        }
        if ICONS_DIR.is_dir():
            for icon_file in sorted(ICONS_DIR.iterdir()):
                if icon_file.is_file() and icon_file.suffix.lower() in icon_mime_map:
                    raw_icon = icon_file.read_bytes()
                    icon_blobs[icon_file.name] = (
                        raw_icon,
                        icon_mime_map[icon_file.suffix.lower()],
                        hashlib.sha256(raw_icon).hexdigest()[:10],
                    )

        css_bundles: dict[str, bytes] = {}
        css_etags: dict[str, str] = {}
        palette_bg_colors: dict[str, dict[str, str]] = {}
        for name, pal_bytes in palettes.items():
            merged = pal_bytes + b"\n" + base_css
            css_bundles[name] = merged
            css_etags[name] = hashlib.sha256(merged).hexdigest()[:10]
            palette_bg_colors[name] = _extract_palette_bg_colors(pal_bytes)

        sw_hash_src = hashlib.sha256()
        sw_hash_src.update(js_bytes)
        sw_hash_src.update(asst_js_bytes)
        sw_hash_src.update(pr_js_bytes)
        sw_hash_src.update(sw_template.encode("utf-8"))
        for k in sorted(css_etags):
            sw_hash_src.update(css_etags[k].encode("utf-8"))
        for k in sorted(icon_blobs):
            sw_hash_src.update(icon_blobs[k][2].encode("utf-8"))
        sw_version = sw_hash_src.hexdigest()[:10]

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

            @app.route("/tailor/static/assistant.js", methods=["GET"], endpoint="tailor_assistant_js")
            def tailor_assistant_js():
                if not asst_js_bytes:
                    flask.abort(404)
                if flask.request.if_none_match and asst_js_etag in flask.request.if_none_match:
                    return flask.Response(status=304)
                resp = flask.Response(asst_js_bytes, mimetype="application/javascript")
                resp.set_etag(asst_js_etag)
                resp.headers["Cache-Control"] = "public, max-age=86400"
                return resp

            @app.route("/tailor/static/proofread.js", methods=["GET"], endpoint="tailor_proofread_js")
            def tailor_proofread_js():
                if not pr_js_bytes:
                    flask.abort(404)
                if flask.request.if_none_match and pr_js_etag in flask.request.if_none_match:
                    return flask.Response(status=304)
                resp = flask.Response(pr_js_bytes, mimetype="application/javascript")
                resp.set_etag(pr_js_etag)
                resp.headers["Cache-Control"] = "public, max-age=86400"
                return resp

            @app.route("/tailor/static/icons/<icon_name>", methods=["GET"], endpoint="tailor_pwa_icon")
            def tailor_pwa_icon(icon_name: str):
                entry = icon_blobs.get(icon_name)
                if entry is None:
                    flask.abort(404)
                raw_icon, mime, etag = entry
                if flask.request.if_none_match and etag in flask.request.if_none_match:
                    return flask.Response(status=304)
                resp = flask.Response(raw_icon, mimetype=mime)
                resp.set_etag(etag)
                resp.headers["Cache-Control"] = "public, max-age=604800"
                return resp

            @app.route("/tailor/manifest.webmanifest", methods=["GET"], endpoint="tailor_pwa_manifest")
            def tailor_pwa_manifest():
                req_theme = str(flask.request.args.get("theme") or "").strip()
                req_style = str(flask.request.args.get("style") or "").strip()
                if not req_theme and hasattr(sxng_request, "preferences"):
                    req_theme = str(sxng_request.preferences.get_value("theme") or "")
                if not req_style and hasattr(sxng_request, "preferences"):
                    req_style = str(sxng_request.preferences.get_value("simple_style") or "auto")
                pal = palette_bg_colors.get(req_theme) or next(iter(palette_bg_colors.values()), {"dark": "#19191b", "black": "#0e0e10", "light": "#fcfcfa"})
                bg = pal["light"] if req_style == "light" else (pal["black"] if req_style == "black" else pal["dark"])

                app_prefix = flask.url_for("index")
                inst_name = str(webapp.settings.get("general", {}).get("instance_name") or "SearXNG").strip() or "SearXNG"

                def _ic_url(fname: str) -> str:
                    et = icon_blobs[fname][2] if fname in icon_blobs else sw_version
                    return f"{app_prefix}tailor/static/icons/{fname}?v={et}"

                icons_list: list[dict[str, str]] = []
                if "icon-192.png" in icon_blobs:
                    icons_list.append({"src": _ic_url("icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"})
                if "icon-512.png" in icon_blobs:
                    icons_list.append({"src": _ic_url("icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"})
                if "icon-maskable-512.png" in icon_blobs:
                    icons_list.append({"src": _ic_url("icon-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"})
                if "icon.svg" in icon_blobs:
                    icons_list.append({"src": _ic_url("icon.svg"), "sizes": "any", "type": "image/svg+xml", "purpose": "any"})

                shortcut_icons = (
                    [{"src": _ic_url("icon-192.png"), "sizes": "192x192", "type": "image/png"}]
                    if "icon-192.png" in icon_blobs
                    else []
                )
                manifest_obj = {
                    "id": app_prefix,
                    "name": inst_name,
                    "short_name": inst_name,
                    "description": f"{inst_name} — private metasearch",
                    "start_url": app_prefix,
                    "scope": app_prefix,
                    "display": "standalone",
                    "orientation": "any",
                    "background_color": bg,
                    "theme_color": bg,
                    "categories": ["utilities", "productivity"],
                    "icons": icons_list,
                    "shortcuts": [
                        {
                            "name": "New Search",
                            "short_name": "Search",
                            "url": app_prefix,
                            "icons": shortcut_icons,
                        },
                        {
                            "name": "Assistant",
                            "short_name": "Assistant",
                            "url": f"{app_prefix}assistant",
                            "icons": shortcut_icons,
                        },
                        {
                            "name": "Proofread",
                            "short_name": "Proofread",
                            "url": f"{app_prefix}proofread",
                            "icons": shortcut_icons,
                        },
                        {
                            "name": "Preferences",
                            "short_name": "Settings",
                            "url": flask.url_for("preferences"),
                            "icons": shortcut_icons,
                        },
                    ],
                }
                body = json.dumps(manifest_obj, indent=2).encode("utf-8")
                etag = hashlib.sha256(body).hexdigest()[:10]
                if flask.request.if_none_match and etag in flask.request.if_none_match:
                    return flask.Response(status=304)
                resp = flask.Response(body, mimetype="application/manifest+json")
                resp.set_etag(etag)
                resp.headers["Cache-Control"] = "public, max-age=3600"
                return resp

            @app.route("/tailor/sw.js", methods=["GET"], endpoint="tailor_pwa_sw")
            def tailor_pwa_sw():
                if not sw_template:
                    flask.abort(404)
                app_prefix = flask.url_for("index")
                rendered = sw_template.replace("__TAILOR_SW_VERSION__", sw_version).replace(
                    "__TAILOR_APP_PREFIX__", app_prefix
                )
                resp = flask.Response(rendered.encode("utf-8"), mimetype="application/javascript")
                resp.headers["Service-Worker-Allowed"] = app_prefix
                resp.headers["Cache-Control"] = "no-cache, max-age=0"
                return resp

            orig_custom_url_for = webapp.custom_url_for
            theme_set = frozenset(theme_names)

            try:
                from searx import favicons as favicons_pkg
                from searx.favicons import cache as favicon_cache_mod
                from searx.favicons import proxy as favicon_proxy_mod

                empty_fav_path = ICONS_DIR / "empty_favicon.svg"
                empty_fav_bytes = empty_fav_path.read_bytes() if empty_fav_path.is_file() else b""
                empty_fav_etag = (
                    hashlib.sha256(empty_fav_bytes).hexdigest()[:16] if empty_fav_bytes else "tailor-empty"
                )

                cfg_cls = type(favicon_proxy_mod.CFG)
                orig_cls_favicon = cfg_cls.favicon

                def _tailor_cls_favicon(cfg_self: t.Any, **replacements: t.Any):
                    if replacements.get("theme") in theme_set and empty_fav_path.is_file():
                        return empty_fav_path, "image/svg+xml"
                    path, mime = orig_cls_favicon(cfg_self, **replacements)
                    if not path.is_file() and replacements.get("theme") in theme_set:
                        return orig_cls_favicon(cfg_self, **{**replacements, "theme": "simple"})
                    return path, mime

                cfg_cls.favicon = _tailor_cls_favicon  # type: ignore[method-assign]
                favicon_proxy_mod.DEFAULT_FAVICON_URL.clear()

                resolver_map = favicon_proxy_mod.CFG.resolver_map
                resolver_map["tailor"] = TAILOR_FAVICON_RESOLVER_FQN
                if "duckduckgo" in resolver_map:
                    resolver_map["duckduckgo"] = TAILOR_FAVICON_RESOLVER_FQN

                cache_obj = getattr(favicon_cache_mod, "CACHE", None)
                cache_cfg = getattr(cache_obj, "cfg", None)
                if cache_cfg is not None and hasattr(cache_cfg, "BLOB_MAX_BYTES"):
                    if int(cache_cfg.BLOB_MAX_BYTES or 0) < 65536:
                        cache_cfg.BLOB_MAX_BYTES = 65536

                if cache_obj is not None and hasattr(cache_obj, "properties") and hasattr(cache_obj, "connect"):
                    try:
                        conn = cache_obj.connect()
                        try:
                            if cache_obj.properties(TAILOR_FAVICON_CACHE_VER_KEY) != "1":
                                with conn:
                                    conn.execute(
                                        "DELETE FROM blob_map WHERE sha256 = ?",
                                        (favicon_cache_mod.FALLBACK_ICON,),
                                    )
                                cache_obj.properties.set(TAILOR_FAVICON_CACHE_VER_KEY, "1")
                        finally:
                            conn.close()
                    except Exception:
                        self.log.warning("Failed to clear stale fallback favicons", exc_info=True)

                @functools.lru_cache(maxsize=4096)
                def _cached_favicon_proxy_url(proxy_path: str, secret_key: str, host: str) -> str:
                    sig = webutils.new_hmac(secret_key, host.encode("utf-8"))
                    return f"{proxy_path}?{urlencode({'authority': host, 'h': sig})}"

                def _tailor_favicon_url(authority: str) -> str:
                    host = _normalize_favicon_authority(authority)
                    if not host:
                        return ""
                    rmap = favicon_proxy_mod.CFG.resolver_map
                    if not rmap:
                        return ""
                    if flask.has_request_context() and hasattr(sxng_request, "preferences"):
                        resolver = str(sxng_request.preferences.get_value("favicon_resolver") or "")
                        if not resolver or resolver not in rmap:
                            return ""
                        proxy_path = flask.url_for("favicon_proxy")
                    else:
                        proxy_path = "/favicon_proxy"
                    return _cached_favicon_proxy_url(proxy_path, favicon_proxy_mod.CFG.secret_key, host)

                def _tailor_favicon_proxy():
                    raw_auth = str(sxng_request.args.get("authority") or "")
                    if not raw_auth or "/" in raw_auth:
                        return "", 400
                    if not webutils.is_hmac_of(
                        favicon_proxy_mod.CFG.secret_key,
                        raw_auth.encode("utf-8"),
                        str(sxng_request.args.get("h") or ""),
                    ):
                        return "", 400
                    resolver = str(sxng_request.preferences.get_value("favicon_resolver") or "")
                    if not resolver or resolver not in favicon_proxy_mod.CFG.resolver_map:
                        return "", 400

                    norm_auth = _normalize_favicon_authority(raw_auth) or raw_auth
                    data, mime = favicon_proxy_mod.search_favicon(resolver, norm_auth)
                    hit_max_age = max(int(getattr(favicon_proxy_mod.CFG, "max_age", 604800) or 604800), 604800)
                    miss_max_age = min(hit_max_age, 604800)

                    if data is not None and mime is not None:
                        etag = hashlib.sha256(data).hexdigest()[:16]
                        cache_hdr = f"private, max-age={hit_max_age}, immutable"
                        if flask.request.if_none_match.contains_weak(etag):
                            r304 = flask.Response(status=304)
                            r304.set_etag(etag)
                            r304.headers["Cache-Control"] = cache_hdr
                            return r304
                        resp = flask.Response(data, mimetype=mime)
                        resp.set_etag(etag)
                        resp.headers["Cache-Control"] = cache_hdr
                        return resp

                    theme = str(sxng_request.preferences.get_value("theme") or "")
                    miss_hdr = f"private, max-age={miss_max_age}, immutable"
                    if theme in theme_set and empty_fav_bytes:
                        if flask.request.if_none_match.contains_weak(empty_fav_etag):
                            r304 = flask.Response(status=304)
                            r304.set_etag(empty_fav_etag)
                            r304.headers["Cache-Control"] = miss_hdr
                            return r304
                        resp = flask.Response(empty_fav_bytes, mimetype="image/svg+xml")
                        resp.set_etag(empty_fav_etag)
                        resp.headers["Cache-Control"] = miss_hdr
                        return resp

                    fav, mimetype = favicon_proxy_mod.CFG.favicon(theme=theme)
                    resp = flask.send_from_directory(fav.parent, fav.name, mimetype=mimetype)
                    resp.headers["Cache-Control"] = miss_hdr
                    return resp

                favicon_proxy_mod.favicon_url = _tailor_favicon_url
                favicons_pkg.favicon_url = _tailor_favicon_url
                favicon_proxy_mod.favicon_proxy = _tailor_favicon_proxy
                favicons_pkg.favicon_proxy = _tailor_favicon_proxy
                if "favicon_proxy" in app.view_functions:
                    app.view_functions["favicon_proxy"] = _tailor_favicon_proxy
            except Exception:
                self.log.warning("Favicon resolver/cache hook failed", exc_info=True)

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
                        if arg_filename == "assistant.js":
                            return f"{app_prefix}tailor/static/assistant.js?v={asst_js_etag}"
                        if arg_filename == "proofread.js":
                            return f"{app_prefix}tailor/static/proofread.js?v={pr_js_etag}"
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

            app.jinja_env.filters["tailor_date"] = _format_tailor_date
            app.jinja_env.filters["tailor_rel_date"] = _format_tailor_rel_date
            app.jinja_env.filters["tailor_short_age"] = _format_tailor_short_age
            app.jinja_env.filters["tailor_duration"] = _format_tailor_duration
            app.jinja_env.filters["tailor_views"] = _format_tailor_views
            app.jinja_env.filters["tailor_video_provider"] = _format_tailor_video_provider
            app.jinja_env.filters["tailor_video_title"] = _format_tailor_video_title
            app.jinja_env.filters["tailor_image_res"] = _format_tailor_image_res
            app.jinja_env.filters["tailor_image_ar"] = _format_tailor_image_ar
            app.jinja_env.filters["tailor_prepare_results"] = _prepare_tailor_results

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

            @app.route("/tailor/appearance", methods=["POST"], endpoint="tailor_set_appearance")
            def tailor_set_appearance():
                if flask.request.headers.get("X-Tailor-Sync") != "1":
                    return flask.jsonify({"error": "Missing sync header"}), 400
                try:
                    from searx.plugins.tailor.accounts import _require_csrf, save_user_preferences
                except Exception:
                    _require_csrf = None
                    save_user_preferences = None
                if _require_csrf is not None and not _require_csrf():
                    return flask.jsonify({"error": "Cross-origin request blocked"}), 403

                data = flask.request.get_json(silent=True) or {}
                style = str(data.get("style") or "").strip().lower()
                if style not in ("auto", "light", "dark", "black"):
                    return flask.jsonify({"error": "Invalid appearance style"}), 400

                if not hasattr(sxng_request, "preferences"):
                    return flask.jsonify({"error": "Preferences unavailable"}), 500

                kv_setting = sxng_request.preferences.key_value_settings.get("simple_style")
                if kv_setting is not None and kv_setting.locked:
                    return flask.jsonify({"error": "Appearance setting is locked"}), 403

                try:
                    sxng_request.preferences.parse_dict({"simple_style": style})
                except Exception:
                    return flask.jsonify({"error": "Failed to apply appearance"}), 400

                resp = flask.jsonify({"ok": True, "style": style})
                resp.headers["Cache-Control"] = "no-store"
                sxng_request.preferences.save(resp)
                user = getattr(flask.g, "tailor_user", None)
                if user is not None and save_user_preferences is not None:
                    save_user_preferences(user["id"], sxng_request.preferences, resp)
                return resp

            @app.route("/tailor/goto", methods=["GET"], endpoint="tailor_goto")
            def tailor_goto():
                from searx.plugins.tailor.browser_search import handle_goto_request

                return handle_goto_request()

            @app.route("/tailor/proxy-status", methods=["GET"], endpoint="tailor_proxy_status_get")
            def tailor_proxy_status_get():
                resp = flask.jsonify(get_proxy_status())
                resp.headers["Cache-Control"] = "no-store"
                return resp

            @app.route("/tailor/proxy-status/check", methods=["POST"], endpoint="tailor_proxy_status_check")
            def tailor_proxy_status_check():
                if flask.request.headers.get("X-Tailor-Sync") != "1":
                    return flask.jsonify({"error": "Missing sync header"}), 400
                try:
                    from searx.plugins.tailor.accounts import _require_csrf
                except Exception:
                    _require_csrf = None
                if _require_csrf is not None and not _require_csrf():
                    return flask.jsonify({"error": "Cross-origin request blocked"}), 403
                probe_proxy(force=True, timeout=1.5)
                resp = flask.jsonify(get_proxy_status())
                resp.headers["Cache-Control"] = "no-store"
                return resp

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

                cur_theme = "tailor"
                cur_style = "auto"
                if hasattr(sxng_request, "preferences"):
                    cur_theme = str(sxng_request.preferences.get_value("theme") or "tailor")
                    cur_style = str(sxng_request.preferences.get_value("simple_style") or "auto")
                pal = palette_bg_colors.get(cur_theme) or next(
                    iter(palette_bg_colors.values()),
                    {"dark": "#19191b", "black": "#0e0e10", "light": "#fcfcfa"},
                )
                app_prefix = flask.url_for("index")

                def _ic(fname: str) -> str:
                    et = icon_blobs[fname][2] if fname in icon_blobs else sw_version
                    return f"{app_prefix}tailor/static/icons/{fname}?v={et}"

                return {
                    "tailor_themes": list(theme_names),
                    "tailor_has_domains": "tailor_domains_get" in app.view_functions,
                    "tailor_has_accounts": "tailor_account_status" in app.view_functions,
                    "tailor_has_ai": ai_registered,
                    "tailor_has_assistant": "tailor_assistant_page" in app.view_functions,
                    "tailor_has_proofread": "tailor_proofread_page" in app.view_functions,
                    "tailor_ai_enabled": ai_active,
                    "tailor_ai_ready": ai_ready,
                    "tailor_proxy_status": get_proxy_status(),
                    "tailor_pwa_style": cur_style,
                    "tailor_pwa_bg_dark": pal["black"] if cur_style == "black" else pal["dark"],
                    "tailor_pwa_bg_light": pal["light"],
                    "tailor_pwa_manifest_url": f"{app_prefix}tailor/manifest.webmanifest?theme={cur_theme}&style={cur_style}",
                    "tailor_pwa_sw_url": f"{app_prefix}tailor/sw.js",
                    "tailor_pwa_apple_icon": _ic("apple-touch-icon.png"),
                    "tailor_pwa_icon_svg": _ic("icon.svg"),
                    "tailor_pwa_icon_192": _ic("icon-192.png"),
                }

        return True
