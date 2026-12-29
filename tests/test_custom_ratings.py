"""Custom rating sources (CUSTOM_RATING_SOURCES): the operator's own URLs,
answering {"value", "scale"?} per title, picked by slug in a request's
weights and rating badges."""
import asyncio
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import httpx
from PIL import Image

import cache
import custom_ratings
import rating_badges

RESERVED = {"imdb", "tmdb", "lb", "pplus"}
EXAMPLE = {"name": "Critics", "url": "https://ratings.example/rating/{type}/{imdb_id}"}


def parse(entries):
    return custom_ratings.parse_sources(json.dumps(entries), RESERVED)


class ParseTests(unittest.TestCase):
    def test_a_valid_entry_is_keyed_by_its_slug(self):
        self.assertEqual(parse([{**EXAMPLE, "name": " Crit-ics 2 "}]),
                         {"critics2": {"name": "Crit-ics 2", "url": EXAMPLE["url"], "icon": ""}})

    def test_bad_entries_are_dropped_and_the_rest_kept(self):
        with self.assertLogs("custom_ratings", "ERROR") as logs:
            got = parse([
                EXAMPLE,
                {**EXAMPLE},                                         # duplicate slug
                {**EXAMPLE, "name": "IMDb"},                         # built-in source
                {**EXAMPLE, "name": "LB"},                           # a weight short code
                {**EXAMPLE, "name": "!!!"},                          # no slug
                {"name": "Ftp", "url": "ftp://ratings.example/{imdb_id}?key=secret"},
                {"name": "Typo", "url": "https://ratings.example/{imbd_id}"},
                {**EXAMPLE, "name": "Icon", "icon": "https://ratings.example/i.png"},
                {**EXAMPLE, "name": "Gif", "icon": "data:image/gif;base64,R0lG"},
                "not an object",
            ])
        self.assertEqual(list(got), ["critics"])
        self.assertEqual(len(logs.output), 9)
        # By position: the entry, and so its URL, is never logged.
        self.assertIn("entry #6 needs an http(s) url", logs.output[4])
        self.assertNotIn("secret", "".join(logs.output))

    def test_data_uri_icons_and_no_limit_on_count(self):
        icons = ["data:image/png;base64,iVBORw0KGgo=", "data:image/svg+xml;base64,PHN2Zy8+", ""]
        got = parse([{**EXAMPLE, "name": f"S{i}", "icon": icons[i % 3]} for i in range(7)])
        self.assertEqual(list(got), [f"s{i}" for i in range(7)])
        self.assertEqual(got["s1"]["icon"], icons[1])

    def test_unusable_settings_never_raise(self):
        with self.assertLogs("custom_ratings", "ERROR"):
            self.assertEqual(custom_ratings.parse_sources("[{", RESERVED), {})
        with self.assertLogs("custom_ratings", "ERROR"):
            self.assertEqual(custom_ratings.parse_sources('{"name": "x"}', RESERVED), {})
        self.assertEqual(custom_ratings.parse_sources("  ", RESERVED), {})


class TemplateTests(unittest.TestCase):
    def test_placeholders_are_url_encoded(self):
        self.assertEqual(
            custom_ratings.fill_url("https://r.example/{type}/{title}?y={year}&t={tmdb_id}",
                                {"type": "series", "title": "Amélie / 2", "year": 2001, "tmdb_id": "194"}),
            "https://r.example/series/Am%C3%A9lie%20%2F%202?y=2001&t=194")

    def test_a_placeholder_without_a_value_skips_the_source(self):
        self.assertIsNone(custom_ratings.fill_url("https://r.example/{imdb_id}", {"imdb_id": None}))
        self.assertIsNone(custom_ratings.fill_url("https://r.example/{imdb_id}", {"imdb_id": ""}))


class ContractTests(unittest.TestCase):
    def test_parse_rating(self):
        p = custom_ratings.parse_rating
        self.assertEqual(p(b'{"value": 7.6, "scale": 10}'), (76.0, 10.0))
        self.assertEqual(p(b'{"value": 7.6}'), (76.0, 10.0))
        self.assertEqual(p(b'{"value": 3, "scale": 5}'), (60.0, 5.0))
        self.assertEqual(p(b'{"value": 0, "scale": 100}'), (0.0, 100.0))
        for bad in (b'{}', b'[]', b'nope', b'{"value": 11}', b'{"value": -1}', b'{"value": "7"}',
                    b'{"value": 5, "scale": 0}', b'{"value": true}', b'{"value": NaN}',
                    b'{"value": 1, "scale": Infinity}'):
            self.assertIsNone(p(bad), bad)


