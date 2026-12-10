# SPDX-License-Identifier: AGPL-3.0-or-later
"""Focused unit tests for browser search orchestration, URL uncloaking tokens, and DOM helpers."""

from __future__ import annotations

import importlib
import os
import sys
import types
import unittest
from unittest import mock
import urllib.parse
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_browser_search(worker_url: str = "http://127.0.0.1:8091") -> types.ModuleType:
    with mock.patch.dict(
        os.environ,
        {
            "SEARXNG_TAILOR_BROWSER_SEARCH_URL": worker_url,
            "SEARXNG_TAILOR_BROWSER_SEARCH_SECRET": "unit-test-worker-secret",
        },
        clear=False,
    ):
        import tailor.browser_search as mod

        return importlib.reload(mod)


class _DummyEngineRef:
    def __init__(self, name: str, category: str = "general") -> None:
        self.name = name
        self.category = category


class _DummyResult:
    def __init__(self, d: dict) -> None:
        self.url = d["url"]
        self.parsed_url = urllib.parse.urlparse(d["url"])
        self.title = d["title"]
        self.content = d.get("content", "")
        self.category = d.get("category", "general")
        self.engines = list(d.get("engines") or [])


class _DummyContainer:
    def __init__(self) -> None:
        self.main_results_map: dict[str, _DummyResult] = {}
        self.paging = False
        self.timings: list = []
        self.unresponsive: list[tuple[str, str]] = []

    def add_unresponsive_engine(self, name: str, err: str) -> None:
        self.unresponsive.append((name, err))

    def extend(self, engine_name: str, batch: list[dict]) -> None:
        for item in batch:
            key = item["url"].rstrip("/")
            existing = self.main_results_map.get(key)
            if existing is None:
                r = _DummyResult({**item, "engines": [engine_name]})
                self.main_results_map[key] = r
            else:
                if engine_name not in existing.engines:
                    existing.engines.append(engine_name)


class _DummyQuery:
    def __init__(self, query: str, enginerefs: list[_DummyEngineRef], categories: list[str] | None = None) -> None:
        self.query = query
        self.engineref_list = enginerefs
        self.categories = categories if categories is not None else ["general"]
        self.pageno = 1
        self.time_range = ""
        self.safesearch = 0
        self.lang = "en-US"


class _DummySearch:
    def __init__(self, sq: _DummyQuery) -> None:
        self.search_query = sq
        self.result_container = _DummyContainer()
        self.start_time = 0.0
        self.actual_timeout = 3.0


