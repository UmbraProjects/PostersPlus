"""The trending catalogs addon serves the snapshots behind the Trending sashes.

A metadata addon (AIOMetadata) imports the catalogs, so a row's order and the
"#N Today" printed on its posters come from one snapshot and line up.
"""

import asyncio
import json
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

from fastapi.testclient import TestClient

import anime
import cache
import param_aliases
import main
import tmdb
from tests.test_trending_snapshot_turnover import _TempDb

# The stored movie / TV lists' signature while anime has its own lists.
TMDB_SIG = "tmdb" + tmdb._ANIME_SPLIT_MARK



def _poster_query(url: str) -> dict:
    """A poster URL's settings as the server reads them: short names spelled
    out (param_aliases)."""
    out: dict = {}
    for k, v in param_aliases.expand(parse_qsl(urlsplit(url).query, keep_blank_values=True)):
        out.setdefault(k, []).append(v)
    return out

class _AddonTest(_TempDb):
    def setUp(self):
        super().setUp()
        self._saved_cfg = (
            main._cfg.TRENDING_CATALOGS_ENABLED, main._cfg.ACCESS_KEY,
            main._cfg.SERVER_TMDB_KEY, main._cfg.TRENDING_FETCH_COUNT,
            main._cfg.TRENDING_BROAD_FETCH_COUNT,
        )
        main._cfg.TRENDING_CATALOGS_ENABLED = True
        main._cfg.ACCESS_KEY = "sekrit"
        main._cfg.SERVER_TMDB_KEY = "k"
        main._cfg.TRENDING_FETCH_COUNT = 40
        main._cfg.TRENDING_BROAD_FETCH_COUNT = 100
        self.client = TestClient(main.app)

    def tearDown(self):
        (main._cfg.TRENDING_CATALOGS_ENABLED, main._cfg.ACCESS_KEY,
         main._cfg.SERVER_TMDB_KEY, main._cfg.TRENDING_FETCH_COUNT,
         main._cfg.TRENDING_BROAD_FETCH_COUNT) = self._saved_cfg
        super().tearDown()

    def _store_with_details(self, media_type, ids, details, sig):
        cache.set_cached_trending_snapshot(
            media_type, {i: n for n, i in enumerate(ids, start=1)}, sig, details,
        )


class ManifestTests(_AddonTest):
    def test_disabled_is_not_found(self):
        main._cfg.TRENDING_CATALOGS_ENABLED = False
        self.assertEqual(self.client.get("/trending/sekrit/manifest.json").status_code, 404)

    def test_access_key_rides_in_the_path(self):
        self.assertEqual(self.client.get("/trending/manifest.json").status_code, 403)
        self.assertEqual(self.client.get("/trending/wrong/manifest.json").status_code, 403)
        resp = self.client.get("/trending/sekrit/manifest.json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["access-control-allow-origin"], "*")
        cats = [(c["type"], c["id"]) for c in resp.json()["catalogs"]]
        self.assertEqual(cats, [
            ("movie", "pp.trending.movie"),
            ("series", "pp.trending.series"),
            ("series", "pp.trending.anime"),
            ("movie", "pp.trending.anime.movie"),
        ])

    def test_no_access_key_serves_the_plain_path(self):
        main._cfg.ACCESS_KEY = ""
        self.assertEqual(self.client.get("/trending/manifest.json").status_code, 200)

    def test_logo_is_an_absolute_url_that_is_served(self):
        manifest = self.client.get(
            "/trending/sekrit/manifest.json",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "posters.example.com"},
        ).json()
        self.assertEqual(manifest["logo"], "https://posters.example.com/static/trending-logo.png")
        logo = self.client.get("/static/trending-logo.png")
        self.assertEqual(logo.status_code, 200)
        self.assertEqual(logo.headers["content-type"], "image/png")

    def test_logo_uses_public_url_when_set(self):
        with mock.patch.object(main._cfg, "PUBLIC_URL", "https://posters.example.org"):
            manifest = self.client.get("/trending/sekrit/manifest.json").json()
        self.assertEqual(manifest["logo"], "https://posters.example.org/static/trending-logo.png")


