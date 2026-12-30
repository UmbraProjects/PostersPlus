"""Custom rating sources (CUSTOM_RATING_SOURCES): the operator's own URLs,
each answering one title's rating as JSON ``{"value": 7.6, "scale": 10}``.

A source is configured on the server only; a request picks it by slug (in its
weights or rating_badges), never by URL.  Anything but a 200 with a value in
0..scale is no rating.  Ratings are stored 0-100 under the slug, and
config.py gives each slug an identity normaliser, so weights, badges and the
score bar take them like any built-in source.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from urllib.parse import quote

logger = logging.getLogger(__name__)

_PLACEHOLDERS = ("type", "imdb_id", "tmdb_id", "title", "year")
_PLACEHOLDER = re.compile(r"\{(\w*)\}")
ICON = re.compile(r"data:image/(png|webp|svg\+xml);base64,")

_TIMEOUT = 3.5
_HIT_TTL = 6 * 3600
# A source may answer "none" while it fetches a title it hasn't seen (a cold
# cache), so a first "none" is asked again after _RETRY_TTL and only a second
# one settles it for _MISS_TTL.
_RETRY_TTL = 60
_MISS_TTL = 600
# slug -> monotonic time: a source that errored or timed out isn't asked again
# before then (its ratings count as missing), so a dead backend doesn't hold
# every new title for the timeout.
_quiet_until: dict[str, float] = {}
# shortcut: one scale per source, its last answer's, for badges that print its
# own form; carry the scale beside the value if a source mixes scales.
_scales: dict[str, float] = {}
_ERROR = "error"


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def parse_sources(raw: str, reserved) -> dict[str, dict]:
    """CUSTOM_RATING_SOURCES by slug.  A bad entry is logged by its position
    (its URL may carry a key) and dropped, never fatal: a typo must not keep
    the server from starting."""
    if not raw.strip():
        return {}
    try:
        entries = json.loads(raw)
    except ValueError as exc:
        logger.error(f"CUSTOM_RATING_SOURCES is not valid JSON ({exc}); ignored")
        return {}
    if not isinstance(entries, list):
        logger.error("CUSTOM_RATING_SOURCES must be a JSON array; ignored")
        return {}
    out: dict[str, dict] = {}
    for i, entry in enumerate(entries, 1):
        e = entry if isinstance(entry, dict) else {}
        name, url, icon = e.get("name"), e.get("url"), e.get("icon") or ""
        name = name.strip() if isinstance(name, str) else ""
        key = slug(name)
        problem = (
            "needs a name with a letter or digit" if not key
            else "needs an http(s) url" if not isinstance(url, str) or not re.match(r"https?://", url)
            else "uses an unknown placeholder" if any(
                p not in _PLACEHOLDERS for p in _PLACEHOLDER.findall(url))
            else "has an icon that isn't a png, webp or svg base64 data URI"
            if not isinstance(icon, str) or (icon and not ICON.match(icon))
            else f"'{key}' is a built-in source" if key in reserved
            else f"'{key}' is listed twice" if key in out
            else ""
        )
        if problem:
            logger.error(f"CUSTOM_RATING_SOURCES entry #{i} {problem}; ignored")
            continue
        out[key] = {"name": name, "url": url, "icon": icon}
    return out


def wanted(sources: dict[str, dict], badges: str, weights: dict | None) -> dict[str, dict]:
    """The *sources* this render has a use for: a badge that shows one
    (*badges*, the providers it draws for this kind of title) or the weight
    set it scores with counting one."""
    picked = set(badges.split(",")) | {s for s, w in (weights or {}).items() if w > 0}
    return {s: src for s, src in sources.items() if s in picked}


def fill_url(template: str, values: dict) -> str | None:
    """*template* with each placeholder URL-encoded; None when one has no value."""
    missing = False

    def sub(m):
        nonlocal missing
        value = values.get(m.group(1))
        if not value:
            missing = True
            return ""
        return quote(str(value), safe="")

    url = _PLACEHOLDER.sub(sub, template)
    return None if missing else url


def parse_rating(body: bytes) -> tuple[float, float] | None:
    """(0-100 value, scale) from a ``{"value", "scale"?}`` body, else None."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    value, scale = data.get("value"), data.get("scale")
    if scale is None:
        scale = 10
    for x in (value, scale):
        if not isinstance(x, (int, float)) or isinstance(x, bool) or not math.isfinite(x):
            return None
    if scale <= 0 or not 0 <= value <= scale:
        return None
    return round(value / scale * 100, 2), float(scale)


