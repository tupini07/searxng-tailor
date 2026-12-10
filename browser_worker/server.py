# SPDX-License-Identifier: AGPL-3.0-or-later
"""Resident Camoufox browser worker for Google and Brave web search + on-click URL uncloaking."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import contextlib
import errno
import hmac
import html
import logging
import os
import random
import re
import socket
import time
import typing as t
from urllib.parse import parse_qs, quote_plus, urlencode, urljoin, urlparse

from aiohttp import web

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("tailor.browser_worker")

HOST = os.environ.get("BROWSER_WORKER_HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(os.environ.get("BROWSER_WORKER_PORT", "8091"))
WORKER_SECRET = os.environ.get("BROWSER_WORKER_SECRET", "").strip()
OUTBOUND_PROXY = os.environ.get("OUTBOUND_PROXY", "").strip()

DIRECT_COOLDOWN_SECONDS = max(60.0, float(os.environ.get("DIRECT_COOLDOWN_SECONDS", "900")))
DIRECT_MAX_COOLDOWN_SECONDS = max(DIRECT_COOLDOWN_SECONDS, float(os.environ.get("DIRECT_MAX_COOLDOWN_SECONDS", "3600")))
PROXY_IDLE_CLOSE_SECONDS = max(60.0, float(os.environ.get("PROXY_IDLE_CLOSE_SECONDS", "300")))
CONTEXT_MAX_SEARCHES = max(10, int(os.environ.get("CONTEXT_MAX_SEARCHES", "50")))
BROWSER_MAX_RSS_MB = max(512, int(os.environ.get("BROWSER_MAX_RSS_MB", "950")))
PAGE_TIMEOUT_MS = max(3000, int(os.environ.get("PAGE_TIMEOUT_MS", "9000")))
MAX_CONCURRENT_PAGES = max(2, int(os.environ.get("MAX_CONCURRENT_PAGES", "4")))
RESOLVE_CACHE_SIZE = max(256, int(os.environ.get("RESOLVE_CACHE_SIZE", "4096")))
SEARCH_CACHE_TTL_SECONDS = max(0.0, float(os.environ.get("SEARCH_CACHE_TTL_SECONDS", "300")))
SEARCH_CACHE_SIZE = max(32, int(os.environ.get("SEARCH_CACHE_SIZE", "256")))

# Global cross-user throughput & human pacing budgets
GOOGLE_MIN_INTERVAL_MS = max(100, int(os.environ.get("GOOGLE_MIN_INTERVAL_MS", "750")))
BRAVE_MIN_INTERVAL_MS = max(100, int(os.environ.get("BRAVE_MIN_INTERVAL_MS", "550")))
RESOLVE_MIN_INTERVAL_MS = max(50, int(os.environ.get("RESOLVE_MIN_INTERVAL_MS", "350")))
GOOGLE_MAX_RPM = max(2, int(os.environ.get("GOOGLE_MAX_RPM", "16")))
BRAVE_MAX_RPM = max(2, int(os.environ.get("BRAVE_MAX_RPM", "22")))
RESOLVE_MAX_RPM = max(4, int(os.environ.get("RESOLVE_MAX_RPM", "24")))
MAX_QUEUE_WAIT_SECONDS = max(1.5, float(os.environ.get("MAX_QUEUE_WAIT_SECONDS", "8.0")))

BLOCK_RESOURCE_TYPES = frozenset({"image", "media", "font", "beacon", "websocket"})
BLOCK_URL_SUBSTRINGS = (
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "google-analytics.com",
    "googletagmanager.com",
    "play.google.com/log",
    "gstatic.com/og/",
)

GOOGLE_CONSENT_COOKIE = {
    "name": "SOCS",
    "value": "CAISHAgBEhJnd3NfMjAyNDA5MTAtMF9SQzIaAmVuIAEaBgiA_L23Bg",
    "domain": ".google.com",
    "path": "/",
}

KNOWN_SITE_HOSTS: dict[str, str] = {
    "reddit": "www.reddit.com",
    "youtube": "www.youtube.com",
    "github": "github.com",
    "gitlab": "gitlab.com",
    "stack overflow": "stackoverflow.com",
    "stackexchange": "stackexchange.com",
    "wikipedia": "en.wikipedia.org",
    "medium": "medium.com",
    "quora": "www.quora.com",
    "x": "x.com",
    "twitter": "x.com",
    "facebook": "www.facebook.com",
    "instagram": "www.instagram.com",
    "linkedin": "www.linkedin.com",
    "tiktok": "www.tiktok.com",
    "hacker news": "news.ycombinator.com",
    "amazon": "www.amazon.com",
    "imdb": "www.imdb.com",
    "npm": "www.npmjs.com",
    "pypi": "pypi.org",
    "crates.io": "crates.io",
}

_DATE_PREFIX_RE = re.compile(
    r"^(?P<date>(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},\s+\d{4}"
    r"|\d{4}-\d{2}-\d{2}"
    r"|\d+\s+(?:minute|hour|day|week|month|year)s?\s+ago)"
    r"\s*(?:—|–|-|·)\s*",
    re.IGNORECASE,
)
_BRAVE_TOKEN_RE = re.compile(r"/go/v1(?:/|#)([\w-]{40,})")
_META_REFRESH_RE = re.compile(
    r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+content=["\'][^"\']*url=([^"\'>\s]+)',
    re.IGNORECASE,
)
_JS_LOCATION_RE = re.compile(
    r'(?:window\.)?location(?:\.href|\.replace)?\s*(?:=|\()\s*["\'](https?://[^"\']+)["\']',
    re.IGNORECASE,
)
_BRAVE_DEST_RE = re.compile(
    r'class=["\'][^"\']*destination[^"\']*["\'][^>]*>([^<]+)<',
    re.IGNORECASE,
)
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_DOMAIN_LIKE_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?::\d{2,5})?$", re.IGNORECASE)
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _extract_youtube_id(url: str) -> str:
    if not url or not url.startswith(("http://", "https://")):
        return ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "youtu.be":
        cand = (parsed.path or "").strip("/").split("/")[0]
        return cand if _YT_ID_RE.match(cand) else ""
    if host == "youtube.com" or host.endswith(".youtube.com"):
        if parsed.path == "/watch":
            vals = parse_qs(parsed.query).get("v")
            if vals and _YT_ID_RE.match(vals[0]):
                return vals[0]
        parts = [p for p in (parsed.path or "").strip("/").split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v") and _YT_ID_RE.match(parts[1]):
            return parts[1]
    return ""


def _enrich_video_media(url: str, raw_thumb: str) -> tuple[str, str]:
    """Return (thumbnail_url, iframe_src) for a video result."""
    yt_id = _extract_youtube_id(url)
    if yt_id:
        thumb = f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg"
        iframe = f"https://www.youtube-nocookie.com/embed/{yt_id}"
        return thumb, iframe
    clean_thumb = str(raw_thumb or "").strip()
    if clean_thumb.startswith(("https://", "http://", "data:image/jpeg;base64,", "data:image/png;base64,", "data:image/webp;base64,")):
        return clean_thumb, ""
    return "", ""


def _read_rss_mb() -> float:
    """Return resident memory (in MiB), preferring cgroup v2 anonymous memory inside containers."""
    try:
        with open("/sys/fs/cgroup/memory.stat", "r", encoding="utf-8", errors="replace") as cf:
            anon_bytes = 0
            sock_bytes = 0
            for line in cf:
                if line.startswith("anon "):
                    anon_bytes = int(line.split()[1])
                elif line.startswith("sock "):
                    sock_bytes = int(line.split()[1])
            if anon_bytes > 0:
                return round((anon_bytes + sock_bytes) / (1024.0 * 1024.0), 1)
    except (OSError, ValueError, IndexError):
        pass

    total_kb = 0
    my_pid = os.getpid()
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid != my_pid:
                try:
                    with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as sf:
                        stat_txt = sf.read()
                    after = stat_txt.rsplit(")", 1)[-1].split()
                    ppid = int(after[1])
                    if ppid != my_pid:
                        # Check grandparent too for browser content subprocesses
                        with open(f"/proc/{ppid}/stat", "r", encoding="utf-8", errors="replace") as pf:
                            p_after = pf.read().rsplit(")", 1)[-1].split()
                        if int(p_after[1]) != my_pid:
                            continue
                except OSError:
                    continue
            try:
                with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            parts = line.split()
                            if len(parts) >= 2 and parts[1].isdigit():
                                total_kb += int(parts[1])
                            break
            except OSError:
                continue
    except OSError:
        return 0.0
    return round(total_kb / 1024.0, 1)


def _parse_proxy_endpoint(raw_url: str) -> tuple[bool, str, str, int, bool]:
    if not raw_url:
        return False, "", "", 0, False
    parsed = urlparse(raw_url)
    scheme = (parsed.scheme or "").lower()
    defaults = {"socks5": 1080, "socks5h": 1080, "socks4": 1080, "http": 80, "https": 443}
    if scheme not in defaults or not parsed.hostname:
        return False, "", "", 0, False
    try:
        port = int(parsed.port or defaults[scheme])
    except ValueError:
        return False, "", "", 0, False
    if not (1 <= port <= 65535):
        return False, "", "", 0, False
    return True, scheme, parsed.hostname, port, bool(parsed.username or parsed.password)


_PROXY_CONFIGURED, _PROXY_SCHEME, _PROXY_HOST, _PROXY_PORT, _PROXY_AUTH = _parse_proxy_endpoint(OUTBOUND_PROXY)
_PLAYWRIGHT_PROXY_SERVER = (
    re.sub(r"^socks5h://", "socks5://", OUTBOUND_PROXY, flags=re.IGNORECASE) if _PROXY_CONFIGURED else ""
)


def _probe_proxy_sync(timeout: float = 1.2) -> bool:
    if not _PROXY_CONFIGURED:
        return False
    try:
        with socket.create_connection((_PROXY_HOST, _PROXY_PORT), timeout=timeout) as sock:
            sock.settimeout(timeout)
            if _PROXY_SCHEME in ("socks5", "socks5h"):
                greeting = b"\x05\x02\x00\x02" if _PROXY_AUTH else b"\x05\x01\x00"
                sock.sendall(greeting)
                reply = sock.recv(2)
                allowed = (0, 2) if _PROXY_AUTH else (0,)
                if len(reply) != 2 or reply[0] != 5 or reply[1] not in allowed:
                    return False
        return True
    except OSError as exc:
        if exc.errno in (errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ETIMEDOUT):
            return False
        return False
    except Exception:
        return False


def _slugify_title(title: str, max_len: int = 48) -> str:
    slug = _SLUG_CLEAN_RE.sub("-", (title or "").lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rsplit("-", 1)[0] or slug[:max_len]
    return slug or "result"


def _is_google_cloaked(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not (host == "google.com" or host.endswith(".google.com")):
        return False
    return parsed.path in ("/goto", "/url")


def _unwrap_plain_google_redirect(url: str) -> str:
    """If a Google /url link already carries a plaintext http(s) target in ?q= or ?url=, unwrap it directly."""
    if not url:
        return url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not (host == "google.com" or host.endswith(".google.com")):
        return url
    if parsed.path in ("/url", "/goto"):
        qs = parse_qs(parsed.query)
        for key in ("q", "url"):
            vals = qs.get(key)
            if vals and vals[0].startswith(("http://", "https://")):
                cand = vals[0].strip()
                cand_host = (urlparse(cand).hostname or "").lower()
                if cand_host and not cand_host.endswith(".google.com") and cand_host != "google.com":
                    return cand
    return url


def _is_brave_cloaked(url: str) -> bool:
    if not url:
        return False
    if url.startswith("/go/v1"):
        return True
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host.endswith("brave.com") and parsed.path.startswith("/go/v1")


def _split_snippet_date(raw_snippet: str) -> tuple[str, str]:
    txt = re.sub(r"\s+", " ", (raw_snippet or "")).strip()
    if not txt:
        return "", ""
    m = _DATE_PREFIX_RE.match(txt)
    if m:
        pub = m.group("date").strip()
        rest = txt[m.end() :].strip()
        if rest:
            return rest, pub
    return txt, ""


def _build_display_url(
    *,
    raw_url: str,
    cloaked: bool,
    cite: str,
    site_name: str,
    title: str,
) -> str:
    """Construct a clean https://host/path display URL for favicons, domain rules, and breadcrumbs."""
    if not cloaked and raw_url.startswith(("http://", "https://")):
        return raw_url

    cleaned_cite = re.sub(r"\s+", " ", (cite or "")).strip()
    cleaned_cite = re.sub(r"^(https?://)\s+", r"\1", cleaned_cite, flags=re.IGNORECASE)

    scheme = "https"
    host = ""
    segs: list[str] = []
    truncated = False

    if cleaned_cite:
        raw_parts = [p.strip() for p in re.split(r"\s*[›»]\s*", cleaned_cite) if p.strip()]
        if raw_parts:
            first = raw_parts[0]
            if first.lower().startswith(("http://", "https://")):
                p0 = urlparse(first)
                scheme = p0.scheme.lower() or "https"
                host = (p0.netloc or "").strip().lower()
                if p0.path and p0.path.strip("/"):
                    segs.extend([s for s in p0.path.strip("/").split("/") if s])
            elif "/" in first and " " not in first:
                p0 = urlparse("https://" + first)
                host = (p0.netloc or "").strip().lower()
                if p0.path and p0.path.strip("/"):
                    segs.extend([s for s in p0.path.strip("/").split("/") if s])
            elif _DOMAIN_LIKE_RE.match(first):
                host = first.lower()

            if host and _DOMAIN_LIKE_RE.match(host):
                for part in raw_parts[1:]:
                    if part.endswith(("...", "…")):
                        truncated = True
                        part = part.rstrip(".…").strip()
                    part_clean = re.sub(r"\s+", "-", part.strip("/ "))
                    if part_clean and part_clean not in ("...", "…"):
                        segs.append(part_clean)
            else:
                host = ""
                segs = []

    if not host and site_name:
        sn = re.sub(r"\s+", " ", site_name).strip()
        # Handle labels like "Reddit · r/baduk" or "GitHub · torvalds/linux"
        sn_parts = [p.strip() for p in re.split(r"\s*[·•|›]\s*", sn) if p.strip()]
        if sn_parts:
            head = sn_parts[0].lower()
            if _DOMAIN_LIKE_RE.match(head):
                host = head
            elif head in KNOWN_SITE_HOSTS:
                host = KNOWN_SITE_HOSTS[head]
            for extra in sn_parts[1:]:
                extra_clean = extra.strip("/ ")
                if extra_clean and " " not in extra_clean:
                    segs.extend([s for s in extra_clean.split("/") if s])

    if not host:
        # Check ": r/subreddit" in title as an extra hint
        sub_m = re.search(r"\br/([A-Za-z0-9_]{2,32})\b", title or "")
        if sub_m:
            host = "www.reddit.com"
            segs = ["r", sub_m.group(1)]

    if not host:
        host = "web.search.local"

    # Append a readable title slug when the breadcrumb lacks a specific leaf path
    # so distinct articles/threads on the same domain or subreddit never collide on hash.
    needs_leaf_slug = truncated or len(segs) == 0 or (host.endswith("reddit.com") and len(segs) <= 2)
    if needs_leaf_slug:
        t_slug = _slugify_title(title)
        if t_slug and (not segs or segs[-1].lower() != t_slug):
            segs.append(t_slug)

    quoted_path = "/".join(quote_plus(s).replace("+", "-") for s in segs if s)
    return f"{scheme}://{host}/{quoted_path}" if quoted_path else f"{scheme}://{host}/"