def _run(coro):
    return asyncio.run(coro)


class MergeTests(unittest.TestCase):
    def setUp(self):
        # The SQLite cache, as a dict of key -> (value, ttl).
        self.store = {}
        for patch in (mock.patch.object(cache, "get_cached_tvdb_json", lambda k: (self.store.get(k) or (None,))[0]),
                      mock.patch.object(cache, "set_cached_tvdb_json", lambda k, v, ttl: self.store.__setitem__(k, (v, ttl))),
                      mock.patch.dict(custom_ratings._quiet_until)):
            patch.start()
            self.addCleanup(patch.stop)
        self.calls = []

    def client(self, respond):
        def handler(request):
            self.calls.append(str(request.url))
            return respond(request)
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def _merge(self, client, sources, **ids):
        async with client:
            return await custom_ratings.merge(
                client, {"imdb": 7.0}, sources, media_type=ids.pop("media_type", "tv"), **ids)

    def test_a_rating_is_added_normalised_and_cached(self):
        client = self.client(lambda r: httpx.Response(200, json={"value": 7.6, "scale": 10}))
        sources = parse([EXAMPLE])
        got = _run(self._merge(client, sources, imdb_id="tt0903747"))
        self.assertEqual(got, ({"imdb": 7.0, "critics": 76.0}, False))
        self.assertEqual(self.calls, ["https://ratings.example/rating/series/tt0903747"])
        self.assertEqual(custom_ratings.native_text("critics", 76.0), "7.6")
        client = self.client(lambda r: httpx.Response(500))
        _run(self._merge(client, sources, imdb_id="tt0903747"))
        self.assertEqual(len(self.calls), 1)   # the hit came from the cache

    def expire(self):
        """Every cached answer, as if its time were up: a first "none" is due
        its retry, anything else is gone."""
        for key, (value, ttl) in list(self.store.items()):
            if "retry_at" in value:
                self.store[key] = ({**value, "retry_at": 0}, ttl)
            else:
                del self.store[key]

    def test_no_rating_is_missing_until_a_second_answer_settles_it(self):
        sources = parse([EXAMPLE])
        for respond in (lambda r: httpx.Response(404, json={}),
                        lambda r: httpx.Response(400, json={}),
                        lambda r: httpx.Response(302, headers={"location": "https://elsewhere.example/"}),
                        lambda r: httpx.Response(200, text="not json"),
                        lambda r: httpx.Response(200, json={"value": 12})):
            self.store.clear()
            first = _run(self._merge(self.client(respond), sources, imdb_id="tt1"))
            again = _run(self._merge(self.client(respond), sources, imdb_id="tt1"))   # cached
            self.expire()
            settled = _run(self._merge(self.client(respond), sources, imdb_id="tt1"))
            self.assertEqual([first, again, settled],
                             [({"imdb": 7.0}, True)] * 2 + [({"imdb": 7.0}, False)])
        self.assertEqual(len(self.calls), 10)
        self.assertEqual({ttl for _, ttl in self.store.values()}, {custom_ratings._MISS_TTL})

    def test_a_cold_title_gets_its_rating_on_the_retry(self):
        answers = iter([httpx.Response(404, json={}), httpx.Response(200, json={"value": 7.6})])
        client = self.client(lambda r: next(answers))
        first = _run(self._merge(client, parse([EXAMPLE]), imdb_id="tt1"))
        [(row, _)] = self.store.values()
        self.assertEqual((first, row["rating"], "retry_at" in row), (({"imdb": 7.0}, True), None, True))
        self.expire()
        client = self.client(lambda r: next(answers))
        self.assertEqual(_run(self._merge(client, parse([EXAMPLE]), imdb_id="tt1")),
                         ({"imdb": 7.0, "critics": 76.0}, False))

    def test_errors_and_timeouts_never_settle(self):
        async def slow(request):
            await asyncio.sleep(1)
            return httpx.Response(200, json={"value": 7})
        for respond in (slow, lambda r: httpx.Response(503), lambda r: httpx.Response(429)):
            for _ in range(3):
                custom_ratings._quiet_until.clear()
                with mock.patch.object(custom_ratings, "_TIMEOUT", 0.05), \
                        self.assertLogs("custom_ratings", "DEBUG") as logs:
                    got = _run(self._merge(self.client(respond), parse([EXAMPLE]), imdb_id="tt1"))
                self.assertEqual(got, ({"imdb": 7.0}, True))
                self.assertNotIn("ratings.example", "".join(logs.output))
        self.assertEqual((len(self.calls), self.store), (9, {}))

    def test_a_failing_source_is_left_alone_for_a_while(self):
        """After a timeout the source isn't asked for the next title either:
        a dead backend doesn't hold every render for the timeout."""
        async def slow(request):
            self.calls.append(str(request.url))
            await asyncio.sleep(1)
            return httpx.Response(200, json={"value": 7})
        sources = parse([EXAMPLE])
        with mock.patch.object(custom_ratings, "_TIMEOUT", 0.05):
            first = _run(self._merge(httpx.AsyncClient(transport=httpx.MockTransport(slow)), sources, imdb_id="tt1"))
            second = _run(self._merge(httpx.AsyncClient(transport=httpx.MockTransport(slow)), sources, imdb_id="tt2"))
        self.assertEqual([first, second], [({"imdb": 7.0}, True)] * 2)
        self.assertEqual(self.calls, ["https://ratings.example/rating/series/tt1"])
        custom_ratings._quiet_until["critics"] = 0   # the pause is over
        client = self.client(lambda r: httpx.Response(200, json={"value": 7.6}))
        self.assertEqual(_run(self._merge(client, sources, imdb_id="tt2")),
                         ({"imdb": 7.0, "critics": 76.0}, False))

    def test_a_title_without_the_id_skips_the_source_without_missing(self):
        client = self.client(lambda r: httpx.Response(200, json={"value": 7}))
        got = _run(self._merge(client, parse([EXAMPLE]), media_type="movie", imdb_id=None))
        self.assertEqual(got, ({"imdb": 7.0}, False))
        self.assertEqual(self.calls, [])

    def test_nothing_wanted_fetches_nothing(self):
        client = self.client(lambda r: httpx.Response(200, json={"value": 7}))
        self.assertEqual(_run(self._merge(client, {}, imdb_id="tt1")), ({"imdb": 7.0}, False))
        self.assertEqual(self.calls, [])

    def test_wanted_by_badge_or_positive_weight(self):
        sources = parse([EXAMPLE, {**EXAMPLE, "name": "Other"}])
        self.assertEqual(list(custom_ratings.wanted(sources, "imdb,critics", None)), ["critics"])
        self.assertEqual(list(custom_ratings.wanted(sources, "", {"other": 0.5, "critics": 0})), ["other"])
        self.assertEqual(custom_ratings.wanted(sources, "", {"imdb": 1}), {})

    def test_a_source_shown_only_on_tv_is_not_wanted_for_a_movie(self):
        # As get_poster asks: the badges narrowed to the title's kind, and
        # the one weight set it scores with.
        sources = parse([EXAMPLE])
        badges = rating_badges.for_kind("imdb,critics", "critics:t", "m")
        self.assertEqual(custom_ratings.wanted(sources, badges, {"imdb": 1, "critics": 0}), {})
        badges = rating_badges.for_kind("imdb,critics", "critics:t", "t")
        self.assertEqual(list(custom_ratings.wanted(sources, badges, {"imdb": 1})), ["critics"])