_MAX_BODY_BYTES = 16 * 1024


async def _fetch(client, source: str, url: str):
    """(0-100 value, scale); None when the source answered without one (a
    redirect too); _ERROR when it didn't answer (timeout, network, 5xx, 429).
    Logged by slug, never by URL: it may carry a key.

    Requests uncompressed bodies and caps streamed bytes at _MAX_BODY_BYTES
    so a misbehaving or compromised endpoint cannot trigger memory exhaustion
    (including httpx <= 0.29.0 stacked-encoding / decompression bombs)."""
    headers = {"Accept-Encoding": "identity"}

    async def _do_fetch():
        if hasattr(client, "stream"):
            async with client.stream("GET", url, follow_redirects=False, headers=headers) as resp:
                if resp.status_code != 200:
                    return resp.status_code, b""
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > _MAX_BODY_BYTES:
                    return -1, b""
                chunks: list[bytes] = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > _MAX_BODY_BYTES:
                        return -1, b""
                    chunks.append(chunk)
                return 200, b"".join(chunks)
        resp = await client.get(url, follow_redirects=False, headers=headers)
        if resp.status_code != 200:
            return resp.status_code, b""
        if len(resp.content) > _MAX_BODY_BYTES:
            return -1, b""
        return 200, resp.content

    try:
        logger.info(f"External API Call: custom rating source {source}")
        status, body = await asyncio.wait_for(_do_fetch(), _TIMEOUT)
    except Exception as exc:
        logger.debug(f"Custom rating source {source} failed: {type(exc).__name__}")
        return _ERROR
    if status == -1:
        logger.warning(f"Custom rating source {source} response exceeded {_MAX_BODY_BYTES} bytes")
        return None
    if status != 200:
        logger.debug(f"Custom rating source {source} answered HTTP {status}")
        return _ERROR if status >= 500 or status == 429 else None
    return parse_rating(body)


async def _rating(client, source: str, url: str):
    """(rating or None, missing): missing while a "none" isn't settled yet
    or the source is failing, so the render isn't kept."""
    # Here, not at the top: config imports this module, and cache imports config.
    from cache import get_cached_tvdb_json, set_cached_tvdb_json
    key = f"custom_rating:v1:{hashlib.sha1(url.encode()).hexdigest()}"
    cached = get_cached_tvdb_json(key)
    # A first "none" carries retry_at; a hit or a settled "none" doesn't.
    retry_at = (cached or {}).get("retry_at")
    if cached is not None and (retry_at is None or time.time() < retry_at):
        return cached.get("rating"), retry_at is not None
    if time.monotonic() < _quiet_until.get(source, 0):
        return None, True
    got = await _fetch(client, source, url)
    if got == _ERROR:
        _quiet_until[source] = time.monotonic() + _RETRY_TTL
        return None, True
    if got:
        set_cached_tvdb_json(key, {"rating": list(got)}, _HIT_TTL)
        return got, False
    if retry_at is not None:
        set_cached_tvdb_json(key, {"rating": None}, _MISS_TTL)
        return None, False
    set_cached_tvdb_json(key, {"rating": None, "retry_at": time.time() + _RETRY_TTL}, _MISS_TTL)
    return None, True


async def merge(client, ratings: dict, sources: dict[str, dict], *, media_type: str,
                imdb_id=None, tmdb_id=None, title=None, year=None) -> tuple[dict, bool]:
    """*ratings* with each of *sources*' rating added under its slug, all
    fetched at once.  missing is True when one has no rating yet (see
    _rating), so the render isn't kept; a source whose URL needs an id the
    title lacks is skipped and doesn't count."""
    if not sources or not isinstance(ratings, dict):
        return ratings, False
    values = {"type": "series" if media_type in ("tv", "series") else "movie",
              "imdb_id": imdb_id, "tmdb_id": tmdb_id, "title": title, "year": year}
    urls = {s: fill_url(src["url"], values) for s, src in sources.items()}
    urls = {s: u for s, u in urls.items() if u}
    got = await asyncio.gather(*(_rating(client, s, u) for s, u in urls.items()))
    found = {}
    for s, (rating, _) in zip(urls, got):
        if rating:
            found[s], _scales[s] = rating
    return {**ratings, **found}, any(missing for _, missing in got)


def native_text(source: str, value: float) -> str:
    """A 0-100 *value* written on the source's own scale ("7.6", "76%")."""
    scale = _scales.get(source, 10)
    return f"{round(value)}%" if scale == 100 else f"{value * scale / 100:.1f}"
