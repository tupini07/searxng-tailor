# SearXNG Tailor

A drop-in UI theme and personalization plugin suite for self-hosted [SearXNG](https://github.com/searxng/searxng) instances.

**SearXNG Tailor** installs via a **single read-only volume mount** on top of the stock `searxng/searxng` Docker image—no custom image builds, no forks, and no vendored upstream JS/CSS bundles to go stale across SearXNG releases.

![Desktop search results with inline domain ranking](docs/images/search-desktop.png)

<p align="center">
  <img src="docs/images/preferences-catppuccin.png" alt="Preferences in Catppuccin Mocha" width="68%" />
  <img src="docs/images/search-mobile.png" alt="Mobile search results" width="29%" />
</p>

## Features

Each plugin in `tailor` is modular—enable all four or pick only the pieces you want:

- **Clean Themes & Redesigned Settings (`searx.plugins.tailor.theme.SXNGPlugin`)**
  - Ships two multi-variant themes out of the box—**Tailor** (warm charcoal dark / warm paper light / system auto) and **Catppuccin** (Mocha dark / Latte light / system auto).
  - Streamlined search results with inline favicons, readable breadcrumb URLs, decluttered headers, and a redesigned card-and-switch Preferences UI.
  - **Installable Mobile & Desktop Web App (PWA):** theme-aware Web App Manifest (`192×192`, `512×512`, maskable, and `180×180` Apple touch icons), iOS/Android standalone status-bar & safe-area inset support, and a privacy-preserving Service Worker that caches only static UI assets with an offline fallback screen.
  - Mobile-first search bar and full-screen autocomplete sheet without horizontal overflow.
  - Synthesizes theme templates against your running SearXNG container at startup so upstream engine, locale, and preference updates keep working automatically.
- **Quick Answer, Assistant & Proofread AI (`searx.plugins.tailor.ai.SXNGPlugin`)**
  - Connect and verify any OpenAI-compatible API (OpenAI, OpenRouter, Azure OpenAI, Groq, Ollama, LiteLLM) from Preferences or your Account modal—a mandatory **Test connection** check unlocks saving so **Quick Answer**, **Assistant**, **Proofread**, and `?` auto-triggers only appear when your endpoint is confirmed working.
  - **Quick Answer:** streams grounded Markdown answers with clickable inline `[1]` `[2]` citations, numbered **References**, and suggested follow-ups—automatically when a search query ends with `?`, or on demand via the **Quick Answer** button in the tabs bar.
  - **Assistant (`/assistant`):** full-page multi-turn chat workspace with persistent, searchable thread history synced to your account:
    - **Separate model selection:** configure a fast model for Quick Answer + automatic 3–6 word thread title derivation, while picking any `/models`-discovered or custom reasoning/coding/vision model in Assistant.
    - **Live SearXNG `web_search` tool loop:** toggleable per-turn web search that executes internal SearXNG metasearches (honoring your domain boost/lower/block rules) and displays an expandable reasoning & search trace with clickable sources.
    - **Seamless Quick Answer handoff:** click any suggested follow-up, type a question, or press **Continue in Assistant →** on a Quick Answer card to open `/assistant` pre-populated with your search prompt, answer, citations, and follow-up turn.
    - **Image attachments:** paste, drag-and-drop, or upload up to 4 images per message (client-side resized for vision-capable models), plus manual inline thread renaming at any time.
  - **Proofread (`/proofread`):** side-by-side Markdown-aware writing & grammar workspace:
    - **Inline word & punctuation diff:** streams revisions from your selected model and highlights every insertion/deletion inline—click any diff hunk to revert or re-apply an individual edit, toggle between **Diff** and **Clean** views, copy clean text in one click, or **Apply** back to the editor with undo.
    - **Synced style presets & author context:** tune **Formality** (*Standard*, *Formal*, *Informal*), **Reading Level** (*Standard* or *CEFR A1–C2*), **Writing Style** (*General*, *Blog*, *Academic*, *Business*, *Casual*, *Creative*, *Email*), **Correction Level** (*Light*, *Standard*, *Comprehensive*), target language, and a 2,000-character **Context** prompt (for custom rules such as Markdown preservation, logical punctuation, or filling `[blank]` placeholders), and save named presets synced across devices.
- **Domain Ranking & Blocking (`searx.plugins.tailor.domains.SXNGPlugin`)**
  - Click the slider icon next to any search result to **Raise** (`2.5×` score), **Lower** (`0.3×` score), or **Block** a domain (automatically matching subdomains).
  - Manage, search, and bulk-add rules from the **Domains** modal in the header.
- **Multi-Device Sync, Auth Gate & Shared Admin Controls (`searx.plugins.tailor.accounts.SXNGPlugin`)**
  - Self-contained SQLite account store (`scrypt` password hashes, rolling `HttpOnly` / `Secure` session cookies, and SQLite-backed brute-force rate limiting) for private, home-lab, Tailscale/VPN, or auth-gated internet deployments.
  - Optional default-deny **auth gate** (`SEARXNG_TAILOR_REQUIRE_AUTH=true`) locks search, autocomplete, image/favicon proxies, preferences, and AI behind `/login` while preserving `?q=...` URL-bar searches across sign-in.
  - **Instance-wide shared search engines & API keys:** administrators (`SEARXNG_TAILOR_ADMINS`) curate enabled search engines centrally in *Preferences → Engines*—changes propagate immediately across all signed-in accounts and other admins, while non-admin users get a clean read-only engine list with `!bang` shortcuts intact. Admins can also add API keys for **Marginalia Search**, **Brave Search API**, **Exa**, and **Jina** directly in the UI without editing `settings.yml` or restarting containers.
  - Syncs personal SearXNG preferences (respecting `preferences.lock` in `settings.yml`), domain ranking/block rules, Quick Answer & Assistant AI configuration, Assistant chat threads, Proofread presets & context, privacy-preserving daily search activity counters, and personal `!bang` shortcuts (`https://example.com/search?q=%s`) across desktop and mobile browsers.

## Quick Start (Docker Compose)

1. Clone this repository alongside your SearXNG configuration:

   ```bash
   git clone https://github.com/tupini07/searxng-tailor.git
   ```

2. Mount `./searxng-tailor/tailor` into `/usr/local/searxng/searx/plugins/tailor:ro` in your `docker-compose.yml`:

   ```yaml
   services:
     searxng:
       image: docker.io/searxng/searxng:latest
       restart: unless-stopped
       ports:
         - "8888:8080"
       volumes:
         - ./config:/etc/searxng:rw
         - ./data:/var/cache/searxng:rw
         - ./searxng-tailor/tailor:/usr/local/searxng/searx/plugins/tailor:ro
   ```

3. Enable the theme and plugins in your `config/settings.yml`:

   ```yaml
   ui:
     default_theme: tailor
     theme_args:
       simple_style: auto # auto | light | dark | black

   plugins:
     searx.plugins.tailor.theme.SXNGPlugin:
       active: true
     searx.plugins.tailor.domains.SXNGPlugin:
       active: true
     searx.plugins.tailor.accounts.SXNGPlugin:
       active: true
     searx.plugins.tailor.ai.SXNGPlugin:
       active: true
   ```

4. *(Recommended)* Enable favicons by copying [`examples/favicons.toml`](examples/favicons.toml) to `config/favicons.toml`, then restart SearXNG:

   ```bash
   docker compose up -d
   ```

Complete reference configs are available in [`examples/`](examples/).

## Environment Variables

All settings have sensible defaults and can be overridden via container environment variables:

| Variable | Default | Description |
| --- | --- | --- |
| `SEARXNG_TAILOR_DOMAIN_RULES` | `/etc/searxng/domain_rules.json` | JSON file storing global/anonymous domain boost, lower, and block rules. |
| `SEARXNG_TAILOR_ACCOUNTS_DB` | `/etc/searxng/accounts.db` | SQLite database path for synced accounts, preferences, domain rules, Assistant threads, and custom `!bangs`. |
| `SEARXNG_TAILOR_REQUIRE_AUTH` | `false` | Set to `true` to enforce a default-deny `/login` gate across search, autocomplete, proxies, preferences, and AI. |
| `SEARXNG_TAILOR_ALLOW_REGISTRATION` | `true` | Set to `false` after creating your accounts to lock down new sign-ups. |
| `SEARXNG_TAILOR_ADMINS` | *(unset)* | Comma-separated usernames granted instance admin controls: user management inside **Account & Sync** plus shared search-engine toggles and live API-key engine configuration in *Preferences → Engines*. |
| `SEARXNG_TAILOR_MIN_PASSWORD_LEN` | `8` (`4` when `REQUIRE_AUTH=false`) | Minimum character length required for new or updated account passwords. |
| `SEARXNG_TAILOR_SESSION_DAYS` | `365` | Rolling session lifetime (in days) for signed-in devices. |
| `SEARXNG_TAILOR_AI_CONFIG` | `/etc/searxng/ai_config.json` | Instance-level Quick Answer AI config file (used when `tailor.accounts` is disabled). |
| `SEARXNG_TAILOR_AI_BASE_URL` | *(unset)* | Optional default OpenAI-compatible base URL (e.g. `https://api.openai.com/v1`). |
| `SEARXNG_TAILOR_AI_API_KEY` | *(unset)* | Optional default API key for Quick Answer. |
| `SEARXNG_TAILOR_AI_MODEL` | *(unset)* | Optional default model ID (e.g. `gpt-4o-mini`). |
| `SEARXNG_TAILOR_AI_ALLOW_PRIVATE_URLS` | `false` | Allow browser-scoped (unsigned-in) AI configurations to connect to private/LAN or non-HTTPS URLs. |
| `SEARXNG_TAILOR_OUTBOUND_PROXY` | *(unset)* | Optional outbound proxy URL (`socks5h://`, `socks5://`, `http://`, or `https://`) for search requests, with background health probing, direct media-proxy bypass, and automatic local fallback + UI warning banner when unreachable. |
| `SEARXNG_TAILOR_OUTBOUND_PROXY_LABEL` | `outbound proxy` | Friendly display label shown in the **Account & Sync** routing card and fallback banner when `SEARXNG_TAILOR_OUTBOUND_PROXY` is set. |
| `SEARXNG_TAILOR_BROWSER_SEARCH_URL` | *(unset)* | Optional URL of the resident Camoufox `browser_worker` service (e.g. `http://browser-worker:8091`) for native Google & Brave web search with on-click `/tailor/goto` uncloaking and automatic fallback to HTTP web engines (`duckduckgo`, `yahoo`, `google cse`). |
| `SEARXNG_TAILOR_BROWSER_SEARCH_SECRET` | *(unset)* | Optional shared secret passed via `X-Browser-Worker-Secret` between SearXNG and `browser_worker`. |
| `SEARXNG_TAILOR_CACHE_DIR` | `/tmp/searxng-tailor-<uid>` | Directory where synthesized theme templates are cached at startup. |

## Adding Custom Color Palettes

Color schemes live in [`tailor/static/palettes/`](tailor/static/palettes/). Every `.css` file in that folder defines `--tailor-*` CSS custom properties for dark, `light`, and `auto` (`prefers-color-scheme: light`) modes and is **automatically registered as a selectable theme** in SearXNG's *User interface → Theme* dropdown on next startup.

## License

Licensed under the [GNU Affero General Public License v3.0 or later](LICENSE) (`AGPL-3.0-or-later`), matching upstream SearXNG.