class BrowserSearchTests(unittest.TestCase):
    def test_goto_token_sign_verify_tamper_and_expiry(self) -> None:
        bs = _load_browser_search()
        tok = bs.sign_goto_token(
            engine="google",
            cloaked_url="https://www.google.com/goto?url=CAESJxyz&gsessionid=abc",
            display_url="https://forums.example.org/t/board-themes/42",
            route="direct",
            ttl_seconds=3600,
            secret="test-secret-123",
        )
        payload, status = bs.verify_goto_token(tok, secret="test-secret-123")
        self.assertEqual(status, "ok")
        assert payload is not None
        self.assertEqual(payload["e"], "google")
        self.assertEqual(payload["d"], "https://forums.example.org/t/board-themes/42")
        self.assertEqual(payload["r"], "direct")

        # Tampered signature or wrong secret must fail
        bad_payload, bad_status = bs.verify_goto_token(tok, secret="wrong-secret")
        self.assertIsNone(bad_payload)
        self.assertEqual(bad_status, "invalid")

        flipped = tok[:-2] + ("AA" if not tok.endswith("AA") else "BB")
        bad_payload2, bad_status2 = bs.verify_goto_token(flipped, secret="test-secret-123")
        self.assertIsNone(bad_payload2)
        self.assertEqual(bad_status2, "invalid")

        # Expired token reports expired while returning payload for safe display_url fallback
        exp_tok = bs.sign_goto_token(
            engine="brave",
            cloaked_url="https://search.brave.com/go/v1#Abx8IlEqqKAl123456789012345678901234567890",
            display_url="https://example.com/guide",
            ttl_seconds=-10,
            secret="test-secret-123",
        )
        exp_payload, exp_status = bs.verify_goto_token(exp_tok, secret="test-secret-123")
        self.assertEqual(exp_status, "expired")
        assert exp_payload is not None
        self.assertEqual(exp_payload["d"], "https://example.com/guide")

    def test_query_plan_preserves_single_engine_bangs_and_holds_fallbacks(self) -> None:
        bs = _load_browser_search()

        # Standard general search: holds DDG/Yahoo/CSE in fallback, keeps Wikipedia/Wiby
        sq = _DummyQuery(
            "online go themes",
            [
                _DummyEngineRef("duckduckgo"),
                _DummyEngineRef("yahoo"),
                _DummyEngineRef("google cse"),
                _DummyEngineRef("wikipedia"),
                _DummyEngineRef("wiby"),
            ],
        )
        run, wanted, keep, fallback = bs._select_plan_for_query(sq)
        self.assertTrue(run)
        self.assertEqual(wanted, ["google", "brave"])
        self.assertEqual([r.name for r in keep], ["wikipedia", "wiby"])
        self.assertEqual([r.name for r in fallback], ["duckduckgo", "yahoo", "google cse"])

        # Explicit !ddg single-engine search must NOT be hijacked
        sq_ddg = _DummyQuery("online go", [_DummyEngineRef("duckduckgo")])
        run_ddg, _, _, _ = bs._select_plan_for_query(sq_ddg)
        self.assertFalse(run_ddg)

        # Images tab search must NOT be hijacked
        sq_img = _DummyQuery("online go", [_DummyEngineRef("duckduckgo images", "images")], categories=["images"])
        run_img, _, _, _ = bs._select_plan_for_query(sq_img)
        self.assertFalse(run_img)

        # Explicit !brave bang routes solely to brave
        sq_br = _DummyQuery("!brave rust async", [_DummyEngineRef("duckduckgo"), _DummyEngineRef("wikipedia")])
        run_br, wanted_br, keep_br, fb_br = bs._select_plan_for_query(sq_br)
        self.assertTrue(run_br)
        self.assertEqual(sq_br.query, "rust async")
        self.assertEqual(wanted_br, ["brave"])
        self.assertEqual(keep_br, [])
        self.assertEqual(fb_br, [])

    def test_orchestration_merges_cloaked_results_and_preserves_parsed_url(self) -> None:
        bs = _load_browser_search()
        sq = _DummyQuery(
            "online go themes",
            [_DummyEngineRef("duckduckgo"), _DummyEngineRef("wikipedia")],
        )
        search = _DummySearch(sq)
        # Simulate Wikipedia already returning one direct uncloaked result
        search.result_container.extend(
            "wikipedia",
            [{"url": "https://en.wikipedia.org/wiki/Go_(game)", "title": "Go (game)", "content": "Board game"}],
        )

        fake_worker_resp = {
            "ok": True,
            "elapsed_ms": 980.0,
            "engines": {
                "google": {
                    "status": "ok",
                    "route": "direct",
                    "elapsed_ms": 910.0,
                    "results": [
                        {
                            "title": "Online-go themes & skins - Customize Online-go",
                            "url": "https://www.google.com/goto?url=CAES_G1",
                            "display_url": "https://userstyles.org/styles/browse",
                            "content": "Custom dark themes",
                            "published": "Jan 14, 2024",
                            "cloaked": True,
                            "route": "direct",
                        },
                        {
                            "title": "Go (game)",
                            "url": "https://www.google.com/goto?url=CAES_WIKI",
                            "display_url": "https://en.wikipedia.org/wiki/Go_(game)",
                            "content": "Wikipedia article",
                            "published": "",
                            "cloaked": True,
                            "route": "direct",
                        },
                    ],
                },
                "brave": {
                    "status": "ok",
                    "route": "direct",
                    "elapsed_ms": 960.0,
                    "results": [
                        {
                            "title": "Online-go themes & skins - Customize Online-go",
                            "url": "https://search.brave.com/go/v1#Abx8IlEqqKAl123456789012345678901234567890",
                            "display_url": "https://userstyles.org/styles/browse/online-go",
                            "content": "Endless themes and skins",
                            "published": "",
                            "cloaked": True,
                            "route": "direct",
                        }
                    ],
                },
            },
        }

        with mock.patch.object(bs, "_worker_json_request", return_value=fake_worker_resp), mock.patch.object(
            bs, "_execute_fallback_engines"
        ) as mock_fb:
            bs.on_pre_search(None, search)
            bs.on_post_search(None, search)
            mock_fb.assert_not_called()

        merged_card = search.result_container.main_results_map["https://userstyles.org/styles/browse/online-go"]
        self.assertEqual(sorted(merged_card.engines), ["brave", "google"])
        self.assertTrue(merged_card.url.startswith("/tailor/goto?t="))
        self.assertEqual(merged_card.parsed_url.netloc, "userstyles.org")
        self.assertEqual(merged_card.parsed_url.path, "/styles/browse/online-go")

        # Wikipedia result matched both wikipedia and google -> stays direct uncloaked!
        wiki_card = search.result_container.main_results_map["https://en.wikipedia.org/wiki/Go_(game)"]
        self.assertEqual(wiki_card.url, "https://en.wikipedia.org/wiki/Go_(game)")

    def test_orchestration_triggers_http_fallback_when_worker_fails_but_not_on_no_results(self) -> None:
        bs = _load_browser_search()

        # 1. Worker unreachable -> fallback runs
        sq1 = _DummyQuery("test query", [_DummyEngineRef("duckduckgo"), _DummyEngineRef("yahoo")])
        s1 = _DummySearch(sq1)
        with mock.patch.object(bs, "_worker_json_request", side_effect=OSError("connection refused")), mock.patch.object(
            bs, "_execute_fallback_engines"
        ) as mock_fb1:
            bs.on_pre_search(None, s1)
            bs.on_post_search(None, s1)
            mock_fb1.assert_called_once()

        # 2. Legitimate zero results (status="ok", results=[]) -> fallback does NOT run
        sq2 = _DummyQuery("nonexistent99887766zxy", [_DummyEngineRef("duckduckgo")])
        s2 = _DummySearch(_DummyQuery("nonexistent99887766zxy", [_DummyEngineRef("duckduckgo"), _DummyEngineRef("wiby")]))
        empty_ok = {
            "ok": True,
            "elapsed_ms": 700.0,
            "engines": {
                "google": {"status": "ok", "route": "direct", "elapsed_ms": 680.0, "results": []},
                "brave": {"status": "ok", "route": "direct", "elapsed_ms": 700.0, "results": []},
            },
        }
        with mock.patch.object(bs, "_worker_json_request", return_value=empty_ok), mock.patch.object(
            bs, "_execute_fallback_engines"
        ) as mock_fb2:
            bs.on_pre_search(None, s2)
            bs.on_post_search(None, s2)
            mock_fb2.assert_not_called()

    def test_worker_display_url_builder_avoids_subreddit_collisions(self) -> None:
        # Import pure helper functions from browser_worker/server.py with stubbed aiohttp if absent
        fake_aiohttp = types.ModuleType("aiohttp")
        fake_aiohttp.web = types.SimpleNamespace(Application=object, Request=object, Response=object)
        with mock.patch.dict(sys.modules, {"aiohttp": fake_aiohttp}):
            import browser_worker.server as bw

            u1 = bw._build_display_url(
                raw_url="https://www.google.com/goto?url=CAES_1",
                cloaked=True,
                cite="20+ comments · 4 years ago",
                site_name="Reddit · r/baduk",
                title="Custom Themes and Stones on OGS? : r/baduk",
            )
            u2 = bw._build_display_url(
                raw_url="https://www.google.com/goto?url=CAES_2",
                cloaked=True,
                cite="10+ comments · 2 years ago",
                site_name="Reddit · r/baduk",
                title="Best dark mode theme for OGS? : r/baduk",
            )
            self.assertTrue(u1.startswith("https://www.reddit.com/r/baduk/"))
            self.assertTrue(u2.startswith("https://www.reddit.com/r/baduk/"))
            self.assertNotEqual(u1, u2)

            u_brave = bw._build_display_url(
                raw_url="https://search.brave.com/go/v1#Abx8IlEqqKAl123456789012345678901234567890",
                cloaked=True,
                cite="https:// userstyles.org › styles  › browse  › online-go",
                site_name="Userstyles.org",
                title="Online-go themes & skins",
            )
            self.assertEqual(u_brave, "https://userstyles.org/styles/browse/online-go")

    def test_is_safe_redirect_destination_blocks_loops_and_local_hosts(self) -> None:
        bs = _load_browser_search()
        self.assertTrue(bs._is_safe_redirect_destination("https://senseis.xmp.net/?OGS"))
        self.assertFalse(bs._is_safe_redirect_destination("javascript:alert(1)"))
        self.assertFalse(bs._is_safe_redirect_destination("http://127.0.0.1:8080/admin"))
        self.assertFalse(bs._is_safe_redirect_destination("http://localhost/secret"))
        self.assertFalse(bs._is_safe_redirect_destination("https://www.google.com/goto?url=CAES123"))
        self.assertFalse(bs._is_safe_redirect_destination("https://search.brave.com/go/v1#tok"))

    def test_quick_answer_sanitize_sources_and_messages_with_goto_links(self) -> None:
        fake_flask = types.ModuleType("flask")
        fake_babel = types.ModuleType("flask_babel")
        fake_babel.gettext = lambda s: s
        fake_searx = types.ModuleType("searx")
        fake_plugins = types.ModuleType("searx.plugins")
        fake_plugins.Plugin = object
        fake_plugins.PluginInfo = object
        with mock.patch.dict(
            sys.modules,
            {
                "flask": fake_flask,
                "flask_babel": fake_babel,
                "searx": fake_searx,
                "searx.plugins": fake_plugins,
            },
        ):
            import tailor.ai as tai

            importlib.reload(tai)
            sources = tai._sanitize_sources(
                [
                    {
                        "title": "Battle The Old School RuneScape Bots On Chess.com!",
                        "url": "https://example.invalid/tailor/goto?t=abc123",
                        "domain": "www.chess.com",
                        "snippet": "Chess.com and Jagex teamed up...",
                        "published": "3 Nov 2025",
                    },
                    {
                        "title": "RuneLite Plugin Hub - Chess",
                        "url": "/tailor/goto?t=def456",
                        "domain": "runelite.net",
                        "snippet": "Play chess inside RuneLite.",
                        "published": "",
                    },
                ],
                limit=8,
            )
            self.assertEqual(len(sources), 2)
            self.assertEqual(sources[0]["url"], "/tailor/goto?t=abc123")
            self.assertEqual(sources[0]["domain"], "chess.com")
            self.assertEqual(sources[1]["domain"], "runelite.net")
            msgs = tai._build_messages("osrs runelite chess", sources)
            self.assertIn("URL: https://chess.com/", msgs[1]["content"])
            self.assertIn("URL: https://runelite.net/", msgs[1]["content"])
            self.assertNotIn("/tailor/goto?", msgs[1]["content"])

    def test_synthetic_display_url_detection_and_resolve_goto_url(self) -> None:
        bs = _load_browser_search()
        # Reddit subreddit breadcrumb without /comments/ is synthetic
        self.assertTrue(
            bs._looks_like_synthetic_display_url(
                "https://www.reddit.com/r/baduk/custom-themes-and-stones-on-ogs",
                "Custom Themes and Stones on OGS?",
            )
        )
        # Real path that does not match slugified title is NOT synthetic
        self.assertFalse(
            bs._looks_like_synthetic_display_url(
                "https://go.dev/doc/install",
                "Download and install - The Go Programming Language",
            )
        )

        goto_path = bs.build_goto_path(
            engine="google",
            cloaked_url="https://www.google.com/goto?url=CAES_TEST",
            display_url="https://forums.example.org/t/themes",
            title="Board Themes",
            secret="test-secret-xyz",
        )
        with mock.patch.object(
            bs,
            "resolve_cloaked_url",
            return_value="https://forums.example.org/t/board-themes/991",
        ) as mock_res:
            real = bs.resolve_goto_url(goto_path, secret="test-secret-xyz")
            self.assertEqual(real, "https://forums.example.org/t/board-themes/991")
            mock_res.assert_called_once()

    def test_assistant_llm_history_and_saved_message_uncloaking(self) -> None:
        import json
        import sqlite3
        import tempfile

        bs = _load_browser_search()
        fake_flask = types.ModuleType("flask")
        fake_babel = types.ModuleType("flask_babel")
        fake_babel.gettext = lambda s: s
        fake_searx = types.ModuleType("searx")
        fake_plugins = types.ModuleType("searx.plugins")
        fake_plugins.Plugin = object
        fake_plugins.PluginInfo = object
        fake_tailor_pkg = types.ModuleType("searx.plugins.tailor")

        with tempfile.NamedTemporaryFile(suffix=".db") as tmp_db:
            with mock.patch.dict(
                os.environ,
                {"SEARXNG_TAILOR_ACCOUNTS_DB": tmp_db.name},
                clear=False,
            ), mock.patch.dict(
                sys.modules,
                {
                    "flask": fake_flask,
                    "flask_babel": fake_babel,
                    "searx": fake_searx,
                    "searx.plugins": fake_plugins,
                    "searx.plugins.tailor": fake_tailor_pkg,
                },
            ):
                import tailor.ai as tai

                importlib.reload(tai)
                fake_tailor_pkg.ai = tai
                fake_tailor_pkg.browser_search = bs
                import tailor.assistant as tasst

                importlib.reload(tasst)
                tasst._ensure_assistant_db()

                goto_1 = bs.build_goto_path(
                    engine="google",
                    cloaked_url="https://www.google.com/goto?url=CAES_ONE",
                    display_url="https://www.reddit.com/r/2007scape/osrs-chess",
                    title="OSRS Chess Plugin",
                )
                goto_2 = bs.build_goto_path(
                    engine="brave",
                    cloaked_url="https://search.brave.com/go/v1#TOK_TWO",
                    display_url="https://runelite.net/plugin-hub/show/chess",
                    title="Chess - RuneLite",
                )
                goto_uncited = bs.build_goto_path(
                    engine="google",
                    cloaked_url="https://www.google.com/goto?url=CAES_THREE",
                    display_url="https://example.org/other",
                    title="Other Post",
                )

                sources = [
                    {"title": "OSRS Chess Plugin", "url": goto_1, "display_url": "https://www.reddit.com/r/2007scape/osrs-chess", "domain": "reddit.com"},
                    {"title": "Chess - RuneLite", "url": goto_2, "domain": "runelite.net"},
                    {"title": "Other Post", "url": goto_uncited, "domain": "example.org"},
                ]
                history = [
                    {"role": "user", "content": "Tell me about OSRS chess", "meta": {}},
                    {"role": "assistant", "content": "See the thread [1] and plugin hub [2].", "meta": {"sources": sources}},
                    {"role": "user", "content": "How do I install it?", "meta": {}},
                ]
                llm_msgs = tasst._build_assistant_llm_messages(history, web_search_enabled=True)
                asst_hist_text = llm_msgs[2]["content"]
                self.assertNotIn("/tailor/goto?", asst_hist_text)
                self.assertIn("https://www.reddit.com/r/2007scape/osrs-chess", asst_hist_text)
                self.assertIn("https://runelite.net/", asst_hist_text)

                # Persist message and verify only cited [1] and [2] are uncloaked into permanent URLs
                with sqlite3.connect(tmp_db.name) as conn:
                    conn.execute(
                        "INSERT INTO assistant_threads (id, owner_key, title, model, web_search, created_at, updated_at) VALUES ('t1', 'u1', 'Chat', 'm', 1, 1, 1)"
                    )
                    meta_init = {
                        "sources": sources,
                        "steps": [{"type": "search", "query": "osrs chess", "results": [{**s, "cite_index": i + 1} for i, s in enumerate(sources)]}],
                    }
                    cur = conn.execute(
                        "INSERT INTO assistant_messages (thread_id, role, content, model, meta_json, created_at) VALUES ('t1', 'assistant', ?, 'm', ?, 1)",
                        ("See [1] and [2].", json.dumps(meta_init)),
                    )
                    msg_id = int(cur.lastrowid)

                resolved_targets = {
                    goto_1: "https://www.reddit.com/r/2007scape/comments/1abcde/osrs_chess_plugin/",
                    goto_2: "https://runelite.net/plugin-hub/show/chess",
                }
                with mock.patch.object(bs, "resolve_goto_url", side_effect=lambda u: resolved_targets.get(u)) as mock_rg:
                    count = tasst._uncloak_message_sources_sync(
                        msg_id,
                        "See [1] and [2].",
                        sources,
                        pause_seconds=0.0,
                    )
                    self.assertEqual(count, 2)
                    # Uncited 3rd link was NOT resolved
                    self.assertEqual(mock_rg.call_count, 2)

                with sqlite3.connect(tmp_db.name) as conn:
                    saved_meta = json.loads(
                        conn.execute("SELECT meta_json FROM assistant_messages WHERE id = ?", (msg_id,)).fetchone()[0]
                    )
                self.assertEqual(
                    saved_meta["sources"][0]["url"],
                    "https://www.reddit.com/r/2007scape/comments/1abcde/osrs_chess_plugin/",
                )
                self.assertEqual(saved_meta["sources"][1]["url"], "https://runelite.net/plugin-hub/show/chess")
                self.assertEqual(saved_meta["sources"][2]["url"], goto_uncited)


if __name__ == "__main__":
    unittest.main()
