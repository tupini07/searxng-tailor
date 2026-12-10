# SPDX-License-Identifier: AGPL-3.0-or-later
"""Optional outbound search proxy with health probing and automatic direct fallback."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import socket
import threading
import time
import typing as t
from urllib.parse import urlparse

try:
    import flask
except ImportError:  # pragma: no cover
    flask = None  # type: ignore[assignment]

log = logging.getLogger("searx.plugins.tailor.proxy")

_RAW_PROXY_URL = os.environ.get("SEARXNG_TAILOR_OUTBOUND_PROXY", "").strip()
_PROXY_LABEL = os.environ.get("SEARXNG_TAILOR_OUTBOUND_PROXY_LABEL", "").strip() or "outbound proxy"

_SUPPORTED_SCHEMES = {
    "socks5": 1080,
    "socks5h": 1080,
    "socks4": 1080,
    "socks4a": 1080,
    "http": 80,
    "https": 443,
}

_DIRECT_FLASK_ENDPOINTS = frozenset(
    {
        "image_proxy",
        "favicon_proxy",
        "autocompleter",
    }
)

# Public API / open-index hosts that never block datacenter IPs and benefit from low-latency direct routing
_DIRECT_API_HOST_SUFFIXES = (
    "wikipedia.org",
    "wikidata.org",
    "wikimedia.org",
    "wiby.me",
    "googleapis.com",
)


def _is_direct_api_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    return any(host == suf or host.endswith("." + suf) for suf in _DIRECT_API_HOST_SUFFIXES)


def _parse_proxy_url(raw_url: str) -> tuple[bool, str, str, int, bool]:
    if not raw_url:
        return False, "", "", 0, False
    parsed = urlparse(raw_url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _SUPPORTED_SCHEMES or not parsed.hostname:
        log.error("Invalid SEARXNG_TAILOR_OUTBOUND_PROXY scheme or host; disabling outbound proxy hook.")
        return False, "", "", 0, False
    try:
        port = int(parsed.port or _SUPPORTED_SCHEMES[scheme])
    except ValueError:
        log.error("Invalid SEARXNG_TAILOR_OUTBOUND_PROXY port; disabling outbound proxy hook.")
        return False, "", "", 0, False
    if not (1 <= port <= 65535):
        log.error("Out-of-range SEARXNG_TAILOR_OUTBOUND_PROXY port; disabling outbound proxy hook.")
        return False, "", "", 0, False
    has_auth = bool(parsed.username or parsed.password)
    return True, scheme, parsed.hostname, port, has_auth


_ENABLED, _SCHEME, _HOST, _PORT, _HAS_AUTH = _parse_proxy_url(_RAW_PROXY_URL)
_PROXY_TUPLE: tuple[tuple[str, str], ...] = (("all://", _RAW_PROXY_URL),) if _ENABLED else ()

_STATE_LOCK = threading.Lock()
_PROBE_LOCK = threading.Lock()
_WAKE_EVENT = threading.Event()
_HOOKS_INSTALLED = False
_MONITOR_STARTED = False

_STATE: dict[str, t.Any] = {
    "enabled": _ENABLED,
    "healthy": True,
    "label": _PROXY_LABEL,
    "latency_ms": None,
    "last_checked_at": 0.0,
    "degraded_since": None,
    "last_error": "",
    "failover_count": 0,
}


def _friendly_socket_error(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "connection timed out"
    if isinstance(exc, OSError):
        if exc.errno in (errno.ECONNREFUSED,):
            return "connection refused"
        if exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH):
            return "host unreachable"
        if exc.errno in (errno.ECONNRESET, errno.EPIPE):
            return "connection reset"
    return "unreachable"


def _probe_proxy_socket(timeout: float = 1.5) -> tuple[bool, float | None, str]:
    if not _ENABLED:
        return False, None, "disabled"
    t0 = time.monotonic()
    try:
        with socket.create_connection((_HOST, _PORT), timeout=timeout) as sock:
            sock.settimeout(timeout)
            if _SCHEME in ("socks5", "socks5h"):
                greeting = b"\x05\x02\x00\x02" if _HAS_AUTH else b"\x05\x01\x00"
                sock.sendall(greeting)
                reply = sock.recv(2)
                allowed = (0, 2) if _HAS_AUTH else (0,)
                if len(reply) != 2 or reply[0] != 5 or reply[1] not in allowed:
                    return False, None, "SOCKS5 handshake failed"
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return True, latency_ms, ""
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return False, None, _friendly_socket_error(exc)


def _close_cached_proxy_clients() -> None:
    if not _ENABLED:
        return
    try:
        from searx.network.client import get_loop
        from searx.network.network import NETWORKS
    except Exception:
        return

    async def _close_matching() -> None:
        to_close = []
        for net in list(NETWORKS.values()):
            clients = getattr(net, "_clients", None)
            if not isinstance(clients, dict):
                continue
            for key in list(clients.keys()):
                if isinstance(key, tuple) and len(key) >= 4 and key[3] == _PROXY_TUPLE:
                    client = clients.pop(key, None)
                    if client is not None:
                        to_close.append(client)
        for client in to_close:
            with contextlib.suppress(Exception):
                await client.aclose()

    with contextlib.suppress(Exception):
        asyncio.run_coroutine_threadsafe(_close_matching(), get_loop())


def _clear_engine_suspensions() -> None:
    try:
        from searx.search import PROCESSORS
    except Exception:
        return
    for proc in list(PROCESSORS.values()):
        suspended = getattr(proc, "suspended_status", None)
        if suspended is None:
            continue
        with contextlib.suppress(Exception):
            if getattr(suspended, "is_suspended", False):
                resume_fn = getattr(suspended, "resume", None)
                if callable(resume_fn):
                    resume_fn()


def probe_proxy(*, force: bool = False, timeout: float = 1.5) -> dict[str, t.Any]:
    """Probe the configured outbound proxy (and browser search worker) and update runtime failover state."""
    with contextlib.suppress(Exception):
        from searx.plugins.tailor.browser_search import is_browser_search_enabled, probe_browser_worker

        if is_browser_search_enabled():
            probe_browser_worker(force=force, timeout=min(2.5, timeout + 0.5))

    if not _ENABLED:
        return get_proxy_status()

    now = time.time()
    if not force:
        with _STATE_LOCK:
            if now - float(_STATE["last_checked_at"]) < 1.5:
                return dict(_STATE)

    with _PROBE_LOCK:
        now = time.time()
        if not force:
            with _STATE_LOCK:
                if now - float(_STATE["last_checked_at"]) < 1.5:
                    return dict(_STATE)

        ok, latency_ms, err = _probe_proxy_socket(timeout=timeout)
        checked_at = time.time()
        became_degraded = False
        became_healthy = False

        with _STATE_LOCK:
            was_healthy = bool(_STATE["healthy"])
            _STATE["last_checked_at"] = checked_at
            if ok:
                _STATE["healthy"] = True
                _STATE["latency_ms"] = latency_ms
                _STATE["last_error"] = ""
                _STATE["degraded_since"] = None
                if not was_healthy:
                    became_healthy = True
            else:
                _STATE["healthy"] = False
                _STATE["latency_ms"] = None
                _STATE["last_error"] = err or "unreachable"
                if was_healthy or _STATE["degraded_since"] is None:
                    _STATE["degraded_since"] = checked_at
                if was_healthy:
                    _STATE["failover_count"] = int(_STATE["failover_count"]) + 1
                    became_degraded = True
            snapshot = dict(_STATE)

        if became_degraded:
            log.warning(
                "Outbound proxy '%s' unreachable (%s); falling back to local direct connections.",
                _PROXY_LABEL,
                err or "unreachable",
            )
            _close_cached_proxy_clients()
        elif became_healthy:
            log.info(
                "Outbound proxy '%s' recovered (%s ms); resuming proxied search routing.",
                _PROXY_LABEL,
                latency_ms,
            )
            _clear_engine_suspensions()

        return snapshot


def get_proxy_status() -> dict[str, t.Any]:
    with _STATE_LOCK:
        snap = dict(_STATE)
    browser_info: dict[str, t.Any] = {"enabled": False}
    with contextlib.suppress(Exception):
        from searx.plugins.tailor.browser_search import get_browser_search_status

        browser_info = get_browser_search_status()
    return {
        "enabled": bool(snap["enabled"]),
        "healthy": bool(snap["healthy"]),
        "mode": "proxy" if (snap["enabled"] and snap["healthy"]) else ("fallback" if snap["enabled"] else "direct"),
        "label": str(snap["label"]),
        "latency_ms": snap["latency_ms"],
        "last_checked_at": round(float(snap["last_checked_at"]), 1) if snap["last_checked_at"] else None,
        "degraded_since": round(float(snap["degraded_since"]), 1) if snap["degraded_since"] else None,
        "error": str(snap["last_error"] or ""),
        "browser_search": browser_info,
    }


def is_proxy_healthy() -> bool:
    with _STATE_LOCK:
        return bool(_STATE["enabled"] and _STATE["healthy"])


def _monitor_loop() -> None:
    while True:
        healthy = is_proxy_healthy()
        wait_seconds = 20.0 if healthy else 10.0
        _WAKE_EVENT.wait(timeout=wait_seconds)
        _WAKE_EVENT.clear()
        with contextlib.suppress(Exception):
            probe_proxy(force=True, timeout=1.5)


async def _get_proxied_client(
    network: t.Any,
    *,
    verify: bool | None = None,
    max_redirects: int | None = None,
    impersonate: str | None = None,
    curl_options: dict[int, t.Any] | None = None,
    enable_http3: bool | None = None,
) -> t.Any:
    from searx.network.client import DEFAULT_IMPERSONATE, new_client

    verify = network.verify if verify is None else verify
    max_redirects = network.max_redirects if max_redirects is None else max_redirects
    impersonate = impersonate or DEFAULT_IMPERSONATE
    enable_http3 = network.enable_http3 if enable_http3 is None else enable_http3
    local_address = next(network._local_addresses_cycle)  # noqa: SLF001
    curl_key = tuple(sorted((int(k), v) for k, v in (curl_options or {}).items()))
    key = (verify, max_redirects, local_address, _PROXY_TUPLE, impersonate, curl_key, enable_http3)
    clients = network._clients  # noqa: SLF001
    if key not in clients or clients[key].is_closed:
        clients[key] = new_client(
            network.enable_http,
            verify,
            network.enable_http2,
            enable_http3,
            network.max_connections,
            dict(_PROXY_TUPLE),
            local_address,
            max_redirects,
            impersonate=impersonate,
            curl_options=curl_options,
        )
    return clients[key]


def install_outbound_proxy() -> None:
    """Install SearXNG network failover hooks and start the health monitor if configured."""
    global _HOOKS_INSTALLED, _MONITOR_STARTED
    browser_enabled = False
    with contextlib.suppress(Exception):
        from searx.plugins.tailor.browser_search import is_browser_search_enabled

        browser_enabled = is_browser_search_enabled()

    if not _ENABLED and not browser_enabled:
        return

    if _ENABLED and not _HOOKS_INSTALLED:
        import searx.network as sxng_net
        from curl_cffi.requests.exceptions import (
            ConnectionError as CurlConnectionError,
            ProxyError,
            RequestException,
            Timeout,
        )
        from searx import sxng_debug
        from searx.network.network import Network

        orig_request = sxng_net.request
        orig_call_client = Network.call_client

        def _wrapped_request(method: str, url: str, **kwargs: t.Any):
            if "_tailor_direct" not in kwargs and flask is not None and flask.has_request_context():
                ep = flask.request.endpoint or ""
                if ep in _DIRECT_FLASK_ENDPOINTS:
                    kwargs["_tailor_direct"] = True
            return orig_request(method, url, **kwargs)

        async def _wrapped_call_client(self: t.Any, stream: bool, method: str, url: str, **kwargs: t.Any):
            direct = bool(kwargs.pop("_tailor_direct", False)) or bool(stream) or _is_direct_api_url(url)
            use_proxy = _ENABLED and not direct and not self.proxies and not self.using_tor_proxy
            if not use_proxy or not is_proxy_healthy():
                return await orig_call_client(self, stream, method, url, **kwargs)

            fallback_kwargs = dict(kwargs)
            retries = self.retries
            was_disconnected = False
            do_raise_for_httperror = Network.extract_do_raise_for_httperror(kwargs)
            kwargs_clients = Network.extract_kwargs_clients(kwargs)

            while retries >= 0:
                if not is_proxy_healthy():
                    return await orig_call_client(self, stream, method, url, **fallback_kwargs)
                client = await _get_proxied_client(self, **kwargs_clients)
                try:
                    req_method = method.upper()
                    response = await client.request(req_method, url, **kwargs)
                    if sxng_debug:
                        await self.log_response(response)
                    if self.is_valid_response(response) or retries <= 0:
                        return self.patch_response(response, do_raise_for_httperror)
                    await client.aclose()
                except (ProxyError, CurlConnectionError, Timeout) as exc:
                    state = await asyncio.to_thread(probe_proxy, force=False, timeout=0.8)
                    if not state["healthy"]:
                        return await orig_call_client(self, stream, method, url, **fallback_kwargs)
                    if isinstance(exc, CurlConnectionError) and not was_disconnected:
                        was_disconnected = True
                        with contextlib.suppress(Exception):
                            await client.aclose()
                        continue
                    if retries <= 0:
                        raise
                except RequestException:
                    if retries <= 0:
                        raise
                retries -= 1

            return await orig_call_client(self, stream, method, url, **fallback_kwargs)

        sxng_net.request = _wrapped_request
        Network.call_client = _wrapped_call_client  # type: ignore[method-assign]
        _HOOKS_INSTALLED = True

    probe_proxy(force=True, timeout=1.5)

    if not _MONITOR_STARTED:
        thread = threading.Thread(target=_monitor_loop, name="tailor-proxy-monitor", daemon=True)
        thread.start()
        _MONITOR_STARTED = True
