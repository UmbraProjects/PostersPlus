"""Open-instance hardening from the 2026-12-05 audit: work one request can make
the server do, whatever rate limit the reverse proxy puts in front of it.

- wait_for_quality hands its render slot back while it waits on the quality
  source, so a few such requests can't stall every render.
- /debug/canvas queues no longer than a /poster render, and rejects oversized
  inputs instead of a 500 from int().
- quality= overrides are cached and coalesced by the tokens they parse to,
  and unknown tokens log once per request.
- Visitor-chosen trending lists are capped (TRENDING_CHOICE_MAX_LISTS).
"""

import asyncio
import logging
import time
import unittest
from unittest import mock

import httpx
from fastapi.testclient import TestClient

import cache
import main
import quality
from tests.test_trending_snapshot_turnover import _TempDb


class ParseQualityTests(unittest.TestCase):
    def test_tokens_are_kept_once_in_badge_order(self):
        # Canonical, because the composite cache is keyed on the result.
        self.assertEqual(quality.parse_quality("HDR10,4K,HDR10,4K"), ["4K", "HDR10"])

    def test_none_is_the_quiet_empty_override(self):
        with self.assertNoLogs("quality", level="WARNING"):
            self.assertEqual(quality.parse_quality("NONE"), [])

    def test_unknown_tokens_log_one_short_line(self):
        junk = ",".join(f"bogus{i}" * 10 for i in range(500))
        with self.assertLogs("quality", level="WARNING") as logs:
            self.assertEqual(quality.parse_quality("4K," + junk), ["4K"])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("+495 more", logs.output[0])
        self.assertLess(len(logs.output[0]), 300)


class HugeIntegerTests(unittest.TestCase):
    """Past 4300 digits int() raises, which was an unhandled 500."""

    def test_a_huge_resolution_is_ignored(self):
        cfg = main.build_request_config({"resolution": "9" * 5000})
        self.assertEqual(cfg.poster_width, main.build_request_config({}).poster_width)


class DebugCanvasTests(unittest.TestCase):
    def setUp(self):
        self._saved = (main._cfg.ACCESS_KEY, main._render_semaphore)
        main._cfg.ACCESS_KEY = ""
        main._render_semaphore = None
        main._quality_wait_semaphore = None
        main._debug_canvas_cache.clear()
        self.client = TestClient(main.app)

    def tearDown(self):
        main._cfg.ACCESS_KEY, main._render_semaphore = self._saved
        main._debug_canvas_cache.clear()

    def test_oversized_inputs_are_a_400(self):
        for params in ({"score": "9" * 5000}, {"year": "1" * 100}, {"style": "x" * 100}):
            self.assertEqual(self.client.get("/debug/canvas", params=params).status_code, 400, params)

    def test_it_queues_no_longer_than_a_poster_render(self):
        sem = asyncio.Semaphore(0)          # every slot taken
        with mock.patch.object(main, "_get_render_semaphore", return_value=sem), \
             mock.patch.object(main._cfg, "POSTER_RENDER_QUEUE_TIMEOUT", 0.05):
            resp = self.client.get("/debug/canvas", params={"title": "Queued"})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.headers["retry-after"], "30")


