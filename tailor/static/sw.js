/* SearXNG Tailor — Privacy-preserving PWA Service Worker
 * Caches only static UI assets (CSS, JS, icons) for instant mobile startup
 * and renders a clean offline fallback when the network or VPN is unreachable.
 * Search queries, results, preferences, and API responses are NEVER cached.
 */
const CACHE_NAME = "tailor-pwa-__TAILOR_SW_VERSION__";
const APP_PREFIX = "__TAILOR_APP_PREFIX__";

const PRECACHE_URLS = [
  `${APP_PREFIX}tailor/static/icons/icon.svg`,
  `${APP_PREFIX}tailor/static/icons/icon-192.png`,
  `${APP_PREFIX}tailor/static/icons/apple-touch-icon.png`,
];

const OFFLINE_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>Offline — SearXNG</title>
  <style>
    :root {
      --bg: #19191b;
      --card: #232327;
      --border: #323238;
      --fg: #e8e8ed;
      --muted: #9a9aa6;
      --accent: #ffb319;
    }
    @media (prefers-color-scheme: light) {
      :root {
        --bg: #fcfcfa;
        --card: #ffffff;
        --border: #e4e2dc;
        --fg: #1d1d20;
        --muted: #66656d;
        --accent: #d89200;
      }
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      min-height: 100dvh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: calc(24px + env(safe-area-inset-top)) 20px calc(24px + env(safe-area-inset-bottom));
      background: var(--bg);
      color: var(--fg);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    }
    .card {
      max-width: 380px;
      width: 100%;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 28px 24px;
      text-align: center;
    }
    .brand {
      font-size: 1.35rem;
      font-weight: 700;
      letter-spacing: -0.02em;
      margin-bottom: 14px;
    }
    .brand span { color: var(--accent); }
    h1 {
      font-size: 1.05rem;
      font-weight: 600;
      margin-bottom: 8px;
    }
    p {
      font-size: 0.88rem;
      line-height: 1.5;
      color: var(--muted);
      margin-bottom: 20px;
    }
    button {
      background: var(--accent);
      color: #161618;
      border: none;
      border-radius: 999px;
      padding: 10px 22px;
      font-size: 0.9rem;
      font-weight: 600;
      cursor: pointer;
    }
  </style>
</head>
<body>
  <main class="card">
    <div class="brand">searx<span>.</span></div>
    <h1>Can't reach SearXNG</h1>
    <p>Check your internet or VPN connection and try again.</p>
    <button type="button" onclick="window.location.reload()">Try again</button>
  </main>
</body>
</html>`;

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(PRECACHE_URLS).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    Promise.all([
      self.registration.navigationPreload
        ? self.registration.navigationPreload.enable().catch(() => {})
        : Promise.resolve(),
      caches
        .keys()
        .then((keys) =>
          Promise.all(
            keys
              .filter((k) => k.startsWith("tailor-pwa-") && k !== CACHE_NAME)
              .map((k) => caches.delete(k))
          )
        ),
    ]).then(() => self.clients.claim())
  );
});

const isCacheableStatic = (pathname) => {
  if (pathname.startsWith(`${APP_PREFIX}tailor/static/`)) return true;
  if (pathname.startsWith(`${APP_PREFIX}static/`)) {
    return /\.(?:css|js|png|svg|ico|woff2?|ttf)$/i.test(pathname);
  }
  return false;
};

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  let url;
  try {
    url = new URL(req.url);
  } catch (_) {
    return;
  }
  if (url.origin !== self.location.origin) return;

  if (req.mode === "navigate") {
    event.respondWith(
      (async () => {
        try {
          const preload = await event.preloadResponse;
          if (preload) return preload;
          return await fetch(req);
        } catch (_) {
          return new Response(OFFLINE_HTML, {
            status: 503,
            headers: {
              "Content-Type": "text/html; charset=utf-8",
              "Cache-Control": "no-store",
            },
          });
        }
      })()
    );
    return;
  }

  if (isCacheableStatic(url.pathname)) {
    event.respondWith(
      caches.match(req).then((cached) => {
        if (cached) return cached;
        return fetch(req).then((resp) => {
          if (resp && resp.ok && resp.status === 200) {
            const copy = resp.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
          }
          return resp;
        });
      })
    );
  }
});