class BadgeTests(unittest.TestCase):
    """The configured icon is the badge's mark; without one, the name."""

    def setUp(self):
        self.rb = rating_badges
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        for patch in (mock.patch.object(rating_badges, "ASSET_DIR", tmp),
                      mock.patch.dict(rating_badges.CUSTOM_RATING_SOURCES)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(rating_badges._mark_rgba.cache_clear)
        self.addCleanup(rating_badges.badge.cache_clear)

    def test_without_an_icon_the_badge_is_the_name(self):
        self.rb.CUSTOM_RATING_SOURCES["crit"] = {"name": "Crit", "url": "", "icon": ""}
        self.assertTrue(self.rb.assets_ready(["crit"]))   # nothing to wait for
        self.assertEqual(self.rb.rating_run([("crit", 76.0)], 20, "native", False), [("text", "Crit 7.6")])

    def icon(self, icon):
        self.rb.CUSTOM_RATING_SOURCES["crit"] = {"name": "Crit", "url": "", "icon": icon}
        self.rb._mark_rgba.cache_clear()
        self.rb.badge.cache_clear()

    def test_a_data_uri_icon_is_drawn_without_waiting(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><rect width="8" height="8" fill="red"/></svg>'
        for kind, body in (("png", _png(16, 16)), ("webp", _png(16, 16, "WEBP")), ("svg+xml", svg)):
            self.icon(f"data:image/{kind};base64," + base64.b64encode(body).decode())
            self.assertTrue(self.rb.assets_ready(["crit"]))   # nothing to fetch
            for style in ("color", "mono"):
                run = self.rb.rating_run([("crit", 76.0)], 20, "native", False, style)
                self.assertEqual([k for k, _ in run], [style if style == "mono" else "badge", "gap", "text"], kind)
                self.assertEqual(run[-1], ("text", "7.6"))

    def test_an_unusable_icon_falls_back_to_the_name(self):
        for icon in ("data:image/png;base64,***",                                    # not base64
                     "data:image/png;base64," + base64.b64encode(b"not an image").decode(),
                     "data:image/png;base64," + base64.b64encode(_png(1, 1, "GIF")).decode(),
                     "data:image/png;base64," + base64.b64encode(_png(4096, 1)).decode()):   # too wide
            self.icon(icon)
            self.assertTrue(self.rb.assets_ready(["crit"]))
            with self.assertLogs("rating_badges", "ERROR"):
                self.assertEqual(self.rb.rating_run([("crit", 76.0)], 20, "native", False),
                                 [("text", "Crit 7.6")])


def _png(w, h, fmt="PNG"):
    out = io.BytesIO()
    Image.new("RGBA", (w, h), (200, 0, 0, 255)).save(out, fmt)
    return out.getvalue()


class WiringTests(unittest.TestCase):
    """A configured slug works where the built-in sources do: in the weights,
    the rating badges and the score.  In a fresh process, as config is read
    at import."""

    def test_a_configured_slug_is_a_rating_source(self):
        script = (
            "import json, config, main, rating_badges, ratings\n"
            "cfg = main.build_request_config({'movie_weights': 'critics:0.5,imdb:0.5,bogus:1',"
            " 'tv_weights': 'critics:1', 'rating_badges': 'critics,imdb,bogus'})\n"
            "print(json.dumps([sorted(config.CUSTOM_RATING_SOURCES), cfg.movie_weights, cfg.tv_weights,"
            " cfg.rating_badges, config.SCORE_NORMALISERS['critics'](76.0),"
            " ratings.calculate_weighted_score({'critics': 76.0, 'imdb': 8.0}, cfg.movie_weights),"
            " rating_badges.score_text('critics', 76.0, 'native', False),"
            " rating_badges.score_text('critics', 76.0, 'normalized', True)]))\n"
        )
        env = {**os.environ, "CUSTOM_RATING_SOURCES": json.dumps([EXAMPLE, {**EXAMPLE, "name": "IMDb"}])}
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = subprocess.run([sys.executable, "-c", script], cwd=root, env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertEqual(json.loads(out.stdout.strip().splitlines()[-1]), [
            ["critics"], {"critics": 0.5, "imdb": 0.5}, {"critics": 1.0}, "critics,imdb",
            76.0, 78, "7.6", "7.6"])

    def test_hidden_ratings_do_not_request_custom_weighted_sources(self):
        import main
        self.assertFalse(main._shows_rating_score(main.build_request_config({"hide_rating": "true"})))
        self.assertFalse(main._shows_rating_score(main.build_request_config({"rating_display_mode": "0"})))
        self.assertFalse(main._shows_rating_score(main.build_request_config({"shape": "landscape", "hide_rating": "true"})))
        self.assertTrue(main._shows_rating_score(main.build_request_config({"rating_display_mode": "1"})))
        self.assertTrue(main._shows_rating_score(main.build_request_config({"shape": "landscape"})))


if __name__ == "__main__":
    unittest.main()