class CatalogTests(_AddonTest):
    def test_movie_catalog_is_the_snapshot_in_rank_order(self):
        self._store_with_details("movie", ["11", "22", "33"], {
            "11": {"name": "First", "year": "2026", "imdb_id": "tt0000011", "poster": "/a.jpg"},
            "22": {"name": "Second", "poster": "/b.jpg"},
            "33": {"name": "Third"},
        }, TMDB_SIG)

        async def _resolve(client, tmdb_id, media_type, key):
            return {"22": "tt0000022"}.get(tmdb_id)

        with mock.patch.object(main, "resolve_tmdb_to_imdb", side_effect=_resolve):
            resp = self.client.get("/trending/sekrit/catalog/movie/pp.trending.movie.json")
        self.assertEqual(resp.status_code, 200)
        metas = resp.json()["metas"]
        self.assertEqual([m["id"] for m in metas], ["tt0000011", "tt0000022", "tmdb:33"])
        self.assertEqual([m["name"] for m in metas], ["First", "Second", "Third"])
        self.assertEqual(metas[0]["poster"], "https://image.tmdb.org/t/p/w500/a.jpg")
        self.assertTrue(all(m["type"] == "movie" for m in metas))
        # Cached briefly: the snapshot can be rebuilt before it expires.
        max_age = int(resp.headers["cache-control"].split("max-age=")[1])
        self.assertEqual(max_age, main._CATALOG_MAX_AGE)

    def test_a_snapshot_without_details_is_filled_from_tmdb(self):
        # Snapshots written before details were stored carry ids only; Nuvio
        # showed those rows as blank tiles named by IMDb id.
        cache.set_cached_trending_snapshot("movie", {"11": 1}, TMDB_SIG)
        calls = []

        async def _meta(client, tmdb_id, key, media_type, lang, secondary=""):
            calls.append((tmdb_id, media_type))
            return ([], False, [], "2026", "Heart of the Beast", "/h.jpg", None, {})

        async def _resolve(client, tmdb_id, media_type, key):
            return "tt7526136"

        with mock.patch.object(main, "_coalesced_fetch_poster_metadata", side_effect=_meta), \
             mock.patch.object(main, "resolve_tmdb_to_imdb", side_effect=_resolve):
            metas = self.client.get("/trending/sekrit/catalog/movie/pp.trending.movie.json").json()["metas"]
        self.assertEqual(calls, [("11", "movie")])
        self.assertEqual(metas[0]["name"], "Heart of the Beast")
        self.assertEqual(metas[0]["poster"], "https://image.tmdb.org/t/p/w500/h.jpg")
        self.assertEqual(metas[0]["releaseInfo"], "2026")

    def test_skip_returns_the_rest_of_the_list(self):
        self._store_with_details("tv", ["1", "2", "3"], {
            k: {"imdb_id": f"tt000000{k}"} for k in ("1", "2", "3")
        }, TMDB_SIG)
        resp = self.client.get("/trending/sekrit/catalog/series/pp.trending.series/skip=2.json")
        self.assertEqual([m["id"] for m in resp.json()["metas"]], ["tt0000003"])
        resp = self.client.get("/trending/sekrit/catalog/series/pp.trending.series/skip=3.json")
        self.assertEqual(resp.json()["metas"], [])

    def test_list_stops_at_the_broad_trending_count(self):
        main._cfg.TRENDING_FETCH_COUNT = 1
        main._cfg.TRENDING_BROAD_FETCH_COUNT = 2
        self._store_with_details("tv", ["1", "2", "3"], {
            k: {"imdb_id": f"tt000000{k}"} for k in ("1", "2", "3")
        }, TMDB_SIG)
        resp = self.client.get("/trending/sekrit/catalog/series/pp.trending.series.json")
        self.assertEqual(len(resp.json()["metas"]), 2)

    def test_anime_catalog_hands_out_anilist_ids(self):
        self._store_with_details("anime", ["anilist:5", "anilist:9"], {
            "anilist:5": {"name": "Five", "poster": "https://img.anili.st/5.jpg"},
        }, "anilist")
        with mock.patch.object(main.anime_ids, "kitsu_for_anilist", lambda a: None):
            resp = self.client.get("/trending/sekrit/catalog/series/pp.trending.anime.json")
        metas = resp.json()["metas"]
        self.assertEqual([m["id"] for m in metas], ["anilist:5", "anilist:9"])
        self.assertEqual(metas[0]["poster"], "https://img.anili.st/5.jpg")

    def test_anime_catalog_hands_out_the_mapped_kitsu_id(self):
        # Stream addons and Nuvio's watch history know Kitsu ids, not
        # AniList's; an entry the mapping has no Kitsu id for stays AniList.
        self._store_with_details("anime", ["anilist:5", "anilist:9"], {}, "anilist")
        with mock.patch.object(main.anime_ids, "kitsu_for_anilist", lambda a: {5: 49001}.get(a)):
            resp = self.client.get("/trending/sekrit/catalog/series/pp.trending.anime.json")
        self.assertEqual([m["id"] for m in resp.json()["metas"]], ["kitsu:49001", "anilist:9"])

    def test_anime_catalog_keeps_ids_unique_and_survives_a_bad_id(self):
        # Two entries on one Kitsu entry: the later keeps its AniList id, so
        # item N still lines up with rank N.  A malformed id is passed through.
        self._store_with_details("anime", ["anilist:5", "anilist:6", "anilist:x"], {}, "anilist")
        with mock.patch.object(main.anime_ids, "kitsu_for_anilist", lambda a: {5: 49001, 6: 49001}.get(a)):
            resp = self.client.get("/trending/sekrit/catalog/series/pp.trending.anime.json")
        self.assertEqual([m["id"] for m in resp.json()["metas"]], ["kitsu:49001", "anilist:6", "anilist:x"])

    def test_unknown_catalog_and_wrong_type_are_not_found(self):
        self.assertEqual(self.client.get("/trending/sekrit/catalog/movie/pp.trending.series.json").status_code, 404)
        self.assertEqual(self.client.get("/trending/sekrit/catalog/movie/other.json").status_code, 404)

    def test_catalog_needs_the_key(self):
        self.assertEqual(self.client.get("/trending/catalog/movie/pp.trending.movie.json").status_code, 403)


