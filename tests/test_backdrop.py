"""Tests for configurable landscape card resolution and the /backdrop endpoint."""
import asyncio
import contextvars
import io
import json
import unittest
from unittest import mock

import httpx
from fastapi import HTTPException
from PIL import Image
from starlette.requests import Request

import landscape
import main
import tmdb


def _png_bytes(w: int, h: int, color=(30, 80, 120), mode="RGB", fmt="PNG") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, (w, h), color).save(buf, format=fmt)
    return buf.getvalue()


def _make_request(path: str, query: str = "", headers: dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": query.encode(),
        "headers": raw_headers,
    }
    return Request(scope)


class LandscapeResolutionTests(unittest.TestCase):
    def test_defaults_and_cache_signatures_are_unchanged(self):
        self.assertEqual(main._cfg.LANDSCAPE_WIDTH, 1000)
        self.assertEqual(main._cfg.LANDSCAPE_HEIGHT, 563)
        portrait = main.build_request_config({})
        ls = main.build_request_config({"shape": "landscape"})
        self.assertEqual(portrait.poster_width, 500)
        self.assertEqual(portrait.landscape_width, 1000)
        self.assertEqual(ls.landscape_width, 1000)
        self.assertNotIn("poster_width", main._render_config_signature(portrait))
        self.assertNotIn("landscape_width", main._render_config_signature(portrait))
        self.assertNotIn("landscape_width", main._render_config_signature(ls))

    def test_portrait_and_landscape_resolutions_are_independent_and_clamped(self):
        with mock.patch.object(main._cfg, "MAX_POSTER_RESOLUTION", 1500), \
                mock.patch.object(main._cfg, "MAX_LANDSCAPE_RESOLUTION", 1920):
            # A dual-shape URL with portrait resolution=1500 must not resize landscape.
            ls_only_portrait_res = main.build_request_config({
                "shape": "landscape", "resolution": "1500",
            })
            self.assertEqual(ls_only_portrait_res.landscape_width, 1000)

            ls = main.build_request_config({
                "shape": "landscape",
                "resolution": "780",
                "landscape_resolution": "3840",
            })
            self.assertEqual(ls.landscape_width, 1920)
            self.assertEqual(ls.poster_width, 500)

            portrait = main.build_request_config({
                "shape": "portrait",
                "resolution": "2000",
                "landscape_resolution": "3840",
            })
            self.assertEqual(portrait.poster_width, 1500)
            self.assertEqual(portrait.landscape_width, 1000)
            self.assertNotIn("landscape_width", main._render_config_signature(portrait))

    def test_landscape_width_gets_distinct_signature_and_canvas_cache_key(self):
        with mock.patch.object(main._cfg, "MAX_LANDSCAPE_RESOLUTION", 1920):
            base = main.build_request_config({"shape": "landscape"})
            hires = main.build_request_config({"shape": "landscape", "landscape_resolution": "1920"})
        self.assertNotEqual(
            main._render_config_signature(base),
            main._render_config_signature(hires),
        )
        k_default = tmdb.landscape_image_cache_key("603", "/bd.jpg")
        def _at_1920():
            tmdb.set_landscape_canvas(1920)
            return tmdb.landscape_image_cache_key("603", "/bd.jpg")
        k_1920 = contextvars.copy_context().run(_at_1920)
        self.assertTrue(k_default.endswith("_1000x563"))
        self.assertTrue(k_1920.endswith("_1920x1080"))

    def test_landscape_badge_metrics_scale_proportionally_with_canvas_height(self):
        cfg = main.build_request_config({"shape": "landscape"})
        _, th_563, pad_x_563, _, bh_563 = landscape._badge_metrics(cfg, 563)
        _, th_1080, pad_x_1080, _, bh_1080 = landscape._badge_metrics(cfg, 1080)
        ratio = 1080 / 563
        self.assertAlmostEqual(pad_x_1080 / pad_x_563, ratio, delta=0.1)
        self.assertAlmostEqual(bh_1080 / bh_563, ratio, delta=0.1)
        # Smoke render at 1920x1080 succeeds cleanly.
        art = Image.new("RGBA", (1920, 1080), (30, 50, 90, 255))
        out = landscape.build_landscape(art, 85, "Drama", cfg, fallback_title="Test Title")
        self.assertEqual(out.size, (1920, 1080))


