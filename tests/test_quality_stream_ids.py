import unittest
from unittest import mock

import httpx

import quality


class EpisodeStreamIdTests(unittest.TestCase):
    def test_an_imdb_id_carries_season_and_episode(self):
        self.assertEqual(quality._episode_stream_id("tt0903747", 2, 5), "tt0903747:2:5")

    def test_an_anime_id_carries_only_the_episode(self):
        for title_id in ("kitsu:7442", "Kitsu:7442", "anilist:16498", "mal:16498"):
            with self.subTest(title_id=title_id):
                self.assertEqual(quality._episode_stream_id(title_id, 2, 5), f"{title_id}:5")


class AnimeQualityRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        for patcher in (
            mock.patch.object(quality, "AIOSTREAMS_URL", "https://aiostreams.example"),
            mock.patch.object(quality, "AIOSTREAMS_AUTH", "auth"),
            mock.patch.object(quality, "set_cached_quality"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _client(self, payload):
        def _respond(request):
            self.requests.append(request)
            return httpx.Response(200, json=payload)

        return httpx.AsyncClient(transport=httpx.MockTransport(_respond))

    async def test_aiostreams(self):
        async with self._client({"success": True, "data": {"results": []}}) as client:
            await quality.fetch_quality_from_aiostreams(client, "kitsu:7442", "series")
        self.assertEqual(self.requests[0].url.params["id"], "kitsu:7442:1")

    async def test_scraper(self):
        async with self._client({"streams": []}) as client:
            await quality.fetch_quality_from_scraper(
                client, "https://addon.example", "kitsu:7442", "series"
            )
        self.assertEqual(self.requests[0].url.path, "/stream/series/kitsu:7442:1.json")