def _is_external_http_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if _is_google_cloaked(url) or _is_brave_cloaked(url):
        return False
    if host in ("consent.google.com", "cloak.invalid"):
        return False
    return True


GOOGLE_EXTRACT_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  const root = document.querySelector("#rso") || document.querySelector("#search") || document.body;
  const anchors = Array.from(root.querySelectorAll("a[href]"));
  for (const a of anchors) {
    const h3 = a.querySelector("h3");
    if (!h3) continue;
    const title = (h3.innerText || "").replace(/\s+/g, " ").trim();
    if (!title) continue;
    if (a.closest('[data-initq], .related-question-pair, [jsname="yEVEwb"], g-scrolling-carousel')) {
      continue;
    }
    const href = a.href || "";
    if (!href || seen.has(href)) continue;
    try {
      const u = new URL(href, location.origin);
      if ((u.hostname === "www.google.com" || u.hostname.endsWith(".google.com")) &&
          (u.pathname === "/search" || u.pathname.startsWith("/preferences") || u.pathname.startsWith("/aclk"))) {
        continue;
      }
    } catch (_) {
      continue;
    }
    seen.add(href);

    const card = a.closest("div.MjjYud, div.g, div.tF2Cxc, div[data-hveid], div.TzHB6b") || a.parentElement;
    let cite = "";
    let siteName = "";
    let snippet = "";
    if (card) {
      const cites = Array.from(card.querySelectorAll("cite"))
        .map((c) => (c.innerText || "").replace(/\s+/g, " ").trim())
        .filter(Boolean);
      cite = cites.find((c) => c.includes(".") || c.includes("›") || c.startsWith("http")) || cites[0] || "";

      const siteEl = card.querySelector("span.VuuXrf, div.byrV5b span, span.OSrXXb");
      if (siteEl) {
        siteName = (siteEl.innerText || "").replace(/\s+/g, " ").trim();
      }
      const dtld = card.getAttribute("data-dtld") || (card.querySelector("[data-dtld]")?.getAttribute("data-dtld") || "");
      if (dtld && !cite.includes(".")) {
        cite = dtld;
      }

      const snipNodes = card.querySelectorAll('div[data-sncf], div.VwiC3b, div.kb0PBd, span.aCOpRe, div[style*="-webkit-line-clamp"]');
      for (const sn of snipNodes) {
        if (sn.querySelector("h3")) continue;
        const txt = (sn.innerText || "").replace(/\s+/g, " ").trim();
        if (txt && txt !== title && txt.length > snippet.length) {
          snippet = txt;
        }
      }
    }
    out.push({ title, raw_url: href, cite, site_name: siteName, snippet });
    if (out.length >= 15) break;
  }
  const bodyText = (document.body?.innerText || "").slice(0, 2500);
  const hasCaptcha = Boolean(
    document.querySelector("#captcha-form, form[action*='sorry'], iframe[src*='recaptcha']") ||
    location.pathname.startsWith("/sorry") ||
    bodyText.includes("unusual traffic from your computer network")
  );
  const noResults = Boolean(
    bodyText.includes("did not match any documents") ||
    bodyText.includes("No results found for")
  );
  return { items: out, hasCaptcha, noResults, finalUrl: location.href };
}
"""

BRAVE_EXTRACT_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  const cards = Array.from(document.querySelectorAll('div.snippet[data-type="web"], [data-type="web"]'));
  for (const card of cards) {
    const a = card.querySelector("a.l1[href]") || card.querySelector("a[href]");
    if (!a) continue;
    const href = a.href || a.getAttribute("href") || "";
    if (!href || seen.has(href)) continue;
    seen.add(href);

    const titleEl = card.querySelector(".search-snippet-title, a.l1 .title, .title");
    const title = ((titleEl ? titleEl.innerText : a.innerText) || "").replace(/\s+/g, " ").trim();
    if (!title) continue;

    const citeEl = card.querySelector("cite.snippet-url, cite");
    const cite = ((citeEl && citeEl.innerText) || "").replace(/\s+/g, " ").trim();

    const siteEl = card.querySelector(".site-name-content .desktop-small-semibold, .sitename, .netloc");
    const siteName = ((siteEl && siteEl.innerText) || "").replace(/\s+/g, " ").trim();

    const descEl = card.querySelector(".generic-snippet .content, .snippet-description, .content");
    const snippet = ((descEl && descEl.innerText) || "").replace(/\s+/g, " ").trim();

    out.push({ title, raw_url: href, cite, site_name: siteName, snippet });
    if (out.length >= 18) break;
  }
  const bodyText = (document.body?.innerText || "").slice(0, 2500);
  const titleText = document.title || "";
  const hasCaptcha = Boolean(
    document.querySelector("#pow-captcha, form[action*='captcha']") ||
    titleText.toLowerCase().includes("captcha") ||
    bodyText.includes("Verifying you're not a bot") ||
    bodyText.includes("Please confirm you're not a robot") ||
    bodyText.includes("Too Many Requests")
  );
  const noResults = Boolean(
    bodyText.includes("Not many great matches came back for your search") ||
    bodyText.includes("No results found")
  );
  return { items: out, hasCaptcha, noResults, finalUrl: location.href };
}
"""