class BackdropPlanAndMediaTests(unittest.TestCase):
    def test_backdrop_plan_respects_mode_and_resolution_cap(self):
        with mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"):
            self.assertEqual(main._effective_backdrop_plan("original", "3840"), ("redirect", 3840))
            self.assertEqual(main._effective_backdrop_plan("resized", "1280"), ("redirect", 1280))

        with mock.patch.object(main._cfg, "BACKDROP_MODE", "proxy"), \
                mock.patch.object(main._cfg, "MAX_BACKDROP_RESOLUTION", "1920"):
            # Omitting delivery in proxy mode serves proxied bytes up to the cap.
            self.assertEqual(main._effective_backdrop_plan(None, None), ("resized", 1920))
            self.assertEqual(main._effective_backdrop_plan("redirect", None), ("redirect", None))
            self.assertEqual(main._effective_backdrop_plan("resized", "3840"), ("resized", 1920))
            self.assertEqual(main._effective_backdrop_plan("resized", "1280"), ("resized", 1280))
            # Original clamps to MAX_BACKDROP_RESOLUTION unless cap is 'original'.
            self.assertEqual(main._effective_backdrop_plan("original", None), ("resized", 1920))
            # Omitting delivery while specifying resolution picks resized.
            self.assertEqual(main._effective_backdrop_plan(None, "1280"), ("resized", 1280))

        with mock.patch.object(main._cfg, "BACKDROP_MODE", "proxy"), \
                mock.patch.object(main._cfg, "MAX_BACKDROP_RESOLUTION", "original"):
            self.assertEqual(main._effective_backdrop_plan(None, None), ("original", None))
            self.assertEqual(main._effective_backdrop_plan("original", None), ("original", None))
            self.assertEqual(main._effective_backdrop_plan("resized", "3840"), ("resized", 3840))

    def test_redirect_url_accepts_tmdb_and_https_but_not_custom_or_protocol_relative(self):
        self.assertEqual(
            main._backdrop_redirect_url("/abc123.jpg"),
            "https://image.tmdb.org/t/p/original/abc123.jpg",
        )
        self.assertEqual(
            main._backdrop_redirect_url("/abc123.jpg", max_width=1280),
            "https://image.tmdb.org/t/p/w1280/abc123.jpg",
        )
        self.assertEqual(
            main._backdrop_redirect_url("https://assets.fanart.tv/fanart/bg.jpg"),
            "https://assets.fanart.tv/fanart/bg.jpg",
        )
        self.assertIsNone(main._backdrop_redirect_url("custom:abc123.jpg"))
        self.assertIsNone(main._backdrop_redirect_url("//evil.example/image.jpg"))
        self.assertIsNone(main._backdrop_redirect_url("http://insecure.example/image.jpg"))

    def test_artwork_media_type_sniffs_image_bytes_first(self):
        png = _png_bytes(12, 8, fmt="PNG")
        self.assertEqual(main._artwork_media_type("custom:uploaded-art", png), "image/png")
        # Misleading non-image or mismatched extension cannot spoof Content-Type.
        self.assertEqual(main._artwork_media_type("https://cdn.example/image.php", png), "image/png")
        self.assertEqual(main._artwork_media_type("https://cdn.example/image.html", png), "image/png")
        self.assertEqual(main._artwork_media_type("https://cdn.example/file.html", b"not-an-image"), "application/octet-stream")
        self.assertEqual(main._artwork_media_type("https://cdn.example/file.webp", b"not-an-image"), "image/webp")

    def test_fetch_original_art_bytes_resizes_off_loop_without_upscaling_or_duplicating_custom(self):
        original = _png_bytes(120, 60, fmt="PNG")
        store = {}

        def _get(k):
            return store.get(k)

        def _set(k, v):
            store[k] = v

        async def run():
            with mock.patch("tmdb.get_cached_tmdb_poster", side_effect=_get), \
                    mock.patch("tmdb.set_cached_tmdb_poster", side_effect=_set), \
                    mock.patch("art_overrides.custom_art_bytes", return_value=original):
                raw = await tmdb.fetch_original_art_bytes(None, "custom:abc", max_width=None)
                self.assertEqual(raw, original)
                self.assertEqual(store, {})  # unresized custom art isn't duplicated into cache

                not_upscaled = await tmdb.fetch_original_art_bytes(None, "custom:abc", max_width=200)
                self.assertEqual(not_upscaled, original)
                self.assertEqual(store, {})  # unchanged custom art isn't cached either

                resized_50 = await tmdb.fetch_original_art_bytes(None, "custom:abc", max_width=50)
                resized_100 = await tmdb.fetch_original_art_bytes(None, "custom:abc", max_width=100)
                return resized_50, resized_100

        r50, r100 = asyncio.run(run())
        with Image.open(io.BytesIO(r50)) as im:
            self.assertEqual(im.size, (50, 25))
        with Image.open(io.BytesIO(r100)) as im:
            self.assertEqual(im.size, (100, 50))
        self.assertEqual(len(store), 2)


