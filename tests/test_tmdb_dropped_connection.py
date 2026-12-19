"""A TMDB request whose connection drops is asked once more (RemoteProtocolError)."""
import unittest

import httpx

import tmdb


class DroppedConnectionRetryTests(unittest.IsolatedAsyncioTestCase):
    async def _get(self, failures: list[Exception]) -> tuple[httpx.Response, int]:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if failures:
                raise failures.pop(0)
            return httpx.Response(200, json={"id": 550})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            resp = await tmdb._get_once_more_if_dropped(
                client, "https://api.themoviedb.org/3/movie/550", params={"api_key": "k"})
        return resp, calls

    async def test_a_dropped_connection_is_asked_once_more(self):
        resp, calls = await self._get(
            [httpx.RemoteProtocolError("Server disconnected without sending a response.")])
        self.assertEqual(resp.json(), {"id": 550})
        self.assertEqual(calls, 2)

    async def test_only_once(self):
        with self.assertRaises(httpx.RemoteProtocolError):
            await self._get([httpx.RemoteProtocolError("x"), httpx.RemoteProtocolError("y")])

    async def test_a_timeout_is_not_retried(self):
        with self.assertRaises(httpx.ReadTimeout):
            await self._get([httpx.ReadTimeout("slow")])


if __name__ == "__main__":
    unittest.main()