GOOGLE_VIDEO_EXTRACT_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  const root = document.getElementById("rso") || document.getElementById("search") || document.body;
  const headings = Array.from(root.querySelectorAll("h3"));
  const durRe = /^(?:\d{1,2}:)?\d{1,2}:\d{2}$/;

  for (const h3 of headings) {
    const a = h3.closest("a[href]");
    if (!a) continue;
    const href = a.href || a.getAttribute("href") || "";
    if (!href || seen.has(href)) continue;
    if (href.includes("google.com/search?")) continue;

    const title = (h3.innerText || "").replace(/\s+/g, " ").trim();
    if (!title) continue;

    let card = a.parentElement;
    while (card && card !== root && card.querySelectorAll("h3").length <= 1) {
      if (card.parentElement && card.parentElement !== root && card.parentElement.querySelectorAll("h3").length <= 1) {
        card = card.parentElement;
      } else {
        break;
      }
    }
    seen.add(href);

    let thumb = "";
    if (card) {
      const imgs = Array.from(card.querySelectorAll("img"));
      for (const im of imgs) {
        const src = im.getAttribute("src") || im.src || "";
        if (!src || src.startsWith("data:image/gif") || src.startsWith("data:image/svg")) continue;
        if (src.startsWith("https://") || src.length > 80) {
          thumb = src;
          break;
        }
      }
    }

    const citeEl = (card || a).querySelector("cite");
    let cite = ((citeEl && citeEl.innerText) || "").replace(/\s+/g, " ").trim();
    let length = "";
    let author = "";
    let published = "";
    let siteName = "";
    let snippet = "";

    const lines = ((card ? card.innerText : a.innerText) || "")
      .split(/\r?\n/)
      .map((s) => s.replace(/\s+/g, " ").trim())
      .filter(Boolean);

    for (const ln of lines) {
      if (ln === title) continue;
      if (!length && durRe.test(ln)) {
        length = ln;
        continue;
      }
      if (!cite && ln.includes("›") && !ln.includes(" ")) {
        cite = ln;
        continue;
      }
      if (!cite && /^[a-z0-9.-]+\.[a-z]{2,}\s*›/i.test(ln)) {
        cite = ln;
        continue;
      }
      if (ln.includes("·")) {
        const parts = ln.split("·").map((p) => p.trim()).filter(Boolean);
        if (parts.length >= 2 && !/\bcomments\b/i.test(ln)) {
          siteName = siteName || parts[0];
          if (parts.length >= 3) {
            author = author || parts[1];
            published = published || parts[parts.length - 1];
          } else {
            published = published || parts[1];
          }
          continue;
        }
      }
      if (/key moments in this video/i.test(ln)) continue;
      if (ln.length > snippet.length && ln !== cite) {
        snippet = ln;
      }
    }

    out.push({ title, raw_url: href, cite, site_name: siteName, snippet, length, author, published, thumbnail: thumb });
    if (out.length >= 15) break;
  }

  const bodyText = (document.body?.innerText || "").slice(0, 2500);
  const hasCaptcha = Boolean(
    document.querySelector("#captcha-form, form[action*='sorry'], iframe[src*='recaptcha']") ||
    location.pathname.startsWith("/sorry") ||
    bodyText.includes("unusual traffic from your computer network")
  );
  const noResults = Boolean(
    bodyText.includes("did not match any documents") ||
    bodyText.includes("did not match any video results") ||
    bodyText.includes("No results found for")
  );
  return { items: out, hasCaptcha, noResults, finalUrl: location.href };
}
"""

BRAVE_VIDEO_EXTRACT_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  const durRe = /^(?:\d{1,2}:)?\d{1,2}:\d{2}$/;
  const dateRe = /^(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},\s+\d{4}|\d+\s+(?:minute|hour|day|week|month|year)s?\s+ago|\d{4}-\d{2}-\d{2})$/i;
  const cards = Array.from(document.querySelectorAll('div.snippet[data-type="videos"], div.snippet'));

  for (const card of cards) {
    const a = card.querySelector("a.l1[href]") || card.querySelector("a.thumbnail[href]") || card.querySelector("a[href]");
    if (!a) continue;
    const href = a.href || a.getAttribute("href") || "";
    if (!href || href.includes("brave.com/videos") || seen.has(href)) continue;
    seen.add(href);

    const titleEl = card.querySelector(".title, .search-snippet-title");
    const title = ((titleEl ? (titleEl.getAttribute("title") || titleEl.innerText) : a.innerText) || "").replace(/\s+/g, " ").trim();
    if (!title) continue;

    const durEl = card.querySelector(".duration");
    let length = ((durEl && durEl.innerText) || "").replace(/\s+/g, " ").trim();

    const thumbImg = card.querySelector("a.thumbnail img, .result-thumbnail-wrapper img");
    const thumbnail = (thumbImg && (thumbImg.getAttribute("src") || thumbImg.src)) || "";

    const siteWrap = card.querySelector(".site-name-content");
    const siteRaw = ((siteWrap && siteWrap.innerText) || "").replace(/\s+/g, " ").trim();
    let siteName = "";
    let author = "";
    if (siteRaw) {
      const sp = siteRaw.split(/\s*›\s*/).map((s) => s.trim()).filter(Boolean);
      if (sp.length >= 1) siteName = sp[0];
      if (sp.length >= 2) author = sp.slice(1).join(" · ");
    }

    let snippet = "";
    let published = "";
    const lines = (card.innerText || "")
      .split(/\r?\n/)
      .map((s) => s.replace(/\s+/g, " ").trim())
      .filter(Boolean);
    for (const ln of lines) {
      if (ln === title || ln === siteRaw) continue;
      if (!length && durRe.test(ln)) {
        length = ln;
        continue;
      }
      if (!published && dateRe.test(ln)) {
        published = ln;
        continue;
      }
      if (ln.length > snippet.length) {
        snippet = ln;
      }
    }

    out.push({ title, raw_url: href, cite: "", site_name: siteName, snippet, length, author, published, thumbnail });
    if (out.length >= 24) break;
  }

  const bodyText = (document.body?.innerText || "").slice(0, 2500);
  const titleText = document.title || "";
  const hasCaptcha = Boolean(
    document.querySelector("#pow-captcha, form[action*='captcha']") ||
    titleText.toLowerCase().includes("captcha") ||
    bodyText.includes("Verifying you're not a bot") ||
    bodyText.includes("Please confirm you're not a robot") ||
    bodyText.includes("Too Many Requests")
  );
  const noResults = Boolean(
    bodyText.includes("Not many great matches came back for your search") ||
    bodyText.includes("No results found")
  );
  return { items: out, hasCaptcha, noResults, finalUrl: location.href };
}
"""