def _cfg_segment(query: str) -> str:
    import base64
    return "cfg-" + base64.urlsafe_b64encode(query.encode()).decode().rstrip("=")


class AddonConfigTests(_AddonTest):
    """The addon URL can carry the configurator's poster settings, so a client
    that installs it directly gets its rows drawn by Posters+."""

    def setUp(self):
        super().setUp()
        self._store_with_details("movie", ["11"], {"11": {"name": "A", "imdb_id": "tt0000011"}}, TMDB_SIG)
        self._store_with_details("anime", ["anilist:5"], {"anilist:5": {"name": "Five"}}, "anilist")

    def _metas(self, path, **headers):
        resp = self.client.get(path, headers=headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["metas"]

    def test_posters_are_rendered_with_the_carried_settings(self):
        seg = _cfg_segment("badge_display_mode=6&tmdb_id=999&access_key=leak&shape=landscape")
        metas = self._metas(f"/trending/sekrit/{seg}/catalog/movie/pp.trending.movie.json",
                            **{"x-forwarded-proto": "https", "x-forwarded-host": "posters.example"})
        poster = metas[0]["poster"]
        self.assertTrue(poster.startswith("https://posters.example/poster?"), poster)
        from urllib.parse import urlsplit
        q = _poster_query(poster)
        self.assertEqual(q["tmdb_id"], ["11"])
        self.assertEqual(q["imdb_id"], ["tt0000011"])
        self.assertEqual(q["type"], ["movie"])
        self.assertEqual(q["access_key"], ["sekrit"])
        self.assertEqual(q["badge_display_mode"], ["6"])
        # Identity from the settings never overrides the item's own.
        self.assertNotIn("shape", q)
        self.assertEqual(len(q["tmdb_id"]), 1)
        # The same settings drawn 16:9 for landscape rows.
        lq = _poster_query(metas[0]["landscapePoster"])
        self.assertEqual(lq["shape"], ["landscape"])
        self.assertEqual(lq["tmdb_id"], ["11"])
        self.assertEqual(lq["badge_display_mode"], ["6"])

    def test_trending_only_sets_the_landscape_order_too(self):
        # An addon installed before the configurator set both orders: a
        # landscape render reads landscape_sash_priority first, so the
        # visitor's own order there hid the rank on landscape rows.
        seg = _cfg_segment("sash_priority=trending,trending_broad&landscape_sash_priority=cult")
        meta = self._metas(f"/trending/sekrit/{seg}/catalog/movie/pp.trending.movie.json")[0]
        for url in (meta["poster"], meta["landscapePoster"]):
            q = _poster_query(url)
            self.assertEqual(q["landscape_sash_priority"], ["trending,trending_broad"])
            self.assertEqual(q["sash_priority"], ["trending,trending_broad"])

    def test_other_sash_orders_keep_their_landscape_order(self):
        seg = _cfg_segment("sash_priority=trending,cult&landscape_sash_priority=cult")
        meta = self._metas(f"/trending/sekrit/{seg}/catalog/movie/pp.trending.movie.json")[0]
        self.assertEqual(_poster_query(meta["landscapePoster"])["landscape_sash_priority"], ["cult"])

    def test_anime_posters_are_requested_by_anilist_id(self):
        seg = _cfg_segment("badge_display_mode=4")
        metas = self._metas(f"/trending/sekrit/{seg}/catalog/series/pp.trending.anime.json")
        self.assertIn("stremio_id=anilist:5", metas[0]["poster"])
        self.assertIn("type=series", metas[0]["poster"])
        self.assertTrue(metas[0]["poster"].startswith("http://testserver/poster?"))
        self.assertIn("stremio_id=anilist:5", metas[0]["landscapePoster"])
        self.assertIn("shape=landscape", metas[0]["landscapePoster"])

    def test_settings_segment_works_on_manifest_and_paged_urls(self):
        seg = _cfg_segment("badge_display_mode=4")
        self.assertEqual(self.client.get(f"/trending/sekrit/{seg}/manifest.json").status_code, 200)
        self.assertEqual(
            self._metas(f"/trending/sekrit/{seg}/catalog/movie/pp.trending.movie/skip=1.json"), [])

    def test_without_settings_posters_stay_tmdb_art(self):
        metas = self._metas("/trending/sekrit/catalog/series/pp.trending.anime.json")
        self.assertNotIn("poster", metas[0])  # no stored art for this one
        self.assertNotIn("landscapePoster", metas[0])

    def test_settings_without_an_access_key(self):
        main._cfg.ACCESS_KEY = ""
        seg = _cfg_segment("badge_display_mode=4")
        metas = self._metas(f"/trending/{seg}/catalog/movie/pp.trending.movie.json")
        self.assertNotIn("access_key", metas[0]["poster"])
        self.assertEqual(self.client.get(f"/trending/{seg}/manifest.json").status_code, 200)

    def test_settings_do_not_bypass_the_key(self):
        seg = _cfg_segment("badge_display_mode=4")
        self.assertEqual(self.client.get(f"/trending/{seg}/manifest.json").status_code, 403)

    def test_unreadable_settings_are_rejected(self):
        resp = self.client.get("/trending/sekrit/cfg-%%%/catalog/movie/pp.trending.movie.json")
        self.assertEqual(resp.status_code, 400)
        resp = self.client.get("/trending/sekrit/cfg-" + "A" * 9000 + "/catalog/movie/pp.trending.movie.json")
        self.assertEqual(resp.status_code, 414)

    def test_unexpected_paths_are_not_found(self):
        self.assertEqual(self.client.get("/trending/sekrit/extra/manifest.json").status_code, 404)
        self.assertEqual(self.client.get("/trending/sekrit/catalog/movie.json").status_code, 404)



class AddonLandscapeTests(_AddonTest):
    """An "sh-" segment names the lists whose rows are landscape: their items
    carry 16:9 art as the poster, marked posterShape "landscape", whether or
    not the URL carries poster settings."""

    def setUp(self):
        super().setUp()
        self._store_with_details("movie", ["11", "22"], {
            "11": {"name": "A", "imdb_id": "tt0000011", "poster": "/a.jpg", "backdrop": "/a-bg.jpg"},
            "22": {"name": "B", "imdb_id": "tt0000022", "poster": "/b.jpg"},
        }, TMDB_SIG)
        self._store_with_details("anime", ["anilist:5"], {
            "anilist:5": {"name": "Five", "poster": "https://img.anili.st/5.jpg",
                          "backdrop": "https://img.anili.st/5-banner.jpg"},
        }, "anilist")

    def _metas(self, path):
        resp = self.client.get(path)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["metas"]

    def test_with_settings_the_poster_is_the_landscape_render(self):
        seg = _cfg_segment("badge_display_mode=6")
        meta = self._metas(f"/trending/sekrit/sh-m/{seg}/catalog/movie/pp.trending.movie.json")[0]
        self.assertEqual(meta["posterShape"], "landscape")
        self.assertEqual(_poster_query(meta["poster"])["shape"], ["landscape"])
        self.assertEqual(meta["poster"], meta["landscapePoster"])
        # The clean backdrop, not the render: a hero draws its own title.
        self.assertEqual(meta["background"], "https://image.tmdb.org/t/p/w1280/a-bg.jpg")

    def test_without_settings_the_poster_is_the_backdrop(self):
        async def _meta(client, tmdb_id, key, media_type, lang, secondary=""):
            return ([], False, [], "2026", "B", "/b.jpg", "/b-bg.jpg", {})

        with mock.patch.object(main, "_coalesced_fetch_poster_metadata", side_effect=_meta) as fetch:
            metas = self._metas("/trending/sekrit/sh-m/catalog/movie/pp.trending.movie.json")
        # The stored backdrop, then TMDB's for the row that had none.
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual([m["poster"] for m in metas], [
            "https://image.tmdb.org/t/p/w780/a-bg.jpg", "https://image.tmdb.org/t/p/w780/b-bg.jpg"])
        self.assertTrue(all(m["posterShape"] == "landscape" for m in metas))
        self.assertEqual([m["background"] for m in metas], [
            "https://image.tmdb.org/t/p/w1280/a-bg.jpg", "https://image.tmdb.org/t/p/w1280/b-bg.jpg"])

    def test_a_title_without_a_backdrop_keeps_its_portrait_poster(self):
        async def _meta(client, tmdb_id, key, media_type, lang, secondary=""):
            return ([], False, [], "2026", "B", "/b.jpg", None, {})

        with mock.patch.object(main, "_coalesced_fetch_poster_metadata", side_effect=_meta):
            meta = self._metas("/trending/sekrit/sh-m/catalog/movie/pp.trending.movie.json")[1]
        self.assertEqual(meta["poster"], "https://image.tmdb.org/t/p/w500/b.jpg")
        self.assertEqual(meta["posterShape"], "poster")

    def test_only_the_named_lists_are_landscape(self):
        metas = self._metas("/trending/sekrit/sh-a/catalog/movie/pp.trending.movie.json")
        self.assertTrue(all(m["posterShape"] == "poster" for m in metas))
        anime = self._metas("/trending/sekrit/sh-a/catalog/series/pp.trending.anime.json")[0]
        self.assertEqual(anime["posterShape"], "landscape")
        self.assertEqual(anime["poster"], "https://img.anili.st/5-banner.jpg")

    def test_without_the_segment_rows_stay_portrait(self):
        metas = self._metas("/trending/sekrit/catalog/movie/pp.trending.movie.json")
        self.assertTrue(all(m["posterShape"] == "poster" for m in metas))

    def test_portrait_rows_carry_the_backdrop_as_background(self):
        # For a client's hero, which otherwise zooms the 2:3 poster across
        # the screen; with poster settings too, where the poster is a render.
        async def _meta(client, tmdb_id, key, media_type, lang, secondary=""):
            return ([], False, [], "2026", "B", "/b.jpg", "/b-bg.jpg", {})

        seg = _cfg_segment("badge_display_mode=6")
        for path in ("/trending/sekrit/catalog/movie/pp.trending.movie.json",
                     f"/trending/sekrit/{seg}/catalog/movie/pp.trending.movie.json"):
            with self.subTest(path=path), \
                    mock.patch.object(main, "_coalesced_fetch_poster_metadata", side_effect=_meta):
                metas = self._metas(path)
                self.assertTrue(all(m["posterShape"] == "poster" for m in metas))
                self.assertEqual([m["background"] for m in metas], [
                    "https://image.tmdb.org/t/p/w1280/a-bg.jpg",
                    "https://image.tmdb.org/t/p/w1280/b-bg.jpg"])

    def test_anime_prefers_the_mapped_tmdb_backdrop_over_the_banner(self):
        async def _meta(client, tmdb_id, key, media_type, lang, secondary=""):
            self.assertEqual((tmdb_id, media_type), ("900", "tv"))
            return ([], False, [], "2026", "Five", "/5.jpg", "/5-bg.jpg", {})

        with mock.patch.object(main.anime_ids, "lookup",
                               return_value=main.anime_ids.MappedIds("900", None)), \
                mock.patch.object(main, "_coalesced_fetch_poster_metadata", side_effect=_meta):
            meta = self._metas("/trending/sekrit/catalog/series/pp.trending.anime.json")[0]
        self.assertEqual(meta["background"], "https://image.tmdb.org/t/p/w1280/5-bg.jpg")
        self.assertEqual(meta["poster"], "https://img.anili.st/5.jpg")

    def test_a_slow_anime_lookup_does_not_hold_up_the_catalog(self):
        async def _slow(*args, **kwargs):
            await asyncio.sleep(0.2)
            return "/late.jpg"

        with mock.patch.object(main, "_ANIME_BACKDROP_WAIT", 0.01), \
                mock.patch.object(main, "_anime_trending_backdrop", side_effect=_slow):
            meta = self._metas("/trending/sekrit/catalog/series/pp.trending.anime.json")[0]
        self.assertEqual(meta["background"], "https://img.anili.st/5-banner.jpg")

    def test_unmapped_anime_falls_back_to_its_anilist_banner(self):
        async def _unresolved(*args, **kwargs):
            return None

        with mock.patch.object(main.anime_ids, "lookup", return_value=None), \
                mock.patch.object(main.anime_resolve, "resolve", side_effect=_unresolved):
            meta = self._metas("/trending/sekrit/catalog/series/pp.trending.anime.json")[0]
        self.assertEqual(meta["background"], "https://img.anili.st/5-banner.jpg")

    def test_segment_order_and_unknown_letters(self):
        seg = _cfg_segment("badge_display_mode=6")
        for path in (f"/trending/sekrit/{seg}/sh-mzz/catalog/movie/pp.trending.movie.json",
                     "/trending/sekrit/sh-MT/catalog/movie/pp.trending.movie.json"):
            self.assertEqual(self._metas(path)[0]["posterShape"], "landscape", path)
        self.assertEqual(self.client.get("/trending/sekrit/sh-m/manifest.json").status_code, 200)

    def test_the_segment_names_catalogs(self):
        self.assertEqual(main._addon_landscape_catalogs("sh-m:tmdb.imdb,t:tmdb,a"),
                         frozenset({"movie:tmdb", "movie:imdb", "tv:tmdb", "anime"}))
        self.assertEqual(main._addon_landscape_catalogs("sh-MT"), frozenset({"movie", "tv"}))
        self.assertEqual(main._addon_landscape_catalogs("sh-x:tmdb,zz"), frozenset())

    def test_another_catalogs_pick_leaves_this_one_portrait(self):
        metas = self._metas("/trending/sekrit/sh-m:imdb/catalog/movie/pp.trending.movie.json")
        self.assertTrue(all(m["posterShape"] == "poster" for m in metas))

    def test_the_default_catalog_by_its_source(self):
        metas = self._metas("/trending/sekrit/sh-m:tmdb/catalog/movie/pp.trending.movie.json")
        self.assertEqual(metas[0]["posterShape"], "landscape")

    def test_segment_does_not_bypass_the_key(self):
        self.assertEqual(self.client.get("/trending/sh-m/manifest.json").status_code, 403)
        self.assertEqual(
            self.client.get("/trending/sekrit/sh-m/sh-t/manifest.json").status_code, 404)

    def test_the_key_is_redacted_beside_the_segment(self):
        self.assertEqual(main._TruncateUrlFilter._redact("/trending/sh-mt/manifest.json"),
                         "/trending/sh-mt/manifest.json")


class AddonBackdropTests(_AddonTest):
    """When BACKDROP_MODE is enabled and a trending catalog carries cfg-
    settings (without backdrop_delivery=off), each item's background points
    at /backdrop so the catalog and /backdrop / shape=backdrop serve one image."""

    def setUp(self):
        super().setUp()
        self._store_with_details("movie", ["11", "22"], {
            "11": {"name": "A", "imdb_id": "tt0000011", "poster": "/a.jpg", "backdrop": "/list-primary.jpg"},
            "22": {"name": "B", "imdb_id": "tt0000022", "poster": "/b.jpg"},
        }, TMDB_SIG)
        self._store_with_details("anime", ["anilist:5"], {
            "anilist:5": {"name": "Five", "poster": "https://img.anili.st/5.jpg",
                          "backdrop": "https://img.anili.st/5-banner.jpg"},
        }, "anilist")

    def _metas(self, path, **headers):
        resp = self.client.get(path, headers=headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["metas"]

    def test_redirect_mode_with_cfg_emits_backdrop_url_and_skips_extra_fetches(self):
        seg = _cfg_segment("badge_display_mode=6&res=1500")
        with mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"), \
                mock.patch.object(main, "_coalesced_fetch_poster_metadata") as meta_fetch:
            metas = self._metas(
                f"/trending/sekrit/{seg}/catalog/movie/pp.trending.movie.json",
                **{"x-forwarded-proto": "https", "x-forwarded-host": "posters.example"},
            )
        # Item 22 already has a name, so no TMDB metadata fetch is needed just for its backdrop.
        self.assertEqual(meta_fetch.call_count, 0)
        bg0 = metas[0]["background"]
        self.assertTrue(bg0.startswith("https://posters.example/backdrop?"), bg0)
        q0 = dict(parse_qsl(urlsplit(bg0).query))
        self.assertEqual(q0, {
            "tmdb_id": "11",
            "imdb_id": "tt0000011",
            "type": "movie",
            "access_key": "sekrit",
        })
        # Portrait resolution=1500 never leaks into /backdrop's resolution.
        self.assertNotIn("resolution", q0)

    def test_short_aliased_backdrop_settings_forward_to_backdrop_url(self):
        seg = _cfg_segment(
            "bdl=resized&bres=1920&_art=original&ll=de&_asm=fanart&_ast=tvdb&_asa=cinemeta&_pp=random&_apa=kitsu&tmdb_key=ukey"
        )
        with mock.patch.object(main._cfg, "BACKDROP_MODE", "proxy"):
            meta = self._metas(f"/trending/sekrit/{seg}/catalog/movie/pp.trending.movie.json")[0]
        bg = meta["background"]
        self.assertTrue(bg.startswith("http://testserver/backdrop?"), bg)
        q = dict(parse_qsl(urlsplit(bg).query))
        self.assertEqual(q, {
            "tmdb_id": "11",
            "imdb_id": "tt0000011",
            "type": "movie",
            "access_key": "sekrit",
            "tmdb_key": "ukey",
            "delivery": "resized",
            "resolution": "1920",
            "art": "original",
            "lang": "de",
            "landscape_art_source_movie": "fanart",
            "landscape_art_source_tv": "tvdb",
            "landscape_art_source_anime": "cinemeta",
            "pick": "random",
            "anime_provider_art": "kitsu",
        })

    def test_backdrop_opt_out_keeps_direct_tmdb_background(self):
        for opt_out in ("bdl=off", "backdrop_delivery=false", "backdrop_delivery=0", "backdrop_delivery=none"):
            with self.subTest(opt_out=opt_out), \
                    mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"):
                seg = _cfg_segment(f"badge_display_mode=6&{opt_out}")
                meta = self._metas(f"/trending/sekrit/{seg}/catalog/movie/pp.trending.movie.json")[0]
                self.assertEqual(meta["background"], "https://image.tmdb.org/t/p/w1280/list-primary.jpg")

    def test_without_cfg_keeps_direct_tmdb_background_even_when_backdrop_mode_on(self):
        with mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"):
            meta = self._metas("/trending/sekrit/catalog/movie/pp.trending.movie.json")[0]
        self.assertEqual(meta["background"], "https://image.tmdb.org/t/p/w1280/list-primary.jpg")

    def test_landscape_rows_keep_landscape_poster_and_use_backdrop_for_background(self):
        seg = _cfg_segment("badge_display_mode=6&bdl=redirect&bres=1280")
        with mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"):
            meta = self._metas(f"/trending/sekrit/sh-m/{seg}/catalog/movie/pp.trending.movie.json")[0]
        self.assertEqual(meta["posterShape"], "landscape")
        self.assertEqual(_poster_query(meta["poster"])["shape"], ["landscape"])
        self.assertEqual(meta["poster"], meta["landscapePoster"])
        self.assertTrue(meta["background"].startswith("http://testserver/backdrop?"))
        self.assertEqual(dict(parse_qsl(urlsplit(meta["background"]).query))["resolution"], "1280")

    def test_anime_catalog_uses_backdrop_when_anime_sources_enabled_and_falls_back_when_off(self):
        seg = _cfg_segment("badge_display_mode=6&_apa=kitsu")
        with mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"), \
                mock.patch.object(main._cfg, "ANIME_SOURCES_ENABLED", True), \
                mock.patch.object(main, "_anime_trending_backdrop") as anime_bd:
            meta = self._metas(f"/trending/sekrit/{seg}/catalog/series/pp.trending.anime.json")[0]
        self.assertEqual(anime_bd.call_count, 0)
        q = dict(parse_qsl(urlsplit(meta["background"]).query))
        self.assertEqual(q, {
            "stremio_id": "anilist:5",
            "type": "series",
            "access_key": "sekrit",
            "anime_provider_art": "kitsu",
        })

        with mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"), \
                mock.patch.object(main._cfg, "ANIME_SOURCES_ENABLED", False), \
                mock.patch.object(main, "_anime_trending_backdrop", return_value=None):
            meta_off = self._metas(f"/trending/sekrit/{seg}/catalog/series/pp.trending.anime.json")[0]
        self.assertEqual(meta_off["background"], "https://img.anili.st/5-banner.jpg")

    def test_catalog_background_matches_shape_backdrop_end_to_end(self):
        """Even when TMDB's list backdrop (/list-primary.jpg) differs from
        fetch_poster_metadata's textless pick (/neutral-best.jpg), the catalog
        background URL and /poster?shape=backdrop resolve to the exact same art."""
        import httpx
        mock_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        self.addCleanup(lambda: asyncio.run(mock_http.aclose()))

        tmdb_meta = (
            [18], True, [], "1994", "A", "/a.jpg", "/neutral-best.jpg",
            {
                "imdb_id": "tt0000011",
                "text_backdrop_path": "/titled-best.jpg",
                "poster_pools": {"backdrops": ["/neutral-best.jpg", "/neutral-2.jpg", "/neutral-3.jpg"]},
            },
        )
        cfg_query = "badge_display_mode=6&bdl=redirect&bres=1280&_pp=random"
        seg = _cfg_segment(cfg_query)

        with mock.patch.object(main._cfg, "BACKDROP_MODE", "redirect"), \
                mock.patch.object(main._cfg, "RANDOM_POSTERS", True), \
                mock.patch.object(main, "_HTTP_CLIENT", mock_http), \
                mock.patch.object(main, "_settle_title_identity", new=mock.AsyncMock(
                    return_value=("11", "movie", False, "tt0000011", False))), \
                mock.patch.object(main, "_coalesced_fetch_poster_metadata", new=mock.AsyncMock(
                    return_value=tmdb_meta)), \
                mock.patch.object(main.art_overrides, "for_title", return_value=None):
            meta = self._metas(f"/trending/sekrit/{seg}/catalog/movie/pp.trending.movie.json")[0]
            bg_parts = urlsplit(meta["background"])
            r_cat = self.client.get(f"{bg_parts.path}?{bg_parts.query}", follow_redirects=False)
            r_shape = self.client.get(
                f"/poster?tmdb_id=11&imdb_id=tt0000011&type=movie&shape=backdrop&access_key=sekrit&{cfg_query}",
                follow_redirects=False,
            )

        self.assertEqual(r_cat.status_code, 302)
        self.assertEqual(r_shape.status_code, 302)
        self.assertEqual(r_cat.headers["location"], r_shape.headers["location"])
        self.assertNotIn("/list-primary.jpg", r_cat.headers["location"])
        self.assertIn("/w1280/neutral-", r_cat.headers["location"])


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class AniListTrendingTests(unittest.TestCase):
    def test_pages_are_read_in_order_deduped_and_capped(self):
        pages = {
            1: {"pageInfo": {"hasNextPage": True}, "media": [
                {"id": 1, "title": {"english": "One", "romaji": "Ichi"}, "seasonYear": 2026,
                 "coverImage": {"large": "l1"}},
                {"id": 2, "title": {"romaji": "Ni"}, "coverImage": {"extraLarge": "x2", "large": "l2"}},
            ]},
            2: {"pageInfo": {"hasNextPage": True}, "media": [
                {"id": 2, "title": {"romaji": "Ni"}},
                {"id": 3, "title": {"romaji": "San"}},
                {"id": 4, "title": {"romaji": "Shi"}},
            ]},
        }
        calls = []

        async def _post(url, json, timeout):
            calls.append(json["variables"]["page"])
            return _Resp({"data": {"Page": pages[json["variables"]["page"]]}})

        client = mock.Mock(post=_post)
        details = {}
        with mock.patch("config.TRENDING_FETCH_COUNT", 1), mock.patch("config.TRENDING_BROAD_FETCH_COUNT", 3):
            ids = asyncio.run(anime.fetch_anilist_trending(client, details))
        self.assertEqual(ids, ["anilist:1", "anilist:2", "anilist:3"])
        self.assertEqual(calls, [1, 2])
        self.assertEqual(details["anilist:1"], {"name": "One", "year": "2026", "poster": "l1", "genres": [16]})
        self.assertEqual(details["anilist:2"]["poster"], "x2")

    def test_query_keeps_to_series_formats(self):
        self.assertIn("format_in: $formats", anime._ANILIST_TRENDING_QUERY)
        self.assertEqual(anime._ANILIST_SERIES_FORMATS, ["TV", "TV_SHORT", "ONA"])
        self.assertEqual(anime._ANILIST_FILM_FORMATS, ["MOVIE"])
        self.assertIn("sort: TRENDING_DESC", anime._ANILIST_TRENDING_QUERY)
        self.assertIn("isAdult: false", anime._ANILIST_TRENDING_QUERY)

    def test_a_failed_read_is_none(self):
        async def _post(url, json, timeout):
            return _Resp({}, status=429)

        self.assertIsNone(asyncio.run(anime.fetch_anilist_trending(mock.Mock(post=_post))))


class AnimeRankTests(_AddonTest):
    @mock.patch.object(cache, "COMPOSITE_MEM_ENTRIES", 500)   # L1 is opt-in
    def test_anime_rank_change_invalidates_anilist_composites(self):
        cache.set_cached_final_poster("anilist:5:tt1:77:series:h", b"x")
        cache.set_cached_final_poster("anilist:55:tt2:78:series:h", b"x")
        self._store_with_details("anime", ["anilist:5"], {}, "anilist")
        cache.set_cached_trending_snapshot("anime", {"anilist:9": 1}, "anilist")
        with cache._composite_l1_lock:
            self.assertNotIn("anilist:5:tt1:77:series:h", cache._composite_l1)
            self.assertIn("anilist:55:tt2:78:series:h", cache._composite_l1)

    def test_anilist_rank_comes_from_the_anime_snapshot(self):
        self._store_with_details("anime", ["anilist:5", "anilist:9"], {}, "anilist")
        rank, expires_at = asyncio.run(main.fetch_trending_rank_entry(None, "anilist:9", "k", "anime"))
        self.assertEqual(rank, 2)
        self.assertIsNotNone(expires_at)

    def test_render_path_ranks_anime_requests_only_with_the_addon_on(self):
        src = Path("main.py").read_text(encoding="utf-8")
        self.assertIn("has_tmdb_id) if anime_split() else []", src)
        self.assertIn("            if _anime_rank_keys\n", src)

    def test_cycle_refreshes_anime_and_rerenders_by_the_leading_key(self):
        seen = {}

        async def _ensure(client, key, endpoint):
            if endpoint == "anime":
                cache.set_cached_trending_snapshot("anime", {"anilist:5": 1}, "anilist")
            return cache.get_cached_trending_snapshot_entry(endpoint)

        async def _regen(matches, *, log_prefix, replay=None):
            seen["matches"] = matches
            return 0

        with mock.patch.object(main, "ensure_trending_snapshot", side_effect=_ensure), \
             mock.patch.object(main, "_regenerate_cached_posters", side_effect=_regen):
            asyncio.run(main._run_trending_fetch_cycle(None))
        matches = seen["matches"]
        self.assertTrue(matches("anilist:5:tt1:77:series:h".split(":")))
        self.assertFalse(matches("anilist:55:tt1:77:series:h".split(":")))
        self.assertFalse(matches("kitsu:5:tt1:77:series:h".split(":")))

    def test_a_failed_anilist_read_is_not_retried_per_request(self):
        # Read twice (the retry), then left alone for the cooldown.
        import tmdb
        calls = []

        async def _fail(client, details_out=None, **_kw):
            calls.append(1)
            return None

        try:
            with mock.patch("anime.fetch_anilist_trending", side_effect=_fail):
                for _ in range(3):
                    self.assertIsNone(asyncio.run(tmdb.ensure_trending_snapshot(None, "k", "anime")))
        finally:
            tmdb._trending_source_failed_at.pop("anime", None)
        self.assertEqual(len(calls), 2)

    def test_only_ranked_titles_keep_details(self):
        cache.set_cached_trending_snapshot(
            "movie", {"1": 1}, TMDB_SIG, {"1": {"name": "a"}, "2": {"name": "b"}},
        )
        self.assertEqual(cache.get_cached_trending_details("movie"), {"1": {"name": "a"}})

    def test_anime_is_only_kept_current_with_the_addon_on(self):
        self.assertIn("anime", main._trending_endpoints())
        main._cfg.TRENDING_CATALOGS_ENABLED = False
        self.assertNotIn("anime", main._trending_endpoints())


if __name__ == "__main__":
    unittest.main()