class BackdropEndpointTests(unittest.IsolatedAsyncioTestCase):
    def _mock_meta(self, backdrop="/bd123.jpg"):
        return ([18], True, [], "1994", "Test", "/ps.jpg", backdrop, {"imdb_id": "tt0111161"})

    async def test_backdrop_disabled_by_default_returns_404_and_shape_backdrop_returns_400(self):
        with mock.patch.object(main._cfg, "BACKDROP_MODE", "off"):
            with self.assertRaises(HTTPException) as ctx:
                await main.get_backdrop(_make_request("/backdrop", "tmdb_id=278&type=movie"))
            self.assertEqual(ctx.exception.status_code, 404)

            req = _make_request("/poster", "tmdb_id=278&type=movie&shape=backdrop&backdrop_delivery=redirect")
            with self.assertRaises(HTTPException) as ctx2:
                await main.get_poster(req, tmdb_id="278", type="movie", shape="backdrop")
            self.assertEqual(ctx2.exception.status_code, 400)

    async def test_backdrop_redirect_mode_and_debug_and_nuvio_delegation(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        self.addAsyncCleanup(client.aclose)

        with mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"), \
                mock.patch.object(main, "_HTTP_CLIENT", client), \
                mock.patch.object(main, "_resolve_tmdb_key", return_value="k"), \
                mock.patch.object(main, "_settle_title_identity", new=mock.AsyncMock(
                    return_value=("278", "movie", False, "tt0111161", False))), \
                mock.patch.object(main, "_coalesced_fetch_poster_metadata", new=mock.AsyncMock(
                    return_value=self._mock_meta("/bd123.jpg"))), \
                mock.patch.object(main.art_overrides, "for_title", return_value=None):
            # Direct /backdrop redirect
            resp = await main.get_backdrop(_make_request("/backdrop", "tmdb_id=278&type=movie"))
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers["location"], "https://image.tmdb.org/t/p/original/bd123.jpg")

            # resolution=1280 redirects to w1280
            resp1280 = await main.get_backdrop(_make_request("/backdrop", "tmdb_id=278&type=movie&resolution=1280"))
            self.assertEqual(resp1280.status_code, 302)
            self.assertEqual(resp1280.headers["location"], "https://image.tmdb.org/t/p/w1280/bd123.jpg")

            # debug=1 returns JSON
            dbg = await main.get_backdrop(_make_request("/backdrop", "tmdb_id=278&type=movie&debug=1"))
            self.assertEqual(dbg.status_code, 200)
            payload = json.loads(dbg.body)
            self.assertEqual(payload["delivery"], "redirect")
            self.assertEqual(payload["redirect_url"], "https://image.tmdb.org/t/p/original/bd123.jpg")
            self.assertFalse(payload["override"])

            # Nuvio shape=backdrop forwards automatically when BACKDROP_MODE is enabled
            delegated_default = await main.get_poster(
                _make_request("/poster", "tmdb_id=278&type=movie&shape=backdrop&resolution=1000"),
                tmdb_id="278", type="movie", shape="backdrop",
            )
            self.assertEqual(delegated_default.status_code, 302)
            self.assertEqual(delegated_default.headers["location"], "https://image.tmdb.org/t/p/original/bd123.jpg")

            # Explicit backdrop_delivery=off opts out and returns 400
            with self.assertRaises(HTTPException) as opted_out:
                await main.get_poster(
                    _make_request("/poster", "tmdb_id=278&type=movie&shape=backdrop&backdrop_delivery=off"),
                    tmdb_id="278", type="movie", shape="backdrop",
                )
            self.assertEqual(opted_out.exception.status_code, 400)

            # Explicit backdrop_delivery & backdrop_resolution override the defaults
            delegated = await main.get_poster(
                _make_request(
                    "/poster",
                    "tmdb_id=278&type=movie&shape=backdrop&backdrop_delivery=redirect&backdrop_resolution=1280",
                ),
                tmdb_id="278", type="movie", shape="backdrop",
            )
            self.assertEqual(delegated.status_code, 302)
            self.assertEqual(delegated.headers["location"], "https://image.tmdb.org/t/p/w1280/bd123.jpg")

    async def test_backdrop_proxy_mode_serves_resized_bytes_and_handles_etag_304(self):
        im_src = Image.new("RGB", (1600, 900), (30, 80, 120))
        im_src.paste((210, 160, 60), (0, 0, 800, 900))
        buf = io.BytesIO()
        im_src.save(buf, format="JPEG")
        img_bytes = buf.getvalue()
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=img_bytes)))
        self.addAsyncCleanup(client.aclose)

        with mock.patch.object(main._cfg, "BACKDROP_MODE", "proxy"), \
                mock.patch.object(main._cfg, "MAX_BACKDROP_RESOLUTION", "1280"), \
                mock.patch.object(main, "_HTTP_CLIENT", client), \
                mock.patch.object(main, "_resolve_tmdb_key", return_value="k"), \
                mock.patch.object(main, "_settle_title_identity", new=mock.AsyncMock(
                    return_value=("278", "movie", False, "tt0111161", False))), \
                mock.patch.object(main, "_coalesced_fetch_poster_metadata", new=mock.AsyncMock(
                    return_value=self._mock_meta("/bd123.jpg"))), \
                mock.patch.object(main.art_overrides, "for_title", return_value=None), \
                mock.patch("tmdb.get_cached_tmdb_poster", return_value=None), \
                mock.patch("tmdb.set_cached_tmdb_poster"):
            resp = await main.get_backdrop(
                _make_request("/backdrop", "tmdb_id=278&type=movie&delivery=resized&resolution=3840")
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.media_type, "image/jpeg")
            with Image.open(io.BytesIO(resp.body)) as im:
                self.assertEqual(im.size, (1280, 720))

            etag = resp.headers["etag"]
            resp304 = await main.get_backdrop(
                _make_request("/backdrop", "tmdb_id=278&type=movie&delivery=resized&resolution=3840",
                              headers={"If-None-Match": etag})
            )
            self.assertEqual(resp304.status_code, 304)

            # /poster?shape=backdrop forwards to /backdrop with server defaults in proxy mode
            # and does not inherit /poster's portrait resolution= parameter.
            forwarded = await main.get_poster(
                _make_request("/poster", "tmdb_id=278&type=movie&shape=backdrop&resolution=1280"),
                tmdb_id="278", type="movie", shape="backdrop",
            )
            self.assertEqual(forwarded.status_code, 200)
            self.assertEqual(forwarded.media_type, "image/jpeg")
            with Image.open(io.BytesIO(forwarded.body)) as im:
                self.assertEqual(im.size, (1280, 720))

    async def test_backdrop_random_pick_is_stable_within_week_across_endpoints_and_type_aliases(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        self.addAsyncCleanup(client.aclose)

        pool = ["/bd1.jpg", "/bd2.jpg", "/bd3.jpg", "/bd4.jpg", "/bd5.jpg"]
        meta = ([18], True, [], "1994", "Test", "/ps.jpg", "/bd1.jpg", {
            "imdb_id": "tt0111161",
            "poster_pools": {"backdrops": pool},
        })

        with mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"), \
                mock.patch.object(main._cfg, "RANDOM_POSTERS", True), \
                mock.patch.object(main, "_HTTP_CLIENT", client), \
                mock.patch.object(main, "_resolve_tmdb_key", return_value="k"), \
                mock.patch.object(main, "_settle_title_identity", new=mock.AsyncMock(
                    side_effect=lambda tid, iid, t, k: (tid or "278", t, False, iid or "tt0111161", False))), \
                mock.patch.object(main, "_coalesced_fetch_poster_metadata", new=mock.AsyncMock(
                    return_value=meta)), \
                mock.patch.object(main.art_overrides, "for_title", return_value=None), \
                mock.patch("main.time.time", return_value=1_700_000_000.0):
            locs = []
            for _ in range(10):
                r_bd = await main.get_backdrop(_make_request("/backdrop", "tmdb_id=278&type=series&pick=random"))
                r_tv = await main.get_backdrop(_make_request("/backdrop", "tmdb_id=278&type=tv&pick=random"))
                r_sh = await main.get_poster(
                    _make_request("/poster", "tmdb_id=278&type=series&shape=backdrop&landscape_poster_pick=random"),
                    tmdb_id="278", type="series", shape="backdrop",
                )
                locs.extend([r_bd.headers["location"], r_tv.headers["location"], r_sh.headers["location"]])
            self.assertEqual(len(set(locs)), 1)

            # Across multiple future weeks, the pick can rotate through the pool.
            weekly = set()
            for w in range(25):
                with mock.patch("main.time.time", return_value=1_700_000_000.0 + w * 7 * 86400):
                    r = await main.get_backdrop(_make_request("/backdrop", "tmdb_id=278&type=series&pick=random"))
                    weekly.add(r.headers["location"])
            self.assertGreater(len(weekly), 1)


if __name__ == "__main__":
    unittest.main()