class BrowserWorker:
    """Manages a warm resident AsyncCamoufox instance, optional proxy fallback, and LRU resolve cache."""

    def __init__(self) -> None:
        self._direct_cm: t.Any = None
        self._direct_browser: t.Any = None
        self._direct_ctx: t.Any = None
        self._direct_searches: int = 0

        self._proxy_cm: t.Any = None
        self._proxy_browser: t.Any = None
        self._proxy_ctx: t.Any = None
        self._proxy_ctx_shared_browser: bool = False
        self._proxy_searches: int = 0
        self._proxy_last_used: float = 0.0

        self._init_lock = asyncio.Lock()
        self._proxy_lock = asyncio.Lock()
        self._brave_pow_lock = asyncio.Lock()
        self._page_sem = asyncio.Semaphore(MAX_CONCURRENT_PAGES)
        self._active_ops = 0

        self._direct_cooldown_until: dict[str, float] = {
            "google": 0.0,
            "brave": 0.0,
            "google_videos": 0.0,
            "brave_videos": 0.0,
        }
        self._direct_strikes: dict[str, int] = {
            "google": 0,
            "brave": 0,
            "google_videos": 0,
            "brave_videos": 0,
        }
        self._engine_last_route: dict[str, str] = {"google": "direct", "brave": "direct"}
        self._engine_last_error: dict[str, str] = {"google": "", "brave": ""}
        self._resolve_cache: OrderedDict[str, str] = OrderedDict()
        self._search_cache: OrderedDict[tuple[t.Any, ...], tuple[float, dict[str, t.Any]]] = OrderedDict()
        self._inflight_searches: dict[tuple[t.Any, ...], asyncio.Future[dict[str, t.Any]]] = {}

        self._rate_locks: dict[str, asyncio.Lock] = {
            "google": asyncio.Lock(),
            "brave": asyncio.Lock(),
            "resolve_google": asyncio.Lock(),
            "resolve_brave": asyncio.Lock(),
        }
        self._rate_last_ts: dict[str, float] = {}
        self._rate_windows: dict[str, deque[float]] = {
            "google": deque(),
            "brave": deque(),
            "resolve_google": deque(),
            "resolve_brave": deque(),
        }

        self._stats = {
            "searches_total": 0,
            "search_cache_hits": 0,
            "coalesced_hits": 0,
            "throttled_requests": 0,
            "direct_hits": 0,
            "proxy_fallbacks": 0,
            "pow_solves": 0,
            "resolves_total": 0,
            "resolve_cache_hits": 0,
            "context_recycles": 0,
            "browser_recycles": 0,
            "started_at": round(time.time(), 1),
        }
        self._housekeeping_task: asyncio.Task[None] | None = None
        self._warmup_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await self._ensure_direct_context()
        self._housekeeping_task = asyncio.create_task(self._housekeeping_loop())
        self._warmup_task = asyncio.create_task(self._warmup_direct_session())
        log.info(
            "Camoufox browser worker ready on %s:%s (proxy_configured=%s, rss_mb=%s)",
            HOST,
            PORT,
            _PROXY_CONFIGURED,
            _read_rss_mb(),
        )

    async def close(self) -> None:
        for task in (self._warmup_task, self._housekeeping_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        await self._close_proxy()
        await self._close_direct()

    async def _warmup_direct_session(self) -> None:
        """Pre-warm Brave PoW token in the background so user searches hit HTTP 200 immediately."""
        await asyncio.sleep(0.5)
        try:
            ctx = await self._ensure_direct_context()
            res = await self._scrape_brave_once(
                ctx,
                query="wikipedia",
                pageno=1,
                time_range="",
                safesearch=0,
                route_name="direct",
            )
            log.info(
                "Background Brave warmup finished: status=%s results=%d elapsed_ms=%s",
                res.get("status"),
                len(res.get("results") or []),
                res.get("elapsed_ms"),
            )
        except Exception as exc:
            log.warning("Background Brave warmup skipped: %s", exc)

    async def _install_context_defaults(self, ctx: t.Any) -> None:
        await ctx.add_cookies([GOOGLE_CONSENT_COOKIE])

        async def _route_filter(route: t.Any) -> None:
            req = route.request
            if req.resource_type in BLOCK_RESOURCE_TYPES:
                await route.abort()
                return
            u = req.url.lower()
            if any(tok in u for tok in BLOCK_URL_SUBSTRINGS):
                await route.abort()
                return
            await route.continue_()

        await ctx.route("**/*", _route_filter)

    async def _ensure_direct_context(self) -> t.Any:
        async with self._init_lock:
            if self._direct_browser is None:
                from camoufox.async_api import AsyncCamoufox

                cm = AsyncCamoufox(headless=True, humanize=True, i_know_what_im_doing=True)
                self._direct_browser = await cm.__aenter__()
                self._direct_cm = cm
                self._direct_ctx = None
                self._direct_searches = 0

            if self._direct_ctx is None or self._direct_searches >= CONTEXT_MAX_SEARCHES:
                saved_cookies: list[dict[str, t.Any]] = []
                if self._direct_ctx is not None:
                    with contextlib.suppress(Exception):
                        saved_cookies = await self._direct_ctx.cookies()
                    with contextlib.suppress(Exception):
                        await self._direct_ctx.close()
                    self._stats["context_recycles"] += 1
                ctx = await self._direct_browser.new_context(
                    locale="en-US",
                    viewport={"width": 1366, "height": 768},
                )
                await self._install_context_defaults(ctx)
                if saved_cookies:
                    with contextlib.suppress(Exception):
                        await ctx.add_cookies(saved_cookies[:64])
                self._direct_ctx = ctx
                self._direct_searches = 0

            return self._direct_ctx

    async def _ensure_proxy_context(self) -> t.Any | None:
        if not _PROXY_CONFIGURED:
            return None
        reachable = await asyncio.to_thread(_probe_proxy_sync, 1.2)
        if not reachable:
            return None

        async with self._proxy_lock:
            self._proxy_last_used = time.monotonic()
            if self._proxy_ctx is not None and self._proxy_searches < CONTEXT_MAX_SEARCHES:
                return self._proxy_ctx

            if self._proxy_ctx is not None:
                with contextlib.suppress(Exception):
                    await self._proxy_ctx.close()
                self._proxy_ctx = None
                self._proxy_searches = 0

            # First try per-context proxy inside the resident browser (zero extra browser RAM)
            await self._ensure_direct_context()
            if self._direct_browser is not None and self._proxy_browser is None:
                try:
                    ctx = await self._direct_browser.new_context(
                        locale="en-US",
                        viewport={"width": 1366, "height": 768},
                        proxy={"server": _PLAYWRIGHT_PROXY_SERVER},
                    )
                    await self._install_context_defaults(ctx)
                    self._proxy_ctx = ctx
                    self._proxy_ctx_shared_browser = True
                    self._proxy_searches = 0
                    return ctx
                except Exception as exc:
                    log.info("Per-context proxy unavailable (%s); starting dedicated proxy browser.", exc)

            if self._proxy_browser is None:
                from camoufox.async_api import AsyncCamoufox

                cm = AsyncCamoufox(
                    headless=True,
                    humanize=True,
                    proxy={"server": _PLAYWRIGHT_PROXY_SERVER},
                    geoip=False,
                    i_know_what_im_doing=True,
                )
                self._proxy_browser = await cm.__aenter__()
                self._proxy_cm = cm

            ctx = await self._proxy_browser.new_context(
                locale="en-US",
                viewport={"width": 1366, "height": 768},
            )
            await self._install_context_defaults(ctx)
            self._proxy_ctx = ctx
            self._proxy_ctx_shared_browser = False
            self._proxy_searches = 0
            return ctx

    async def _close_direct(self) -> None:
        async with self._init_lock:
            if self._proxy_ctx_shared_browser and self._proxy_ctx is not None:
                with contextlib.suppress(Exception):
                    await self._proxy_ctx.close()
                self._proxy_ctx = None
            if self._direct_ctx is not None:
                with contextlib.suppress(Exception):
                    await self._direct_ctx.close()
                self._direct_ctx = None
            if self._direct_cm is not None:
                with contextlib.suppress(Exception):
                    await self._direct_cm.__aexit__(None, None, None)
                self._direct_cm = None
                self._direct_browser = None

    async def _close_proxy(self) -> None:
        async with self._proxy_lock:
            if self._proxy_ctx is not None:
                with contextlib.suppress(Exception):
                    await self._proxy_ctx.close()
                self._proxy_ctx = None
            if self._proxy_cm is not None:
                with contextlib.suppress(Exception):
                    await self._proxy_cm.__aexit__(None, None, None)
                self._proxy_cm = None
                self._proxy_browser = None
            self._proxy_ctx_shared_browser = False

    async def _housekeeping_loop(self) -> None:
        while True:
            await asyncio.sleep(30.0)
            try:
                if self._active_ops > 0:
                    continue
                if (
                    self._proxy_browser is not None
                    and not self._proxy_ctx_shared_browser
                    and time.monotonic() - self._proxy_last_used > PROXY_IDLE_CLOSE_SECONDS
                ):
                    log.info("Closing idle dedicated proxy browser to reclaim memory.")
                    await self._close_proxy()

                rss_mb = _read_rss_mb()
                if rss_mb > BROWSER_MAX_RSS_MB and self._active_ops == 0:
                    log.info("Worker RSS %.1f MiB > %d MiB while idle; recycling browser.", rss_mb, BROWSER_MAX_RSS_MB)
                    await self._close_proxy()
                    await self._close_direct()
                    await self._ensure_direct_context()
                    self._stats["browser_recycles"] += 1
            except Exception as exc:
                log.warning("Housekeeping warning: %s", exc)

    def _cache_put(self, key: str, value: str) -> None:
        self._resolve_cache[key] = value
        self._resolve_cache.move_to_end(key)
        while len(self._resolve_cache) > RESOLVE_CACHE_SIZE:
            self._resolve_cache.popitem(last=False)

    def _cache_get(self, key: str) -> str | None:
        val = self._resolve_cache.get(key)
        if val is not None:
            self._resolve_cache.move_to_end(key)
        return val

    def _search_cache_get(self, key: tuple[t.Any, ...]) -> dict[str, t.Any] | None:
        if SEARCH_CACHE_TTL_SECONDS <= 0:
            return None
        entry = self._search_cache.get(key)
        if entry is None:
            return None
        ts, payload = entry
        if time.monotonic() - ts > SEARCH_CACHE_TTL_SECONDS:
            self._search_cache.pop(key, None)
            return None
        self._search_cache.move_to_end(key)
        return payload

    def _search_cache_put(self, key: tuple[t.Any, ...], payload: dict[str, t.Any]) -> None:
        if SEARCH_CACHE_TTL_SECONDS <= 0 or not payload.get("ok"):
            return
        self._search_cache[key] = (time.monotonic(), payload)
        self._search_cache.move_to_end(key)
        while len(self._search_cache) > SEARCH_CACHE_SIZE:
            self._search_cache.popitem(last=False)

    async def _acquire_rate_slot(
        self,
        bucket: str,
        *,
        min_interval_ms: int,
        max_rpm: int,
        jitter_ms: int = 300,
    ) -> bool:
        """Enforce global cross-user inter-request human pacing and sliding-window RPM budget."""
        lock = self._rate_locks[bucket]
        t_enter = time.monotonic()
        try:
            await asyncio.wait_for(lock.acquire(), timeout=MAX_QUEUE_WAIT_SECONDS)
        except asyncio.TimeoutError:
            self._stats["throttled_requests"] += 1
            return False

        try:
            now = time.monotonic()
            win = self._rate_windows[bucket]
            while win and now - win[0] > 60.0:
                win.popleft()
            if len(win) >= max_rpm:
                self._stats["throttled_requests"] += 1
                return False

            last_ts = self._rate_last_ts.get(bucket, 0.0)
            gap_s = (min_interval_ms + random.randint(0, max(0, jitter_ms))) / 1000.0
            wait_s = (last_ts + gap_s) - now
            if wait_s > 0:
                if (now - t_enter) + wait_s > MAX_QUEUE_WAIT_SECONDS:
                    self._stats["throttled_requests"] += 1
                    return False
                await asyncio.sleep(wait_s)
                now = time.monotonic()
                while win and now - win[0] > 60.0:
                    win.popleft()
                if len(win) >= max_rpm:
                    self._stats["throttled_requests"] += 1
                    return False

            self._rate_last_ts[bucket] = now
            win.append(now)
            return True
        finally:
            lock.release()

    async def _scrape_google_once(
        self,
        ctx: t.Any,
        *,
        query: str,
        pageno: int,
        time_range: str,
        safesearch: int,
        lang: str,
        route_name: str,
        category: str = "general",
        enforce_rate: bool = True,
    ) -> dict[str, t.Any]:
        is_videos = category == "videos"
        if enforce_rate and not await self._acquire_rate_slot(
            "google",
            min_interval_ms=GOOGLE_MIN_INTERVAL_MS,
            max_rpm=GOOGLE_MAX_RPM,
        ):
            return {
                "engine": "google",
                "status": "throttled",
                "route": route_name,
                "elapsed_ms": 0.0,
                "error": "rate budget exceeded",
                "results": [],
            }

        t0 = time.monotonic()
        hl = "en"
        if lang and lang not in ("all", "auto"):
            hl = lang.split("-")[0].lower()[:5] or "en"
        params: dict[str, str] = {"q": query, "hl": hl}
        if is_videos:
            params["udm"] = "7"
        if pageno > 1:
            params["start"] = str((pageno - 1) * 10)
        tbs_map = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}
        if time_range in tbs_map:
            params["tbs"] = tbs_map[time_range]
        if safesearch >= 2:
            params["safe"] = "active"
        elif safesearch == 1:
            params["safe"] = "medium"

        target_url = f"https://www.google.com/search?{urlencode(params)}"
        extract_script = GOOGLE_VIDEO_EXTRACT_JS if is_videos else GOOGLE_EXTRACT_JS
        async with self._page_sem:
            page = await ctx.new_page()
            try:
                resp = await page.goto(target_url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                http_status = resp.status if resp is not None else 0

                if "consent.google." in page.url:
                    btn = page.locator("button:has-text('Reject all'), button:has-text('Accept all')").first
                    with contextlib.suppress(Exception):
                        await btn.click(timeout=2500)
                        await page.wait_for_load_state("domcontentloaded", timeout=4000)

                if "/sorry" in page.url or http_status in (403, 429, 503):
                    return {
                        "engine": "google",
                        "status": "blocked",
                        "route": route_name,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "error": f"challenged ({http_status})",
                        "results": [],
                    }

                with contextlib.suppress(Exception):
                    await page.wait_for_selector(
                        "#rso h3, #search h3, #captcha-form, #topstuff",
                        state="attached",
                        timeout=4200,
                    )

                try:
                    raw = await page.evaluate(extract_script)
                except Exception:
                    await page.wait_for_load_state("domcontentloaded", timeout=4000)
                    raw = await page.evaluate(extract_script)
            finally:
                with contextlib.suppress(Exception):
                    await page.close()

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if raw.get("hasCaptcha"):
            return {
                "engine": "google",
                "status": "blocked",
                "route": route_name,
                "elapsed_ms": elapsed_ms,
                "error": "captcha challenge",
                "results": [],
            }

        results = []
        for item in raw.get("items") or []:
            raw_u = _unwrap_plain_google_redirect(str(item.get("raw_url") or "").strip())
            if not raw_u:
                continue
            cloaked = _is_google_cloaked(raw_u)
            title = str(item.get("title") or "").strip()
            snippet, split_pub = _split_snippet_date(str(item.get("snippet") or ""))
            published = str(item.get("published") or "").strip() or split_pub
            display_url = _build_display_url(
                raw_url=raw_u,
                cloaked=cloaked,
                cite=str(item.get("cite") or ""),
                site_name=str(item.get("site_name") or ""),
                title=title,
            )
            entry: dict[str, t.Any] = {
                "title": title,
                "url": raw_u,
                "display_url": display_url,
                "content": snippet,
                "published": published,
                "cloaked": cloaked,
                "route": route_name,
            }
            if is_videos:
                thumb, iframe_src = _enrich_video_media(
                    raw_u if not cloaked else display_url,
                    str(item.get("thumbnail") or ""),
                )
                entry["thumbnail"] = thumb
                entry["iframe_src"] = iframe_src
                entry["length"] = str(item.get("length") or "").strip()
                entry["author"] = str(item.get("author") or "").strip()
            results.append(entry)

        if not results and not raw.get("noResults"):
            return {
                "engine": "google",
                "status": "error",
                "route": route_name,
                "elapsed_ms": elapsed_ms,
                "error": "empty SERP",
                "results": [],
            }

        return {
            "engine": "google",
            "status": "ok",
            "route": route_name,
            "elapsed_ms": elapsed_ms,
            "error": "",
            "results": results,
        }

    async def _solve_brave_pow(self, page: t.Any) -> bool:
        """Click Brave's client-side PoW 'Verify' button to acquire __Secure-token#brave-search-captcha."""
        async with self._brave_pow_lock:
            try:
                btn = page.locator('button:has-text("Verify")').first
                await btn.wait_for(state="visible", timeout=5000)
                await btn.click()
                await page.wait_for_selector(
                    'div.snippet[data-type="web"], div.snippet[data-type="videos"], [data-type="web"], #results',
                    state="attached",
                    timeout=14000,
                )
                self._stats["pow_solves"] = int(self._stats.get("pow_solves", 0)) + 1
                log.info("Solved Brave PoW verification challenge.")
                return True
            except Exception as exc:
                log.warning("Brave PoW verification did not complete: %s", exc)
                return False

    async def _scrape_brave_once(
        self,
        ctx: t.Any,
        *,
        query: str,
        pageno: int,
        time_range: str,
        safesearch: int,
        route_name: str,
        category: str = "general",
        enforce_rate: bool = True,
    ) -> dict[str, t.Any]:
        is_videos = category == "videos"
        if enforce_rate and not await self._acquire_rate_slot(
            "brave",
            min_interval_ms=BRAVE_MIN_INTERVAL_MS,
            max_rpm=BRAVE_MAX_RPM,
        ):
            return {
                "engine": "brave",
                "status": "throttled",
                "route": route_name,
                "elapsed_ms": 0.0,
                "error": "rate budget exceeded",
                "results": [],
            }

        t0 = time.monotonic()
        safe_val = "strict" if safesearch >= 2 else ("moderate" if safesearch == 1 else "off")
        with contextlib.suppress(Exception):
            await ctx.add_cookies(
                [{"name": "safesearch", "value": safe_val, "domain": "search.brave.com", "path": "/"}]
            )

        params: dict[str, str] = {"q": query}
        if not is_videos:
            params["source"] = "web"
        if pageno > 1:
            params["offset"] = str(pageno - 1)
        tf_map = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}
        if time_range in tf_map:
            params["tf"] = tf_map[time_range]

        endpoint = "videos" if is_videos else "search"
        target_url = f"https://search.brave.com/{endpoint}?{urlencode(params)}"
        wait_sel = (
            'div.snippet[data-type="videos"], div.snippet, #pow-captcha, #results'
            if is_videos
            else 'div.snippet[data-type="web"], [data-type="web"], #pow-captcha, #results'
        )
        extract_js = BRAVE_VIDEO_EXTRACT_JS if is_videos else BRAVE_EXTRACT_JS

        async with self._page_sem:
            page = await ctx.new_page()
            try:
                resp = await page.goto(target_url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                http_status = resp.status if resp is not None else 0
                if http_status == 429:
                    solved = await self._solve_brave_pow(page)
                    if not solved:
                        return {
                            "engine": "brave",
                            "status": "blocked",
                            "route": route_name,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            "error": "HTTP 429 (PoW failed)",
                            "results": [],
                        }
                elif http_status in (403, 503):
                    return {
                        "engine": "brave",
                        "status": "blocked",
                        "route": route_name,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "error": f"HTTP {http_status}",
                        "results": [],
                    }

                with contextlib.suppress(Exception):
                    await page.wait_for_selector(
                        wait_sel,
                        state="attached",
                        timeout=3800,
                    )

                raw = await page.evaluate(extract_js)
                if raw.get("hasCaptcha"):
                    solved = await self._solve_brave_pow(page)
                    if solved:
                        raw = await page.evaluate(extract_js)
            finally:
                with contextlib.suppress(Exception):
                    await page.close()

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if raw.get("hasCaptcha"):
            return {
                "engine": "brave",
                "status": "blocked",
                "route": route_name,
                "elapsed_ms": elapsed_ms,
                "error": "captcha challenge",
                "results": [],
            }

        results = []
        for item in raw.get("items") or []:
            raw_u = str(item.get("raw_url") or "").strip()
            if not raw_u:
                continue
            if raw_u.startswith("/"):
                raw_u = urljoin("https://search.brave.com", raw_u)
            cloaked = _is_brave_cloaked(raw_u)
            title = str(item.get("title") or "").strip()
            snippet, split_pub = _split_snippet_date(str(item.get("snippet") or ""))
            published = str(item.get("published") or "").strip() or split_pub
            display_url = _build_display_url(
                raw_url=raw_u,
                cloaked=cloaked,
                cite=str(item.get("cite") or ""),
                site_name=str(item.get("site_name") or ""),
                title=title,
            )
            entry = {
                "title": title,
                "url": raw_u,
                "display_url": display_url,
                "content": snippet,
                "published": published,
                "cloaked": cloaked,
                "route": route_name,
            }
            if is_videos:
                thumb, iframe_src = _enrich_video_media(
                    raw_u if not cloaked else display_url,
                    str(item.get("thumbnail") or ""),
                )
                entry["thumbnail"] = thumb
                entry["iframe_src"] = iframe_src
                entry["length"] = str(item.get("length") or "").strip()
                entry["author"] = str(item.get("author") or "").strip()
            results.append(entry)

        if not results and not raw.get("noResults"):
            return {
                "engine": "brave",
                "status": "error",
                "route": route_name,
                "elapsed_ms": elapsed_ms,
                "error": "empty SERP",
                "results": [],
            }

        return {
            "engine": "brave",
            "status": "ok",
            "route": route_name,
            "elapsed_ms": elapsed_ms,
            "error": "",
            "results": results,
        }

    async def _run_engine_with_fallback(
        self,
        engine: str,
        *,
        query: str,
        pageno: int,
        time_range: str,
        safesearch: int,
        lang: str,
        category: str = "general",
    ) -> dict[str, t.Any]:
        cd_key = f"{engine}_videos" if category == "videos" else engine
        now = time.monotonic()
        direct_in_cooldown = now < self._direct_cooldown_until.get(cd_key, 0.0)

        async def _call(ctx: t.Any, route_name: str, *, enforce_rate: bool = True) -> dict[str, t.Any]:
            if engine == "google":
                return await self._scrape_google_once(
                    ctx,
                    query=query,
                    pageno=pageno,
                    time_range=time_range,
                    safesearch=safesearch,
                    lang=lang,
                    route_name=route_name,
                    category=category,
                    enforce_rate=enforce_rate,
                )
            return await self._scrape_brave_once(
                ctx,
                query=query,
                pageno=pageno,
                time_range=time_range,
                safesearch=safesearch,
                route_name=route_name,
                category=category,
                enforce_rate=enforce_rate,
            )

        # 1. Try VPS Direct first unless Direct is currently in post-CAPTCHA cooldown
        res: dict[str, t.Any] | None = None
        if not direct_in_cooldown:
            try:
                direct_ctx = await self._ensure_direct_context()
                self._direct_searches += 1
                res = await _call(direct_ctx, "direct")
                if res["status"] in ("ok", "throttled"):
                    if res["status"] == "ok":
                        self._stats["direct_hits"] += 1
                        self._direct_strikes[cd_key] = 0
                        if category == "general":
                            self._engine_last_route[engine] = "direct"
                            self._engine_last_error[engine] = ""
                    return res
                if res["status"] == "blocked":
                    strikes = self._direct_strikes.get(cd_key, 0) + 1
                    self._direct_strikes[cd_key] = strikes
                    cd_sec = min(DIRECT_MAX_COOLDOWN_SECONDS, DIRECT_COOLDOWN_SECONDS * (2 ** (strikes - 1)))
                    log.warning(
                        "Engine %s challenged on direct (%s); cooling down direct for %.0fs (strike %d).",
                        cd_key,
                        res.get("error"),
                        cd_sec,
                        strikes,
                    )
                    self._direct_cooldown_until[cd_key] = time.monotonic() + cd_sec
            except Exception as exc:
                log.warning("Engine %s direct error: %s", cd_key, exc)
                with contextlib.suppress(Exception):
                    await self._close_direct()
                res = {
                    "engine": engine,
                    "status": "error",
                    "route": "direct",
                    "elapsed_ms": 0.0,
                    "error": str(exc)[:160],
                    "results": [],
                }

        # 2. Fallback to Outbound SOCKS5 Proxy if configured & reachable
        if _PROXY_CONFIGURED:
            try:
                proxy_ctx = await self._ensure_proxy_context()
                if proxy_ctx is not None:
                    self._proxy_searches += 1
                    proxy_res = await _call(proxy_ctx, "proxy", enforce_rate=(res is None))
                    if proxy_res["status"] in ("ok", "throttled"):
                        if proxy_res["status"] == "ok":
                            self._stats["proxy_fallbacks"] += 1
                            if category == "general":
                                self._engine_last_route[engine] = "proxy"
                                self._engine_last_error[engine] = ""
                        return proxy_res
                    res = proxy_res
            except Exception as exc:
                log.warning("Engine %s proxy fallback error: %s", cd_key, exc)
                with contextlib.suppress(Exception):
                    await self._close_proxy()

        # 3. If Direct was in cooldown and Proxy was unavailable/failed, give Direct one fresh attempt
        if direct_in_cooldown and res is None:
            try:
                direct_ctx = await self._ensure_direct_context()
                self._direct_searches += 1
                res = await _call(direct_ctx, "direct")
                if res["status"] == "ok":
                    self._direct_cooldown_until[cd_key] = 0.0
                    self._direct_strikes[cd_key] = 0
                    if category == "general":
                        self._engine_last_route[engine] = "direct"
                        self._engine_last_error[engine] = ""
                    return res
            except Exception as exc:
                res = {
                    "engine": engine,
                    "status": "error",
                    "route": "direct",
                    "elapsed_ms": 0.0,
                    "error": str(exc)[:160],
                    "results": [],
                }

        final = res or {
            "engine": engine,
            "status": "error",
            "route": "none",
            "elapsed_ms": 0.0,
            "error": "unavailable",
            "results": [],
        }
        if category == "general":
            self._engine_last_route[engine] = final.get("route", "none")
            self._engine_last_error[engine] = str(final.get("error") or "")
        return final

    async def search(
        self,
        *,
        query: str,
        engines: list[str],
        pageno: int = 1,
        time_range: str = "",
        safesearch: int = 0,
        lang: str = "all",
        category: str = "general",
    ) -> dict[str, t.Any]:
        cat = "videos" if category == "videos" else "general"
        wanted = [e for e in engines if e in ("google", "brave")]
        if not wanted:
            wanted = ["google", "brave"]

        self._stats["searches_total"] += 1
        norm_q = re.sub(r"\s+", " ", query.strip().lower())
        cache_key = (cat, tuple(wanted), norm_q, int(pageno), time_range, int(safesearch), lang.lower())

        cached = self._search_cache_get(cache_key)
        if cached is not None:
            self._stats["search_cache_hits"] += 1
            return {**cached, "cached": True}

        inflight = self._inflight_searches.get(cache_key)
        if inflight is not None:
            self._stats["coalesced_hits"] += 1
            shared = await asyncio.shield(inflight)
            return {**shared, "coalesced": True}

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, t.Any]] = loop.create_future()
        self._inflight_searches[cache_key] = fut

        self._active_ops += 1
        t0 = time.monotonic()
        try:
            tasks = [
                self._run_engine_with_fallback(
                    eng,
                    query=query,
                    pageno=pageno,
                    time_range=time_range,
                    safesearch=safesearch,
                    lang=lang,
                    category=cat,
                )
                for eng in wanted
            ]
            outcomes = await asyncio.gather(*tasks)
            by_engine = {item["engine"]: item for item in outcomes}
            any_ok = any(item["status"] == "ok" for item in outcomes)
            out = {
                "ok": any_ok,
                "category": cat,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "engines": by_engine,
            }
            if any_ok:
                self._search_cache_put(cache_key, out)
            fut.set_result(out)
            return out
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            self._inflight_searches.pop(cache_key, None)
            self._active_ops -= 1

    async def _resolve_with_ctx(self, ctx: t.Any, engine: str, raw_url: str) -> str | None:
        if engine == "brave" or _is_brave_cloaked(raw_url):
            m = _BRAVE_TOKEN_RE.search(raw_url)
            if not m:
                return None
            tok = m.group(1)
            req_url = f"https://search.brave.com/go/v1/{tok}?r=1"
            resp = await ctx.request.get(
                req_url,
                max_redirects=0,
                headers={"Referer": "https://search.brave.com/go/v1"},
                timeout=5500,
            )
            loc = resp.headers.get("location") or ""
            if loc:
                cand = urljoin("https://search.brave.com", loc)
                if _is_external_http_url(cand):
                    return cand
            if resp.status == 200:
                body = await resp.text()
                dm = _BRAVE_DEST_RE.search(body)
                if dm:
                    cand = html.unescape(dm.group(1).strip())
                    if _is_external_http_url(cand):
                        return cand
            return None

        # Google /goto or /url
        unwrapped = _unwrap_plain_google_redirect(raw_url)
        if _is_external_http_url(unwrapped):
            return unwrapped

        resp = await ctx.request.get(
            raw_url,
            max_redirects=0,
            headers={"Referer": "https://www.google.com/"},
            timeout=5500,
        )
        loc = resp.headers.get("location") or ""
        if loc:
            cand = urljoin("https://www.google.com", loc)
            if _is_external_http_url(cand):
                return cand
        if resp.status == 200:
            body = await resp.text()
            for rx in (_META_REFRESH_RE, _JS_LOCATION_RE):
                mm = rx.search(body)
                if mm:
                    cand = html.unescape(mm.group(1).strip())
                    if _is_external_http_url(cand):
                        return cand
        return None

    async def resolve(self, *, engine: str, url: str, route: str = "direct") -> str | None:
        self._stats["resolves_total"] += 1
        cached = self._cache_get(url)
        if cached:
            self._stats["resolve_cache_hits"] += 1
            return cached

        if _is_external_http_url(url):
            return url

        is_brave = engine == "brave" or _is_brave_cloaked(url)
        if not is_brave:
            unwrapped = _unwrap_plain_google_redirect(url)
            if _is_external_http_url(unwrapped):
                self._cache_put(url, unwrapped)
                return unwrapped

        rate_bucket = "resolve_brave" if is_brave else "resolve_google"
        if not await self._acquire_rate_slot(
            rate_bucket,
            min_interval_ms=RESOLVE_MIN_INTERVAL_MS,
            max_rpm=RESOLVE_MAX_RPM,
            jitter_ms=200,
        ):
            return None

        self._active_ops += 1
        try:
            ctx_order: list[t.Any] = []
            if route == "proxy" and _PROXY_CONFIGURED:
                p_ctx = await self._ensure_proxy_context()
                if p_ctx is not None:
                    ctx_order.append(p_ctx)
                ctx_order.append(await self._ensure_direct_context())
            else:
                ctx_order.append(await self._ensure_direct_context())
                if _PROXY_CONFIGURED and self._proxy_ctx is not None:
                    ctx_order.append(self._proxy_ctx)

            for ctx in ctx_order:
                try:
                    resolved = await self._resolve_with_ctx(ctx, engine, url)
                    if resolved and _is_external_http_url(resolved):
                        self._cache_put(url, resolved)
                        return resolved
                except Exception as exc:
                    log.debug("Resolve attempt failed (%s): %s", engine, exc)
            return None
        finally:
            self._active_ops -= 1

    def health_snapshot(self) -> dict[str, t.Any]:
        now = time.monotonic()
        cooldowns = {
            eng: max(0.0, round(until - now, 1))
            for eng, until in self._direct_cooldown_until.items()
        }
        web_cooldowns = [cooldowns.get("google", 0.0), cooldowns.get("brave", 0.0)]
        active_route = "direct"
        if all(v > 0 for v in web_cooldowns):
            active_route = "proxy" if _PROXY_CONFIGURED else "cooldown"
        elif any(r == "proxy" for r in self._engine_last_route.values()):
            active_route = "mixed"
        return {
            "ok": self._direct_browser is not None,
            "route": active_route,
            "proxy_configured": _PROXY_CONFIGURED,
            "engine_routes": dict(self._engine_last_route),
            "engine_errors": dict(self._engine_last_error),
            "direct_cooldown_remaining_s": cooldowns,
            "rss_mb": _read_rss_mb(),
            "resolve_cache_size": len(self._resolve_cache),
            "search_cache_size": len(self._search_cache),
            "stats": dict(self._stats),
        }