class QualityWaitSlotTests(unittest.IsolatedAsyncioTestCase):
    """The inline quality wait runs without a render slot, and the slot count
    is whole again however the request ends."""

    def setUp(self):
        self._saved = {k: getattr(main._cfg, k) for k in (
            "ACCESS_KEY", "SERVER_TMDB_KEY", "SERVER_MDBLIST_KEYS",
            "POSTER_RENDER_CONCURRENCY", "QUALITY_WAIT_TIMEOUT")}
        self._http_client = main._HTTP_CLIENT
        main._cfg.ACCESS_KEY = ""
        main._cfg.SERVER_TMDB_KEY = "test-key"
        main._cfg.SERVER_MDBLIST_KEYS = []
        main._cfg.POSTER_RENDER_CONCURRENCY = 1
        main._cfg.QUALITY_WAIT_TIMEOUT = 5
        # Nothing leaves the test: every other upstream call is a 404.
        main._HTTP_CLIENT = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(404)))
        main._render_semaphore = None
        main._quality_wait_semaphore = None
        main._renders_queued = 0
        main._active_poster_renders = 0
        main._render_inflight.clear()

    async def asyncTearDown(self):
        await main._HTTP_CLIENT.aclose()

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(main._cfg, name, value)
        main._HTTP_CLIENT = self._http_client
        main._render_semaphore = None
        main._quality_wait_semaphore = None
        main._renders_queued = 0
        main._active_poster_renders = 0
        main._render_inflight.clear()

    async def test_the_slot_is_free_while_quality_is_awaited(self):
        waiting = asyncio.Event()
        release = asyncio.Event()
        seen = {}

        async def _quality(*args, **kwargs):
            sem = main._get_render_semaphore()
            seen["slot_free"] = not sem.locked()
            seen["active"] = main._active_poster_renders
            seen["wait_bounded"] = main._quality_wait_semaphore.locked()
            waiting.set()
            await release.wait()
            return ["4K"]

        async def _meta(*args, **kwargs):
            return (["Drama"], "Title", [], "2020", None, None, None,
                    {"imdb_id": "tt0000001", "tmdb_release_date": "2020-01-01"})

        def _boom(*args, **kwargs):
            # Past the quality wait: ends the render on the 404 path, whose
            # finally hands the slot back.
            raise ValueError("stubbed: no poster")

        patches = [
            mock.patch.object(main, "_coalesced_fetch_poster_metadata", side_effect=_meta),
            mock.patch.object(main, "fetch_quality", side_effect=_quality),
            mock.patch.object(main, "quality_source_configured", return_value=True),
            mock.patch.object(main, "get_cached_quality", return_value=None),
            mock.patch.object(main, "_uses_quality", return_value=True),
            mock.patch.object(main, "_quality_title_cooling", return_value=False),
            mock.patch.object(main, "_quality_backoff_remaining", return_value=0),
            mock.patch.object(main, "build_poster", side_effect=_boom),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            task = asyncio.create_task(client.get("/poster", params={
                "tmdb_id": "987654321", "imdb_id": "tt0000001", "type": "movie",
                "wait_for_quality": "true", "cb": "quality-wait-slot"}))
            try:
                await asyncio.wait_for(waiting.wait(), 10)
            except TimeoutError:
                task.cancel()
                self.fail(f"the request never reached the quality wait: {await task}")
            release.set()
            resp = await task

        self.assertTrue(seen["slot_free"])
        self.assertTrue(seen["wait_bounded"])
        self.assertEqual(seen["active"], 0)
        self.assertIn(resp.status_code, (200, 404, 500))
        sem = main._get_render_semaphore()
        self.assertFalse(sem.locked())
        self.assertEqual(sem._value, 1)
        self.assertEqual(main._active_poster_renders, 0)


class TrendingChoiceCapTests(_TempDb):
    def test_a_new_choice_past_the_cap_drops_the_least_recently_asked(self):
        now = time.time()
        self._store("movie", {"1": 1}, now)                       # operator's: never counted
        self._store("movie@a.h0", {"1": 1}, now - 300)
        self._store("movie@b.h0", {"1": 1}, now - 200)
        with cache._db_lock:
            cache.get_db().execute(
                "UPDATE trending_cache SET requested_at = ? WHERE media_type = ?",
                (int(now), "movie@a.h0"))                         # a asked for just now
            cache.get_db().commit()
        with mock.patch.object(cache._cfg, "TRENDING_CHOICE_MAX_LISTS", 2):
            cache.set_cached_trending_snapshot("movie@c.h0", {"2": 1}, "sig")
        self.assertEqual(sorted(cache.trending_list_keys()), ["movie", "movie@a.h0", "movie@c.h0"])

    def test_a_refresh_of_a_stored_choice_drops_nothing(self):
        now = time.time()
        for name in ("a", "b", "c"):
            self._store(f"movie@{name}.h0", {"1": 1}, now - 100)
        with mock.patch.object(cache._cfg, "TRENDING_CHOICE_MAX_LISTS", 2):
            cache.set_cached_trending_snapshot("movie@a.h0", {"2": 1}, "sig")
        self.assertEqual(len(cache.trending_list_keys()), 3)


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()