def _check_secret(request: web.Request) -> bool:
    if not WORKER_SECRET:
        return True
    provided = request.headers.get("X-Browser-Worker-Secret", "")
    return bool(provided and hmac.compare_digest(provided, WORKER_SECRET))


def create_app(worker: BrowserWorker | None = None) -> web.Application:
    bw = worker or BrowserWorker()

    async def on_startup(_app: web.Application) -> None:
        await bw.start()

    async def on_cleanup(_app: web.Application) -> None:
        await bw.close()

    async def handle_health(request: web.Request) -> web.Response:
        if not _check_secret(request) and request.remote not in ("127.0.0.1", "::1"):
            return web.json_response({"error": "unauthorized"}, status=401)
        snap = bw.health_snapshot()
        return web.json_response(snap, status=200 if snap["ok"] else 503)

    async def handle_search(request: web.Request) -> web.Response:
        if not _check_secret(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        query = str(payload.get("query") or "").strip()[:500]
        if not query:
            return web.json_response({"error": "empty query"}, status=400)
        engines = payload.get("engines")
        if not isinstance(engines, list):
            engines = ["google", "brave"]
        pageno = max(1, min(20, int(payload.get("pageno") or 1)))
        time_range = str(payload.get("time_range") or "").strip().lower()
        safesearch = max(0, min(2, int(payload.get("safesearch") or 0)))
        lang = str(payload.get("lang") or "all").strip()
        category = str(payload.get("category") or "general").strip().lower()
        result = await bw.search(
            query=query,
            engines=[str(e).lower() for e in engines],
            pageno=pageno,
            time_range=time_range,
            safesearch=safesearch,
            lang=lang,
            category=category,
        )
        return web.json_response(result)

    async def handle_resolve(request: web.Request) -> web.Response:
        if not _check_secret(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        url = str(payload.get("url") or "").strip()
        engine = str(payload.get("engine") or "").strip().lower()
        route = str(payload.get("route") or "direct").strip().lower()
        if not url:
            return web.json_response({"error": "missing url"}, status=400)
        t0 = time.monotonic()
        resolved = await bw.resolve(engine=engine, url=url, route=route)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if not resolved:
            return web.json_response({"ok": False, "elapsed_ms": elapsed_ms}, status=502)
        return web.json_response({"ok": True, "url": resolved, "elapsed_ms": elapsed_ms})

    app = web.Application()
    app["worker"] = bw
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/search", handle_search)
    app.router.add_post("/resolve", handle_resolve)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host=HOST, port=PORT, access_log=None)
