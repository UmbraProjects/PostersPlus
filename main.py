#main.py
import asyncio
import dataclasses
import hashlib
import base64
import hmac
import io
import json
import logging
import mimetypes
import fcntl
import os
import random
import re
import threading
import time
import httpx
import numpy as np
try:
    import cv2 as _cv2
    _HAS_CV2 = True
except Exception:
    _cv2 = None
    _HAS_CV2 = False
from datetime import datetime, timedelta, timezone
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Callable
from functools import lru_cache, partial
from html import escape as _html_escape
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    force=True,
)
# Pull uvicorn's loggers into our root handler so all output shares the same format.
for _uv_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
    _uv_logger = logging.getLogger(_uv_name)
    _uv_logger.handlers = []
    _uv_logger.propagate = True


class _TruncateUrlFilter(logging.Filter):
    """
    Redact API keys and truncate long URL paths in log records.

    Two responsibilities:
      1. For uvicorn.access records, truncate the request path so long URLs
         don't fill the log.
      2. For ALL records, redact every common API-key query parameter pattern
         in both record.msg and record.args.  This catches keys that slip
         through when an httpx exception is logged (its __str__ includes the
         full upstream URL with our outbound api_key=) as well as anything
         else that might inadvertently include a key.
    """
    _MAX = 80
    # Match query params we hold (tmdb_key, mdblist_key, access_key, and the
    # admin_key the dashboard page accepts once in its address) AND the
    # upstream parameter names we forward keys under (api_key, apikey).
    _KEY_RE = re.compile(
        r'((?:tmdb_key|mdblist_key|access_key|admin_key|api_key|apikey)=)[^&\s\'\"]*',
        re.IGNORECASE,
    )

    # The trending addon takes the access key as a path segment
    # (/trending/<key>/manifest.json), where a query-param pattern can't see
    # it; the 80-character truncation keeps it, as it comes first.
    _PATH_KEY_RE = re.compile(r'(/trending/)(?!cfg-|tl-|sh-|manifest\.json|catalog/)[^/\s?\'\"]+')

    @classmethod
    def _redact(cls, value):
        if isinstance(value, str):
            return cls._PATH_KEY_RE.sub(r'\1***', cls._KEY_RE.sub(r'\1***', value))
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn.access records: args = (client_addr, method, path, http_version, status_code, ...)
        if (
            record.name == "uvicorn.access"
            and isinstance(record.args, tuple)
            and len(record.args) >= 3
        ):
            path = record.args[2]
            if isinstance(path, str):
                path = self._redact(path)
                if len(path) > self._MAX:
                    path = path[: self._MAX] + "…"
                record.args = (record.args[0], record.args[1], path) + record.args[3:]

        # Generic redaction for every other record (application logs).
        # We redact in msg and args so the formatted output is safe regardless
        # of whether the record uses % substitution or pre-formatted strings.
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._redact(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: self._redact(v) for k, v in record.args.items()}

        # Tracebacks (logger.exception / exc_info=True) are formatted lazily
        # by the handler.  Pre-format and redact exc_text here so the
        # downstream formatter uses our sanitised copy rather than re-rendering.
        if record.exc_info and not record.exc_text:
            import traceback
            record.exc_text = self._redact(
                "".join(traceback.format_exception(*record.exc_info))
            )
        elif record.exc_text:
            record.exc_text = self._redact(record.exc_text)

        return True


# Attach to the root handler, not the root logger — propagation calls
# callHandlers() directly on parent loggers, skipping their logger-level filters.
_url_filter = _TruncateUrlFilter()
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_url_filter)

# httpx logs every outbound HTTP request at INFO level, including full URLs with
# API keys in query strings.  Raise its level to WARNING so those lines are never
# written to the log — our own try/except blocks capture errors explicitly.
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Request coalescing
# ---------------------------------------------------------------------------
# Maps final_cache_key -> Future[bytes] for in-flight renders.
# When multiple requests arrive simultaneously for the same uncached poster
# (common during a burst from AIOMetadata loading a library), only the first
# runs the full pipeline; the rest await its Future and get the result for free.
# This dict is per-worker-process — cross-process deduplication would require
# a shared store like Redis, but intra-process coalescing handles the common
# burst pattern well enough at this scale.
# The future carries (jpeg_bytes, provisional, expires_at): a coalesced request
# has to know whether the render it is riding on was provisional, or it would
# hand out a validator for a poster the server never committed to.
_render_inflight: dict[str, "asyncio.Future[tuple[bytes, bool, int | None]]"] = {}

# Coalesces concurrent fetch_poster_metadata calls for the same (tmdb_id,
# media_type, language) tuple.  Without this, simultaneous /poster + /logo
# requests for the same cold title each fire their own TMDB API call.
_metadata_inflight: dict[str, "asyncio.Future[tuple]"] = {}


async def _coalesced_fetch_poster_metadata(
    client: "httpx.AsyncClient",
    tmdb_id: str,
    tmdb_key: str,
    media_type: str,
    lang: str,
    secondary_lang: str = "",
) -> tuple:
    endpoint = "tv" if media_type in ("tv", "series") else "movie"
    inflight_key = tmdb_metadata_cache_key(endpoint, tmdb_id, lang, secondary_lang)

    existing = _metadata_inflight.get(inflight_key)
    if existing is not None:
        logger.debug(f"Coalescing metadata fetch for {media_type}/{tmdb_id} ({lang})")
        # Shielded so a cancelled waiter cannot cancel the owner's future.
        return await asyncio.shield(existing)

    fut: "asyncio.Future[tuple]" = asyncio.get_running_loop().create_future()
    fut.add_done_callback(
        lambda f: f.exception() if not f.cancelled() and f.exception() else None
    )
    _metadata_inflight[inflight_key] = fut
    try:
        result = await fetch_poster_metadata(
            client, tmdb_id, tmdb_key, media_type, lang, secondary_lang
        )
        fut.set_result(result)
        return result
    except Exception as exc:
        if not fut.done():
            fut.set_exception(exc)
        raise
    except BaseException:
        if not fut.done():
            fut.cancel()
        raise
    finally:
        _metadata_inflight.pop(inflight_key, None)


# How long a request coalesced onto another's render waits before giving up on
# it with a 503.  Longer than POSTER_RENDER_QUEUE_TIMEOUT, so a render still
# queued resolves its riders (turned away with it) before this runs out.  It
# exists so a render that never resolves its future costs its riders a delay
# rather than hanging them for good.
_RENDER_COALESCE_TIMEOUT = 120.0


class _RenderAbandoned(Exception):
    """Set on a render future whose owner exited without a result, so the
    requests riding it fall through and render for themselves."""


class _RenderBusy(Exception):
    """Set on a render future whose owner was turned away at admission
    (POSTER_RENDER_QUEUE_TIMEOUT): its riders are turned away with it rather
    than each queueing a render of the same poster behind the same backlog."""


# Turned-away renders are logged as a count at most this often: in the burst
# that needs them they come by the thousand.
_RENDER_BUSY_LOG_EVERY = 60.0
_render_busy_count = 0
_render_busy_logged_at = 0.0


def _render_busy_response() -> "Response":
    """503 for a render the queue couldn't take in time.  Never cached: the
    poster renders fine once the burst has passed."""
    global _render_busy_count, _render_busy_logged_at
    _render_busy_count += 1
    now = time.monotonic()
    if now - _render_busy_logged_at >= _RENDER_BUSY_LOG_EVERY:
        logger.warning(
            f"Render queue: turned away {_render_busy_count} poster request(s) that waited "
            f"over POSTER_RENDER_QUEUE_TIMEOUT={_cfg.POSTER_RENDER_QUEUE_TIMEOUT:g}s for one of "
            f"{_cfg.POSTER_RENDER_CONCURRENCY} render slots ({_renders_queued} still queued)"
        )
        _render_busy_count = 0
        _render_busy_logged_at = now
    return Response(
        content=b"Render queue is full; try again shortly",
        status_code=503, media_type="text/plain",
        headers={"Retry-After": "30", "Cache-Control": "no-store"},
    )


async def _acquire_render_slot(sem: "asyncio.Semaphore") -> bool:
    """Take a render slot, waiting at most POSTER_RENDER_QUEUE_TIMEOUT.
    False when the wait ran out."""
    timeout = _cfg.POSTER_RENDER_QUEUE_TIMEOUT
    if timeout <= 0:
        await sem.acquire()
        return True
    try:
        await asyncio.wait_for(sem.acquire(), timeout)
    except TimeoutError:
        return False
    return True


async def _ride_inflight_render(request: "Request", final_cache_key: str) -> "Response | None":
    """The response of another request's in-flight render of this poster, or
    None when there is none or it failed, in which case the caller renders.
    A 503 when that render was turned away at admission, or is still
    unresolved after _RENDER_COALESCE_TIMEOUT: rendering it separately then
    only queues a duplicate behind whatever is holding the first one up, which
    is how a backlog fed itself into a 12k-deep queue.

    Shielded: cancelling a rider must not cancel the render it rides, which
    the owner would then find already done when it goes to set its result.
    """
    fut = _render_inflight.get(final_cache_key)
    if fut is None:
        return None
    logger.info(f"Coalescing request for {final_cache_key}")
    try:
        # The render we rode on decides our headers too: riding on a
        # provisional one and then stamping an ETag would cache exactly
        # the poster it was withheld to avoid.
        _bytes, _provisional, _expires_at = await asyncio.wait_for(
            asyncio.shield(fut), _RENDER_COALESCE_TIMEOUT
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"Coalesced render of {final_cache_key} still unresolved after "
            f"{_RENDER_COALESCE_TIMEOUT:.0f}s; turning this request away"
        )
        return _render_busy_response()
    except _RenderBusy:
        return _render_busy_response()
    except Exception:
        return None
    return _poster_response(request, _bytes, final_cache_key, _provisional, _expires_at)


def _unpublish_render(final_cache_key: str | None, fut: "asyncio.Future | None") -> None:
    """Resolve *fut* if its owner never did and drop it from _render_inflight
    — only if it is still the published one: a rider that timed out may have
    published its own since."""
    if fut is None or final_cache_key is None:
        return
    if not fut.done():
        fut.set_exception(_RenderAbandoned(final_cache_key))
    if _render_inflight.get(final_cache_key) is fut:
        del _render_inflight[final_cache_key]


# ---------------------------------------------------------------------------
# Background quality fetching
# ---------------------------------------------------------------------------
# Quality data (AIOStreams / scrapers) is fetched in the background so poster
# responses are never blocked by a slow scraper call.  The poster is served
# immediately without quality badges on a cache miss; the next request for the
# same title will find the quality cached and render badges normally.
#
# _quality_bg_inflight: tracks imdb_ids with an active background fetch so
#   scroll bursts don't launch duplicate fetches for the same title.
# _quality_bg_semaphore: caps concurrent AIOStreams calls so a large burst
#   doesn't hammer the scrapers with hundreds of simultaneous requests.

_quality_bg_inflight: set[str] = set()
_quality_bg_semaphore: "asyncio.Semaphore | None" = None   # created inside event loop
_quality_source_backoff_until: dict[str, float] = {}
_quality_source_fail_count: dict[str, int] = {}

# The event loop holds only a weak reference to a task, so a fire-and-forget
# one can be garbage-collected mid-run.  A background quality fetch lost that
# way never reaches its finally, and its id stays in _quality_bg_inflight — no
# badges for that title until a restart.  Held here until each finishes.
_background_tasks: set["asyncio.Task"] = set()


def _spawn_background(coro) -> "asyncio.Task":
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


# ---------------------------------------------------------------------------
# Rating fetch deduplication
# ---------------------------------------------------------------------------
# Prevents concurrent requests for the same imdb_id (different raw_params /
# final_cache_key) from triggering duplicate MDBlist API calls.  The most
# common burst: AIOMetadata requests many posters simultaneously; several
# share an uncached title with different user-config hashes so render
# coalescing alone doesn't protect them.
#
# _rating_fetch_inflight: maps imdb_id -> asyncio.Event that fires once the
#   first fetch completes.  Subsequent requests wait, then re-read the DB.
# _rating_backoff: maps (imdb_id, API key) -> loop-time after which a new
#   attempt is allowed. Scoping by key lets a rotated or replaced key retry
#   the same title immediately. Network failures use an escalating ladder
#   (30s/2m/8m/1h); a quota 429 parks the key until its daily reset
#   (X-RateLimit-Reset). A burst 429/503 is per-IP and sets no per-title or
#   per-key state at all — see _mdblist_ip_pause_until.

_rating_fetch_inflight:         dict[str, asyncio.Event] = {}
_rating_backoff:                dict[tuple[str, str], float] = {}
_rating_fail_count:             dict[tuple[str, str], int]   = {}
_mdblist_semaphore:             "asyncio.Semaphore | None" = None  # caps concurrent MDBlist HTTP calls; created inside event loop
# Caps parallel burned-in-text scans. Each slot owns an independent RapidOCR
# session in a dedicated executor, so cold-cache OCR cannot occupy render workers.
# Created inside the event loop.
_detect_semaphore:              "asyncio.Semaphore | None" = None
_detect_executor:               "ThreadPoolExecutor | None" = None
# Maps immutable image/detector keys to active OCR tasks. Different poster
# configurations often render the same source image during a burst; they should
# share one scan even when their final composite cache keys differ.
_text_detection_inflight:       dict[str, "asyncio.Task[bool | None]"] = {}
_foreground_detection_count = 0
_active_poster_renders = 0
# Admission control for fresh renders (POSTER_RENDER_CONCURRENCY). Cache hits and
# coalesced waiters bypass it; see _get_render_semaphore(). Created inside the
# event loop. _renders_queued counts requests parked on it, for /stats.
_render_semaphore:              "asyncio.Semaphore | None" = None
# Bounds the inline quality waits (wait_for_quality), which run without a
# render slot: without it every such request would be a concurrent scraper
# fetch.  Same size as the render slots, the bound the waits had when they
# held one.
_quality_wait_semaphore:        "asyncio.Semaphore | None" = None
_renders_queued = 0
_background_detection_queue: "asyncio.Queue[_DeferredTextDetection] | None" = None
_background_detection_keys: set[str] = set()
_background_detection_task: "asyncio.Task[None] | None" = None


@dataclass(frozen=True)
class _DeferredTextDetection:
    cache_key: str
    image_cache_key: str
    title: tuple[str, ...]
    source: str
    tmdb_id: str
    media_type: str
    image_path: str
    vote_count: int | None
    source_key: str


def _get_detect_semaphore() -> "asyncio.Semaphore":
    """Lazily create the detection-admission semaphore inside the event loop."""
    global _detect_semaphore
    if _detect_semaphore is None:
        _detect_semaphore = asyncio.Semaphore(_cfg.TEXTLESS_DETECTION_CONCURRENCY)
    return _detect_semaphore


# SQLite calls on the /poster path run here rather than on the event loop.  A
# write waits on _db_lock (shared with the prune's VACUUM) and on other workers'
# write locks for up to busy_timeout, and on the loop that stalled every
# request in the worker, cache hits included.  Its own pool, not the default
# executor: renders saturate that one, and a cache read queued behind them
# would turn a hit into a wait.
_DB_EXECUTOR_THREADS = 4
_db_executor: "ThreadPoolExecutor | None" = None


def _get_db_executor() -> ThreadPoolExecutor:
    global _db_executor
    if _db_executor is None:
        _db_executor = ThreadPoolExecutor(
            max_workers=_DB_EXECUTOR_THREADS, thread_name_prefix="db",
        )
    return _db_executor


async def _db_call(fn, *args, **kwargs):
    """Run a blocking cache.py call on the DB pool."""
    return await asyncio.get_running_loop().run_in_executor(
        _get_db_executor(), partial(fn, *args, **kwargs)
    )


def _get_detect_executor() -> ThreadPoolExecutor:
    """Dedicated workers so OCR bursts cannot starve poster compositing."""
    global _detect_executor
    if _detect_executor is None:
        _detect_executor = ThreadPoolExecutor(
            max_workers=_cfg.TEXTLESS_DETECTION_CONCURRENCY,
            thread_name_prefix="text-detect",
        )
    return _detect_executor


def _shutdown_detect_executor() -> None:
    global _detect_executor
    if _detect_executor is not None:
        _detect_executor.shutdown(wait=True, cancel_futures=True)
        _detect_executor = None


async def _bounded_quality_wait(coro_fn, *args):
    """Run an inline quality fetch under the quality-wait bound (see
    _quality_wait_semaphore).  The caller's timeout covers queueing too."""
    global _quality_wait_semaphore
    if _quality_wait_semaphore is None:
        _quality_wait_semaphore = asyncio.Semaphore(_cfg.POSTER_RENDER_CONCURRENCY)
    async with _quality_wait_semaphore:
        return await coro_fn(*args)


def _get_render_semaphore() -> "asyncio.Semaphore":
    """Lazily create the render-admission semaphore inside the event loop.

    Bounds how many uncached /poster renders run at once so a burst from a cold
    catalog grid queues here, in order, instead of oversubscribing the shared
    HTTP pool and failing with PoolTimeout. Only the render pipeline itself is
    gated: a composite cache hit returns before this is touched, and a request
    coalesced onto an in-flight render waits on that render's future, never on a
    slot of its own. A slot is also not held while waiting on another request's
    MDBList fetch (the rating-coalescing event), so a holder can never be
    blocked on a request that is itself queued for a slot.
    """
    global _render_semaphore
    if _render_semaphore is None:
        _render_semaphore = asyncio.Semaphore(_cfg.POSTER_RENDER_CONCURRENCY)
    return _render_semaphore


def _reserve_foreground_detection() -> None:
    global _foreground_detection_count
    _foreground_detection_count += 1


def _release_foreground_detection() -> None:
    global _foreground_detection_count
    _foreground_detection_count = max(0, _foreground_detection_count - 1)


def _start_text_detection(
    cache_key: str,
    image: Image.Image,
    *,
    title: tuple[str, ...],
    source: str,
    tmdb_id: str,
    vote_count: int | None,
    source_key: str,
    media_type: str | None = None,
    image_path: str | None = None,
    foreground: bool = True,
    foreground_reserved: bool = False,
) -> "asyncio.Task[bool | None]":
    """Start or join one OCR scan for an immutable source image."""
    cached = get_cached_text_detection(cache_key)
    if cached is not None:
        if foreground and foreground_reserved:
            _release_foreground_detection()
        async def _cached_result() -> bool:
            return cached
        return asyncio.create_task(_cached_result())

    existing = _text_detection_inflight.get(cache_key)
    if existing is not None:
        if foreground and foreground_reserved:
            _release_foreground_detection()
        logger.info(
            f"Coalescing burned-in text scan for {tmdb_id} "
            f"(votes={vote_count}, source={source_key})"
        )
        return existing

    if foreground and not foreground_reserved:
        _reserve_foreground_detection()

    async def _scan() -> bool | None:
        from text_detect import poster_has_burned_in_text

        try:
            async with _get_detect_semaphore():
                result = await asyncio.get_running_loop().run_in_executor(
                    _get_detect_executor(),
                    lambda: poster_has_burned_in_text(
                        image,
                        conf=_cfg.PPOCR_BOX_THRESHOLD,
                        title=title,
                        source=source,
                        debug=True,
                    ),
                )
            if result is not None:
                await _db_call(set_cached_text_detection, cache_key, result)
            if result is True and source == "poster" and media_type and image_path:
                from textless_report import report_fake_textless_poster
                report_fake_textless_poster(
                    media_type=media_type,
                    tmdb_id=tmdb_id,
                    image_path=image_path,
                    vote_count=vote_count,
                )
            return result
        finally:
            if foreground:
                _release_foreground_detection()

    logger.info(
        f"Scanning textless poster {tmdb_id} for burned-in text "
        f"(votes={vote_count}, source={source_key}, "
        f"priority={'foreground' if foreground else 'background'})"
    )
    task = asyncio.create_task(_scan())
    _text_detection_inflight[cache_key] = task

    def _cleanup(done: "asyncio.Task[bool | None]") -> None:
        if _text_detection_inflight.get(cache_key) is done:
            _text_detection_inflight.pop(cache_key, None)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(_cleanup)
    return task


def _queue_background_text_detection(item: _DeferredTextDetection) -> None:
    """Queue one vote-gated scan without retaining its decoded image."""
    if get_cached_text_detection(item.cache_key) is not None:
        return
    if item.cache_key in _background_detection_keys:
        return
    if _background_detection_queue is None:
        logger.warning(
            f"Background text-detection queue unavailable for {item.tmdb_id}; "
            "scan will retry on the next request"
        )
        return
    _background_detection_keys.add(item.cache_key)
    _background_detection_queue.put_nowait(item)
    logger.info(
        f"Queued vote-gated text scan for {item.tmdb_id} "
        f"(votes={item.vote_count}, pending={_background_detection_queue.qsize()})"
    )


def _load_detection_image(image_cache_key: str) -> Image.Image | None:
    cached_bytes = get_cached_tmdb_poster(image_cache_key)
    if not cached_bytes:
        return None
    return Image.open(io.BytesIO(cached_bytes)).convert("RGBA")


# How long a render waits on a text scan.  A scan normally takes well under a
# second; one stuck behind a stalled model download would otherwise hold the
# render, and its render slot, indefinitely.
_DETECTION_WAIT_SECS = 30.0


async def _await_detection(task) -> "bool | None":
    """A scan's result, or None ("unknown", as when detection is unavailable)
    if it takes longer than _DETECTION_WAIT_SECS.  The scan itself carries on
    and caches its result for the next render."""
    try:
        return await asyncio.wait_for(asyncio.shield(task), _DETECTION_WAIT_SECS)
    except asyncio.TimeoutError:
        logger.warning(f"Text scan still running after {_DETECTION_WAIT_SECS:.0f}s; rendering without it")
        return None


# How long a deferred scan waits for the worker to go idle before it runs
# anyway.  A worker that always has a render in flight never idles, and every
# render of a title whose scan is still queued is provisional — each one
# another miss for the next request — so without this the most-viewed titles
# (the ones gated to the background) could stay provisional indefinitely.
# Scans run one at a time here, so this costs at most one OCR slot.
_BG_DETECTION_MAX_WAIT = 30.0


async def _wait_for_idle_detection(deadline: float) -> None:
    loop = asyncio.get_running_loop()
    while (_foreground_detection_count > 0 or _active_poster_renders > 0) and loop.time() < deadline:
        await asyncio.sleep(0.1)


async def _background_text_detection_worker() -> None:
    """Drain vote-gated scans while no foreground scan is queued or running,
    or once one has waited _BG_DETECTION_MAX_WAIT for that."""
    assert _background_detection_queue is not None
    while True:
        item = await _background_detection_queue.get()
        try:
            if get_cached_text_detection(item.cache_key) is not None:
                continue
            deadline = asyncio.get_running_loop().time() + _BG_DETECTION_MAX_WAIT
            await _wait_for_idle_detection(deadline)

            image = await asyncio.get_running_loop().run_in_executor(
                None, _load_detection_image, item.image_cache_key
            )
            if image is None:
                logger.warning(
                    f"Deferred text scan source unavailable for {item.tmdb_id}; "
                    "scan will retry on the next request"
                )
                continue

            # A poster render may have arrived while the image was loading.
            await _wait_for_idle_detection(deadline)

            await asyncio.shield(_start_text_detection(
                item.cache_key,
                image,
                title=item.title,
                source=item.source,
                tmdb_id=item.tmdb_id,
                vote_count=item.vote_count,
                media_type=item.media_type,
                image_path=item.image_path,
                source_key=item.source_key,
                foreground=False,
            ))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                f"Deferred text scan failed for {item.tmdb_id}: {exc}"
            )
        finally:
            _background_detection_keys.discard(item.cache_key)
            _background_detection_queue.task_done()


# Per-key cooldown timestamps (event-loop time). Keyed by the API key string so
# rotation is independent — a rate-limited key stands down while the other serves.
_mdblist_key_cooldown: dict[str, float] = {}
# Index into _cfg.SERVER_MDBLIST_KEYS for the currently active server-side key.
_mdblist_active_key_idx: int = 0

# Process-wide MDBList pacing and burst pause. The daily quota is per key, but
# MDBList also throttles per *IP*: a burst of calls within a few seconds gets
# 503s, then 429 + Retry-After (10 s) for every key on the address. Neither
# belongs to a key — rotating through a burst only spends another refused
# call — so both live here, shared by /poster renders and the cache warmer.
_mdblist_next_slot: float = 0.0        # loop time the next request may start (MDBLIST_MIN_INTERVAL)
_mdblist_ip_pause_until: float = 0.0   # loop time the current burst pause ends
_MDBLIST_BURST_PAUSE_DEFAULT = 10.0    # a burst 429/503 with no Retry-After
_MDBLIST_BURST_PAUSE_MAX     = 120.0   # sanity cap on Retry-After
# A live render waits through a pause this long for a complete, cacheable
# poster; anything longer renders provisionally and lets the client retry.
_MDBLIST_BURST_WAIT_MAX      = 30.0
# Burst pauses one cache-warm cycle tolerates before giving MDBList up for the cycle.
_CACHE_WARM_MAX_BURST_PAUSES = 3


def _mdblist_ip_pause_remaining(now: float | None = None) -> float:
    if now is None:
        now = asyncio.get_running_loop().time()
    return max(0.0, _mdblist_ip_pause_until - now)


async def _mdblist_wait_for_slot() -> None:
    """Hold the caller through any burst pause, then until its paced slot.

    Slots are reserved before sleeping, so concurrent callers (up to
    MDBLIST_CONCURRENCY) line up MDBLIST_MIN_INTERVAL apart rather than all
    waking on the same tick. Call it with the MDBList semaphore held.
    """
    global _mdblist_next_slot
    loop = asyncio.get_running_loop()
    while True:
        now = loop.time()
        pause_left = _mdblist_ip_pause_until - now
        if pause_left > 0:
            await asyncio.sleep(pause_left)
            continue
        interval = _cfg.MDBLIST_MIN_INTERVAL
        if interval <= 0:
            return
        slot = max(now, _mdblist_next_slot)
        _mdblist_next_slot = slot + interval
        if slot > now:
            await asyncio.sleep(slot - now)
            if _mdblist_ip_pause_until > loop.time():
                continue  # a burst landed while we slept — wait that out too
        return


@asynccontextmanager
async def _mdblist_outbound():
    """Held around one outbound MDBList request: the concurrency cap, then pacing."""
    global _mdblist_semaphore
    if _mdblist_semaphore is None:
        _mdblist_semaphore = asyncio.Semaphore(_cfg.MDBLIST_CONCURRENCY)
    async with _mdblist_semaphore:
        await _mdblist_wait_for_slot()
        yield



def _quality_backoff_remaining(now: float | None = None) -> float:
    if now is None:
        now = asyncio.get_running_loop().time()
    return max(0.0, _quality_source_backoff_until.get(active_quality_source(), 0.0) - now)


# A title the quality source failed on its own (TITLE_FAILED): left alone this
# long, while the source keeps answering for every other title.
_QUALITY_TITLE_RETRY = 3600.0
_quality_title_failed: dict[str, float] = {}


def _quality_title_cooling(quality_id: str | None, now: float | None = None) -> bool:
    if quality_id is None or quality_id not in _quality_title_failed:
        return False
    if now is None:
        now = asyncio.get_running_loop().time()
    if now < _quality_title_failed[quality_id]:
        return True
    del _quality_title_failed[quality_id]
    return False


def _record_quality_result(result, quality_id: str | None = None) -> None:
    # QUALITY_PENDING means the source answered and is healthy — it just has no
    # value for this title yet. It is neither a success to reset the failure
    # count on nor a failure to count, so the backoff state is left untouched.
    if result is QUALITY_PENDING:
        return
    if result is TITLE_FAILED:
        # The source answered; only this title is set aside.
        if quality_id is not None:
            now = asyncio.get_running_loop().time()
            if len(_quality_title_failed) >= 10000:
                for k in [k for k, t in _quality_title_failed.items() if t <= now]:
                    del _quality_title_failed[k]
            if len(_quality_title_failed) < 10000:
                _quality_title_failed[quality_id] = now + _QUALITY_TITLE_RETRY
        return
    source = active_quality_source()
    if result is not FETCH_FAILED:
        _quality_source_backoff_until.pop(source, None)
        _quality_source_fail_count.pop(source, None)
        return
    now = asyncio.get_running_loop().time()
    if _quality_source_backoff_until.get(source, 0.0) > now:
        return
    failures = _quality_source_fail_count.get(source, 0) + 1
    _quality_source_fail_count[source] = failures
    delay = min(30.0 * (4 ** (failures - 1)), 1800.0)
    _quality_source_backoff_until[source] = now + delay
    logger.warning(f"Quality source {source} unavailable; backing off for {delay:.0f}s")


def _next_mdblist_server_key(current_key: str, now: float | None = None) -> str | None:
    """Select a healthy configured server key after *current_key*.

    A request-supplied key that is spent hands over to the server's keys too,
    starting at the active one: the user asked for a poster, and one with the
    operator's ratings beats one without any. It takes a configured key to do
    that, so a key-less instance still returns None.
    """
    global _mdblist_active_key_idx
    keys = _cfg.SERVER_MDBLIST_KEYS
    if not keys:
        return None
    if now is None:
        now = asyncio.get_running_loop().time()
    if current_key not in keys:
        for offset in range(len(keys)):
            idx = (_mdblist_active_key_idx + offset) % len(keys)
            if now >= _mdblist_key_cooldown.get(keys[idx], 0.0):
                _mdblist_active_key_idx = idx
                return keys[idx]
        return None
    start = keys.index(current_key)
    for offset in range(1, len(keys)):
        idx = (start + offset) % len(keys)
        candidate = keys[idx]
        if now >= _mdblist_key_cooldown.get(candidate, 0.0):
            _mdblist_active_key_idx = idx
            return candidate
    return None


def _mdblist_server_key_number(key: str | None) -> int | None:
    if not key:
        return None
    for idx, candidate in enumerate(_cfg.SERVER_MDBLIST_KEYS):
        if candidate == key:
            return idx + 1
    return None


def _mdblist_server_key_label(key: str | None) -> str:
    number = _mdblist_server_key_number(key)
    if number is None:
        return "request-supplied key"
    return f"configured key #{number}"


def _mark_mdblist_rate_limit(
    canonical_id: str | None, key: str, result
) -> tuple[float, str | None]:
    """Record a _RateLimited result; returns (seconds to wait, fallback key).

    MDBList throttles two ways and they need opposite handling:

    * Quota 429 (``result.quota_exhausted``): the key is spent for the day and
      carries no Retry-After, only X-RateLimit-Reset. Retrying hourly until
      then just burns log lines, so the key sleeps until the reset (capped at
      a day in case the header is nonsense) and a configured sibling takes
      over meanwhile. A spent request-supplied key is replaced by a
      configured key the same way.
    * Burst 429 or 503: per-IP, a few seconds long (Retry-After: 10 when
      given). Every key on the address is refused for the same window, so
      the process as a whole pauses (_mdblist_ip_pause_until) and no key is
      cooled down or rotated — the fallback is always None. Nothing is
      recorded against the title either; it is retried as soon as the pause
      lifts.

    *canonical_id* is None for a refusal that wasn't about one title (a bulk
    request): the key's cooldown is recorded, and no per-title backoff.
    """
    global _mdblist_ip_pause_until
    now = asyncio.get_running_loop().time()
    if not getattr(result, "quota_exhausted", False):
        pause = float(result.retry_after) if result.retry_after else _MDBLIST_BURST_PAUSE_DEFAULT
        pause = min(max(pause, 1.0), _MDBLIST_BURST_PAUSE_MAX)
        _mdblist_ip_pause_until = max(_mdblist_ip_pause_until, now + pause)
        return pause, None
    reset_at = result.reset_at
    if result.retry_after:
        backoff_secs = min(float(result.retry_after), 3600.0)
    else:
        backoff_secs = min(max(float(reset_at) - time.time(), 60.0), 86400.0)
    _mdblist_key_cooldown[key] = now + backoff_secs
    if canonical_id:
        _rating_backoff[_rating_retry_key(canonical_id, key)] = now + backoff_secs
    return backoff_secs, _next_mdblist_server_key(key, now)


def _warm_mdblist_key_with_quota(current_key: str, now: float, reserve: int) -> str | None:
    """
    Pick a configured key the cache warmer may still spend: not cooling down,
    and with unknown or above-reserve daily quota. Tries *current_key* first,
    then its siblings in order.

    Deliberately does not touch _mdblist_active_key_idx: a key at the reserve
    floor is fine for live requests (that is what the reserve is for), so the
    warmer moving on to a sibling must not drag live traffic along with it.
    """
    keys = _cfg.SERVER_MDBLIST_KEYS
    if current_key not in keys:
        return current_key if now >= _mdblist_key_cooldown.get(current_key, 0.0) else None
    start = keys.index(current_key)
    for offset in range(len(keys)):
        candidate = keys[(start + offset) % len(keys)]
        if now < _mdblist_key_cooldown.get(candidate, 0.0):
            continue
        remaining = mdblist_quota_remaining(candidate)
        if remaining is not None and remaining <= reserve:
            continue
        return candidate
    return None


async def _background_quality_fetch(
    quality_id: str,
    media_type: str,
    season: int,
    episode: int,
    release_date: str | None,
) -> None:
    """Fetch quality tokens from the configured quality source and cache them.  Never raises."""
    global _quality_bg_semaphore
    if _quality_bg_semaphore is None:
        _quality_bg_semaphore = asyncio.Semaphore(_cfg.QUALITY_BG_CONCURRENCY)
    try:
        async with _quality_bg_semaphore:
            if _HTTP_CLIENT is None:
                return
            remaining = _quality_backoff_remaining()
            if remaining > 0:
                logger.debug(
                    f"Quality fetch skipped for {quality_id}; source cooldown has {remaining:.0f}s remaining"
                )
                return
            result = await _with_retry(
                fetch_quality,
                _HTTP_CLIENT, quality_id, media_type, season, episode, release_date,
            )
            _record_quality_result(result, quality_id)
            if result is QUALITY_PENDING:
                # QualiCache is collecting in the background; the next request
                # for this title picks up the value once it lands.
                logger.info(f"Background quality fetch pending for {quality_id}")
            elif isinstance(result, list):
                logger.info(f"Background quality fetch complete for {quality_id}")
    except Exception as exc:
        _record_quality_result(FETCH_FAILED)
        logger.warning(f"Background quality fetch failed for {quality_id}: {exc}")
    finally:
        _quality_bg_inflight.discard(quality_id)

# Local imports
from age_badge import draw_quality_age_badge, draw_quality_corner_bookmark, draw_tier_bar, _score_points
from landscape import build_landscape
import fonts
import pxscale
from pxscale import px, pxi, pxr, pxri, fixed, fixedi
from awards import dominant_frost_rgb, _frosted_tint
from awards import FETCH_FAILED, _RateLimited, draw_award_badge, draw_award_sash, parse_mdblist_awards, reconcile_cached_awards
from awards import _SIDE_MARGIN as awards_side_margin, side_chip_band, _notch_heights as notch_heights
import certifications
import custom_ratings
import graphic_badges
import rating_badges
import trending_rank
import trending_lists
import trending_names
import top10_charts
import param_aliases
import awards as _awards_mod
if not _awards_mod._HAS_SKIA:
    # Still correct, just ~3x slower per sash — worth saying once, since the
    # usual cause is an image missing the libEGL/libGL stubs (see dockerfile).
    logger.warning("skia unavailable — diagonal sashes use the slower PIL fallback")
from festivals import match_festival_keyword
from i18n import (has_language, load_languages, native_digits, translate_genre, translate_sash,
                  upper_label, visual)
from cache import (
    STALE_NEXT_EPISODE_RETRY,
    get_cached_tvdb_json,
    get_cached_trending_snapshot_entry,
    pop_trending_turnover_replay,
    get_cached_trending_details,
    prune_trending_choices,
    requested_trending_lists,
    next_trending_fetch_at,
    get_cached_movie_release_info,
    get_cached_quality,
    get_cached_rating,
    get_cached_final_poster_entry,
    get_cached_final_poster_l1,
    get_cached_final_poster_render_meta,
    get_cached_final_poster_render_meta_l1,
    get_cached_face_boxes,
    set_cached_face_boxes,
    set_cached_final_poster,
    delete_cached_final_poster,
    get_cached_tmdb_poster,
    get_cached_tmdb_metadata,
    get_cached_text_detection,
    set_cached_text_detection,
    init_db,
    is_digital_release,
    set_cached_rating,
    delete_cached_tmdb_metadata,
    prune_caches,
    release_status_ttl_seconds,
    get_cache_stats,
    get_app_state,
    set_app_state,
    get_db,
)
from digital_release import digital_release_poll_loop
import imdb_dataset
import anime_ids
import anime_resolve
import anime_search
import anime_season
import watchlist
import box_office
import admin as _admin
from imdb_dataset import imdb_dataset_refresh_loop
import config as _cfg
import log_store
log_store.install(_cfg.LOG_DIR, _cfg.LOG_VIEWER_MAX_MB, _TruncateUrlFilter._redact)
import discovery
import i18n
from discovery import (
    ALL_PRIORITY_SLOTS,
    RELEASE_STATUS_SLOTS,
    DiscoveryMeta,
    extract_discovery_meta,
    TRENDING_SLOTS,
    pick_sash,
    shown_trending_rank,
    tv_release_facts,
    tvdb_revival,
)
from quality import (
    QUALITY_PENDING,
    QUALITY_SOURCES,
    TITLE_FAILED,
    BadgeItem,
    active_quality_source,
    fetch_quality,
    get_resized_badge,
    parse_quality,
    quality_source_configured,
    render_badges_left,
)
from ratings import (
    CustomScorePalette,
    MDBLIST_QUOTA,
    calculate_weighted_score,
    bar_fill_color,
    draw_frosted_bar,
    draw_score_bar,
    frosted_score_colors,
    SCORE_COLOR_FROSTED,
    fetch_rating,
    fetch_ratings_bulk,
    is_anime_rated,
    mdblist_bulk_available,
    MDBLIST_BULK_MAX_IDS,
    mdblist_quota_remaining,
    mdblist_release_dates,
    mdblist_tv_horror,
    parse_custom_score_palette,
    refresh_mdblist_quota_from_account,
    score_color_for_mode,
    _draw_solid_pip,
    _score_color,
    _score_color_alt,
    _score_color_metal,
)
from tmdb import composite_logo, logo_drop_shadow, paste_measured, LOGO_SHADOW_CHOICES, logo_centre_y, fetch_logo, image_language_order, fetch_poster_metadata, fetch_poster_image, fetch_backdrop_image, fetch_landscape_image, fetch_landscape_crop, fetch_trending_rank_entry, fetch_anime_trending_rank_entry, _expire_overlapping_lists, trending_kind, anime_split, ANIME_ENDPOINTS, ensure_trending_snapshot, fetch_trending_candidates, fetch_popular_candidates, fetch_supplemental_candidates, fetch_catalog_candidates, fetch_release_status, fetch_upcoming_movie_release, fetch_following_episode_date, fetch_recent_movie_digital_release_date, svg_logo_supported, tmdb_metadata_cache_key, _CROP_VERSION, _fetch_metahub_logo, LOGO_ABS_MAX_H, parse_logo_priority, logo_priority_sources, logo_priority_uses_custom, logo_priority_draws_text, logo_priority_falls_back_to_art, split_logo_priority_at_art, resolve_imdb_to_tmdb, resolve_tmdb_to_imdb, resolve_tvdb_to_tmdb, IdResolveError, TmdbIdGone, tmdb_bearer_auth, tmdb_key_rejected, mark_tmdb_id_gone, tmdb_id_gone, forget_imdb_mapping_to, poster_image_cache_key, backdrop_image_cache_key, trending_source_url, _compute_movie_status_from_dates, _parse_tmdb_date, fetch_badge_facts, fetch_network_logo_path, poster_canvas, set_poster_canvas, POSTER_WIDTHS, fetch_logo_image, fetch_original_art_bytes, tmdb_original_art_url, logo_language_steps, logo_step_available, _image_matches_language, sanitise_source_url, fetch_cropped_art, landscape_canvas, set_landscape_canvas
# How long a poster rendered while its trending list was unreadable is kept:
# the same as that list's retry cooldown.
from tmdb import _TRENDING_SOURCE_RETRY_SECS as _TRENDING_UNREAD_TTL
from tmdb import trending_source_signature

import tvdb
import anime
import art_overrides
import award_lists
from mdblist_batch import RatingBatcher

# Supported landscape canvas widths (16:9).
# Default is 1000 (1000x563); larger widths opt in via MAX_LANDSCAPE_RESOLUTION.
LANDSCAPE_WIDTHS = (1000, 1280, 1500, 1920, 2560, 3000, 3840)
# Supported /backdrop widths (16:9 / source aspect ratio, never upscaled).
BACKDROP_WIDTHS = (1280, 1920, 2560, 3840)

# Live renders that miss the rating cache within the batch window of each
# other, on the same route, type and key, share one bulk request
# (mdblist_batch.py).  The window is what a lone cold poster waits before its
# rating call goes out, so it follows the key's daily quota: a key spending
# well under what it has left for the day can afford more, smaller requests
# and waits less; one that would run short at its current rate (or hasn't
# been seen yet) keeps the full window, which saves the most requests.
# Pacing against the per-IP burst limit is the gate's job either way.
_MDBLIST_BATCH_WINDOW_MAX = 0.1
_MDBLIST_BATCH_WINDOWS = ((3.0, 0.01), (1.5, 0.04))   # (headroom at least, window)


def _mdblist_batch_window(key: str, now: float | None = None) -> float:
    """Seconds a new batch for *key* waits for company before it is sent."""
    quota = MDBLIST_QUOTA.get(key)
    if now is None:
        now = time.time()
    if (quota is None or not quota.limit or quota.remaining is None
            or quota.reset_at is None or not quota.is_current(now)):
        return _MDBLIST_BATCH_WINDOW_MAX
    # Headroom: what is left over what today's rate so far would spend by the
    # reset.  The first hour counts as an hour, so a few early calls don't
    # project a runaway rate.
    day_left = min(1.0, max(0.0, quota.reset_at - now) / 86400)
    elapsed = max(1 / 24, 1.0 - day_left)
    used = max(0, quota.limit - quota.remaining)
    projected = used / elapsed * day_left
    headroom = float("inf") if projected <= 0 else quota.remaining / projected
    for at_least, window in _MDBLIST_BATCH_WINDOWS:
        if headroom >= at_least:
            return window
    return _MDBLIST_BATCH_WINDOW_MAX


_mdblist_batcher = RatingBatcher(
    single=lambda *a, **kw: fetch_rating(*a, **kw),
    bulk=lambda *a, **kw: fetch_ratings_bulk(*a, **kw),
    bulk_available=lambda: mdblist_bulk_available(),
    gate=_mdblist_outbound,
    window=_mdblist_batch_window,
    max_ids=MDBLIST_BULK_MAX_IDS,
)
import reports
import presets
import custom_fonts
import fanart
import cinemeta

# ---------------------------------------------------------------------------
# Persistent HTTP client
# ---------------------------------------------------------------------------
# One client for the lifetime of the process. httpx keeps TCP connections
# alive in its connection pool, so repeated requests to the same host
# (TMDB, MDblist, AIOStreams) reuse the existing socket rather than paying
# TLS + TCP handshake overhead on every poster request.
#
# Timeouts are split:
#   connect=5s  — fail fast when a host is unreachable
#   read=12s    — allow slow responses from external APIs
#   pool=10s    — don't block forever waiting for a pool slot, but do wait:
#                 a request that queues a few seconds behind a burst still
#                 renders, one that gives up is a 504 the client may cache
#
# The pool is sized from POSTER_RENDER_CONCURRENCY so an operator who raises
# the render cap doesn't silently reintroduce pool exhaustion: each render
# fans out to ~4 upstream calls at its peak, and the background loops
# (quality fetches, TVDB, trending, warm cycles) share the same pool.

_HTTP_CLIENT: httpx.AsyncClient | None = None

# Peak concurrent upstream calls per render (art + logo + rating + trending).
_HTTP_CALLS_PER_RENDER = 4
_HTTP_POOL_MIN_CONNECTIONS = 40
# Connections left for the loops that don't go through /poster: TVDB, trending,
# digital-release sync, the IMDb dataset refresh.
_HTTP_POOL_BACKGROUND_HEADROOM = 8


def _http_pool_size(render_concurrency: int) -> int:
    return max(
        _HTTP_POOL_MIN_CONNECTIONS,
        render_concurrency * _HTTP_CALLS_PER_RENDER
        + _cfg.QUALITY_BG_CONCURRENCY
        + _HTTP_POOL_BACKGROUND_HEADROOM,
    )


def _make_http_client() -> httpx.AsyncClient:
    _max_connections = _http_pool_size(_cfg.POSTER_RENDER_CONCURRENCY)
    return httpx.AsyncClient(
        timeout=httpx.Timeout(connect=5.0, read=12.0, write=5.0, pool=10.0),
        limits=httpx.Limits(
            max_connections=_max_connections,
            max_keepalive_connections=max(20, _max_connections // 2),
            keepalive_expiry=30,
        ),
        # No Accept-Encoding: httpx's default (gzip, deflate) applies, which
        # TMDB and MDBList honour on their JSON.  Image hosts serve images
        # uncompressed either way.
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        },
        http2=False,   # most poster APIs don't support h2; skip the negotiation
        event_hooks={"request": [tmdb_bearer_auth]},
    )


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------

def _configurator_key_ok(supplied: str | None) -> bool:
    """The access gate for the configurator page and the endpoints only it
    calls.  Waived when the operator protects the configurator with its own
    login (CONFIGURATOR_EXTERNAL_AUTH); /poster and the addons keep _key_ok."""
    return _cfg.CONFIGURATOR_EXTERNAL_AUTH or _key_ok(supplied)


_request_client_ip: ContextVar["str | None"] = ContextVar("_request_client_ip", default=None)
# Below this an ACCESS_KEY could be guessed online, so wrong guesses are
# counted per address and a run of them locks the address out (the admin
# dashboard's counters).  A longer key isn't worth guessing, and throttling
# it anyway would let clients with a stale key, all behind one reverse-proxy
# address, lock every other client out with them.
_ACCESS_KEY_MIN_LEN = 12


def _key_ok(supplied: str | None) -> bool:
    """Whether *supplied* passes the instance access gate (always, when no
    ACCESS_KEY is set).  Compared as bytes: compare_digest on str raises for
    non-ASCII input, which turned a probe into a 500."""
    if not _cfg.ACCESS_KEY:
        return True
    ip = _request_client_ip.get()
    throttled = ip is not None and len(_cfg.ACCESS_KEY) < _ACCESS_KEY_MIN_LEN
    if throttled and _admin._locked(ip):
        raise HTTPException(status_code=429, detail="Too many failed attempts; try again later",
                            headers={"Retry-After": str(int(_admin._LOCKOUT_SECS))})
    ok = bool(supplied) and hmac.compare_digest(
        supplied.encode("utf-8"), _cfg.ACCESS_KEY.encode("utf-8")
    )
    if not ok and supplied and throttled:
        _admin._record_failure(ip, "Access key")
    return ok


_TMDB_ID_RE  = re.compile(r'^[0-9]{1,10}\Z')
_IMDB_ID_RE  = re.compile(r'^tt[0-9]{1,10}\Z')
_VALID_TYPES = frozenset({"movie", "tv", "series"})


def _check_tmdb_id(val: str) -> None:
    if not _TMDB_ID_RE.match(val):
        raise HTTPException(status_code=400, detail="Invalid tmdb_id")


def _check_imdb_id(val: str) -> None:
    if not _IMDB_ID_RE.match(val):
        raise HTTPException(status_code=400, detail="Invalid imdb_id")


def _normalise_optional_id(raw: str | None, name: str) -> str:
    """Trim an optional id param, reading an unsubstituted placeholder as absent.

    A template pasted into a metadata provider arrives with the placeholder
    still in it when that provider has no id for the title — AIOMetadata's
    optional "{name?}" form is left verbatim by older builds, and some addons
    reject the "?" syntax outright so operators write the plain form. Either way
    the value is "no id", not a malformed one, and 400ing it would take down
    every poster served through that template.

    Deliberately narrow: only this parameter's own two literals. Accepting any
    brace-wrapped value would silently swallow genuine typos.
    """
    value = (raw or "").strip()
    if value in ("{" + name + "}", "{" + name + "?}"):
        return ""
    return value


# What Nuvio's "{shape}" placeholder substitutes, mapped onto our two layouts.
# Its resolver fills the placeholder from the shape the catalogue asked for —
# "poster", "landscape" or "square" — so a client that sends shape={shape} is
# asking in its own vocabulary, not ours.  "poster" already rendered correctly
# by accident (an unrecognised value fell through to the portrait default);
# naming it here makes that deliberate and, more usefully, lets the composite
# cache key collapse it onto the same entry as a URL with no shape at all.
_SHAPE_ALIASES = {
    "portrait":  "portrait",
    "poster":    "portrait",   # Nuvio's word for the 2:3 slot
    "landscape": "landscape",
}


def _normalise_shape(raw: str | None) -> str:
    """Canonicalise the ``shape`` parameter, or raise for one we cannot render.

    ``square`` and ``backdrop`` have to be refused rather than coerced.
    Nuvio only asks for it when a Stremio addon declares ``posterShape:
    "square"`` on a catalogue item, and only once the pattern contains
    ``{shape}`` — without the placeholder it leaves those items alone. We have
    no square renderer, so coercing it would push a 2:3 poster into a 1:1 tile
    and squash it. An error instead hands the item back to Nuvio's fallback
    interceptor, which restores the addon's own square art: the shapes we do
    serve are replaced, the one we don't is left as it was. ``backdrop`` is
    refused for the same reason: coercing it to portrait would answer a
    backdrop slot with a valid 2:3 poster in the wrong format.

    Everything else stays lenient and lands on portrait, including an
    unsubstituted "{shape}" from a build that does not know the placeholder —
    same reading as _normalise_optional_id gives a literal id.
    """
    value = (raw or "").strip().lower()
    if not value or value in ("{shape}", "{shape?}"):
        return "portrait"
    if value in ("square", "backdrop"):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported shape: PostersPlus renders portrait and landscape, not {value}.",
        )
    return _SHAPE_ALIASES.get(value, "portrait")


def _canonical_rating_id(imdb_id: str, anime_key: str, tmdb_id: str) -> str:
    """The immutable cache/coalescing identity for a request.

    Chosen once, before any metadata is fetched, and never revised: it keys the
    rating cache read, the rating cache write, the coalescing map and the
    back-off tables, so a value that changed mid-request would read one row and
    write another — turning every subsequent request for that title into a fresh
    MDBList call, permanently.

    An IMDb id discovered later from TMDB metadata therefore never lands here.
    See _quality_identity() for the identity that may use it.

    The "tmdb:" form can't collide with a bare TMDB id or a tt-prefixed IMDb id,
    and matches the namespacing the anime path already stores in these columns —
    so no migration is needed.

    An anime request with a real TMDB id but no IMDb id takes the "tmdb:" form
    too, so it shares MDBList's row with a plain TMDB-id request for the same
    show; only one with neither falls back to the anime key.  (On the anime
    path *tmdb_id* is the anime key itself when there is no TMDB id.)
    """
    if imdb_id:
        return imdb_id
    if tmdb_id and _TMDB_ID_RE.match(tmdb_id):
        return f"tmdb:{tmdb_id}"
    return anime_key or f"tmdb:{tmdb_id}"


def _merge_imdb_dataset_rating(
    ratings_dict, effective_imdb_id: str | None, rcfg: "RequestConfig"
):
    """Supply the "imdb" entry in *ratings_dict* from the local IMDb dataset.

    Three modes, per rcfg.imdb_rating_source:

      "mdblist"  (default) — no-op. The IMDb weight comes from MDBList like
                             every other source.
      "dataset"            — always override. MDBList is not consulted for
                             this one source at all, so the weight works
                             with no MDBList key configured.
      "fallback"           — backfill only. MDBList's answer wins whenever
                             it has one; the dataset fills the gap when it
                             does not.

    "fallback" is the mode that pays off for operators who do use MDBList,
    and it covers two distinct gaps with one rule. A hard gap: MDBList was
    rate-limited, timed out, or every configured key is cooling down, so
    the failure path arrives here with an empty dict. And a soft gap:
    MDBList answered fine but carried no IMDb score for this title, or
    carried one that RATING_MIN_VOTES filtered out. Both look identical
    from here — "imdb" is absent — so both are covered by testing for its
    absence rather than by inspecting how the fetch went.

    Note the deliberate asymmetry with fallback_to_imdb, which is a
    *scoring* fallback: it fires when no weighted source scored at all and
    reaches for whatever "imdb" value is present. This one fires earlier,
    at the point the ratings are assembled, and is what puts a value there
    for it to find. The two compose: dataset backfill, then weighting,
    then fallback_to_imdb if the weights still produced nothing.

    In every no-op case the existing MDBList behaviour is left exactly as
    it was — this only ever adds or replaces the single "imdb" key, and
    only when it has something to put there.
    """
    if not isinstance(ratings_dict, dict):
        return ratings_dict
    mode = rcfg.imdb_rating_source
    if mode not in ("dataset", "fallback"):
        return ratings_dict
    if mode == "fallback" and ratings_dict.get("imdb") is not None:
        return ratings_dict
    if not effective_imdb_id:
        return ratings_dict
    value = imdb_dataset.get_rating(effective_imdb_id)
    if value is None:
        return ratings_dict
    return {**ratings_dict, "imdb": value}


_ANIME_FILL_SOURCES = ("anilist", "kitsu")
# What _fill_anime_scores can supply: the two above, and MyAnimeList through
# Jikan where MDBList's (the show's first season) isn't the title's own.
_ANIME_SCORE_SOURCES = _ANIME_FILL_SOURCES + ("myanimelist",)



def _shows_rating_badges(rcfg: "RequestConfig") -> bool:
    """Whether this render draws rating badges at all: portrait in the modes
    that have room for them, landscape when it asks (landscape_rating_badges).
    A landscape URL carries no rating_display_mode, so portrait's test would
    read the default and say no."""
    if not rcfg.rating_badges or rcfg.hide_rating:
        return False
    if rcfg.shape == "landscape":
        return rcfg.landscape_rating_badges
    return rcfg.rating_display_mode in (2, 3, 4)


def _shows_rating_score(rcfg: "RequestConfig") -> bool:
    """Whether this render draws the weighted score (or may fall back to it)."""
    if rcfg.hide_rating:
        return False
    return rcfg.shape == "landscape" or rcfg.rating_display_mode != 0


def _anime_sources_wanted(rcfg: "RequestConfig", weight_sets) -> set[str]:
    """The AniList / Kitsu / MyAnimeList scores this request has a use for: a
    badge that shows one, or a weight set that counts one.  Nothing else
    fetches them."""
    wanted: set[str] = set()
    if _shows_rating_badges(rcfg):
        wanted |= set(rcfg.rating_badges.split(",")) & set(_ANIME_SCORE_SOURCES)
    for weights in weight_sets:
        wanted |= {s for s in _ANIME_SCORE_SOURCES if (weights or {}).get(s, 0) > 0}
    return wanted


async def _fill_anime_scores(client, ratings_dict, wanted, *, media_type: str,
                             tmdb_id: str | None, imdb_id: str | None,
                             own: "tuple[str, int] | None" = None,
                             later_season: bool = False,
                             own_mal_id: int | None = None):
    """Add the AniList, Kitsu and MyAnimeList scores *wanted* that
    *ratings_dict* lacks.

    MDBList carries only MyAnimeList for anime, and a request by anime id
    brings only its own site's score, so without this a title shows AniList
    or Kitsu only when asked for by that site's id.  Each comes from the
    entry itself where there is one, else from the show's first season:

    * An anime-id request (*own*) takes the other site's score from its own
      entry's sibling, and MyAnimeList's from Jikan by the entry's MAL id.
    * The TMDB / IMDb id names the whole show, whose first season is what
      anime_ids.reverse_lookup (or, for a show the mapping lacks yet,
      anime_resolve.reverse) gives.  That is the title for a TMDB-id request
      and the fallback for a later season (*later_season*) whose own entry
      has no score yet: a new season's Kitsu score waits for enough ratings.
    * MyAnimeList: MDBList's score is the first season's, so it stands for
      everything but a later season, which asks Jikan for its own and keeps
      MDBList's when Jikan has none.  With no MDBList score at all (no IMDb
      or TMDB id to ask by), Jikan is asked for the entry's or the show's.

    Merged per request, like the other extras, never into the rating row.

    Returns (ratings, pending): pending when a fetch failed for a reason
    other than the site having no such entry, so the render isn't kept.
    """
    if not isinstance(ratings_dict, dict):
        return ratings_dict, False
    out, pending = dict(ratings_dict), False

    def siblings(ids: dict) -> dict:
        # The list pairs Kitsu and AniList entries on their MAL rows.
        ids = dict(ids)
        if "anilist" in ids and "kitsu" not in ids:
            k = anime_ids.kitsu_for_anilist(ids["anilist"])
            if k is not None:
                ids["kitsu"] = k
        if "kitsu" in ids and "anilist" not in ids:
            a = min(anime_ids.anilist_for_kitsu(ids["kitsu"]), default=None)
            if a is not None:
                ids["anilist"] = a
        return ids

    season_ids = siblings({own[0]: own[1]}) if own is not None and own[0] in _ANIME_FILL_SOURCES else {}
    # For a first season the show's entry is the same one, and covers a
    # sibling the list doesn't pair with the requested id.
    show_ids = siblings(anime_ids.reverse_lookup(media_type, tmdb_id, imdb_id)
                        or anime_resolve.reverse(media_type, tmdb_id))

    async def provider_score(ns: str, aid: int):
        nonlocal pending
        try:
            result = await anime.fetch_anime_metadata(client, ns, aid)
        except Exception as exc:                       # never fail the render over a badge
            logger.warning(f"Anime score fill failed for {ns}:{aid}: {exc}")
            result = None
        if isinstance(result, tuple):
            return result[7] or {}
        # None is also what a genuine miss returns, and that one is
        # negative-cached; without the marker it was a blip or a throttle.
        if not anime.known_miss(ns, aid):
            pending = True
        return None

    # AniList / Kitsu: the entry's own, then the show's first season's.
    fill = [ns for ns in _ANIME_FILL_SOURCES if ns in wanted and ns not in out]
    season_meta: dict = {}

    async def score_for(ns: str):
        for ids in (season_ids, show_ids):
            aid = ids.get(ns)
            if aid is None:
                continue
            meta = await provider_score(ns, aid)
            if meta is None:
                continue
            if ids is season_ids:
                season_meta[ns] = meta
            if meta.get("anime_score") is not None:
                return ns, meta["anime_score"]
        return ns, None

    for ns, score in await asyncio.gather(*(score_for(ns) for ns in fill)):
        if score is not None:
            out[ns] = score

    # MyAnimeList through Jikan, where MDBList's isn't the title's own.
    if "myanimelist" in wanted and anime.jikan_enabled() and (
            later_season or "myanimelist" not in out):
        mal_ids: list[int] = []
        if own is not None:
            mal_ids.append(own_mal_id or next(
                (m for m in (anime_ids.mal_for(ns, aid) for ns, aid in season_ids.items()) if m), None)
                or (season_meta.get("anilist") or {}).get("anime_mal_id"))
        if "myanimelist" not in out:
            mal_ids.append(next(
                (m for m in (anime_ids.mal_for(ns, aid) for ns, aid in show_ids.items()) if m), None))
        for mal_id in dict.fromkeys(m for m in mal_ids if m):
            score, answered = await anime.fetch_mal_score(client, int(mal_id))
            if not answered:
                pending = True
                break
            if score is not None:
                out["myanimelist"] = score
                break
    return out, pending


def _mdblist_row_ratings(ratings_dict):
    """A rating row's scores as MDBList gives them.  MDBList never returns an
    AniList or Kitsu score; a row carrying one had a request's anime provider
    score written into it (see get_poster), so it is dropped here."""
    if not isinstance(ratings_dict, dict):
        return ratings_dict
    return {k: v for k, v in ratings_dict.items() if k not in ("anilist", "kitsu")}


def _ratings_base(ratings_dict):
    """Normalise "MDBList was never asked" to an empty dict.

    An instance with no MDBList key and no cached rating row resolves its
    rating tuple from cached_ratings_dict, which is None rather than {}.
    That is precisely the configuration the dataset / direct-TMDB sources
    exist to serve, so it has to reach the merge helpers as a dict —
    otherwise they are skipped, no MDBList-free source is ever consulted,
    and the score is left as None (which the debug JSON then fails to
    int()).

    Anything that is already a dict, and any non-None sentinel such as the
    "N/A" string, is passed through untouched: those are real answers, not
    an absence of one.
    """
    return {} if ratings_dict is None else ratings_dict


def _merge_direct_tmdb_rating(ratings_dict, tmdb_data: dict, rcfg: "RequestConfig"):
    """Supply the "tmdb" entry in *ratings_dict* from TMDB's own vote_average.

    Same three modes as _merge_imdb_dataset_rating, per
    rcfg.tmdb_rating_source: "mdblist" (default, no-op), "direct" (always
    override), "fallback" (backfill only when MDBList has no "tmdb" value,
    whether because the fetch failed or because it simply carried none).
    See that function for why absence is the right thing to test.

    "fallback" is close to free here in a way it is not for the IMDb
    dataset: there is no download, no table and no readiness window, so an
    MDBList outage is covered for this source on an instance that has
    opted into nothing else.

    Unlike the IMDb dataset, this costs nothing extra: vote_average rides
    along in the same TMDB details call already made for genre, year and
    credits, so this is a pure re-use of data already in hand — no schedule,
    no local storage, no separate opt-in infrastructure. It works with no
    MDBList key configured at all, same rationale as the IMDb dataset source.

    SCORE_NORMALISERS["tmdb"] is the identity function because MDBList's own
    "tmdb" source is already expressed on a 0-100 scale; TMDB's API reports
    vote_average on a 0-10 scale, so it is rescaled here to match.

    RATING_MIN_VOTES applies here exactly as it does to every MDBList-sourced
    rating (see ratings.fetch_mdblist_data), including MDBList's own "tmdb".
    Without it this path would be the one rating source in the app with no
    vote floor, and a single 10/10 vote on an obscure title would render a
    score of 100.
    """
    if not isinstance(ratings_dict, dict):
        return ratings_dict
    mode = rcfg.tmdb_rating_source
    if mode not in ("direct", "fallback"):
        return ratings_dict
    if mode == "fallback" and ratings_dict.get("tmdb") is not None:
        return ratings_dict
    vote_average = tmdb_data.get("vote_average") if tmdb_data else None
    if vote_average is None:
        return ratings_dict
    try:
        vote_average = float(vote_average)
    except (TypeError, ValueError):
        return ratings_dict
    if vote_average <= 0:
        return ratings_dict
    vote_count = tmdb_data.get("vote_count")
    try:
        vote_count = int(vote_count) if vote_count is not None else None
    except (TypeError, ValueError):
        vote_count = None
    if vote_count is not None and vote_count < _cfg.RATING_MIN_VOTES:
        logger.info(
            f"Skipping direct TMDB rating: vote_count={vote_count} < "
            f"{_cfg.RATING_MIN_VOTES}"
        )
        return ratings_dict
    return {**ratings_dict, "tmdb": vote_average * 10}


def _quality_identity(
    imdb_id: str, anime_key: str, effective_imdb_id: str | None
) -> str | None:
    """The id sent to the configured quality source, or None to skip the lookup.

    Unlike the rating identity this is an *upstream* identity — Torrentio, Comet,
    AIOStreams and QualiCache have to recognise it — so it is resolved after
    metadata, and may use an IMDb id that only TMDB knew about.

    Precedence is load-bearing. The anime-native id outranks a TMDB-discovered
    IMDb id because it is what Stremio itself sends those addons for anime, and
    because promoting the tt id would orphan every quality row already cached
    under "kitsu:…". A title with no IMDb id at all yields None: there is no
    accepted "tmdb:<id>" stream id for the ordinary sources, so the lookup is
    skipped rather than issued in a form nothing answers.
    """
    return imdb_id or anime_key or effective_imdb_id or None


def _check_type(val: str) -> None:
    if val not in _VALID_TYPES:
        raise HTTPException(status_code=400, detail="Invalid type")


async def _anime_or_tmdb_rank(client: httpx.AsyncClient, keys: list[str], tmdb_id: str | None,
                              tmdb_key: str, media_type: str,
                              lists: "trending_lists.TrendingLists | None" = None,
                              ) -> "tuple[int | None, float | None]":
    """An anime poster's rank: its place on the anime list, else (for a title
    the TMDB lists keep, such as Chinese animation) its TMDB rank.  The
    expiry is the anime list's unless the TMDB rank is the one shown."""
    rank, expires_at = await fetch_anime_trending_rank_entry(client, keys, tmdb_key,
                                                             film=media_type == "movie", lists=lists)
    if rank is None and tmdb_id:
        t_rank, t_expires = await fetch_trending_rank_entry(client, tmdb_id, tmdb_key, media_type, lists)
        if t_rank is not None:
            return t_rank, t_expires
        # Unranked on both: kept until the sooner list changes.  An anime list
        # that couldn't be read stays None, so the render is kept only for the
        # retry cooldown and the rank it may be missing turns up soon.
        if expires_at is not None and t_expires is not None:
            expires_at = min(expires_at, t_expires)
    return rank, expires_at


def _anime_trending_keys(namespace: str | None, anime_id: int | None, media_type: str,
                         tmdb_id: str, imdb_id: str, has_tmdb_id: bool) -> list[str]:
    """The ids an anime poster's rank is looked up by on the anime lists, or
    [] for a title that isn't anime (it ranks on TMDB's lists).

    An AniList or Kitsu id (a MyAnimeList id arrives as one of those) names
    one entry, a season on both sites, so it is ranked as that entry alone.
    A TMDB or IMDb id names the whole show, whose seasons AniList ranks
    apart, so any of them counts.  The TMDB id goes along too, for an anime
    list from a custom source, which ranks by it."""
    keys: list[int] = []
    if namespace == "anilist" and anime_id is not None:
        keys = [anime_id]
    elif namespace == "kitsu" and anime_id is not None:
        keys = anime_ids.anilist_for_kitsu(anime_id)
    else:
        keys = anime_ids.anilist_for_title(media_type, tmdb_id if has_tmdb_id else None,
                                           imdb_id or None)
    if namespace is None and not keys and not (
            # Mapped through Kitsu alone: still anime, and so off TMDB's lists.
            has_tmdb_id and anime_ids.reverse_lookup(media_type, tmdb_id, imdb_id or None)):
        return []                                   # not anime
    out = [anime.namespaced_id("anilist", k) for k in keys]
    if has_tmdb_id:
        out.append(str(tmdb_id))
    return out


def _resolve_anime_request(
    anilist_id: str, kitsu_id: str, stremio_id: str = "", mal_id: str = ""
) -> "tuple[str | None, int | None]":
    """Select the anime provider for this request, or (None, None) for the
    ordinary TMDB path.

    *stremio_id* is the preferred input: it carries the raw Stremio meta id
    ("kitsu:7442", "tt0903747", "tmdb:1396"), so a client can send it with a
    plain, always-populated placeholder and never needs the optional "{name?}"
    syntax that some addons reject. Non-anime ids simply yield the TMDB path.

    The per-namespace params remain accepted so URLs generated before this
    existed keep working.

    A malformed per-namespace id raises 400 rather than falling through to the
    TMDB path, where it would surface as a confusing "Invalid tmdb_id".  AniList
    wins when both are supplied — arbitrary, but deterministic, so a client that
    sends both always lands on the same cache entry.

    A MyAnimeList id ("mal:1535", or mal_id=) is never an art source itself;
    it is translated through the community mapping to the Kitsu or AniList id
    of the same entry and returned as that, so it shares the provider's cache
    entry.  It comes last: a provider id sent alongside is the client's own
    answer.  A well-formed MAL id the mapping doesn't know is the TMDB path,
    as an unrecognised Stremio namespace is.
    """
    if not _cfg.ANIME_SOURCES_ENABLED:
        return None, None

    # A raw Stremio id is never malformed from our point of view — anything we
    # don't recognise is just a non-anime title — so it never raises.
    namespace, parsed = anime.parse_stremio_id(stremio_id)
    if namespace is not None and namespace != "mal":
        return namespace, parsed
    # A mal: Stremio id is held back until the provider params have had their
    # say, and is then tried ahead of mal_id.
    stremio_mal = parsed if namespace == "mal" else None
    for namespace, raw in (("anilist", anilist_id), ("kitsu", kitsu_id), ("mal", mal_id)):
        if namespace == "mal" and stremio_mal is not None:
            mapped = anime_ids.mal_to_provider(stremio_mal)
            if mapped is not None:
                return mapped
        raw = (raw or "").strip()
        if not raw:
            continue
        # A template pasted into a metadata provider may arrive with the
        # placeholder unsubstituted ("{kitsu_id}") when that provider has no id
        # for the title. Treat it as absent rather than malformed — otherwise a
        # single anime placeholder in the URL would 400 every live-action
        # poster served through the same template.
        if raw.startswith("{") and raw.endswith("}"):
            continue
        parsed = anime.parse_anime_id(namespace, raw)
        if parsed is None:
            raise HTTPException(status_code=400, detail=f"Invalid {namespace}_id")
        if namespace == "mal":
            return anime_ids.mal_to_provider(parsed) or (None, None)
        return namespace, parsed
    return None, None


def _no_tmdb_key_detail(imdb_id: str) -> str:
    base = (
        "No TMDB API key available. Either provide tmdb_key= as a query parameter "
        "or configure the TMDB_API_KEY environment variable on the server."
    )
    if _cfg.CINEMETA_ENABLED and not imdb_id:
        base += (
            " Without a key, a request that carries imdb_id (or a tt... stremio_id) "
            "can still render from Cinemeta."
        )
    return base


def _raise_if_client_key_rejected(exc: BaseException, tmdb_key: str | None, title: str) -> None:
    """A 401 from TMDB on the request's own tmdb_key= is the client's to fix:
    answer it as one.  Falling back to Cinemeta or TVDB instead would hide it
    behind a poorer poster, and only on titles nothing has cached yet."""
    if tmdb_key and tmdb_key != _cfg.SERVER_TMDB_KEY and tmdb_key_rejected(exc):
        logger.warning(f"TMDB rejected the request's own tmdb_key (401) for {title}")
        raise HTTPException(
            status_code=401, detail="TMDB rejected the tmdb_key in this request",
        ) from exc


async def _imdb_id_as_anime(imdb_id: str, media_type: str, tmdb_key: str | None) -> int | None:
    """The Kitsu id an IMDb-only request renders as, or None.

    An IMDb id TMDB has no record of may be an anime season IMDb lists as a
    show of its own (anime_resolve.anime_for_imdb).  Only with a key, so that
    "no record" is TMDB's answer; a lookup that failed leaves the request to
    the ordinary path.
    """
    key = _resolve_tmdb_key(tmdb_key)
    if not (imdb_id and _IMDB_ID_RE.match(imdb_id) and key and _HTTP_CLIENT is not None
            and _cfg.ANIME_SOURCES_ENABLED and _cfg.CINEMETA_ENABLED and anime_ids.is_ready()):
        return None
    try:
        if await resolve_imdb_to_tmdb(_HTTP_CLIENT, imdb_id, media_type, key) is not None:
            return None
    except IdResolveError:
        return None
    kitsu_id = await anime_resolve.anime_for_imdb(_HTTP_CLIENT, imdb_id, media_type)
    if kitsu_id is not None:
        logger.info(f"{imdb_id} is unknown to TMDB — rendering as kitsu:{kitsu_id}")
    return kitsu_id


async def _resolve_title_identity(
    tmdb_id: str, imdb_id: str, media_type: str, tmdb_key: str | None,
) -> "tuple[str, str, bool]":
    """Settle the ordinary (non-anime) request's identity and spine.

    Returns ``(tmdb_id, media_type, use_cinemeta)``. ``tmdb_id`` is the real
    one when it is known — sent, or resolved from ``imdb_id`` — and otherwise
    the IMDb id standing in, the way the anime path stands in its namespaced
    id: downstream art fetching, log lines and detection keys are written in
    terms of tmdb_id, and a non-numeric one simply skips the TMDB-only lookups.

    The spine is TMDB whenever it can be: a key and a TMDB id. Cinemeta takes
    over — when enabled, and only ever with an IMDb id to ask it about —
    when there is no key, or when TMDB has no record for the IMDb id. With
    neither spine available the request fails here, with the reason.

    ``media_type`` may come back corrected: an IMDb id names one title, and a
    keyed /find says which of TMDB's lists it lives in.
    """
    cinemeta_ok = _cfg.CINEMETA_ENABLED and bool(imdb_id)

    if tmdb_id:
        if tmdb_key:
            return tmdb_id, media_type, False
        if cinemeta_ok:
            logger.info(f"No TMDB key — rendering {imdb_id} from Cinemeta")
            return tmdb_id, media_type, True
        raise HTTPException(status_code=400, detail=_no_tmdb_key_detail(imdb_id))

    # IMDb-only. Resolved before the composite cache is consulted so the key
    # matches what a client sending both ids produces; the mapping is
    # persisted, so this is a local read after the first request.
    if not tmdb_key and not cinemeta_ok:
        raise HTTPException(status_code=400, detail=_no_tmdb_key_detail(imdb_id))
    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    try:
        resolved = await resolve_imdb_to_tmdb(_HTTP_CLIENT, imdb_id, media_type, tmdb_key)
    except IdResolveError as exc:
        _raise_if_client_key_rejected(exc, tmdb_key, imdb_id)
        if not cinemeta_ok:
            raise HTTPException(
                status_code=502,
                detail=f"Could not resolve {imdb_id} to a TMDB id: {exc}",
            ) from exc
        logger.warning(f"{exc} — rendering {imdb_id} from Cinemeta instead")
        return imdb_id, media_type, True

    if resolved is not None and tmdb_key:
        _kind = "tv" if media_type in ("tv", "series") else "movie"
        if resolved["media_type"] != _kind:
            logger.info(
                f"{imdb_id} is a TMDB {resolved['media_type']}, not {media_type} — "
                "using TMDB's type"
            )
            media_type = resolved["media_type"]
        return resolved["tmdb_id"], media_type, False

    if cinemeta_ok:
        if tmdb_key:
            logger.info(f"TMDB has no record for {imdb_id} — rendering from Cinemeta")
        else:
            logger.info(f"No TMDB key — rendering {imdb_id} from Cinemeta")
        # Keep a Cinemeta-supplied TMDB id when there is one: it costs nothing
        # (the document is what the spine renders from) and it is what the
        # Globe / Emmy award lists are keyed on.
        return (resolved["tmdb_id"] if resolved else imdb_id), media_type, True

    raise HTTPException(
        status_code=404,
        detail=(
            f"TMDB has no {media_type} record linked to {imdb_id}. "
            "Send tmdb_id directly if you have one."
        ),
    )


def _parse_tvdb_stremio_id(stremio_id: str) -> int | None:
    """The TVDB id in a ``tvdb:<id>`` (or ``tvdb:<id>:<s>:<e>``) Stremio id —
    what AIOMetadata's TVDB catalogs send for titles TMDB and IMDb don't list."""
    namespace, _, rest = (stremio_id or "").strip().partition(":")
    raw = rest.split(":", 1)[0]
    if namespace.lower() != "tvdb" or not raw.isascii() or not raw.isdigit():
        return None
    return int(raw) if len(raw) <= 10 and int(raw) > 0 else None


# AIOMetadata's Up Next, Resume and Unwatched rows give each item a synthetic
# meta id that wraps the show's real one with the episode it points at, so the
# row's cache entry moves on when the episode does: "upnext_tt0121955_trakt123"
# (Trakt), "mdblist_upnext_tmdb:2190_S1E1", "simkl_upnext_tt0121955_S1E1",
# "pmdb_resume_tmdb:2190_S1E1" (a movie's has nothing after the last "_") and
# "unwatched_tt0121955". Nuvio reads none of the per-service ids out of these,
# so {id} is all that reaches us.
_WRAPPED_STREMIO_ID_RE = re.compile(
    r'^(?:(?:mdblist_upnext|simkl_upnext|pmdb_resume|upnext)_(?P<row>[^_]+)_[A-Za-z0-9]*'
    r'|unwatched_(?P<plain>[^_]+))\Z'
)
_UNWRAPPED_ID_RE = re.compile(r'^(?:tt[0-9]{1,10}|(?:tmdb|tvdb|kitsu|anilist|mal):[0-9]{1,10})\Z')
_TMDB_STREMIO_ID_RE = re.compile(r'^tmdb:([0-9]{1,10})\Z')
# Any other addon's own id scheme that carries an IMDb id as one whole segment,
# e.g. Halloween After Dark's episode rows "had:episode:tt13491734:6:6", or a
# plain Stremio episode id "tt0121955:1:2". Only a tt… id is taken from these:
# a bare number could be a TMDB id, a TVDB id or an episode number. Ids in a
# namespace with its own parser keep going there, suffix and all.
_ID_SEGMENT_SPLIT_RE = re.compile(r'[:_/]')
_PARSED_NAMESPACES = frozenset({"tmdb", "tvdb", *anime.ID_NAMESPACES})


def _embedded_imdb_id(raw: str) -> str | None:
    """The one IMDb id that is a whole segment of *raw*, or None when there is
    none or more than one (no telling which title is meant)."""
    segments = _ID_SEGMENT_SPLIT_RE.split(raw)
    if segments[0].lower() in _PARSED_NAMESPACES:
        return None
    found = {s for s in segments if _IMDB_ID_RE.match(s)}
    return found.pop() if len(found) == 1 else None


def _unwrap_stremio_id(stremio_id: str) -> str:
    """The title's own id inside one of AIOMetadata's synthetic row ids, or the
    single IMDb id inside any other id we don't recognise; *stremio_id*
    unchanged when it is neither."""
    raw = (stremio_id or "").strip()
    if not raw or _UNWRAPPED_ID_RE.match(raw):
        return stremio_id
    m = _WRAPPED_STREMIO_ID_RE.match(raw)
    if m is not None:
        inner = m.group("row") or m.group("plain")
        if _UNWRAPPED_ID_RE.match(inner):
            return inner
    return _embedded_imdb_id(raw) or stremio_id


async def _resolve_tvdb_identity(
    tvdb_id: int, media_type: str, tmdb_key: str | None,
) -> "tuple[str, str, bool]":
    """``_resolve_title_identity`` for a request carrying only a TVDB id.

    TMDB, when it links the TVDB id, takes the title from there as if its TMDB
    id had been sent.  Otherwise TVDB is the spine: ``tvdb:<id>`` stands in as
    the id (non-numeric, so the TMDB-only lookups skip themselves) and the
    Cinemeta-spine branch, finding no IMDb id to ask Cinemeta about, reads the
    title from TVDB.
    """
    if tmdb_key and _HTTP_CLIENT is not None:
        try:
            resolved = await resolve_tvdb_to_tmdb(_HTTP_CLIENT, tvdb_id, media_type, tmdb_key)
        except IdResolveError as exc:
            _raise_if_client_key_rejected(exc, tmdb_key, f"tvdb:{tvdb_id}")
            logger.warning(f"{exc} — rendering tvdb:{tvdb_id} from TVDB instead")
            resolved = None
        if resolved is not None:
            return resolved["tmdb_id"], resolved["media_type"], False
    if not tvdb.tvdb_enabled():
        raise HTTPException(
            status_code=404,
            detail=(
                f"tvdb:{tvdb_id} has no TMDB record and this server has no TVDB "
                "key to render it from. Send tmdb_id or imdb_id if you have one."
            ),
        )
    return f"tvdb:{tvdb_id}", media_type, True


async def _imdb_id_under_tmdb(
    tmdb_id: str, imdb_id: str, media_type: str, tmdb_key: str | None, use_cinemeta: bool,
) -> str:
    """The IMDb id a TMDB-spined request keeps: the one TMDB links its id to.

    Once a TMDB id is in charge — sent, or resolved from the IMDb id — it
    decides the title, and an IMDb id TMDB doesn't link to it names something
    else. The case that matters is an anthology: IMDb files Monster as one
    series with a season per story, TMDB as three shows, so tt13207736 beside
    TMDB's Ed Gein show would give Ed Gein the anthology's ratings, sash and
    stream quality. Dropped then, the IMDb id TMDB links (if any) is picked up
    after metadata as usual. An ordinary title keeps its IMDb id unchanged, so
    its cache keys don't move.

    A Cinemeta-spined request keeps its IMDb id: that is what it renders from.
    """
    return (await _imdb_id_under_tmdb_checked(tmdb_id, imdb_id, media_type, tmdb_key, use_cinemeta))[0]


async def _settle_title_identity(
    tmdb_id: str, imdb_id: str, media_type: str, tmdb_key: str | None,
) -> "tuple[str, str, bool, str, bool]":
    """_resolve_title_identity, then _imdb_id_under_tmdb_checked.

    Returns ``(tmdb_id, media_type, use_cinemeta, imdb_id, imdb_unverified)``.
    A TMDB id the link check finds deleted (TmdbIdGone — a duplicate a
    client's catalog still names) is set aside, and the IMDb id beside it
    decides the title instead: it can only be raised when there is one.
    """
    media_type_in = media_type
    tmdb_id, media_type, use_cinemeta = await _resolve_title_identity(
        tmdb_id, imdb_id, media_type_in, tmdb_key
    )
    try:
        kept, unverified = await _imdb_id_under_tmdb_checked(
            tmdb_id, imdb_id, media_type, tmdb_key, use_cinemeta
        )
        return tmdb_id, media_type, use_cinemeta, kept, unverified
    except TmdbIdGone as exc:
        logger.info(f"{exc} — resolving {imdb_id} instead")
        # Our own id map may be what named the deleted entry.
        forget_imdb_mapping_to(imdb_id, tmdb_id)
    tmdb_id, media_type, use_cinemeta = await _resolve_title_identity(
        "", imdb_id, media_type_in, tmdb_key
    )
    try:
        kept, unverified = await _imdb_id_under_tmdb_checked(
            tmdb_id, imdb_id, media_type, tmdb_key, use_cinemeta
        )
    except TmdbIdGone as exc:
        logger.warning(f"{exc} — keeping {imdb_id} unverified for now")
        return tmdb_id, media_type, use_cinemeta, imdb_id, True
    return tmdb_id, media_type, use_cinemeta, kept, unverified


# Query marker on the one redirect a request gets after the TMDB id our id map
# gave it turns out deleted.
_GONE_RETRY = "gone_retry"


def _is_tmdb_title_404(exc: httpx.HTTPStatusError, endpoint: str, tmdb_id: str) -> bool:
    """Whether *exc* is TMDB's 404 for the title's own details page, i.e. the
    TMDB id itself is gone rather than one of its images."""
    try:
        url = exc.request.url
    except RuntimeError:  # built without a request
        return False
    return (exc.response is not None and exc.response.status_code == 404
            and url.host == "api.themoviedb.org" and url.path == f"/3/{endpoint}/{tmdb_id}")


async def _imdb_id_under_tmdb_checked(
    tmdb_id: str, imdb_id: str, media_type: str, tmdb_key: str | None, use_cinemeta: bool,
) -> tuple[str, bool]:
    """_imdb_id_under_tmdb, and whether the link went unchecked.

    A lookup that failed (a timeout, a 5xx, a 429) says nothing about the
    link, so the client's IMDb id is kept, as it is right for nearly every
    title.  Dropping it cached the poster for days under another identity
    (tmdb:<id>) with its rating fetched again by TMDB id.  The caller treats
    the render as provisional, so a wrong guess (an anthology) is short-lived.
    """
    if not imdb_id or use_cinemeta or not tmdb_key or not _TMDB_ID_RE.match(tmdb_id):
        return imdb_id, False
    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    try:
        linked = await resolve_tmdb_to_imdb(_HTTP_CLIENT, tmdb_id, media_type, tmdb_key)
    except TmdbIdGone:
        raise
    except IdResolveError as exc:
        logger.warning(f"{exc} — keeping {imdb_id} unverified for now")
        return imdb_id, True
    if linked == imdb_id:
        return imdb_id, False
    logger.info(
        f"Dropping {imdb_id}: TMDB {media_type}/{tmdb_id} links "
        f"{linked or 'no IMDb id'}, and the TMDB id decides the title"
    )
    return "", False


# ---------------------------------------------------------------------------
# Key resolution helpers
# ---------------------------------------------------------------------------

# A key param still holding its own placeholder ("{tmdb_key}", "{tmdb_key?}")
# came from a client that had no key to substitute — an older AIOMetadata build
# leaving the optional form verbatim, or a resolver with no key placeholders at
# all. That is "no key", not a key to send to TMDB/MDBList and fail with.

def _resolve_tmdb_key(query_key: str) -> str | None:
    query_key = _normalise_optional_id(query_key, "tmdb_key")
    if query_key:
        return query_key
    if _cfg.SERVER_TMDB_KEY:
        return _cfg.SERVER_TMDB_KEY
    return None


def _resolve_mdblist_key(query_key: str) -> str | None:
    query_key = _normalise_optional_id(query_key, "mdblist_key")
    if query_key:
        return query_key
    if _cfg.SERVER_MDBLIST_KEYS:
        return _cfg.SERVER_MDBLIST_KEYS[_mdblist_active_key_idx % len(_cfg.SERVER_MDBLIST_KEYS)]
    return None


def _rating_retry_key(canonical_id: str, mdblist_key: str) -> tuple[str, str]:
    """Identify retry state for one title on one MDBList API key."""
    return canonical_id, mdblist_key


def _detection_vote_ok(vote_count: int | None) -> bool:
    """True when an asset should be scanned during the foreground request."""
    return vote_count is not None and vote_count <= _cfg.TEXTLESS_DETECTION_MAX_VOTES


# ---------------------------------------------------------------------------
# Per-request configuration
# ---------------------------------------------------------------------------

_CLIENT_EDGE_INSETS = {
    "stremio_tv_nuvio": (0.0, 0.0),
    "stremio_desktop_web": (0.007, 0.004),
    # Plex renders posters uncropped in its grid/details views — no edge
    # compensation needed. Used by the plex_sync.py companion script.
    "plex": (0.0, 0.0),
    # Same story for Jellyfin's web/desktop clients — posters render
    # uncropped in the library grid and detail views. Used by the
    # jellyfin_sync.py companion script.
    "jellyfin": (0.0, 0.0),
}


@dataclass
class RequestConfig:
    """
    Holds all user-tuneable config values for a single request.
    Defaults come from the global config module; query params override them.
    """
    show_award_sash:     bool = field(default_factory=lambda: _cfg.SHOW_AWARD_SASH)
    sash_poster_color:   bool = False   # diagonal sash colour derived from poster art
    cinema_greyscale:    bool = True    # greyscale art when release_status == "Cinema"
    cinema_greyscale_skip_if_available: bool = False  # keep colour if Web/Remux source found
    # Greyscale even with no release-status sash listed.  The trending addon's
    # Trending Only list sets it: its rows keep the greyscale their owner's
    # posters have without the status sash taking the rank's place.
    cinema_greyscale_without_sash: bool = False
    # The logo greyed on an unavailable title, as cinema_greyscale greys the
    # art (same triggers, greyscale_no_quality included), with or without the
    # art switch: on its own it greys the logo over colour art.  Landscape's
    # own is landscape_greyscale_logo.
    greyscale_logo:      bool = False
    # The rating greyed likewise (bar, glow, palette-coloured score, rating
    # badges, the Bar), for a poster all in grey.  Landscape's own is
    # landscape_greyscale_rating.
    greyscale_rating:    bool = False
    release_status_cinema_only: bool = False  # only show release status when "Cinema"
    release_status_dates: bool = True   # "Oct 16 Cinema" instead of Cinema / Production when TMDB has dated it
    airing_dates:        bool = True    # "Airing Oct 15": an airing show's next episode date
    # The Foreign Language sash ("Japanese") on anime: by anime id, or TMDB's
    # Animation on a Japanese original.  Off leaves it out on anime only.
    anime_foreign_sash:  bool = True
    badge_display_mode:  int  = field(default_factory=lambda: _cfg.BADGE_DISPLAY_MODE)
    rating_display_mode: int  = field(default_factory=lambda: _cfg.SHOW_RATING_DISPLAY_MODE)

    accent_bar_font_size_ratio:    float = field(default_factory=lambda: _cfg.ACCENT_BAR_MODE_FONT_SIZE_RATIO)
    # Score Bar mode label suffix: 0 = Year (legacy default), 1 = Info sash, 2 = Year + Info sash
    accent_bar_append_mode:        int   = 0
    # Score Bar position knob — distance from poster bottom edge as fraction of height.
    # Default matches the legacy hardcoded 30px on a 500x750 poster.
    accent_bar_bottom_ratio:       float = 0.04
    # The Rating Bar's bar: "floating", the inset pill above the bottom, or
    # "edge", landscape's full-width strip along the bottom edge, which the
    # client's rounded corners clip as they clip the art.
    accent_bar_style:              str   = "floating"
    numeric_score_font_size_ratio: float = field(default_factory=lambda: _cfg.NUMERIC_SCORE_MODE_FONT_SIZE_RATIO)
    # Clean mode (mode 2) numeric format.  When True, the rating is divided by
    # 10 and shown to one decimal (87 → "8.7", 100 → "10.0").  Default keeps
    # the legacy 0-100 integer form.
    score_out_of_10: bool = False
    accent_bar_y_offset:           float = field(default_factory=lambda: _cfg.ACCENT_BAR_MODE_FONT_Y_OFFSET)
    numeric_score_y_offset:        float = field(default_factory=lambda: _cfg.NUMERIC_SCORE_MODE_FONT_Y_OFFSET)
    score_glow_threshold:          int   = field(default_factory=lambda: _cfg.SCORE_GLOW_THRESHOLD)
    score_glow_blur:               int   = field(default_factory=lambda: _cfg.SCORE_GLOW_BLUR)
    score_glow_alpha:              int   = field(default_factory=lambda: _cfg.SCORE_GLOW_ALPHA)
    # Glow colour: "" = white (default), "match" = the score bar's own colour, or
    # a 6-digit hex string for a custom colour.
    score_glow_color:              str   = ""
    minimalist_mode_font_size_ratio:  float = field(default_factory=lambda: _cfg.MINIMALIST_MODE_FONT_SIZE_RATIO)
    minimalist_mode_font_x_offset: float = field(default_factory=lambda: _cfg.MINIMALIST_MODE_FONT_X_OFFSET)
    minimalist_mode_font_y_offset: float = field(default_factory=lambda: _cfg.MINIMALIST_MODE_FONT_Y_OFFSET)
    # What to append after the genre in Minimalist mode:
    #   0 = Year (Genre + year, rating as a colour-coded pip — the original look)
    #   1 = Rating (Genre | Score, score printed as text)
    #   2 = Year + Rating (Genre | Year | Score)
    #   3 = Split (the mode-2 group split across both margins)
    minimalist_append_mode: int = 0
    minimalist_score_out_of_10: bool = False
    # Centre the strip on the poster instead of hanging it off the right margin,
    # so it sits under the logo (which is centred).  No effect under Split,
    # whose two groups are defined by the margins they sit on.
    minimalist_center: bool = False
    # Separator glyphs.  The field separator (genre | year) is "pip" — the
    # silver bar — or "bullet"; it covers Year mode's score-coloured separator
    # too, which takes the same shape in the score's colour.  The rating
    # separator, immediately before a printed score, adds "star" and defaults
    # to it.  Both default to what the mode already drew, so nothing changes
    # for anyone who doesn't ask.
    minimalist_separator: str = "pip"
    minimalist_rating_separator: str = "star"

    # Frosted bar (rating_display_mode == 4)
    bar_height_ratio:        float = 0.080
    bar_font_size_ratio:     float = 0.55
    bar_frost_opacity:       float = 0.85
    bar_frost_saturation:    float = 1.2   # frosted colour-cast strength (0 = grey)
    bar_bottom_inset:        float = 0.0
    bar_style:               str   = "frosted"  # "frosted"|"silver"|"gold"|"rating_black"|"rating_frosted"
    bar_accent:              str   = "silver"   # "silver"|"gold"|"palette_0"|"palette_1"|"palette_2"|"palette_custom"
    bar_score_out_of_10:     bool  = False
    bar_append:              str   = "rating_year"  # "rating_year"|"rating"|"year"|"sash"
    # The order genre, year and rating print in, in every mode that prints
    # more than one of them: "genre,year,rating" and so on.  "" is each
    # mode's own order.
    meta_order:              str   = ""

    # Rating provider badges (Clean, Minimalist and Bar): each listed
    # provider's own score behind its logo, in place of the ★ and the weighted
    # score — see rating_badges.  "" is off.  Scale "native" prints each score
    # as the provider does (7.8, 92%, 3.9); "normalized" on the weighted
    # score's scale, following the mode's out-of-10 switch.
    rating_badges:           str   = ""
    # The badges narrowed to some kinds of title ("imdb:mt" — movies and TV,
    # not anime), from the same parameter; see rating_badges.parse_kinds.
    rating_badge_kinds:      str   = ""
    # At most this many badges drawn, from the top of the list down, skipping
    # sites the title has no score from.  0 is no cap (only the room).
    rating_badge_max:        int   = 0
    rating_badge_scale:      str   = "native"
    # "color": each site's own colours.  "mono": every badge in the text
    # colour beside it, so a tinted vignette or light bar can't clash.
    rating_badge_style:      str   = "color"

    logo_max_w_ratio:   float = field(default_factory=lambda: _cfg.LOGO_MAX_W_RATIO)
    logo_max_h_ratio:   float = field(default_factory=lambda: _cfg.LOGO_MAX_H_RATIO)
    logo_bottom_ratio:  float = field(default_factory=lambda: _cfg.LOGO_BOTTOM_RATIO)
    logo_bottom_anchor:  bool  = False
    # Soft black shadow under the (light) logo or drawn title, so it reads
    # over the art without sitting down in the vignette: off | soft | strong.
    # Portrait only — the landscape logo always has its own soft shadow.
    logo_shadow:         str   = "off"
    # Logo finish: punch lifts the logo's own saturation and contrast.  0 = off.
    logo_punch:          float = 0.0
    # How a logo is sized and placed.  "box" (default): by its bounding box.
    # "optical": by what you see (tmdb.optical_fit) — its solid ink sized to
    # one optical size, centred on the ink, the ink's bottom on the baseline.
    logo_fit:            str   = "box"
    sash_winner_star:    bool  = False

    badge_height:            int   = field(default_factory=lambda: _cfg.BADGE_HEIGHT)
    badge_gap:               int   = field(default_factory=lambda: _cfg.BADGE_GAP)
    badge_anchor_x:          float = field(default_factory=lambda: _cfg.BADGE_ANCHOR_X_RATIO)
    badge_anchor_y:          float = field(default_factory=lambda: _cfg.BADGE_ANCHOR_Y_RATIO)
    badge_min_score:          int  = 2
    combined_badge_stacked:   bool = False
    # Graphic badge groups (badge_display_mode 7), "anchor:max:slot,slot" — see
    # graphic_badges.parse_group.  Stored in canonical spelling, "" for off.
    badge_group1:             str  = graphic_badges.DEFAULT_GROUP1
    badge_group2:             str  = ""
    badge_group3:             str  = ""
    badge_group4:             str  = ""
    # The "cinema" slot's disc look — graphic_badges.CINEMA_STYLES.
    badge_cinema_style:       str  = graphic_badges.DEFAULT_CINEMA_STYLE
    # The quality marks' look — graphic_badges.QUALITY_STYLES: "solid" (the
    # filled boxes and bare Dolby marks) or "frosted" (each on a glass chip).
    badge_quality_style:      str  = graphic_badges.DEFAULT_QUALITY_STYLE
    # The same choice for the certificate and for the network and studio
    # logos — graphic_badges.CHIP_STYLES.  One setting each for both shapes.
    badge_cert_style:         str  = graphic_badges.DEFAULT_CHIP_STYLE
    badge_logo_style:         str  = graphic_badges.DEFAULT_CHIP_STYLE
    # A multiplier on the network and studio logos' size, which is otherwise
    # set by the group's row height and each logo's shape and ink — see
    # graphic_badges.logo_size.  One setting for both shapes.
    badge_logo_scale:         float = graphic_badges.LOGO_SCALE_DEFAULT
    # What a graphic badge group does when its line is taken (the sash, a
    # logo or another group there): "move" slides it on to the next line with
    # room, "hide" keeps it on its own line and drops the badges that don't
    # fit there — all of them when none do.  Kept per shape.
    badge_overflow:           str  = "move"
    # Which old badge the "legacy" slot draws — graphic_badges.LEGACY_STYLES.
    # One setting for both shapes.
    badge_legacy_style:       str  = graphic_badges.DEFAULT_LEGACY_STYLE
    # Whose age certificate the "cert" slot draws: an ISO 3166-1 country code.
    # One setting for both shapes.
    badge_cert_country:       str  = certifications.DEFAULT_COUNTRY

    movie_weights: dict | None = None
    tv_weights:    dict | None = None
    # Opt-in weights for titles carrying an anime rating (see is_anime_rated).
    # None means "same as movie_weights / tv_weights", which is what every URL
    # from before these existed gets.
    anime_movie_weights: dict | None = None
    anime_tv_weights:    dict | None = None
    fallback_to_imdb: bool = False
    # Where the "imdb" weight comes from. "mdblist" (default) is the MDBList
    # response, same as every other weighted source. "dataset" looks it up
    # locally from IMDb's own free non-commercial dataset (imdb_dataset.py),
    # bypassing MDBList for this source entirely. "fallback" keeps MDBList as
    # the source of truth and only consults the dataset when MDBList has no
    # IMDb value — an outage, an exhausted key, or simply a title it has no
    # score for. See _merge_imdb_dataset_rating.
    imdb_rating_source: str = "mdblist"
    # Same three modes for the "tmdb" weight, against TMDB's own vote_average
    # from the metadata call PostersPlus already makes for genre/year/credits:
    # "mdblist" (default), "direct" (always), "fallback" (only when MDBList
    # has no tmdb value). Zero extra requests in every mode.
    # See _merge_direct_tmdb_rating.
    tmdb_rating_source: str = "mdblist"

    logo_language: str = field(default_factory=lambda: _cfg.DEFAULT_LOGO_LANGUAGE)
    # Secondary preferred language ("custom").  Only consulted when the logo
    # priority lists "custom"; blank elsewhere (and blank there just skips it).
    logo_language_secondary: str = ""
    # Original languages (base codes, comma-joined, sorted) whose titles have
    # their labels — genre, sashes, a text title standing in for a logo — in
    # that language rather than logo_language: "ar" draws an Arabic film's
    # labels in Arabic and every other poster's as before.  Only a language
    # with a translation file switches.  Blank (the default) leaves every
    # poster in logo_language.
    original_labels: str = ""
    # The language this render's labels are in, when original_labels switched
    # it; blank means logo_language.  Set per render, not read from the URL,
    # and kept out of the composite cache key: original_labels is in it, and
    # a title's original language doesn't change.  Read through label_lang.
    label_language: str = ""
    # Font the labels are drawn in: a fonts.LABEL_FONTS key, or an uploaded
    # font's "custom-…" key (custom_fonts).  A font that has
    # no glyphs for label_lang's labels gives way to one that does (Hebrew
    # is drawn in Rubik and Arabic in Almarai whatever is chosen).
    label_font: str = fonts.DEFAULT_LABEL_FONT
    # Logo priority: the ordered sources a logo is looked for in, first match
    # wins — a preset name ("native_original", the default: native → original
    # → neutral → English → text) or a comma list of native, native_if_original,
    # custom, original, english, neutral and text.  See tmdb.LOGO_PRIORITY_SOURCES
    # for what each means and tmdb.parse_logo_priority for the canonical form.
    logo_priority: str = "native_original"
    # Fallback-poster style for titles with no art: "minimal" (procedural textured
    # backdrop) or "photoreal" (hand-made photographic art that blends with real
    # posters).  Missing photoreal art degrades to the minimal set.
    fallback_bg_style: str = "minimal"
    # Original-art mode: serve TMDB's primary poster (title/logo baked into the
    # art) as-is, skipping our own logo overlay, text detection and the textless/
    # backdrop fallbacks.  The logo is part of the art in this mode.
    use_original_art: bool = False
    # Which poster original-art mode serves:
    #   "primary"   = TMDB's designated default poster (most recognisable)
    #   "top_rated" = highest-voted poster, by logo_priority language order
    original_art_source: str = "primary"
    # Poster art source, chosen separately for films, series and anime
    # (Japanese animation, or a request by anime id; see _poster_source_for).
    # Each is "tmdb" (default) or:
    #   "fanart"   fanart.tv: textless, or in the logo language under original
    #              art; needs the operator's FANART_POSTERS + key.
    #   "tvdb"     TVDB's no-language (textless) poster, or under original art
    #              one in the request's language; needs TVDB_POSTER_SOURCE +
    #              the TVDB key.
    #   "cinemeta" the Metahub poster Stremio itself shows (the official
    #              one-sheet, title baked in), served as-is; key-less, needs
    #              CINEMETA_ENABLED and an IMDb id.  Original art only:
    #              Metahub has no textless posters.
    # A title the source has nothing for keeps its TMDB poster.  The legacy
    # poster_source param sets all three ("fanart_anime": fanart for anime).
    poster_source_movie: str = "tmdb"
    poster_source_tv:    str = "tmdb"
    poster_source_anime: str = "tmdb"
    # The poster for a title requested by an anime id (AniList, Kitsu, MAL):
    #   "provider" (default) the requested provider's own cover;
    #   "kitsu" / "anilist"  that provider's cover, through the id mapping;
    #   "tmdb" / "fanart" / "tvdb"  the TMDB title's art, with that source's
    #       usual rules (fanart/tvdb as offered, as for poster_source).
    # The id needs a counterpart (the mapping, or the TMDB id the client
    # sent or anime_resolve found); without one the provider's cover stays.
    anime_provider_art: str = "provider"
    # "top" (default) or "random": one of the source's top five candidates,
    # re-rolled each time the poster renders.  Needs RANDOM_POSTERS.
    poster_pick: str = "top"
    # Landscape's own two (the parser keeps the portrait ones above off a
    # landscape render, which draws backdrops):
    #   landscape_anime_provider_art  "provider" (default) the TMDB backdrop by
    #       the landscape Anime Source, as ever; "kitsu" the entry's Kitsu cover
    #       where it cuts to 16:9 clean (anime_season.kitsu_cover), for a title
    #       requested by an anime id with a TMDB counterpart.
    #   landscape_poster_pick  "top" or "random" of the source's top five
    #       backdrops.  Needs RANDOM_POSTERS.
    landscape_anime_provider_art: str = "provider"
    landscape_poster_pick: str = "top"
    sash_priority: list[str] = field(default_factory=lambda: list(_cfg.SASH_PRIORITY))
    muted: bool = False
    textless: bool = False
    top_gradient:    str = "high"   # off | low | medium | high | custom - strength of the top vignette
    bottom_gradient: str = "high"   # off | low | medium | high | custom - strength of the bottom vignette
    top_vignette_sash_only: bool = False
    # Tint a vignette from the poster art instead of painting it black.  Chosen per
    # band: the top sits under sashes, badges and the age rating while the bottom
    # sits under the logo and rating bar, so they are not one decision.  Both draw
    # the same whole-poster colour sample the frosted bar / notch / sash use, so a
    # tinted vignette always agrees with them.  (Legacy `vignette_poster_color`
    # sets both — see build_request_config.)
    vignette_poster_color_top: bool = False
    vignette_poster_color_bottom: bool = False
    # Defaults for the sliders and their two toggles are what the tuning settled
    # on; the two per-band toggles above stay off because tinting a vignette is a
    # transformative change to every poster on a shelf and belongs opted into.
    vignette_color_saturation: float = 2.5  # chroma of the tint (0 = plain black vignette)
    vignette_color_lightness: float = 1.3   # scales the tint's Value (1.0 = the tuned base)
    vignette_color_blur: float = 1.0        # 0 = follows the art, 1 = flat dominant colour
    vignette_color_ramp: bool = True        # ramp between the poster's two colours, not one flat tint
    vignette_color_local: bool = True       # weigh the band's own seam against the whole poster
    # How the fog turns the poster's colour into paint (see _vignette_tint_band):
    #   "shade"     — a darker shade of it, keeping nearly all its colour (default)
    #   "muted"     — a calm, dark, low-colour tone of it, near-identical in depth
    #                 on every poster
    #   "reference" — the colour exactly as it is, like the notch's match mode
    # The saturation and lightness sliders only apply to "shade".
    vignette_color_style: str = "shade"
    top_gradient_opacity: float | None = None
    top_gradient_height: float | None = None
    bottom_gradient_opacity: float | None = None
    bottom_gradient_height: float | None = None
    # Shape of the bottom band's fade, as the exponent of 1 - (1 - t)^curve:
    # below 1 the darkening builds gently and saves its depth for the bottom
    # edge, above 1 it arrives sooner.  0 keeps each band's own shape (the
    # black band's ease-out, the tinted band's smoothstep).  Portrait only.
    bottom_gradient_curve: float = 0.0
    # Multiplies the art's colour before anything is drawn over it, so the
    # whole poster sits a little darker and the logo and labels lift off it.
    # 1.0 leaves the art as it is.  Portrait only.
    art_gain: float = 1.0
    hide_genre: bool = False
    # Drops the release year from the label in every rating mode, and from the
    # landscape info strip.  Minimalist's Year mode carries the score in the
    # colour of the separator before the year, so with no year to hang it on
    # that mode prints the score instead — otherwise hiding the year would
    # quietly hide the rating too.
    hide_year: bool = False
    # Drops every representation of the score from the label, in whichever
    # rating mode is drawing it — the printed number, the accent bar, the
    # score-coloured separator and the bar's rating fill alike.  A cue that
    # encodes the rating as a colour is still the rating, so "hidden" has to
    # mean all of them or the switch would only half work.
    hide_rating: bool = False
    # hide_rating, but only for a title nobody can have watched yet: a film
    # not out in cinemas or anywhere else ("Production"), or a series that has
    # not aired an episode.  Trakt and IMDb take scores for announced titles,
    # and a handful of them printed on a show years from air reads as a
    # verdict.  Decided per render, so the same URL shows the score the day
    # the title comes out.
    hide_unreleased_rating: bool = False
    # --- Landscape (16:9) rendering -------------------------------------
    # "portrait" (default, unchanged) | "landscape".  Landscape is a separate
    # renderer, not a variant of the portrait layout — see landscape.py.
    shape: str = "portrait"
    # Portrait canvas width, 2:3: 500 (the default), 780 (TMDB's w780 art), or
    # 1000 / 1500 / 2000 (the original art, shrunk to fit) — tmdb.POSTER_WIDTHS.
    # "resolution" in the URL.
    # Fixed-pixel settings (badge height/gap, glow blur) are given at 500 and
    # scaled to the canvas at render time — see _scale_render_cfg.
    poster_width: int = 500
    # Landscape canvas width, 16:9: 1000 (the default, 1000x563) or larger
    # widths in LANDSCAPE_WIDTHS when MAX_LANDSCAPE_RESOLUTION allows them.
    # "landscape_resolution" in the URL (independent of portrait's resolution=).
    landscape_width: int = 1000
    # Which art the landscape renderer draws on:
    #   "textless" — the language-neutral backdrop, with our logo composited
    #   "original" — the highest-voted language-tagged backdrop (title treatment
    #                already baked in), served as-is with no logo of ours
    landscape_art: str = "textless"
    # Where landscape art comes from, per media type as for posters:
    # "tmdb" (default) or "tvdb" — TVDB's best no-language background for
    # textless, or its best background in the request's language for
    # original; offered with the TVDB poster source (TVDB_POSTER_SOURCE).
    # "fanart" is fanart.tv's most-liked background (textless) or thumb in
    # the request's language (original); offered with FANART_POSTERS.
    # "cinemeta" is Metahub's background, textless only (Metahub has no
    # titled backgrounds); offered with CINEMETA_ENABLED.  TMDB's when the
    # source has none.  The legacy landscape_art_source sets all three.
    landscape_art_source_movie: str = "tmdb"
    landscape_art_source_tv:    str = "tmdb"
    landscape_art_source_anime: str = "tmdb"
    # With no backdrop from any source (nor an anime provider's banner),
    # crop the poster art to 16:9 rather than drawing the genre canvas.
    landscape_poster_crop: bool = False
    # Where the info badge sits: a corner ("top_left" | "top_right" |
    # "bottom_left" | "bottom_right") or "logo", stacked on the logo; with no
    # logo of ours drawn it takes the logo's slot itself.  A badge that lands
    # on the logo or the info line moves off it, away from its edge.
    landscape_badge_pos: str = "top_left"
    # Where the landscape logo (or title) sits: "left" | "right" | "center"
    # in the bottom row, where the info strip takes the other side (or the
    # row under a centred logo), or "top_left" | "top_center" | "top_right",
    # leaving the bottom row to the info strip, on the logo's side.
    landscape_logo_pos: str = "left"
    # Graphic badges on landscape (landscape_badge_display_mode=7).  Opt-in
    # and apart from badge_display_mode: one "{shape}" URL is two configs, and
    # the portrait's badge mode must not decide the landscape's.  The groups
    # are the split badge_group1-4 (landscape_badge_group1, ...).
    landscape_graphic_badges: bool = False
    # Where the landscape "Genre • Year • Score" line goes: "auto" (placed
    # against the logo, see landscape.build_landscape) or a slot of its own,
    # "bottom_left" ... "top_right".
    landscape_info_pos: str = "auto"
    # Colour link between the landscape band and its badge, when the band is
    # tinted: "off" | "badge_follows_vignette" | "vignette_follows_badge".
    landscape_color_link: str = "off"
    # Size of the landscape info badge relative to its tuned size (1.0).  Font
    # and padding scale together, so the pill keeps its proportions.
    landscape_badge_scale: float = 1.0
    landscape_info_scale: float = 1.0   # size of the landscape "Genre • Year • Score" line
    landscape_score_out_of_10: bool = False   # "8.7" rather than "87" on that line
    # The glyph before that line's score: "bullet" ("• 87"), "pip" (the
    # portrait bar) or "star" ("★ 87", as Clean labels it); "bullet_star" and
    # "pip_star" divide with the first and label with the second.  The older
    # landscape_score_star=true means "star".
    landscape_rating_separator: str = "bullet"
    # ...and between the other fields (genre, year): "bullet" or "pip", as
    # minimalist_separator on a portrait.
    landscape_separator: str = "bullet"
    landscape_info_center: bool = False       # that line centred on the poster, in its row
    # Landscape's Display Mode: "line" (the "Genre • Year • Score" line) |
    # "rating_bar" (the line without its score, and the score as a bar along
    # the bottom edge in the portrait Rating Bar's palette and glow) | "bar"
    # (portrait's Bar mode, read from the same bar_* settings, in the line's
    # place).  Its own setting rather than a landscape_ twin of
    # rating_display_mode, whose default is the portrait Rating Bar.
    landscape_rating_mode: str = "line"
    # Portrait settings brought to landscape.  Each is a landscape setting of
    # its own, off (or as it was) by default, so a "{shape}" URL's landscape
    # side is unchanged until it asks:
    #   landscape_greyscale        — greyscale art while a film is in cinemas or
    #                                not out (cinema_greyscale, without needing
    #                                the release-status sash)
    #   landscape_badge_style      — the info pill: "glass" (the frosted glass it
    #                                has always been) | "black" | "silver" | "gold"
    #   landscape_badge_shape      — the badge's outline: "pill" (round ends,
    #                                capitals) | "chip" (portrait's side chip:
    #                                rounded corners)
    #   landscape_badge_case       — its label: "auto" (capitals on the pill,
    #                                the label's own case on the chip, as the
    #                                portrait chip has it) | "upper" | "mixed"
    #   landscape_badge_text_color — the dark pills' label colour
    #   landscape_winner_star      — a ★ on an award winner's pill
    #   landscape_logo_scale       — the logo's (or drawn title's) box, x0.5-1.5
    #   landscape_rating_badges    — the rating_badges sites' scores on the info
    #                                line, in place of the weighted score
    landscape_greyscale: bool = False
    landscape_greyscale_logo: bool = False
    landscape_greyscale_rating: bool = False
    landscape_badge_style: str = "glass"
    landscape_badge_shape: str = "pill"
    landscape_badge_case: str = "auto"
    landscape_badge_text_color: tuple[int, int, int] | None = None
    landscape_winner_star: bool = False
    landscape_logo_scale: float = 1.0
    landscape_rating_badges: bool = False
    # The info pill's Badge Settings, after portrait's Notch Settings (see
    # _LANDSCAPE_BADGE_TUNING for their ranges).  Landscape's own rather than
    # landscape_ twins of the sash_badge_* ones: those size and place a notch,
    # and a "{shape}" URL's notch values would reshape every landscape pill.
    #   width / height — the pill's padding across / its height, with the text
    #                    size left alone; font — the text inside it
    #   glass_opacity  — the glass style's frost layer (landscape._LIFT_OPACITY)
    #   opacity        — the dark styles' body, 0.90 being their usual look
    #   saturation     — how much of the poster's colour the glass carries
    #   x / y          — moved in from its corner, as a share of the width /
    #                    height; below zero pulls it out towards the edge
    landscape_badge_width: float = 1.0
    landscape_badge_height: float = 1.0
    landscape_badge_font: float = 1.0
    landscape_badge_glass_opacity: float = 0.86
    landscape_badge_opacity: float = 0.90
    landscape_badge_saturation: float = 1.0
    landscape_badge_x: float = 0.0
    landscape_badge_y: float = 0.0
    score_color_mode: int = 2
    score_custom_palette: CustomScorePalette | None = None
    sash_badge: bool = False              # legacy; superseded by sash_mode (kept for back-compat parsing)
    sash_mode: str = "sash"               # "sash" (diagonal) | "notch"
    sash_badge_style:  str   = "frosted" # "silver" | "gold" | "frosted"
    sash_badge_pos:    str   = "center"  # notch: "center" | "left" | "right" | "auto" | "auto_hug" | "edge_left" | "edge_right"
    sash_badge_size_w: float = 1.05      # horizontal scale of badge
    sash_badge_size_h: float = 1.05      # vertical scale of badge
    sash_badge_inset: float = 0.0          # top-edge offset as fraction of poster height (± small)
    sash_chip_y:      float = 0.0          # side chip: moved down by this fraction of poster height
    sash_chip_x:      float = 0.0          # side chip: moved in from its corner by this fraction of poster width
    sash_edge_y:      float = 0.5          # edge notch: its centre, as a fraction of poster height
    sash_badge_pad:   float = 1.0          # vertical padding scale (<1 tightens top/bottom space)
    sash_badge_font_ratio:   float = 0.43  # font size as fraction of badge height
    sash_badge_frost_opacity: float = 0.75 # frosted overlay opacity (0.0–1.0)
    sash_badge_opacity: float | None = None  # black/silver/gold body opacity; None = 0.90, their own
    sash_badge_frost_saturation: float = 1.2 # frosted colour-cast strength (0 = grey)
    # Take the frosted notch's colour from whatever a tinted vignette landed on,
    # instead of from its own whole-poster sample.  Ignored when neither band is
    # tinted, or when the band that is came out too near black to have a colour.
    notch_vignette_color: bool = False
    # Reference colour mode: match the frosted tint to the poster's true colour
    # (bolder, un-pastel) instead of the saturation-scaled frosted tint. Global.
    frost_reference:         bool  = False
    sash_length_ratio: float = 1.15  # diagonal sash length as fraction of poster width
    sash_height_ratio: float = 0.12  # diagonal sash height (thickness) as fraction of poster width
    sash_side:         str   = "right"  # diagonal sash corner: "right" | "left"
    # How a trending rank shows: "sash" (the "#3 Today" sash label, in its
    # priority slot) | "number" (a large silver numeral in the top corner) |
    # "ribbon" (a bookmark ribbon hanging from the top edge).  The last two are
    # drawn apart from the sash, which moves on to the next label.  Portrait
    # only; a landscape render keeps the sash label.
    trending_style:    str   = "sash"
    trending_scale:    float = 1.0      # number / ribbon size against its default
    trending_label:    bool  = False    # ribbon: FILM / SERIES / ANIME under the rank
    trending_corner:   bool  = False    # ribbon: nested into the corner, not inset from it
    # The trending lists the rank is read from, as trending_lists' canonical
    # token: "" for the operator's, else only where the visitor's pick differs.
    trending_list:     str   = ""
    trending_ribbon_style: str = "charcoal"  # ribbon: "charcoal" or a notch style (frosted/black/silver/gold)
    trending_frost_opacity:    float = 0.75  # frosted ribbon: frost layer opacity (0.0–1.0)
    trending_frost_saturation: float = 1.2   # frosted ribbon: colour-cast strength (0 = grey)
    trending_side:     str   = "left"   # top corner the number / ribbon takes: "left" | "right";
                                        # "center" hangs the number under the notch, wherever drawn
                                        # (number only: parsed as "left" for the ribbon)
    # Under a side-chip notch, the numeral centred on the chip ("center") or
    # lined up with the chip's outer edge ("edge").  A centred notch keeps it centred.
    trending_align:    str   = "center"
    # What the sash or notch does on a poster showing a rank mark: "keep" (as
    # configured) | "hide" | "opposite" (the diagonal sash, or the notch as a
    # side chip, moves to the corner the mark leaves free).
    trending_sash:     str   = "keep"
    wait_for_quality: bool = False  # block response until quality is fetched (for poster-warm workflows)
    greyscale_no_quality: bool = False  # greyscale art when no quality found (needs wait_for_quality)
    # Drop the quality a film still in cinemas (or not out at all) turns up
    # with: before its digital release a "4K" is a cam or a mislabel.  Out
    # digitally is TMDB's digital or disc date passing, or a movieleaks post
    # (the release status's own rule).  A series is out once it has premiered:
    # before that, whatever turns up is a fake or a mislabel too.
    quality_after_digital: bool = False
    rating_text_color: tuple[int, int, int] | None = None
    sash_text_color:   tuple[int, int, int] | None = None

    @property
    def label_lang(self) -> str:
        """The language the labels are drawn in: logo_language, or the
        title's own when original_labels switched it (label_language)."""
        return self.label_language or self.logo_language


# Settings the landscape renderer shares with portrait but wants set
# differently out of the box.  Portrait leaves the tinted vignette opted-in,
# because tinting is a transformative change to a shelf of posters; the
# landscape layout was designed around it — one band, the badge coloured to
# match — so a bare shape=landscape URL renders that look.  Local blending is
# off because the band's seam on a 16:9 frame is usually the subjects, not the
# set, and the whole-frame colour reads truer.  Everything not listed keeps the
# RequestConfig default.
_LANDSCAPE_DEFAULTS: dict[str, object] = {
    "vignette_poster_color_bottom": True,
    "vignette_color_ramp":          True,
    "vignette_color_local":         False,
    "vignette_color_saturation":    2.0,
    "vignette_color_lightness":     1.3,
    "vignette_color_blur":          1.0,
    "landscape_color_link":         "badge_follows_vignette",
    # The band this layout was tuned with is the bottom's "high" (see
    # landscape._BOTTOM_LEVELS), the RequestConfig default already; the top
    # band is opt-in, and tinted like the bottom one when it is turned on.
    "top_gradient":                 "off",
    "vignette_poster_color_top":    True,
    "landscape_art":                "textless",
    "landscape_badge_pos":          "top_left",
}


def _apply_landscape_defaults(cfg: "RequestConfig") -> None:
    for name, value in _LANDSCAPE_DEFAULTS.items():
        setattr(cfg, name, value)


# Settings both renderers read but the configurator keeps a value for per
# shape.  Each also answers to a "landscape_"-prefixed parameter that only a
# landscape render reads, so one URL can carry both values: Nuvio's "{shape}"
# placeholder resolves a single URL to either layout, and with one parameter
# between them the portrait value would land on the 16:9 slot too (or the
# landscape one on the 2:3) — the tinted band being the visible casualty.
#
# A landscape render reads landscape_<name>, then <name>, then its own default.
# The middle step is what keeps shape=landscape URLs written before the split
# rendering as they did; a dual URL that wants the landscape default back
# under a portrait value has to say so with the prefixed parameter.
_LANDSCAPE_SPLIT_PARAMS: tuple[str, ...] = (
    "vignette_poster_color_bottom",
    "vignette_color_ramp",
    "vignette_color_local",
    "vignette_color_style",
    "vignette_color_saturation",
    "vignette_color_lightness",
    "vignette_color_blur",
    "hide_genre",
    "hide_year",
    "hide_rating",
    "textless",
    "sash_mode",
    # Kept per shape for the landscape Bar, but falling back to the plain one:
    # landscape's frosted graphic badges read it before the Bar came over.
    "frost_reference",
    # Landscape's own graphic badge groups, drawn only with landscape_badge_display_mode=7.
    *graphic_badges.GROUP_PARAMS,
    # The graphic badges' looks, the rating badges' cap, scale and style, the
    # info line's order and the sash priority were one setting for both shapes
    # until they were kept per shape.  The plain name is the fallback, as a
    # landscape URL written before carries the landscape's values under it.
    "badge_quality_style",
    "badge_cert_style",
    "badge_logo_style",
    "badge_cinema_style",
    "badge_logo_scale",
    "rating_badge_max",
    "rating_badge_scale",
    "rating_badge_style",
    "meta_order",
    "sash_priority",
)


# Kept per shape like the above, but a landscape render reads only the
# landscape_<name> form and never falls back to <name>.  These vignette levels
# were portrait-only until landscape mirrored them, so every landscape URL
# written before carries the portrait's values (top_gradient=medium, ...) under
# the plain names — read as landscape ones, they would redraw those posters.
_LANDSCAPE_OWN_PARAMS: tuple[str, ...] = (
    "top_gradient",
    "top_gradient_opacity",
    "top_gradient_height",
    "bottom_gradient",
    "bottom_gradient_opacity",
    "bottom_gradient_height",
    "top_vignette_sash_only",
    "vignette_poster_color_top",
    # The graphic badges' overflow, new with both shapes' own.
    "badge_overflow",
    # The trending rank mark, landscape's own since it gained one: until then
    # landscape kept the "#N Today" label whatever trending_style a URL had.
    "trending_style",
    "trending_scale",
    "trending_side",
    "trending_sash",
    "trending_ribbon_style",
    "trending_frost_opacity",
    "trending_frost_saturation",
    "trending_label",
    "trending_corner",
    # The Rating Bar's palette and glow and the Bar's settings, read by
    # landscape's Display Mode (landscape_rating_mode).  Landscape's own, as
    # a portrait's Bar or Rating Bar must not restyle the landscape one; the
    # plain names in a landscape URL were the portrait's until it had them.
    "score_color_mode",
    "score_custom_palette",
    "score_glow_threshold",
    "score_glow_blur",
    "score_glow_alpha",
    "score_glow_color",
    "bar_style",
    "bar_accent",
    "bar_append",
    "bar_score_out_of_10",
    "bar_height_ratio",
    "bar_font_size_ratio",
    "bar_frost_opacity",
    "bar_frost_saturation",
    # The trending ribbon's text colour, the one thing sash_text_color colours
    # on landscape.  Its control was portrait-only, so the plain name in a
    # landscape URL is always the portrait sash's colour.
    "sash_text_color",
)


def _landscape_view(params: dict) -> dict:
    """*params* as a landscape render reads them: each landscape_<name> in
    _LANDSCAPE_SPLIT_PARAMS stands in for <name>, and each <name> in
    _LANDSCAPE_OWN_PARAMS is read from landscape_<name> alone."""
    out = {k: v for k, v in params.items() if k not in _LANDSCAPE_OWN_PARAMS}
    # The legacy vignette_poster_color seeds the top band too (see
    # build_request_config), which landscape never read it for.
    if "vignette_poster_color" in out:
        out["vignette_poster_color_top"] = str(_LANDSCAPE_DEFAULTS["vignette_poster_color_top"]).lower()
    # landscape_vignette_top=true, from before landscape had levels: the
    # tinted top band it drew is the "high" level.
    if (_parse_bool(params.get("landscape_vignette_top"), False)
            and "landscape_top_gradient" not in params):
        out["top_gradient"] = "high"
        out["vignette_poster_color_top"] = "true"
    for name in (*_LANDSCAPE_SPLIT_PARAMS, *_LANDSCAPE_OWN_PARAMS):
        if f"landscape_{name}" in params:
            out[name] = params[f"landscape_{name}"]
    return out


def _unreleased_for_rating(status: str | None, media_type: str, tmdb_data: dict) -> bool:
    """Whether hide_unreleased_rating should hide the score on this title.

    *status* is the release status the sash reads.  Only "Production" counts —
    "Cinema" is out, and people who have seen it are rating it.  A series can
    sit at TMDB's "In Production" with episodes already aired (between
    seasons, or a status nobody updated), and an aired episode is people
    having watched it, so that keeps its score.

    A series is judged on its episodes, not only the status word: TMDB can
    mark a show "Returning Series" before anything has aired, and whatever
    status that maps to, nobody has watched it yet.
    """
    if media_type in ("tv", "series"):
        aired = _parse_tmdb_date((tmdb_data.get("last_episode") or {}).get("air_date"))
        if aired is not None and aired <= datetime.now().date():
            return False
        if status == "Production":
            return True
        # No aired episode, but episode data that says one is coming.
        # Without any episode data (anime providers ship none) the status
        # word is all there is, and only "Production" says unaired.
        return (status not in ("Ended", "Cancelled")
                and bool(tmdb_data.get("next_episode") or tmdb_data.get("seasons")))
    return status == "Production"


def _parse_bool(val: str | None, default: bool) -> bool:
    if val is None:
        return default
    return val.strip().lower() not in ("0", "false", "no")


def _parse_hex_color(val: str | None) -> tuple[int, int, int] | None:
    if not val:
        return None
    v = val.strip().lstrip("#")
    if len(v) != 6:
        return None
    try:
        return (int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))
    except ValueError:
        return None


def _select_rating_weights(
    ratings: dict,
    media_type: str,
    *,
    anime_native: bool,
    movie_weights: dict,
    tv_weights: dict,
    anime_movie_weights: dict,
    anime_tv_weights: dict,
) -> dict:
    """The weight set a title scores with.

    A title is anime when it carries a rating from an anime source, or was
    requested by anime id — the same fact known before the fetch, and the one
    that still holds when the provider returned no score. The caller passes
    the movie/TV set again as the anime set when the request named no anime
    weights, which is what keeps pre-existing URLs scoring as they always did.
    """
    anime = anime_native or is_anime_rated(ratings)
    if media_type in ("tv", "series"):
        return anime_tv_weights if anime else tv_weights
    return anime_movie_weights if anime else movie_weights


def _parse_weights(raw: str | None, sources: list[str]) -> dict | None:
    if not raw:
        return None
    out = {}
    try:
        for part in raw.split(","):
            part = part.strip()
            if ":" not in part:
                continue
            key, val = part.split(":", 1)
            key = key.strip().lower()
            if key in sources:
                out[key] = max(0.0, min(1.0, float(val)))
    except Exception:
        return None
    return out if out else None


# A sash_priority value that opens with this token is a *diff* against the
# default order rather than a replacement for it.  Spelling it out keeps the
# legacy form untouched: an all-exclusions value like "-cult" still means "only
# these slots", which is how the configurator says "every sash off", and
# quietly reinterpreting that as "default minus cult" would switch sashes back
# on for anyone who had turned them all off.
_SASH_DIFF_SEED = "default2"

# The default order each seed's positions count in.  A diff names absolute
# positions ("cast@12"), so when the default order changes a new seed takes
# over and URLs saved with an old one keep the order they were saved against.
# "default": before Premiere moved under Airing (2026-10-12).
_SASH_PRIORITY_V1: tuple[str, ...] = (
    "watchlist",
    "wins",
    "gg_wins",
    "festival",
    "pic_noms",
    "metacritic",
    "gg_noms",
    "trending",
    "trending_broad",
    "premiere",
    "new_release",
    "just_added",
    "new_season",
    "season_finale",
    "studio",
    "director",
    "cast",
    "blockbuster",
    "cult",
    "foreign",
    "true_story",
    "short_film",
    "mini_series",
    "binge_ready",
    "returning",
    "airing",
    "cancelled",
    "ended",
    "physical",
    "streaming",
    "cinema",
    "production",
    "renewed",
)
_SASH_DIFF_BASES: dict[str, "tuple[str, ...] | list[str]"] = {
    "default": _SASH_PRIORITY_V1,
    _SASH_DIFF_SEED: _cfg.SASH_PRIORITY,
}


def _apply_sash_diff(tokens: list[str], base: "list[str] | tuple[str, ...] | None" = None) -> list[str]:
    """Default order, with "-slot" removals and "slot@N" moves applied in order.

    Written for URL length: the full order is 30 slots and ~350 characters, and
    a URL carrying it is most of the way to the 2000-character ceiling some
    metadata clients enforce.  Most people move one or two slots, which this
    says in a dozen characters.

    Unknown slots and unparseable positions are skipped rather than rejected, on
    the same principle as the legacy branch — a URL that half-parses still
    renders a poster, where a 400 renders nothing.
    """
    order = list(_cfg.SASH_PRIORITY if base is None else base)
    for token in tokens:
        if token in _SASH_DIFF_BASES:
            continue
        if token.startswith("-"):
            slot = token[1:]
            if slot in order:
                order.remove(slot)
            continue
        slot, _, position = token.partition("@")
        if slot not in ALL_PRIORITY_SLOTS:
            continue
        if position:
            try:
                index = int(position)
            except ValueError:
                continue
            if slot in order:
                order.remove(slot)
            order.insert(max(0, min(index, len(order))), slot)
        elif slot not in order:
            order.append(slot)
    return order


def _parse_sash_priority(raw: str | None) -> list[str]:
    if not raw:
        return list(_cfg.SASH_PRIORITY)
    tokens = [s.strip() for s in raw.split(",") if s.strip()]

    if tokens and tokens[0] in _SASH_DIFF_BASES:
        return _apply_sash_diff(tokens[1:], _SASH_DIFF_BASES[tokens[0]])
    # Tokens prefixed with "-" are explicit exclusions
    excluded  = {t[1:] for t in tokens if t.startswith("-") and t[1:] in ALL_PRIORITY_SLOTS}
    active    = [t      for t in tokens if not t.startswith("-") and t in ALL_PRIORITY_SLOTS]

    # Back-compat: the legacy combined "structural" / "release_status" tokens
    # expand in place to their granular slots so older saved URLs keep working.
    if "structural" in active:
        idx = active.index("structural")
        expanded = [s for s in ["short_film", "mini_series", "binge_ready"] if s not in excluded and s not in active]
        active = active[:idx] + expanded + active[idx+1:]
        
    if "release_status" in active:
        idx = active.index("release_status")
        expanded = [s for s in RELEASE_STATUS_SLOTS if s not in excluded and s not in active]
        active = active[:idx] + expanded + active[idx+1:]

    # "Renewed" was split out of "Airing" — a show between seasons used to read
    # Airing — so a list that asked for Airing gets it right behind, unless it
    # says otherwise.  Without this, every saved explicit list would quietly
    # lose the sash on those shows.
    if "airing" in active and "renewed" not in active and "renewed" not in excluded:
        idx = active.index("airing")
        active = active[:idx + 1] + ["renewed"] + active[idx + 1:]
        
    # An empty, exclusion-free selection means no real sash config was supplied,
    # so fall back to the full default set. Otherwise the explicit selection is
    # authoritative: slots the user did not list are omitted rather than
    # force-appended, so sashes added in a newer version stay off until the user
    # opts in (re-import the old URL, then enable the new sashes).
    if not active and not excluded:
        return list(_cfg.SASH_PRIORITY)
    return active


_QUALITY_BADGE_MODES = (1, 2, 4, 5, 6)


# An ISO 639 code with an optional region ("en", "pt-br", "zh-tw").  Anything
# else falls back: each distinct value is its own TMDB lookup on the server's
# key and its own metadata row, so free text let a script fan out both.
_LANGUAGE_RE = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{2,4})?")


def _parse_original_labels(value: "str | None") -> str:
    """original_labels as stored: the valid codes' base languages ("ar-EG"
    is "ar"), deduplicated and sorted, comma-joined."""
    codes = set()
    for part in (value or "").split(","):
        part = part.strip().lower()
        if part and _LANGUAGE_RE.fullmatch(part):
            codes.add(part.split("-", 1)[0])
    return ",".join(sorted(codes))


def _own_label_language(cfg: "RequestConfig", original_language: "str | None") -> str:
    """The title's original language when original_labels asks for its
    labels in it and there is a translation to draw them with, else ""."""
    base = (original_language or "").strip().lower().split("-", 1)[0]
    if not base or not cfg.original_labels or base not in cfg.original_labels.split(","):
        return ""
    if base == cfg.logo_language.split("-", 1)[0] or not has_language(base):
        return ""
    return base


def _clean_language(value: "str | None", default: str) -> str:
    if value is None:
        return default
    value = value.strip().lower()
    if value == "" or _LANGUAGE_RE.fullmatch(value):
        return value
    return default


def _uses_quality(cfg: "RequestConfig") -> bool:
    """Whether this request draws anything from stream quality — and so is
    worth fetching, waiting for or holding the composite back over.  Graphic
    badges only count when a group shows a quality badge: certificate, network
    and studio come from TMDB alone.  Landscape draws graphic badges only, and
    only when it opts in (landscape_graphic_badges)."""
    if cfg.shape == "landscape":
        return cfg.landscape_graphic_badges and graphic_badges.groups_use_quality(cfg)
    if cfg.badge_display_mode in _QUALITY_BADGE_MODES:
        return True
    return cfg.badge_display_mode == 7 and graphic_badges.groups_use_quality(cfg)


def _gradient_alpha(opacity: float) -> int:
    """A custom gradient's opacity as 0-255 alpha.  The configurator sends a
    fraction (0-1); a hand-written URL may give the alpha itself (2-255).
    Between the two, 1.5 meant alpha 1 (all but invisible) where a fraction
    was surely meant, so it is read as full opacity."""
    if opacity < 2.0:
        return int(min(opacity, 1.0) * 255)
    return int(opacity)


META_FIELDS = ("genre", "year", "rating")


def _meta_sorted(cfg: "RequestConfig", keys) -> list[str]:
    """``keys`` (from META_FIELDS, in the mode's own order) in the order
    meta_order asks for; unchanged when it asks for none."""
    if not cfg.meta_order:
        return list(keys)
    order = cfg.meta_order.split(",")
    return sorted(keys, key=order.index)


def _sash_holds_left(cfg: "RequestConfig") -> bool:
    """Whether the sash or notch occupies the top-left corner, so a Corner
    Bookmark quality badge should take the top right instead."""
    if cfg.sash_mode == "sash":
        return cfg.sash_side == "left"
    return cfg.sash_mode == "notch" and cfg.sash_badge_pos == "left"


def _render_config_signature(cfg: "RequestConfig") -> str:
    """Canonical text of everything a render takes from its URL, for the
    composite cache key.

    Built from the parsed config rather than the raw query: a parameter the
    parser ignores (a typo, a cache-buster, "&x=<random>") no longer mints a
    new cache entry and a full render, and spellings that parse the same
    ("0.3" and "0.30", "1" and "true", a clamped out-of-range value and its
    bound) share one.  Sets are sorted so the text is the same in every
    worker; string hashing is randomised per process.
    """
    def _stable(value):
        if isinstance(value, (set, frozenset)):
            return sorted(value, key=repr)
        return repr(value)

    fields = dataclasses.asdict(cfg)
    # Poster and landscape source were one field each before they split per
    # media type; a split the old field could express is written as it was,
    # so those composites keep their keys.
    for _name in _PER_TYPE_SOURCES:
        _per_type = tuple(fields.pop(f"{_name}_{k}") for k in _MEDIA_KINDS)
        if _per_type[0] == _per_type[1] == _per_type[2]:
            fields[_name] = _per_type[0]
        elif _per_type == ("tmdb", "tmdb", "fanart"):
            fields[_name] = "fanart_anime"
        else:
            fields[_name] = list(_per_type)
    # Per render, decided by the title: original_labels is what keys it.
    fields.pop("label_language", None)
    # The landscape rating separator was a star switch when composites were
    # first keyed with it; the two settings it had are written as they were.
    _lrsep = fields.pop("landscape_rating_separator")
    fields["landscape_score_star"] = _lrsep == "star"
    if _lrsep not in ("bullet", "star"):
        fields["landscape_rating_separator"] = _lrsep
    # Fields added after composites were first cached are left out at their
    # default, so adding one doesn't change — and re-render — every cached key.
    for name, default in _SIGNATURE_OMIT_AT_DEFAULT.items():
        if fields.get(name) == default:
            del fields[name]
    # The cinema badge's default look was the popcorn's "timing" colour when
    # composites were first keyed with it; written that way still, so the
    # rename to "auto" doesn't re-key (and re-render) every cached poster.
    # Posters that draw the badge are refreshed by render revision 16.
    if fields.get("badge_cinema_style") == "auto":
        fields["badge_cinema_style"] = "timing"
    # An operator's font keeps its key when it is replaced; its file is named
    # by content hash, so a new upload re-renders the posters drawn in it.
    if str(fields.get("label_font", "")).startswith(custom_fonts.KEY_PREFIX):
        fields["label_font_file"] = custom_fonts.file_of(fields["label_font"])
    # Premiere moved under Airing in the default order (seed "default2").  The
    # new default is keyed as the old one was, so the change doesn't re-key —
    # and re-render — every cached composite; the few it draws differently
    # (a new show on air) expire with Airing's tier within days.  The old
    # order, now only reached spelled out, takes a marker so the two never
    # share a key.
    if fields.get("sash_priority") == list(_cfg.SASH_PRIORITY):
        fields["sash_priority"] = list(_SASH_PRIORITY_V1)
    elif fields.get("sash_priority") == list(_SASH_PRIORITY_V1):
        fields["sash_priority"] = [*_SASH_PRIORITY_V1, "#v1"]
    return json.dumps(fields, sort_keys=True, default=_stable)


# The landscape Badge Settings (RequestConfig.landscape_badge_*): each one's
# accepted range.  A little wider than the configurator's sliders, as elsewhere.
_LANDSCAPE_BADGE_TUNING: dict[str, tuple[float, float]] = {
    "landscape_badge_width":         (0.5, 2.0),
    "landscape_badge_height":        (0.5, 2.0),
    "landscape_badge_font":          (0.5, 1.5),
    "landscape_badge_glass_opacity": (0.0, 1.0),
    "landscape_badge_opacity":       (0.0, 1.0),
    "landscape_badge_saturation":    (0.0, 2.0),
    "landscape_badge_x":             (-0.05, 0.30),
    "landscape_badge_y":             (-0.07, 0.30),
}

_SIGNATURE_OMIT_AT_DEFAULT = {"poster_width": 500, "landscape_width": 1000, "accent_bar_style": "floating", "airing_dates": True, "anime_foreign_sash": True, "rating_badges": "", "rating_badge_scale": "native",
                              "trending_list": "",
                              "rating_badge_style": "color",
                              "cinema_greyscale_without_sash": False, "trending_style": "sash",
                              "trending_scale": 1.0, "trending_label": False, "trending_corner": False,
                              "trending_ribbon_style": "charcoal",
                              "trending_frost_opacity": 0.75, "trending_frost_saturation": 1.2,
                              "trending_side": "left", "trending_sash": "keep",
                              "trending_align": "center",
                              "sash_badge_opacity": None,
                              "landscape_logo_pos": "left",
                              "landscape_graphic_badges": False, "landscape_info_pos": "auto",
                              "rating_badge_kinds": "", "rating_badge_max": 0,
                              "sash_chip_x": 0.0, "sash_edge_y": 0.5, "meta_order": "",
                              "label_font": fonts.DEFAULT_LABEL_FONT,
                              "quality_after_digital": False, "landscape_art_source": "tmdb",
                              "landscape_greyscale": False, "landscape_badge_style": "glass",
                              "landscape_greyscale_logo": False, "greyscale_logo": False,
                              "logo_shadow": "off",
                              "landscape_greyscale_rating": False, "greyscale_rating": False,
                              "landscape_badge_shape": "pill", "landscape_badge_case": "auto",
                              "landscape_separator": "bullet",
                              "landscape_badge_text_color": None, "landscape_winner_star": False,
                              "landscape_logo_scale": 1.0, "landscape_rating_badges": False,
                              "landscape_info_center": False, "landscape_rating_mode": "line",
                              "badge_quality_style": graphic_badges.DEFAULT_QUALITY_STYLE,
                              "badge_cert_style": graphic_badges.DEFAULT_CHIP_STYLE,
                              "badge_logo_style": graphic_badges.DEFAULT_CHIP_STYLE,
                              "badge_logo_scale": graphic_badges.LOGO_SCALE_DEFAULT,
                              "badge_overflow": "move",
                              "badge_legacy_style": graphic_badges.DEFAULT_LEGACY_STYLE,
                              "badge_cert_country": certifications.DEFAULT_COUNTRY,
                              "landscape_poster_crop": False,
                              "original_labels": "",
                              "anime_provider_art": "provider",
                              "landscape_anime_provider_art": "provider",
                              "landscape_poster_pick": "top",
                              "art_gain": 1.0, "bottom_gradient_curve": 0.0,
                              "logo_punch": 0.0,
                              "logo_fit": "box",
                              **{name: RequestConfig.__dataclass_fields__[name].default
                                 for name in _LANDSCAPE_BADGE_TUNING}}


def _random_backdrop(
    tmdb_data: dict, picked: str, neutral: "str | None",
    *, rng: "random.Random | None" = None,
) -> str:
    """One of TMDB's top five backdrops of the kind *picked* is (language-
    neutral when it is the neutral pick, text-bearing otherwise), for
    landscape_poster_pick=random.  Rows cached before the pools keep *picked*
    until their weekly refresh."""
    pool = (tmdb_data.get("poster_pools") or {}).get(
        "backdrops" if picked == neutral else "text_backdrops") or []
    return (rng or random).choice(pool) if len(pool) > 1 else picked


def _scale_render_cfg(cfg: "RequestConfig") -> "RequestConfig":
    """The config a render draws with, its fixed-pixel settings scaled from the
    500-wide canvas they are specified against to the one being drawn.
    Everything else in the layout is already a ratio of the canvas."""
    if cfg.poster_width == _cfg.POSTER_WIDTH:
        return cfg
    k = cfg.poster_width / _cfg.POSTER_WIDTH
    return dataclasses.replace(
        cfg,
        badge_height=max(1, round(cfg.badge_height * k)),
        badge_gap=round(cfg.badge_gap * k),
        score_glow_blur=round(cfg.score_glow_blur * k),
    )


# The TMDB metadata keys a poster pick reads, beyond the poster and backdrop
# paths: what an anime-id request swaps in to draw TMDB's art.
_TMDB_POSTER_ART_KEYS = ("text_backdrop_path", "alt_poster_path", "original_poster_path",
                         "poster_langs", "poster_pools")


# Art sources picked per media type: RequestConfig carries <name>_movie,
# <name>_tv and <name>_anime for each.
_PER_TYPE_SOURCES = ("poster_source", "landscape_art_source")
_MEDIA_KINDS = ("movie", "tv", "anime")


def _offered_art_sources(cinemeta_has_art: bool) -> dict[str, bool]:
    """The art sources this instance lets users pick.  Metahub's posters
    all carry the title and its backgrounds none, so Cinemeta is offered
    for posters only under original art and for landscape only under
    textless; the caller says which applies."""
    return {
        "tmdb": True,
        "fanart": bool(_cfg.FANART_POSTERS and _cfg.FANART_API_KEY),
        "tvdb": tvdb.poster_source_enabled(),
        "cinemeta": bool(_cfg.CINEMETA_ENABLED) and cinemeta_has_art,
    }


def _parse_per_type_source(cfg: RequestConfig, params: dict, name: str,
                           offered: dict[str, bool]) -> None:
    """Set cfg.<name>_movie/_tv/_anime.  The legacy single <name> param sets
    all three ("fanart_anime": fanart for anime, TMDB for the rest) and a
    per-type param beats it.  A source not offered parses as "tmdb", so those
    requests share the TMDB composite rather than minting an identical one."""
    legacy = (params.get(name) or "").strip().lower()
    fallbacks = ("tmdb", "tmdb", "fanart") if legacy == "fanart_anime" else (legacy,) * 3
    for kind, fallback in zip(_MEDIA_KINDS, fallbacks):
        src = (params.get(f"{name}_{kind}") or "").strip().lower() or fallback
        setattr(cfg, f"{name}_{kind}", src if offered.get(src) else "tmdb")


def _source_for(cfg: RequestConfig, name: str, media_type: str, anime: bool) -> str:
    """The <name> source a title takes: the anime choice for anime, else the
    film or series one."""
    kind = "anime" if anime else "movie" if media_type == "movie" else "tv"
    return getattr(cfg, f"{name}_{kind}")


def build_request_config(params: dict) -> RequestConfig:
    """Build a RequestConfig from raw query-param strings.

    All numeric overrides are clamped to a sensible range so a malicious or
    careless caller can't pass values that would melt a worker (e.g.
    score_glow_blur=99999 turning into a Gaussian kernel of that radius, or
    badge_height=99999 triggering a multi-GB image resize).  Bounds are
    deliberately a little more generous than the configurator sliders so
    power users can push past UI limits without bypassing safety.
    """
    cfg = RequestConfig()
    # Landscape has its own defaults for a few shared settings (see
    # _apply_landscape_defaults); they seed the config before the params are
    # read, so an explicit parameter still wins.  The landscape_-prefixed
    # overrides are folded in here too, so everything below parses one name.
    if _normalise_shape(params.get("shape")) == "landscape":
        _apply_landscape_defaults(cfg)
        params = _landscape_view(params)

    # Client profiles provide defaults only; explicit inset parameters below
    # remain authoritative for users who fine-tune either edge manually.
    _client_insets = _CLIENT_EDGE_INSETS.get(
        (params.get("primary_client") or "").strip().lower()
    )
    if _client_insets is not None:
        cfg.bar_bottom_inset, cfg.sash_badge_inset = _client_insets

    def _b(key, default): return _parse_bool(params.get(key), default)

    def _f(key, default, lo: float, hi: float):
        """Float param with hard clamp to [lo, hi]; invalid → default.
        Rounded to 3 places (the configurator sends 2): every distinct float
        is its own render and composite, so 0.0800001, 0.0800002, … would
        each be one."""
        try:
            value = float(params[key]) if key in params else None
        except (ValueError, TypeError):
            return default
        # NaN compares false against both bounds, so it would slip through
        # the clamp as whichever bound min()/max() happened to return.
        if value is None or value != value:
            return default
        return round(max(lo, min(hi, value)), 3)

    def _i(key, default, lo: int, hi: int):
        """Int param with hard clamp to [lo, hi]; invalid → default."""
        try:
            return max(lo, min(hi, int(params[key]))) if key in params else default
        except (ValueError, TypeError):
            return default

    cfg.show_award_sash         = _b("show_award_sash",        cfg.show_award_sash)
    cfg.sash_poster_color       = _b("sash_poster_color",      cfg.sash_poster_color)
    cfg.cinema_greyscale        = _b("cinema_greyscale",       cfg.cinema_greyscale)
    cfg.cinema_greyscale_skip_if_available = _b("cinema_greyscale_skip_if_available", cfg.cinema_greyscale_skip_if_available)
    cfg.cinema_greyscale_without_sash = _b("cinema_greyscale_without_sash", cfg.cinema_greyscale_without_sash)
    cfg.greyscale_logo          = _b("greyscale_logo",         cfg.greyscale_logo)
    cfg.greyscale_rating        = _b("greyscale_rating",       cfg.greyscale_rating)
    cfg.release_status_cinema_only = _b("release_status_cinema_only", cfg.release_status_cinema_only)
    cfg.release_status_dates    = _b("release_status_dates",   cfg.release_status_dates)
    cfg.airing_dates            = _b("airing_dates",           cfg.airing_dates)
    cfg.anime_foreign_sash      = _b("anime_foreign_sash",     cfg.anime_foreign_sash)
    cfg.muted                   = _b("muted",                  cfg.muted)
    cfg.score_out_of_10         = _b("score_out_of_10",        cfg.score_out_of_10)
    cfg.textless                = _b("textless",               cfg.textless)
    # top_gradient accepts off / low / medium / high.  Legacy boolean values
    # (true / false) from pre-v1.0.4 URLs map to high / off respectively so
    # cached configurator links keep working.
    _tg_raw = (params.get("top_gradient") or "").strip().lower()
    if _tg_raw in _TOP_GRADIENT_LEVELS:
        cfg.top_gradient = _tg_raw
    elif _tg_raw in ("true", "1", "yes"):
        cfg.top_gradient = "high"
    elif _tg_raw in ("false", "0", "no"):
        cfg.top_gradient = "off"
    elif _tg_raw == "custom":
        cfg.top_gradient = "custom"
    # else: leave RequestConfig default ("high")

    # bottom_gradient — same four-level enum as top.  Brand-new param so no
    # legacy boolean form to honour; unknown values fall through to the
    # RequestConfig default ("high") which matches the legacy behaviour.
    _bg_raw = (params.get("bottom_gradient") or "").strip().lower()
    if _bg_raw in _BOTTOM_GRADIENT_LEVELS:
        cfg.bottom_gradient = _bg_raw
    elif _bg_raw == "custom":
        cfg.bottom_gradient = "custom"

    cfg.top_vignette_sash_only = _b("top_vignette_sash_only", cfg.top_vignette_sash_only)
    # vignette_poster_color was a single toggle covering both bands before they were
    # split. Honour it as the default for each side so existing URLs and presets
    # keep rendering identically; an explicit per-band param wins over it.
    # Absent, each side falls back to the config's own default — which for a
    # landscape request is already the landscape one — not to a bare False.
    _vpc_legacy = params.get("vignette_poster_color")
    cfg.vignette_poster_color_top    = _b("vignette_poster_color_top",
                                          _parse_bool(_vpc_legacy, cfg.vignette_poster_color_top))
    cfg.vignette_poster_color_bottom = _b("vignette_poster_color_bottom",
                                          _parse_bool(_vpc_legacy, cfg.vignette_poster_color_bottom))
    cfg.vignette_color_saturation = _f("vignette_color_saturation", cfg.vignette_color_saturation, 0.0, 3.0)
    cfg.vignette_color_blur       = _f("vignette_color_blur",       cfg.vignette_color_blur,       0.0, 1.0)
    cfg.vignette_color_lightness  = _f("vignette_color_lightness",  cfg.vignette_color_lightness,
                                       _VIGNETTE_LIGHT_MIN, _VIGNETTE_LIGHT_MAX)
    cfg.vignette_color_ramp    = _b("vignette_color_ramp",    cfg.vignette_color_ramp)
    cfg.vignette_color_local   = _b("vignette_color_local",   cfg.vignette_color_local)
    _vc_style = str(params.get("vignette_color_style", "")).strip().lower()
    if _vc_style in _VIGNETTE_COLOR_STYLES:
        cfg.vignette_color_style = _vc_style
    # Custom band depth is a fraction of the poster height; opacity is either a
    # 0-1 fraction or a raw 0-255 alpha (see the band geometry in build_poster).
    # Unclamped, the height sized a numpy band of height x ratio rows, so
    # top_gradient_height=500 cost a gigabyte per render.
    cfg.top_gradient_opacity    = _f("top_gradient_opacity",    cfg.top_gradient_opacity,    0.0, 255.0)
    cfg.top_gradient_height     = _f("top_gradient_height",     cfg.top_gradient_height,     0.0, 1.0)
    cfg.bottom_gradient_opacity = _f("bottom_gradient_opacity", cfg.bottom_gradient_opacity, 0.0, 255.0)
    cfg.bottom_gradient_height  = _f("bottom_gradient_height",  cfg.bottom_gradient_height,  0.0, 1.0)
    # 0 is "the band's own shape"; anything else is the exponent, kept off the
    # degenerate ends (a near-zero exponent is a flat block, a huge one a line).
    cfg.bottom_gradient_curve   = _f("bottom_gradient_curve",   cfg.bottom_gradient_curve,   0.0, 4.0)
    if 0.0 < cfg.bottom_gradient_curve < 0.2:
        cfg.bottom_gradient_curve = 0.2
    cfg.art_gain                = _f("art_gain",                cfg.art_gain,                0.5, 1.0)
    cfg.hide_genre = _b("hide_genre", cfg.hide_genre)
    cfg.hide_year = _b("hide_year", cfg.hide_year)
    cfg.hide_rating = _b("hide_rating", cfg.hide_rating)
    cfg.hide_unreleased_rating = _b("hide_unreleased_rating", cfg.hide_unreleased_rating)

    cfg.shape = _normalise_shape(params.get("shape"))
    _res_raw = params.get("landscape_resolution") if cfg.shape == "landscape" else params.get("resolution")
    _res = (_res_raw or "").strip().lower()

    # Length-capped before int(): past 4300 digits int() raises (CPython's
    # conversion limit), which was an unhandled 500.
    _res_width = ({"high": 780, "hd": 780}.get(_res) if cfg.shape != "landscape" else None) or (
        int(_res) if _res.isascii() and _res.isdigit() and len(_res) <= 6 else None
    )

    if cfg.shape == "landscape":
        if _res_width in LANDSCAPE_WIDTHS:
            _res_cap = max(_cfg.MAX_LANDSCAPE_RESOLUTION, _cfg.LANDSCAPE_WIDTH)
            cfg.landscape_width = max(
                w for w in LANDSCAPE_WIDTHS
                if w <= min(_res_width, _res_cap)
            )
    else:
        if _res_width in POSTER_WIDTHS:
            _res_cap = max(_cfg.MAX_POSTER_RESOLUTION, _cfg.POSTER_WIDTH)
            cfg.poster_width = max(
                w for w in POSTER_WIDTHS
                if w <= min(_res_width, _res_cap)
            )
    _ls_art = (params.get("landscape_art") or "").strip().lower()
    if _ls_art in ("textless", "original"):
        cfg.landscape_art = _ls_art
    _ls_badge = (params.get("badge_pos") or "").strip().lower()
    if _ls_badge in ("top_left", "top_right", "bottom_left", "bottom_right", "logo"):
        cfg.landscape_badge_pos = _ls_badge
    _ls_logo = (params.get("landscape_logo_pos") or "").strip().lower()
    if _ls_logo in ("left", "right", "center", "top_left", "top_center", "top_right"):
        cfg.landscape_logo_pos = _ls_logo
    _ls_info = (params.get("landscape_info_pos") or "").strip().lower()
    if _ls_info in ("bottom_left", "bottom_center", "bottom_right", "top_left", "top_center", "top_right"):
        cfg.landscape_info_pos = _ls_info
    # Only Graphic Badges draw on landscape, so 7 is the one value that means anything.
    cfg.landscape_graphic_badges = (params.get("landscape_badge_display_mode") or "").strip() == "7"
    _ls_link = (params.get("landscape_color_link") or "").strip().lower()
    if _ls_link in ("off", "badge_follows_vignette", "vignette_follows_badge"):
        cfg.landscape_color_link = _ls_link
    cfg.landscape_badge_scale = _f("landscape_badge_scale", cfg.landscape_badge_scale, 0.5, 2.5)
    cfg.landscape_info_scale  = _f("landscape_info_scale",  cfg.landscape_info_scale,  0.5, 2.0)
    cfg.landscape_score_out_of_10 = _b("landscape_score_out_of_10", cfg.landscape_score_out_of_10)
    _lrsep = (params.get("landscape_rating_separator") or "").strip().lower()
    if _lrsep in ("bullet", "pip", "star", "bullet_star", "pip_star"):
        cfg.landscape_rating_separator = _lrsep
    elif _b("landscape_score_star", False):
        cfg.landscape_rating_separator = "star"
    if (params.get("landscape_separator") or "").strip().lower() == "pip":
        cfg.landscape_separator = "pip"
    cfg.landscape_info_center     = _b("landscape_info_center",     cfg.landscape_info_center)
    _lrm = (params.get("landscape_rating_mode") or "").strip().lower()
    if _lrm in ("line", "rating_bar", "bar"):
        cfg.landscape_rating_mode = _lrm
    cfg.landscape_greyscale       = _b("landscape_greyscale",       cfg.landscape_greyscale)
    cfg.landscape_greyscale_logo  = _b("landscape_greyscale_logo",  cfg.landscape_greyscale_logo)
    cfg.landscape_greyscale_rating = _b("landscape_greyscale_rating", cfg.landscape_greyscale_rating)
    _ls_style = (params.get("landscape_badge_style") or "").strip().lower()
    if _ls_style in ("glass", "black", "silver", "gold"):
        cfg.landscape_badge_style = _ls_style
    if (params.get("landscape_badge_shape") or "").strip().lower() == "chip":
        cfg.landscape_badge_shape = "chip"
    _ls_case = (params.get("landscape_badge_case") or "").strip().lower()
    if _ls_case in ("upper", "mixed"):
        cfg.landscape_badge_case = _ls_case
    cfg.landscape_badge_text_color = _parse_hex_color(params.get("landscape_badge_text_color"))
    cfg.landscape_winner_star     = _b("landscape_winner_star",     cfg.landscape_winner_star)
    cfg.landscape_logo_scale      = _f("landscape_logo_scale",      cfg.landscape_logo_scale, 0.5, 1.5)
    for _name, (_lo, _hi) in _LANDSCAPE_BADGE_TUNING.items():
        setattr(cfg, _name, _f(_name, getattr(cfg, _name), _lo, _hi))
    cfg.landscape_rating_badges   = _b("landscape_rating_badges",   cfg.landscape_rating_badges)

    cfg.sash_badge              = _b("sash_badge",              cfg.sash_badge)
    # sash_mode supersedes the legacy sash_badge bool; fall back to it for old
    # URLs/presets (sash_badge=true → notch, false → diagonal sash).
    _sm_raw = (params.get("sash_mode") or "").strip().lower()
    if _sm_raw in ("hidden", "sash", "notch"):
        cfg.sash_mode = _sm_raw
    elif "show_award_sash" in params and not cfg.show_award_sash:
        cfg.sash_mode = "hidden"   # legacy: sashes turned off
    elif "sash_badge" in params:
        cfg.sash_mode = "notch" if cfg.sash_badge else "sash"
    cfg.sash_badge_inset         = _f("sash_badge_inset",         cfg.sash_badge_inset,         -0.02, 0.02)
    cfg.sash_badge_pad           = _f("sash_badge_pad",           cfg.sash_badge_pad,           0.5, 1.5)
    cfg.sash_chip_y              = _f("sash_chip_y",              cfg.sash_chip_y,              -0.02, 0.15)
    cfg.sash_chip_x              = _f("sash_chip_x",              cfg.sash_chip_x,              -0.045, 0.25)
    cfg.sash_edge_y              = _f("sash_edge_y",              cfg.sash_edge_y,              0.05, 0.95)
    cfg.sash_badge_font_ratio    = _f("sash_badge_font_ratio",    cfg.sash_badge_font_ratio,    0.10, 1.0)
    cfg.sash_badge_frost_opacity = _f("sash_badge_frost_opacity", cfg.sash_badge_frost_opacity, 0.0, 1.0)
    if "sash_badge_opacity" in params:
        # 0.90 is how the dark styles draw anyway, so it shares their key.
        _op = _f("sash_badge_opacity", 0.90, 0.0, 1.0)
        cfg.sash_badge_opacity = None if _op == 0.90 else _op
    cfg.sash_badge_frost_saturation = _f("sash_badge_frost_saturation", cfg.sash_badge_frost_saturation, 0.0, 2.0)
    cfg.notch_vignette_color        = _b("notch_vignette_color", cfg.notch_vignette_color)
    cfg.sash_badge_size_w       = _f("sash_badge_size_w",       cfg.sash_badge_size_w,       0.5, 2.0)
    cfg.sash_badge_size_h       = _f("sash_badge_size_h",       cfg.sash_badge_size_h,       0.5, 2.0)
    _style_raw = params.get("sash_badge_style", cfg.sash_badge_style)
    if _style_raw in ("silver", "gold", "frosted", "black"):
        cfg.sash_badge_style = _style_raw
    _pos_raw = (params.get("sash_badge_pos") or "").strip().lower()
    if _pos_raw in ("center", "left", "right", "auto", "auto_hug", "edge_left", "edge_right"):
        cfg.sash_badge_pos = _pos_raw
    cfg.sash_length_ratio       = _f("sash_length_ratio",      cfg.sash_length_ratio,      0.8, 1.5)
    cfg.sash_height_ratio       = _f("sash_height_ratio",      cfg.sash_height_ratio,      0.06, 0.20)
    _side_raw = (params.get("sash_side") or "").strip().lower()
    if _side_raw in ("left", "right"):
        cfg.sash_side = _side_raw
    _ts_raw = (params.get("trending_style") or "").strip().lower()
    if _ts_raw in trending_rank.STYLES:
        cfg.trending_style = _ts_raw
    cfg.trending_scale  = _f("trending_scale", cfg.trending_scale, 0.5, 2.0)
    cfg.trending_label  = _b("trending_label", cfg.trending_label)
    cfg.trending_corner = _b("trending_corner", cfg.trending_corner)
    _trs_raw = (params.get("trending_ribbon_style") or "").strip().lower()
    if _trs_raw in trending_rank.RIBBON_STYLES:
        cfg.trending_ribbon_style = _trs_raw
    cfg.trending_frost_opacity    = _f("trending_frost_opacity",    cfg.trending_frost_opacity,    0.0, 1.0)
    cfg.trending_frost_saturation = _f("trending_frost_saturation", cfg.trending_frost_saturation, 0.0, 2.0)
    _tside_raw = (params.get("trending_side") or "").strip().lower()
    if _tside_raw in ("left", "right", "center"):
        cfg.trending_side = _tside_raw
    if cfg.trending_side == "center" and cfg.trending_style != "number":
        # Only the number hangs under the notch; the ribbon takes the left
        # corner, so the request shares that composite.
        cfg.trending_side = "left"
    _talign_raw = (params.get("trending_align") or "").strip().lower()
    if _talign_raw in ("center", "edge") and cfg.trending_side == "center":
        cfg.trending_align = _talign_raw
    _tsash_raw = (params.get("trending_sash") or "").strip().lower()
    if _tsash_raw in ("keep", "hide", "opposite"):
        cfg.trending_sash = _tsash_raw
    # Canonical, so spellings of one pick (and a pick of the operator's own
    # lists) share a composite.
    # Only the lists posters rank on: the other catalogs picked don't change a render.
    cfg.trending_list = trending_lists.parse(params.get(trending_lists.PARAM)).rank_token()
    cfg.wait_for_quality        = _b("wait_for_quality",        cfg.wait_for_quality)
    cfg.greyscale_no_quality    = _b("greyscale_no_quality",    cfg.greyscale_no_quality)
    cfg.quality_after_digital   = _b("quality_after_digital",   cfg.quality_after_digital)
    cfg.score_color_mode        = _i("score_color_mode",       cfg.score_color_mode,       0,   4)
    cfg.score_custom_palette    = parse_custom_score_palette(params.get("score_custom_palette"))
    cfg.badge_display_mode      = _i("badge_display_mode",     cfg.badge_display_mode,     0,   7)
    cfg.rating_display_mode     = _i("rating_display_mode",    cfg.rating_display_mode,    0,   4)

    if "show_quality_badges" in params and "badge_display_mode" not in params:
        if _parse_bool(params.get("show_quality_badges"), True):
            cfg.badge_display_mode = 1
        else:
            cfg.badge_display_mode = 0

    # Font-size ratios are multiplied by the poster width — anything above ~0.3
    # would overflow the poster; we cap at 0.5 to leave headroom for experimentation.
    cfg.accent_bar_font_size_ratio    = _f("accent_bar_font_size_ratio",    cfg.accent_bar_font_size_ratio,    0.0, 0.5)
    cfg.accent_bar_append_mode        = _i("accent_bar_append_mode",        cfg.accent_bar_append_mode,        0,   2)
    cfg.accent_bar_bottom_ratio       = _f("accent_bar_bottom_ratio",       cfg.accent_bar_bottom_ratio,       0.0, 0.5)
    if (params.get("accent_bar_style") or "").strip().lower() == "edge":
        cfg.accent_bar_style = "edge"
    cfg.numeric_score_font_size_ratio = _f("numeric_score_font_size_ratio", cfg.numeric_score_font_size_ratio, 0.0, 0.5)
    cfg.accent_bar_y_offset           = _f("accent_bar_y_offset",           cfg.accent_bar_y_offset,           0.0, 1.0)
    cfg.numeric_score_y_offset        = _f("numeric_score_y_offset",        cfg.numeric_score_y_offset,        0.0, 1.0)
    cfg.score_glow_threshold          = _i("score_glow_threshold",          cfg.score_glow_threshold,          0,   100)
    # Glow blur is a Gaussian kernel radius — cost is O(r²) per pixel, so anything
    # above ~50 starts measurably slowing the render.  Hard cap at 50.
    cfg.score_glow_blur               = _i("score_glow_blur",               cfg.score_glow_blur,               0,   50)
    cfg.score_glow_alpha              = _i("score_glow_alpha",              cfg.score_glow_alpha,              0,   255)
    _gc_raw = (params.get("score_glow_color") or "").strip().lstrip("#").lower()
    if _gc_raw == "match":
        cfg.score_glow_color = "match"
    elif len(_gc_raw) == 6 and all(ch in "0123456789abcdef" for ch in _gc_raw):
        cfg.score_glow_color = _gc_raw
    else:
        cfg.score_glow_color = ""
    cfg.minimalist_mode_font_size_ratio = _f("minimalist_mode_font_size_ratio", cfg.minimalist_mode_font_size_ratio, 0.0, 0.5)
    cfg.minimalist_mode_font_x_offset = _f("minimalist_mode_font_x_offset", cfg.minimalist_mode_font_x_offset, 0.0, 1.0)
    cfg.minimalist_mode_font_y_offset = _f("minimalist_mode_font_y_offset", cfg.minimalist_mode_font_y_offset, 0.0, 1.0)
    cfg.minimalist_append_mode = _i("minimalist_append_mode", cfg.minimalist_append_mode, 0, 3)
    cfg.minimalist_score_out_of_10 = _b("minimalist_score_out_of_10", cfg.minimalist_score_out_of_10)
    cfg.minimalist_center = _b("minimalist_center", cfg.minimalist_center)
    _msep = (params.get("minimalist_separator") or "").strip().lower()
    if _msep in ("pip", "bullet"):
        cfg.minimalist_separator = _msep
    # "star" only here: it labels the score it sits in front of, so it has
    # nothing to say between a genre and a year.
    # "bullet_star": the bullet as the separator and a ★ labelling the score.
    # "pip_star": the bar as the separator and a ★ labelling the score.
    _mrsep = (params.get("minimalist_rating_separator") or "").strip().lower()
    if _mrsep in ("pip", "bullet", "star", "bullet_star", "pip_star"):
        cfg.minimalist_rating_separator = _mrsep

    # landscape_rating_badge_list: landscape's own sites, spelled as
    # rating_badges is, so a "{shape}" URL can show different ones on each
    # layout.  Absent, landscape shows the portrait's; present but empty, none.
    # (landscape_rating_badges was the on/off switch long before.)
    _rb_raw = params.get("rating_badges")
    if cfg.shape == "landscape" and params.get("landscape_rating_badge_list") is not None:
        _rb_raw = params.get("landscape_rating_badge_list")
    cfg.rating_badges = rating_badges.parse_providers(_rb_raw)
    cfg.rating_badge_kinds = rating_badges.parse_kinds(_rb_raw)
    cfg.rating_badge_max = _i("rating_badge_max", 0, 0, 6)
    if cfg.rating_badge_max >= len([p for p in cfg.rating_badges.split(",") if p]):
        cfg.rating_badge_max = 0   # no fewer than the list: the same render as no cap
    _rbs = (params.get("rating_badge_scale") or "").strip().lower()
    if _rbs in rating_badges.SCALES:
        cfg.rating_badge_scale = _rbs
    _rbst = (params.get("rating_badge_style") or "").strip().lower()
    if _rbst in rating_badges.STYLES:
        cfg.rating_badge_style = _rbst

    cfg.bar_height_ratio        = _f("bar_height_ratio",        cfg.bar_height_ratio,        0.04, 0.20)
    cfg.bar_font_size_ratio     = _f("bar_font_size_ratio",     cfg.bar_font_size_ratio,     0.15, 0.70)
    cfg.bar_frost_opacity       = _f("bar_frost_opacity",       cfg.bar_frost_opacity,       0.0,  1.0)
    cfg.bar_frost_saturation    = _f("bar_frost_saturation",    cfg.bar_frost_saturation,    0.0,  2.0)
    cfg.frost_reference         = _b("frost_reference",         cfg.frost_reference)
    cfg.bar_bottom_inset        = _f("bar_bottom_inset",        cfg.bar_bottom_inset,        0.0,  0.10)
    _bst = (params.get("bar_style") or "").strip().lower()
    if _bst in ("frosted", "pure_black", "silver", "gold", "rating_black", "rating_frosted"):
        cfg.bar_style = _bst
    _bac = (params.get("bar_accent") or "").strip().lower()
    if _bac in ("silver", "gold", "sample", "palette_0", "palette_1", "palette_2", "palette_custom"):
        cfg.bar_accent = _bac
    cfg.bar_score_out_of_10     = _b("bar_score_out_of_10",     cfg.bar_score_out_of_10)
    _bap = (params.get("bar_append") or "").strip().lower()
    if _bap in ("rating_year", "rating", "year", "sash"):
        cfg.bar_append = _bap
    _mo = [t.strip().lower() for t in (params.get("meta_order") or "").split(",") if t.strip()]
    if sorted(_mo) == sorted(META_FIELDS):
        cfg.meta_order = ",".join(_mo)

    cfg.logo_max_w_ratio   = _f("logo_max_w_ratio",   cfg.logo_max_w_ratio,  0.0, 1.5)
    cfg.logo_max_h_ratio   = _f("logo_max_h_ratio",   cfg.logo_max_h_ratio,  0.0, 1.0)
    cfg.logo_bottom_ratio  = _f("logo_bottom_ratio",  cfg.logo_bottom_ratio, 0.0, 1.0)
    cfg.logo_bottom_anchor = _b("logo_bottom_anchor", cfg.logo_bottom_anchor)
    _lsh = (params.get("logo_shadow") or "").strip().lower()
    if _lsh in LOGO_SHADOW_CHOICES:
        cfg.logo_shadow = _lsh
    cfg.logo_punch         = _f("logo_punch",         cfg.logo_punch,         0.0, 1.0)
    _lfit = str(params.get("logo_fit", "")).strip().lower()
    if _lfit in ("box", "optical"):
        cfg.logo_fit = _lfit
    cfg.sash_winner_star   = _b("sash_winner_star",   cfg.sash_winner_star)

    # badge_height in pixels — generous enough to cover any reasonable customisation
    # but well below the size that would cost real memory on resize.
    cfg.badge_height             = _i("badge_height",             cfg.badge_height,             1,   200)
    cfg.badge_gap                = _i("badge_gap",                cfg.badge_gap,                0,   100)
    cfg.badge_anchor_x           = _f("badge_anchor_x",           cfg.badge_anchor_x,           0.0, 1.0)
    cfg.badge_anchor_y           = _f("badge_anchor_y",           cfg.badge_anchor_y,           0.0, 1.0)
    cfg.badge_min_score      = _i("badge_min_score",
                                  _i("combined_badge_min_score", cfg.badge_min_score, 2, 6),
                                  2, 6)
    cfg.combined_badge_stacked   = _b("combined_badge_stacked",   cfg.combined_badge_stacked)
    for _gname in graphic_badges.GROUP_PARAMS:
        if _gname in params:
            setattr(cfg, _gname, graphic_badges.format_group(graphic_badges.parse_group(params[_gname])))
    _cinema_style = graphic_badges.cinema_style(params.get("badge_cinema_style"))
    if _cinema_style:
        cfg.badge_cinema_style = _cinema_style
    _quality_style = graphic_badges.quality_style(params.get("badge_quality_style"))
    if _quality_style:
        cfg.badge_quality_style = _quality_style
    for _name in ("badge_cert_style", "badge_logo_style"):
        _chip_style = graphic_badges.chip_style(params.get(_name))
        if _chip_style:
            setattr(cfg, _name, _chip_style)
    cfg.badge_logo_scale = _f("badge_logo_scale", cfg.badge_logo_scale, *graphic_badges.LOGO_SCALE_RANGE)
    if (params.get("badge_overflow") or "").strip().lower() == "hide":
        cfg.badge_overflow = "hide"
    _legacy_style = graphic_badges.legacy_style(params.get("badge_legacy_style"))
    if _legacy_style:
        cfg.badge_legacy_style = _legacy_style
    cfg.badge_cert_country = certifications.country(params.get("badge_cert_country"))

    all_sources = list(_cfg.MOVIE_WEIGHTS.keys())
    cfg.movie_weights = _parse_weights(params.get("movie_weights"), all_sources)

    tv_sources = list(_cfg.TV_WEIGHTS.keys())
    cfg.tv_weights = _parse_weights(params.get("tv_weights"), tv_sources)
    cfg.anime_movie_weights = _parse_weights(
        params.get("anime_movie_weights"), list(_cfg.ANIME_MOVIE_SOURCES)
    )
    cfg.anime_tv_weights = _parse_weights(
        params.get("anime_tv_weights"), list(_cfg.ANIME_TV_SOURCES)
    )
    cfg.fallback_to_imdb = _b("fallback_to_imdb", cfg.fallback_to_imdb)
    _irs = params.get("imdb_rating_source", cfg.imdb_rating_source).strip().lower()
    cfg.imdb_rating_source = (
        _irs if _irs in ("mdblist", "dataset", "fallback") else cfg.imdb_rating_source
    )
    _trs = params.get("tmdb_rating_source", cfg.tmdb_rating_source).strip().lower()
    cfg.tmdb_rating_source = (
        _trs if _trs in ("mdblist", "direct", "fallback") else cfg.tmdb_rating_source
    )

    cfg.logo_language        = _clean_language(params.get("logo_language"), cfg.logo_language)
    cfg.logo_language_secondary = _clean_language(
        params.get("logo_language_secondary"), cfg.logo_language_secondary
    )
    if "original_labels" in params:
        cfg.original_labels = _parse_original_labels(params.get("original_labels"))
    _lf = (params.get("label_font") or "").strip().lower()
    if fonts.is_label_font(_lf):
        cfg.label_font = _lf
    _lp = parse_logo_priority(params.get("logo_priority"))
    if _lp:
        cfg.logo_priority = _lp
    elif "logo_native_fallback" in params:
        # Legacy param (boolean): true → native_original, false → native_text.
        cfg.logo_priority = "native_original" if _b("logo_native_fallback", True) else "native_text"
    _fbs = (params.get("fallback_bg_style") or "").strip().lower()
    if _fbs in ("minimal", "photoreal"):
        cfg.fallback_bg_style = _fbs
    cfg.use_original_art      = _b("use_original_art", cfg.use_original_art)
    _oas = (params.get("original_art_source") or "").strip().lower()
    if _oas in ("primary", "top_rated"):
        cfg.original_art_source = _oas
    _parse_per_type_source(cfg, params, "poster_source",
                           _offered_art_sources(cinemeta_has_art=cfg.use_original_art))
    _apa = (params.get("anime_provider_art") or "").strip().lower()
    if _apa in anime.NAMESPACES or (
            _apa in ("tmdb", "fanart", "tvdb")
            and _offered_art_sources(cinemeta_has_art=False).get(_apa)):
        cfg.anime_provider_art = _apa
    # Likewise "top" while the operator hasn't allowed random picks.  Landscape
    # draws from backdrops, which neither setting touches.
    if (params.get("poster_pick") or "").strip().lower() == "random" and _cfg.RANDOM_POSTERS:
        cfg.poster_pick = "random"
    if cfg.shape == "landscape":
        cfg.poster_source_movie = cfg.poster_source_tv = cfg.poster_source_anime = "tmdb"
        cfg.anime_provider_art = "provider"
        cfg.poster_pick = "top"
        if (params.get("landscape_anime_provider_art") or "").strip().lower() == "kitsu":
            cfg.landscape_anime_provider_art = "kitsu"
        if (params.get("landscape_poster_pick") or "").strip().lower() == "random" and _cfg.RANDOM_POSTERS:
            cfg.landscape_poster_pick = "random"
        _parse_per_type_source(
            cfg, params, "landscape_art_source",
            _offered_art_sources(cinemeta_has_art=cfg.landscape_art != "original"))
        cfg.landscape_poster_crop = _b("landscape_poster_crop", cfg.landscape_poster_crop)
    cfg.sash_priority        = _parse_sash_priority(params.get("sash_priority"))
    cfg.rating_text_color    = _parse_hex_color(params.get("rating_text_color"))
    cfg.sash_text_color      = _parse_hex_color(params.get("sash_text_color"))

    return cfg


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _resolved(value):
    return value


async def _quietly(coro) -> None:
    """Run *coro* for its side effect (a cache it fills); a failure is left
    for the real call that follows to meet and report."""
    try:
        await coro
    except Exception:
        pass


def _start_release_prefetch(client, rcfg, media_type: str, tmdb_id, tmdb_data: dict,
                            has_tmdb_id: bool, tmdb_key) -> "tuple[asyncio.Task | None, asyncio.Task | None]":
    """Start a movie's release-status and top-grossing-year lookups early.

    Both are cached (the release-info row; box_office's per-year list), so
    the calls made later in the render read what these fill.  Gated loosely
    on what could use them: a lookup that turns out unused only warms a cache
    the next render of the title would fill anyway."""
    if media_type in ("tv", "series") or not (has_tmdb_id and tmdb_key):
        return None, None
    status_task = blockbuster_task = None
    wants_status = (
        any(s in rcfg.sash_priority for s in ("release_status", *RELEASE_STATUS_SLOTS))
        or rcfg.hide_unreleased_rating or rcfg.quality_after_digital
        or rcfg.cinema_greyscale or rcfg.landscape_greyscale
        or rcfg.badge_display_mode == 7 or rcfg.landscape_graphic_badges
    )
    if wants_status:
        status_task = asyncio.create_task(_quietly(fetch_release_status(
            client, tmdb_id, tmdb_key, media_type, tmdb_data.get("tmdb_status"),
            vote_count=tmdb_data.get("vote_count"),
        )))
    year = box_office.release_year(tmdb_data.get("tmdb_release_date"))
    if year is not None and "blockbuster" in rcfg.sash_priority and rcfg.sash_mode != "hidden":
        blockbuster_task = asyncio.create_task(_quietly(
            box_office.top_grossing_ids(client, year, tmdb_key)))
    return status_task, blockbuster_task


async def _settle_prefetch(task: "asyncio.Task | None") -> None:
    """Wait for an early lookup, so the call after it reads its cache instead
    of racing it with a second request."""
    if task is not None:
        await task


async def _with_retry(coro_fn, *args, **kwargs):
    """Call coro_fn(*args, **kwargs) and retry once if FETCH_FAILED is returned."""
    result = await coro_fn(*args, **kwargs)
    if result is FETCH_FAILED:
        result = await coro_fn(*args, **kwargs)
    return result


def _text_center(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    cx: float,
    cy: float,
) -> tuple[float, float]:
    bbox = draw.textbbox((0, 0), text, font=font)
    bbox_width = bbox[2] - bbox[0]
    ascent, descent = font.getmetrics()
    x = cx - bbox_width / 2 - bbox[0]
    optical_adjust = px(ascent * 0.22)
    y = cy - (ascent + descent) / 2 - descent + optical_adjust
    return x, y


# ---------------------------------------------------------------------------
# Poster composition
# ---------------------------------------------------------------------------

# Top-vignette strength.  Each entry maps a level name to
# (top_height_ratio, top_max_alpha).  None means "don't draw the gradient
# at all".  The "high" preset matches the legacy always-on behaviour so
# existing URLs / cached posters render identically when top_gradient is
# omitted.  Tweak the values here to retune any preset.
_TOP_GRADIENT_LEVELS: dict[str, tuple[float, int] | None] = {
    "off":    None,
    "low":    (0.20, 150),
    "medium": (0.25, 190),
    "high":   (0.40, 220),
}

# Bottom-vignette strength.  Same shape as the top gradient — (height_ratio,
# max_alpha).  Defaults to "high" which matches the legacy alpha-255 / 50%-
# height fade.  The previous auto-softening for Minimalist/Compact rating
# modes is dropped now that users can pick the level themselves; if you
# liked the softer look on those modes, set bottom_vignette=medium.
_BOTTOM_GRADIENT_LEVELS: dict[str, tuple[float, int] | None] = {
    "off":    None,
    "low":    (0.30, 180),
    "medium": (0.40, 210),
    "high":   (0.50, 225),
}
# Easing exponent shared across all bottom-gradient presets — controls the
# curve shape (1.0 = linear; >1 starts darker at the bottom and fades faster
# at the top).  Decoupled from strength so retuning one doesn't affect the
# other.
_BOTTOM_GRADIENT_CURVE = 1.5

# --- Poster-coloured vignette ------------------------------------------------
# The colour itself is picked and painted by the fog functions further down (see
# "Fog colour"); these are the settings and gates they share with the rest of
# the band.
#
# Top of the configurator's Colour Saturation range.  The slider is scaled
# around its tuned default (_FOG_SAT_REF), and this is also what the levelling
# pass reads as "fully asked for".
_VIGNETTE_SAT_FULL = 3.0
# Range of the Lightness slider, scaled around its tuned default (_FOG_LIGHT_REF).
_VIGNETTE_LIGHT_MIN = 0.4
_VIGNETTE_LIGHT_MAX = 2.5
# Noise gate on sampled colour, in chroma (max - min channel, 0-1): below _FLOOR
# a pixel or cell is treated as colourless, reaching full trust at _SOLID.
# Deliberately generous — this exists only to reject greyscale art and
# near-black shadow noise, NOT to scale down honestly muted palettes.
_VIGNETTE_HUE_FLOOR = 0.02
_VIGNETTE_HUE_SOLID = 0.08
# The colour vote is a hue histogram of this many bins.  Colour in real art is
# spread over neighbouring hues — a sunset is not one hue but a band of them — so
# support is measured over a family of ±_SPAN bins (≈ ±30°), not a single slice.
_VIGNETTE_HUE_BINS = 36
_VIGNETTE_HUE_SPAN = 3
# A pixel too dark to read as a colour doesn't get a vote at all, however
# chromatic it measures.  This is where invented reds come from, and why they are
# nearly always red: black in real artwork is not neutral.  The Wire's lower half
# is RGB (13, 4, 3) — the eye calls that black, but it is HSV Saturation 0.79 at
# hue 0.02, and there is enough of it to outvote the poster's actual yellow.  Film
# stock, colour grading and chroma subsampling all leave warm residue in the
# shadows; almost nothing leaves green or blue residue there.
_VIGNETTE_DARK_FLOOR = 0.06   # below this Value a pixel's hue is discarded
_VIGNETTE_DARK_SOLID = 0.16   # ...and above this it is trusted in full
# Confidence a band has to reach before a frosted notch (or a landscape badge) is
# allowed to match it.  Below this the band's colour is a guess, and the one
# thing on the poster wearing it would be the element asked to agree with it.
_VIGNETTE_MATCH_MIN_CONF = 0.35


def _vignette_level_band(
    image: Image.Image, box: tuple[int, int, int, int], ramp: Image.Image, amount: float
) -> None:
    """Darken over-bright artwork inside one vignette band, in place.

    The tint is composited *over* the art at the vignette's alpha, so whatever the
    art does at (1 - alpha) lands in the result untouched.  That is the entire
    reason a poster whose bottom is white cloud reads pale next to one whose bottom
    is dark, at identical settings — the tint contributes the same to both.  This
    scales the bright case down so the bleed-through is comparable, weighted by the
    same alpha ramp so there is no seam, and scaled by ``amount`` — how hard the
    two sliders are asking for a wash at all — so a faint one doesn't aggressively
    regrade the poster.

    ``amount`` deliberately does *not* include the tint's confidence.  Hue
    confidence answers "is this the poster's colour", which has nothing to do with
    how much art should show through; letting it in meant the posters whose hue was
    least trusted — the near-monochrome ones — were also the only ones that kept
    their art legible under the band, which is exactly the inconsistency this
    function exists to remove.

    The bleed is judged locally, over a wide blur of the art's luminance, not as
    one mean for the whole band.  A single scale factor treated a band that is
    half white cloud and half shadow as uniformly mid-grey: the cloud still
    punched through as a bright patch in the fog, and the shadow was darkened for
    nothing.  Levelling each region to the same budget is what makes the fog read
    as one even density across the width.  The blur is wide enough that the
    factor itself has no detail to show — it only ever describes areas.

    Only ever darkens: art already below the bleed budget is left exactly alone.
    """
    if amount <= 0:
        return
    x0, y0, x1, y1 = box
    prof = np.asarray(ramp, dtype=np.float32)
    peak = float(prof.max())
    if peak <= 0:
        return
    band = image.crop(box)
    arr  = np.asarray(band, dtype=np.float32).copy()
    # Low-frequency luminance of the art, i.e. what reaches the eye through the
    # fog once the frost has taken the detail away.  Reduced, blurred and scaled
    # back up — the radius is a large fraction of the band, so this is far
    # cheaper than a full-size Gaussian and indistinguishable from one.
    radius = max(1.0, (x1 - x0) * _VIGNETTE_LEVEL_RADIUS)
    shrink = max(1, int(radius / 4))
    luma   = band.convert("L")
    if shrink > 1:
        luma = luma.resize((max(1, luma.width // shrink), max(1, luma.height // shrink)),
                           Image.Resampling.BOX)
    luma = luma.filter(ImageFilter.GaussianBlur(radius / shrink))
    luma = np.asarray(luma.resize(band.size, Image.Resampling.BILINEAR), dtype=np.float32)
    bleed = (1.0 - peak / 255.0) * np.maximum(luma, 1e-3)
    k = np.clip(_VIGNETTE_ART_BLEED / bleed, _VIGNETTE_LEVEL_FLOOR, 1.0)
    k = 1.0 - (1.0 - k) * min(1.0, amount)
    # Weighted by the band's own ramp, so levelling fades in with the fog and
    # there is no seam where it starts.
    k = 1.0 - (1.0 - k) * (prof / peak)
    # Scale the RGB channels only — an RGBA band keeps its alpha.
    arr[..., :3] *= k[..., None]
    image.paste(Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)), (x0, y0))


def _vignette_hue_gate(field: np.ndarray) -> np.ndarray:
    """0–1 confidence that each cell of ``field`` carries a usable hue.

    Keyed on chroma — HSV Value x Saturation, which reduces to (max - min) / 255 —
    so it rejects white, grey and near-black equally, and accepts a dark but vivid
    hue.  0 means there is nothing there worth tinting from.
    """
    maxc = field.max(axis=-1)
    minc = field.min(axis=-1)
    chroma = np.where(maxc > 0, (maxc - minc) / 255.0, 0.0)
    return np.clip(
        (chroma - _VIGNETTE_HUE_FLOOR) / (_VIGNETTE_HUE_SOLID - _VIGNETTE_HUE_FLOOR), 0.0, 1.0
    )
# Horizontal resolution the band is reduced to at blur=0, before being smoothed
# back up.  High enough that the band visibly follows the art (which is the whole
# point of the low end of the slider), low enough that faces and title text stay
# a colour haze rather than a legible ghost.
_VIGNETTE_TINT_COLUMNS = 64
# Easing exponents for the blur slider.  Both are front-loaded so the flattening
# is obvious within the first half of the travel — at a linear ramp the top end
# was indistinguishable from the bottom, since even a coarse sample is already
# smooth once it has been scaled back up.
_VIGNETTE_BLUR_DETAIL_CURVE = 3.0   # how fast the sampled detail collapses
_VIGNETTE_BLUR_MIX_CURVE    = 0.7   # how fast it commits to the flat dominant colour
# Peak Gaussian radius applied to the artwork inside the band, as a fraction of
# poster width so it is resolution-independent.  Flattening the *tint* alone left
# the art underneath perfectly sharp, which reads as a plain colour cast rather
# than as blur; frosting the art is what actually sells the top of the slider.
# The ceiling is what decides whether a busy poster (a spider's legs, a cartoon
# background) reads as a deliberate wash or as colour sprayed over legible art —
# at 0.09 even the top of the slider left too much of it standing.  Returns
# diminish fast above this: a Gaussian takes away detail but not contrast, so
# doubling the radius again buys a few percent where the bleed budget below buys
# a third.  Frosting the art is what sells the top of the slider; levelling it is
# what makes the top of the slider look the same on every poster.
_VIGNETTE_BLUR_MAX_RATIO = 0.24
# Fractions of that radius the frost interpolates between with depth, sharp art
# first.  Spaced geometrically because blur is perceived that way — the step
# from 0 to an eighth of the radius is as visible as the step from half to all
# of it.
_VIGNETTE_FROST_LEVELS = (0.0, 0.125, 0.25, 0.5, 1.0)
# How much of the artwork's own luminance the band tolerates bleeding through the
# vignette, in luma units at peak alpha.  The tint's own contribution is already
# near-constant across posters (~33); what made a bright poster look washed next
# to a dark one was purely this bleed — a poster whose bottom is white cloud sends
# ~30 luma through a "high" vignette, a dark one ~3.  Levelling only ever darkens,
# so dark art is untouched by construction and can never be made worse.
#
# This budget, not the blur radius, is what decides whether a band reads as mist
# or as art seen through a colour cast: blur removes *detail* but keeps contrast,
# and it is surviving contrast that the eye reads as "the background is still
# there".  Doubling the radius barely moves that; halving the budget does.
_VIGNETTE_ART_BLEED  = 3.0
# ...and the floor has to be low enough for the budget to be reachable on bright
# art.  At 0.30 a poster whose band is white paper or cloud hit the floor before
# it hit the budget, so the very posters that showed the most kept showing it.
_VIGNETTE_LEVEL_FLOOR = 0.12   # never darken the art below this fraction
# Radius of the luminance blur levelling is judged over, as a fraction of band
# width.  Wide enough that the levelling factor describes regions — a patch of
# sky, a lit face — and never follows an edge, which would print a dark halo
# around it.
_VIGNETTE_LEVEL_RADIUS = 0.08
# Columns the two-tone ramp is drawn at.  It needs its own floor because the blur
# slider collapses the sample to a single cell at the top end, which would leave
# the ramp with nowhere to ramp.
_VIGNETTE_RAMP_COLUMNS = 24
# Depth of the seam above a band's inner edge, as a fraction of the poster, that
# the fog pick counts as art the band covers (see _fog_pick's cover_box): the
# join the eye sees is the band and the strip of art it fades out into.
_VIGNETTE_SEAM_H = 0.08


# --- Fog colour -----------------------------------------------------------------
# The tinted band is a fog made of a colour the poster already has.  It used to
# land every poster on one fixed intensity and take only the hue from the art,
# which was consistent and looked like an overlay: a vivid orange poster got a
# mud-brown band (dark orange with its chroma capped *is* brown), a pale pink one
# got a maroon more saturated than anything in it.  The fog now keeps the colour's
# own hue and nearly its own chroma and changes only its lightness, so the band
# reads as that colour in shadow — part of the poster, not a third colour on it.
#
# Everything below works in OKLab / OKLCH, where lightness and chroma are what the
# eye sees; HSV Value and Saturation are neither.
_OKLAB_M1 = np.array([[0.4122214708, 0.5363325363, 0.0514459929],
                      [0.2119034982, 0.6806995451, 0.1073969566],
                      [0.0883024619, 0.2817188376, 0.6299787005]], dtype=np.float32)
_OKLAB_M2 = np.array([[0.2104542553, 0.7936177850, -0.0040720468],
                      [1.9779984951, -2.4285922050, 0.4505937099],
                      [0.0259040371, 0.7827717662, -0.8086757660]], dtype=np.float32)
_OKLAB_M1_INV = np.linalg.inv(_OKLAB_M1).astype(np.float32)
_OKLAB_M2_INV = np.linalg.inv(_OKLAB_M2).astype(np.float32)

# Per-pixel weight in the colour vote reaches full at this chroma (max - min
# channel, 0-1).  Area-led rather than chroma-led: a muted cast that covers half
# the poster has to outvote a vivid accent covering a twentieth of it, which is
# what let a red dress decide Battlestar's colour over the room she stands in.
_FOG_CHROMA_FULL = 0.12
# Skin, and the skin-coloured things around it — wood, hair, tan clothing, at any
# brightness — count a quarter.  Posters that are mostly people were the worst
# outputs: the warm mass always won and the band came out brown.
_FOG_SKIN_WEIGHT = 0.25
# The art the band covers counts this much extra on top of the whole poster.  A
# colour there is the one the fog replaces, so matching it is what makes the join
# disappear — The Paper's teal carpet, Shogun's teal ground.  A bonus rather than
# a requirement, because the covered art is often neutral (white paper, black
# floor), and then the poster's most prominent colour elsewhere is the right one.
_FOG_COVER_BONUS = 1.5
# Support (weighted share of the poster in one hue family) below which the colour
# is not trusted at all, and at which it is trusted fully.
_FOG_SUPPORT_LOW  = 0.006
_FOG_SUPPORT_FULL = 0.030
# Lightness of the fog, OKLab L.  Taken mostly from the colour itself and a
# quarter from the art it covers, each capped at _ART_CAP, then clamped: the top
# of the range is where white labels still read, the bottom where a colour is
# still visibly a colour rather than black.
_FOG_L_ART_CAP = 0.52
_FOG_L_MIN     = 0.24
_FOG_L_MAX     = 0.48
_FOG_L_COVER   = 0.25
# How much chroma survives the darkening: chroma × (L_fog / L_art) ** this.  Low,
# because the same chroma at a lower lightness is what reads as "the same colour
# in shade"; scaling chroma with lightness is what turned every band to mud.
_FOG_CHROMA_KEEP = 0.25
# Yellows and oranges can't be darkened in place — dark yellow is olive, dark
# orange is brown.  Painters shift them toward red as they go into shadow, and so
# does this: hues between _WARM_LO and _WARM_HI (OKLCH degrees) move toward
# _WARM_TO in proportion to how far they were darkened, gaining a little chroma.
_FOG_WARM_LO, _FOG_WARM_HI, _FOG_WARM_TO = 45.0, 115.0, 40.0
# Faces don't vote at all.  Colour alone can't tell skin from sand or a sepia
# grade, so the quarter weight above is all the colour test can safely do; a
# detected face box can.  Skin-coloured pixels inside a face box — padded to
# take in hair, ears and neck — are dropped outright.  A cast of people in dark
# uniforms against black (Stargate SG-1) otherwise came out a pink-brown fog,
# the one colour on the poster being their faces.
_FOG_FACE_PAD_X    = 0.35   # of the box width, each side
_FOG_FACE_PAD_UP   = 0.35   # of the box height, above
_FOG_FACE_PAD_DOWN = 0.90   # of the box height, below (chin, neck)
_FOG_FACE_MIN_SCORE = 0.75
# When nothing on the poster is trustworthy colour — below this confidence — the
# fog doesn't fade to black or settle for the least bad candidate.  It takes the
# complement of the poster's overall cast instead, and a neutral or black poster
# gets a deep blue: a colour that sits with the art rather than one borrowed from
# something in it that was never meant to be its colour.
_FOG_FALLBACK_CONF = 0.35
_FOG_FALLBACK_L    = 0.42
_FOG_FALLBACK_C    = 0.08
_FOG_FALLBACK_HUE  = 255.0   # OKLCH degrees: a deep blue
_FOG_CAST_MIN_C    = 0.015   # below this the cast is neutral, and blue it is
# "muted" style: every poster's fog at nearly one dark lightness, and only a
# fraction of the colour's chroma, capped — a calm, cinematic tone of the
# poster's colour rather than the colour itself in shade.  Hue is kept exactly;
# at this little chroma a dark yellow reads as a warm khaki, not as mud, so the
# warm shift _fog_paint needs isn't needed here.
_FOG_MUTED_L      = 0.30    # at an art lightness of 0.5
_FOG_MUTED_L_TILT = 0.12    # how far lighter / darker art moves it
_FOG_MUTED_L_MIN  = 0.24
_FOG_MUTED_L_MAX  = 0.38
_FOG_MUTED_C_KEEP = 0.45
_FOG_MUTED_C_MAX  = 0.065
_VIGNETTE_COLOR_STYLES = ("shade", "muted", "reference")
# The tuned defaults the saturation and lightness sliders are scaled around.
_FOG_SAT_REF   = 2.5
_FOG_LIGHT_REF = 1.3
# Two-tone: a second family qualifies when it scores at least _SHARE of the
# primary, has at least _MIN_C chroma, and sits _MIN_HUE-_MAX_HUE degrees away.
# Analogous pairs only: a red-orange into a magenta, a teal into a deep blue.
# Complementary pairs (Supergirl's blue and red, Shogun's teal and red) blend
# through a neutral in the middle and read as two unrelated colours.
_FOG_RAMP_SHARE   = 0.25
_FOG_RAMP_MIN_C   = 0.06
_FOG_RAMP_MIN_HUE = 30.0
_FOG_RAMP_MAX_HUE = 110.0


# Precomputed 256-entry sRGB→linear LUT (float32) so uint8 inputs skip the
# expensive per-pixel ** 2.4 pow.
_SRGB_U8_C = np.arange(256, dtype=np.float32) / 255.0
_SRGB_TO_LIN_LUT = np.where(
    _SRGB_U8_C <= 0.04045, _SRGB_U8_C / 12.92, ((_SRGB_U8_C + 0.055) / 1.055) ** 2.4
).astype(np.float32)
del _SRGB_U8_C


def _srgb_to_oklab(rgb: np.ndarray) -> np.ndarray:
    """sRGB (..., 3) on 0-255 → OKLab (..., 3)."""
    arr = np.asarray(rgb)
    if arr.dtype == np.uint8:
        lin = _SRGB_TO_LIN_LUT[arr]
    else:
        c = np.clip(arr.astype(np.float32, copy=False), 0.0, 255.0) / 255.0
        lin = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    return np.cbrt(lin @ _OKLAB_M1.T) @ _OKLAB_M2.T


def _oklab_to_linear(lab: np.ndarray) -> np.ndarray:
    return ((lab @ _OKLAB_M2_INV.T) ** 3) @ _OKLAB_M1_INV.T


def _oklab_to_srgb(lab: np.ndarray) -> np.ndarray:
    """OKLab (..., 3) → sRGB (..., 3) on 0-255, clipped."""
    lin = np.clip(_oklab_to_linear(lab), 0.0, 1.0)
    return 255.0 * np.where(lin <= 0.0031308, lin * 12.92,
                            1.055 * lin ** (1.0 / 2.4) - 0.055)


def _oklch_to_srgb(L: np.ndarray, C: np.ndarray, h: np.ndarray) -> np.ndarray:
    """OKLCH (h in degrees) → sRGB 0-255, reducing chroma until it fits the gamut
    so the hue and lightness asked for are the ones delivered."""
    L, C, h = (np.asarray(x, dtype=np.float32) for x in (L, C, h))
    ca, sa = np.cos(np.radians(h)), np.sin(np.radians(h))

    def _fits(c):
        lin = _oklab_to_linear(np.stack([L, c * ca, c * sa], axis=-1))
        return (lin.min(axis=-1) >= -1e-4) & (lin.max(axis=-1) <= 1.0 + 1e-4)

    ok = _fits(C)
    if not bool(np.all(ok)):
        lo, hi = np.zeros_like(C), C.copy()
        for _ in range(14):                     # bisection on chroma, per cell
            mid = (lo + hi) / 2
            fit = _fits(mid)
            lo, hi = np.where(fit, mid, lo), np.where(fit, hi, mid)
        C = np.where(ok, C, lo)
    return _oklab_to_srgb(np.stack([L, C * ca, C * sa], axis=-1))


def _downsample_rgb_64(img: Image.Image) -> np.ndarray:
    """64x64 uint8 RGB area-average of *img*.  PIL's separable BOX filter on RGB
    is ~2-6x faster than OpenCV's generic non-integer INTER_AREA loop."""
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    if rgb.size == (64, 64):
        return np.asarray(rgb)
    return np.asarray(rgb.resize((64, 64), Image.Resampling.BOX))


def _fog_profile(
    img: Image.Image, faces: list[tuple[float, float, float, float]] | None = None,
    _rgb64: np.ndarray | None = None,
) -> dict:
    """Per-pixel OKLab, HSV hue and vote weight of a 64x64 reduction, plus the
    per-hue-family support curve (same 36 bins and ±3 family as the old pick).

    ``faces`` are (x, y, w, h) boxes in ``img``'s own pixels; skin-coloured
    pixels inside them (padded, see _FOG_FACE_PAD_*) get no vote.  ``face`` in
    the result marks those pixels, so the fallback cast can skip them too."""
    rgb64 = _rgb64 if _rgb64 is not None else _downsample_rgb_64(img)
    a = rgb64.astype(np.float32) / 255.0
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    maxc   = a.max(axis=-1)
    chroma = maxc - a.min(axis=-1)
    safe   = np.maximum(chroma, 1e-6)
    hue = np.where(maxc == r, ((g - b) / safe) % 6.0,
          np.where(maxc == g, (b - r) / safe + 2.0, (r - g) / safe + 4.0)) / 6.0
    sat = np.where(maxc > 0, chroma / np.maximum(maxc, 1e-6), 0.0)
    skin = ((r > g) & (g > b) & (hue >= 0.01) & (hue <= 0.12)
            & (sat >= 0.15) & (sat <= 0.75) & (maxc >= 0.12))
    w = np.clip((chroma - _VIGNETTE_HUE_FLOOR) / (_FOG_CHROMA_FULL - _VIGNETTE_HUE_FLOOR), 0.0, 1.0)
    w = w * np.where(skin, _FOG_SKIN_WEIGHT, 1.0)
    face = np.zeros_like(skin)
    if faces:
        gh, gw = skin.shape
        ys = (np.arange(gh) + 0.5) / gh * img.height
        xs = (np.arange(gw) + 0.5) / gw * img.width
        for fx, fy, fw, fh in faces:
            inx = (xs >= fx - fw * _FOG_FACE_PAD_X) & (xs <= fx + fw * (1 + _FOG_FACE_PAD_X))
            iny = (ys >= fy - fh * _FOG_FACE_PAD_UP) & (ys <= fy + fh * (1 + _FOG_FACE_PAD_DOWN))
            face |= iny[:, None] & inx[None, :]
        face &= skin
        w = np.where(face, 0.0, w)
    w = w * np.clip((maxc - _VIGNETTE_DARK_FLOOR)
                    / (_VIGNETTE_DARK_SOLID - _VIGNETTE_DARK_FLOOR), 0.0, 1.0)
    idx  = np.minimum((hue * _VIGNETTE_HUE_BINS).astype(np.int32), _VIGNETTE_HUE_BINS - 1)
    hist = np.bincount(idx.ravel(), weights=w.ravel(),
                       minlength=_VIGNETTE_HUE_BINS) / w.size
    support = np.zeros(_VIGNETTE_HUE_BINS, dtype=np.float64)
    for offset in range(-_VIGNETTE_HUE_SPAN, _VIGNETTE_HUE_SPAN + 1):
        support += (1.0 - abs(offset) / (_VIGNETTE_HUE_SPAN + 1)) * np.roll(hist, -offset)
    return {
        "lab": _srgb_to_oklab(rgb64.reshape(-1, 3)),
        "hue": hue.reshape(-1), "w": w.reshape(-1), "support": support,
        "x": np.tile(np.linspace(0.0, 1.0, a.shape[1]), a.shape[0]),
        "face": face.reshape(-1),
    }


def _fog_family(prof: dict, peak: int) -> tuple[np.ndarray, float] | None:
    """(representative OKLab, horizontal centroid 0-1) of one hue family.

    The representative is the mean of the family's *more vivid* half by weight, so
    a pink dress on white paper comes back as the dress's pink rather than as the
    pinkish white an average of every pink-leaning pixel would give."""
    centre = (peak + 0.5) / _VIGNETTE_HUE_BINS
    dh = np.abs(prof["hue"] - centre)
    dh = np.minimum(dh, 1.0 - dh)
    m  = (dh <= (_VIGNETTE_HUE_SPAN + 0.5) / _VIGNETTE_HUE_BINS) * prof["w"]
    m_sum = float(m.sum())
    if m_sum <= 0:
        return None
    lab = prof["lab"]
    # Chroma & sort order depend only on prof["lab"]; cache once per profile
    # rather than re-sorting 4096 pixels for every candidate ramp bin.
    C = prof.get("_C")
    if C is None:
        C = np.hypot(lab[:, 1], lab[:, 2])
        order = np.argsort(C)
        prof["_C"] = C
        prof["_order"] = order
    else:
        order = prof["_order"]
    cum   = np.cumsum(m[order])
    cut   = C[order][min(len(C) - 1, int(np.searchsorted(cum, 0.5 * cum[-1])))]
    mv    = m * (C >= cut)
    return ((lab * mv[:, None]).sum(axis=0) / mv.sum(),
            float((prof["x"] * m).sum() / m_sum))


def _fog_complement(prof: dict) -> tuple[float, float, float]:
    """The fallback fog colour: the complement of the poster's overall cast, or a
    deep blue when the cast is neutral.  See _FOG_FALLBACK_*.

    The cast is the mean OKLab a/b of every pixel that is neither near-black nor
    a face — what the poster leans toward as a whole, however faintly."""
    lab  = prof["lab"]
    keep = (lab[:, 0] > 0.12) & ~prof["face"]
    cast = lab[keep, 1:].mean(axis=0) if keep.any() else np.zeros(2, dtype=np.float32)
    if float(np.hypot(*cast)) < _FOG_CAST_MIN_C:
        hue = _FOG_FALLBACK_HUE
    else:
        hue = (float(np.degrees(np.arctan2(cast[1], cast[0]))) + 180.0) % 360.0
    rgb = _oklch_to_srgb(np.float32(_FOG_FALLBACK_L), np.float32(_FOG_FALLBACK_C), np.float32(hue))
    return tuple(float(c) for c in rgb)


_FACE_BOX_MEM_MAX = 512
_FACE_BOX_MEM_LOCK = threading.Lock()
_FACE_BOX_MEM: OrderedDict[tuple[str, str], list] = OrderedDict()


def _fog_faces(poster: Image.Image, _rgb64: np.ndarray | None = None) -> list[tuple[float, float, float, float]]:
    """Face boxes (x, y, w, h) to keep out of the fog's colour vote.  Confident
    detections only: a borderline YuNet hit is as likely to be a cushion (see
    face_detect.detect_faces), and dropping skin-coloured pixels there would take
    a real colour out of the vote.  Empty when detection is unavailable."""
    try:
        import cache as _cache_mod
        import face_detect
        # Hash a 64x64 area average (12 KB) instead of the full 1.5-3.7 MB raw
        # RGBA buffer (~25x faster; every pixel still contributes to the digest,
        # and the same 64x64 sample is reused by _fog_profile).
        if poster.width * poster.height > 64 * 64:
            fp = _rgb64 if _rgb64 is not None else _downsample_rgb_64(poster)
            digest = hashlib.blake2b(fp.data, digest_size=16).hexdigest()
        else:
            digest = hashlib.blake2b(poster.tobytes(), digest_size=16).hexdigest()
        key = f"{face_detect.DETECTOR_SIGNATURE}:{poster.mode}:{poster.width}x{poster.height}:64:{digest}"
        mem_key = (_cache_mod.DB_PATH, key)
        with _FACE_BOX_MEM_LOCK:
            boxes = _FACE_BOX_MEM.get(mem_key)
            if boxes is not None:
                _FACE_BOX_MEM.move_to_end(mem_key)
        if boxes is None:
            boxes = get_cached_face_boxes(key)
            if boxes is None:
                boxes = face_detect.detect_face_boxes(poster)
                if face_detect.available():
                    set_cached_face_boxes(key, boxes)
                    with _FACE_BOX_MEM_LOCK:
                        _FACE_BOX_MEM[mem_key] = boxes
                        if len(_FACE_BOX_MEM) > _FACE_BOX_MEM_MAX:
                            _FACE_BOX_MEM.popitem(last=False)
            else:
                with _FACE_BOX_MEM_LOCK:
                    _FACE_BOX_MEM[mem_key] = boxes
                    if len(_FACE_BOX_MEM) > _FACE_BOX_MEM_MAX:
                        _FACE_BOX_MEM.popitem(last=False)
        return [(x, y, w, h) for x, y, w, h, score in boxes
                if score >= _FOG_FACE_MIN_SCORE]
    except Exception:
        return []


def _fog_pick(
    poster: Image.Image, cover_box: tuple[int, int, int, int], local: bool, want_ramp: bool,
    faces: list[tuple[float, float, float, float]] | None = None,
    _whole: dict | None = None,
) -> tuple[tuple[float, float, float] | None, float, tuple[float, float, float] | None, float]:
    """(primary, confidence, secondary, cover_lightness) for one fog band.

    ``cover_box`` is the art the band will cover plus its seam.  The candidates are
    the poster's own hue families; each scores its support over the whole poster
    plus _FOG_COVER_BONUS times its support over the covered art (only when
    ``local`` — "Blend Into Nearby Art" — is on).  The winner is returned as the
    family's representative colour, not as a fog colour: _fog_paint does the
    darkening, per cell, so the local end of the blur slider maps the same way.

    ``secondary`` is the best analogous family (see _FOG_RAMP_*), ordered so the
    two ends of the ramp sit on the side of the poster each colour is on.

    ``faces`` are (x, y, w, h) boxes in ``poster`` pixels, kept out of the vote.
    Below _FOG_FALLBACK_CONF the pick gives up on the art's colours and returns
    the complement of its cast (see _fog_complement) at full confidence.
    """
    cx0, cy0 = cover_box[0], cover_box[1]
    whole = _whole if _whole is not None else _fog_profile(poster, faces)
    cover = _fog_profile(poster.crop(cover_box),
                         [(x - cx0, y - cy0, w, h) for x, y, w, h in faces or ()])
    score = whole["support"] + (_FOG_COVER_BONUS * cover["support"] if local else 0.0)
    peak  = int(np.argmax(score))
    conf  = float(np.clip((whole["support"][peak] - _FOG_SUPPORT_LOW)
                          / (_FOG_SUPPORT_FULL - _FOG_SUPPORT_LOW), 0.0, 1.0))
    cover_l = float(np.median(cover["lab"][:, 0]))
    fam = _fog_family(whole, peak)
    if fam is None or conf < _FOG_FALLBACK_CONF:
        return _fog_complement(whole), 1.0, None, cover_l
    p_lab, p_x = fam
    primary = tuple(float(c) for c in _oklab_to_srgb(p_lab))
    secondary = None
    if want_ramp and conf > 0:
        p_h = np.degrees(np.arctan2(p_lab[2], p_lab[1]))
        best = 0.0
        for q in range(_VIGNETTE_HUE_BINS):
            if score[q] < _FOG_RAMP_SHARE * score[peak] or score[q] <= best:
                continue
            f2 = _fog_family(whole, q)
            if f2 is None or np.hypot(f2[0][1], f2[0][2]) < _FOG_RAMP_MIN_C:
                continue
            dh = abs((np.degrees(np.arctan2(f2[0][2], f2[0][1])) - p_h + 180.0) % 360.0 - 180.0)
            if _FOG_RAMP_MIN_HUE <= dh <= _FOG_RAMP_MAX_HUE:
                best, secondary, s_x = float(score[q]), tuple(float(c) for c in _oklab_to_srgb(f2[0])), f2[1]
        if secondary is not None and s_x < p_x:
            primary, secondary = secondary, primary      # ramp runs left to right
    return primary, conf, secondary, cover_l


def _fog_paint(
    rgb: np.ndarray, cover_l: float | None, confidence: float,
    saturation: float, lightness: float,
) -> np.ndarray:
    """Colours the poster has (..., 3) → the fog colours to paint, same shape.

    Keeps each colour's hue and nearly all its chroma (_FOG_CHROMA_KEEP) and moves
    its lightness into the fog's range (_FOG_L_*), leaning a quarter toward the
    art the band covers.  Warm hues shift toward red as they darken rather than
    going olive or brown (_FOG_WARM_*).  ``confidence`` drains chroma and some of
    the lightness, so a poster with no trustworthy colour gets a dark neutral.
    """
    lab = _srgb_to_oklab(rgb)
    L = lab[..., 0]
    C = np.hypot(lab[..., 1], lab[..., 2])
    h = np.degrees(np.arctan2(lab[..., 2], lab[..., 1])) % 360.0
    art_l = np.minimum(L, _FOG_L_ART_CAP)
    cov_l = art_l if cover_l is None else min(cover_l, _FOG_L_ART_CAP)
    Lf = np.clip((1.0 - _FOG_L_COVER) * art_l + _FOG_L_COVER * cov_l, _FOG_L_MIN, _FOG_L_MAX)
    k  = np.minimum(1.0, Lf / np.maximum(L, 1e-6))
    Cf = C * k ** _FOG_CHROMA_KEEP
    warm = (h > _FOG_WARM_LO) & (h < _FOG_WARM_HI) & (k < 0.9)
    h  = np.where(warm, h - (h - _FOG_WARM_TO) * np.clip((1.0 - k) * 1.2, 0.0, 0.6), h)
    Cf = np.where(warm, Cf * 1.1, Cf)
    conf = max(0.0, min(1.0, confidence))
    Cf = Cf * conf * max(0.0, saturation) / _FOG_SAT_REF
    Lf = Lf * (0.4 + 0.6 * conf) * min(_VIGNETTE_LIGHT_MAX, max(_VIGNETTE_LIGHT_MIN, lightness)) / _FOG_LIGHT_REF
    return _oklch_to_srgb(np.clip(Lf, 0.0, 0.9), Cf, h)


def _fog_paint_muted(rgb: np.ndarray, confidence: float) -> np.ndarray:
    """Colours the poster has (..., 3) → the "muted" style's fog colours.

    See _FOG_MUTED_*.  ``confidence`` drains chroma only: the depth of a muted
    band is the same whatever it found, which is most of why a row of them reads
    as one calm shelf.  The fallback's complement comes out as a faint slate."""
    lab = _srgb_to_oklab(rgb)
    L = lab[..., 0]
    C = np.hypot(lab[..., 1], lab[..., 2])
    h = np.degrees(np.arctan2(lab[..., 2], lab[..., 1])) % 360.0
    Lf = np.clip(_FOG_MUTED_L + _FOG_MUTED_L_TILT * (np.minimum(L, 0.8) - 0.5),
                 _FOG_MUTED_L_MIN, _FOG_MUTED_L_MAX)
    Cf = np.minimum(C * _FOG_MUTED_C_KEEP, _FOG_MUTED_C_MAX) * max(0.0, min(1.0, confidence))
    return _oklch_to_srgb(Lf, Cf, h)


def _vignette_tint_band(
    src: Image.Image,
    box: tuple[int, int, int, int],
    dominant: tuple[float, float, float],
    confidence: float,
    saturation: float,
    blur: float,
    secondary: tuple[float, float, float] | None = None,
    lightness: float = 1.0,
    columns: int = _VIGNETTE_TINT_COLUMNS,
    ramp_columns: int = _VIGNETTE_RAMP_COLUMNS,
    cover_lightness: float | None = None,
    style: str = "shade",
) -> Image.Image:
    """Colour field to paint one vignette band with, sampled from the poster art.

    ``box`` is the band's crop rect in ``src`` — the artwork snapshot taken
    *before* any gradient darkened it, since sampling the graded image would just
    return the near-black a previous band already painted.

    ``blur`` (0–1) trades local colour for the whole-poster ``dominant``: at 0 the
    band follows the art across its width (a red left edge stays red), at 1 it is
    one flat wash of the dominant colour.  It drives both the coarseness of the
    downsample and the mix toward the dominant, each on its own front-loaded curve
    (see _VIGNETTE_BLUR_*_CURVE) so the two ends read as clearly different.  The
    same slider also frosts the art itself — see _vignette_frost_band, which is
    what makes the high end read as blur rather than as a flat colour cast.

    ``dominant`` / ``secondary`` are colours the poster actually has (see
    _fog_pick), and every cell of the band is painted as a darker shade of the
    colour under it — its own hue and nearly its own chroma, at a lightness white
    labels read on.  See _fog_paint for the mapping and why the fog follows the
    art rather than landing at one fixed intensity.

    ``confidence`` (0–1) is how far the colour is to be trusted; it drains chroma
    and some lightness, so an untrustworthy pick fades toward a dark neutral.
    ``saturation`` (0–_VIGNETTE_SAT_FULL) scales chroma around the tuned default;
    0 is exactly black, i.e. the untinted vignette.  ``lightness`` scales the
    fog's lightness around its tuned default.  ``cover_lightness`` is the OKLab
    lightness of the art the band covers, which the fog leans toward a little so
    a dark poster's fog stays dark.

    ``style`` picks the mapping (see RequestConfig.vignette_color_style).
    "muted" paints a calm, dark, low-colour tone instead (_fog_paint_muted).
    "reference" skips both and paints each cell the poster's colour as
    it is — the frosted notch's match mode, for the band.  _fog_paint can only
    offer a colour in shade, and some colours have no shade that still reads as
    them: darkened, The Wire's pale yellow is olive, and shifted warm to avoid
    that it is orange.  Both sliders are ignored here; confidence still fades an
    untrustworthy pick toward black.

    ``columns`` / ``ramp_columns`` are the cell counts the two defaults above
    describe for a 500px band; a wider canvas passes its own so the local end
    of the blur slider stays as fine as it is on a poster (see landscape.py).
    """
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    if bw <= 0 or bh <= 0:
        return Image.new("RGB", (max(bw, 1), max(bh, 1)), (0, 0, 0))

    # Downsample to a handful of colour cells (BOX / INTER_AREA = area average,
    # so every pixel contributes), then let the upscale do the smoothing — far
    # cheaper than a Gaussian over the full-size band and indistinguishable at
    # this softness.
    detail = (1.0 - blur) ** _VIGNETTE_BLUR_DETAIL_CURVE
    cols   = max(1, min(bw, int(round(columns * detail))))
    if secondary is not None:
        # The ramp needs columns to ramp across, and blur has just taken them away
        # at the top of its range — give it back a floor of its own.
        cols = max(1, min(bw, max(cols, ramp_columns)))
    rows   = max(1, min(bh, max(1, cols // 2)))
    band = src.crop(box)
    rgb_band = band if band.mode == "RGB" else band.convert("RGB")
    field = np.asarray(
        rgb_band if (cols, rows) == (bw, bh) else rgb_band.resize((cols, rows), Image.Resampling.BOX),
        dtype=np.float32,
    )
    if secondary is None:
        dom = np.asarray(dominant, dtype=np.float32)
    else:
        # Two-tone: the poster's two real colours, ramped left to right across the
        # band, shaped (1, cols, 3) to broadcast over the rows.  Only analogous
        # pairs get here (see _FOG_RAMP_*), so a straight OKLab blend stays inside
        # the family instead of detouring round the wheel; smoothstep keeps each
        # end flat so the band reads as two colours meeting, not a rainbow.
        t    = np.linspace(0.0, 1.0, cols, dtype=np.float32)
        t    = (t * t * (3.0 - 2.0 * t))[:, None]
        ends = _srgb_to_oklab(np.asarray([dominant, secondary], dtype=np.float32))
        dom  = _oklab_to_srgb(ends[0] * (1.0 - t) + ends[1] * t)[None, :, :]
    if blur > 0:
        mix   = blur ** _VIGNETTE_BLUR_MIX_CURVE
        field = field * (1.0 - mix) + dom * mix

    # A cell with no colour of its own borrows the poster's rather than dropping to
    # black.  White and black are the two things local sampling handles worst — a
    # snowfield or a shadow has no hue to offer, and leaving those cells black made
    # whole bands of monochrome posters look untinted.  Borrowing keeps the band
    # coloured wherever the poster has any colour at all; if the poster has none,
    # the pick's confidence is 0 and the fog is a dark neutral.
    borrow = (1.0 - _vignette_hue_gate(field))[..., None]
    field  = field * (1.0 - borrow) + dom * borrow

    if style == "reference":
        tint = field * max(0.0, min(1.0, confidence))
    elif style == "muted":
        tint = _fog_paint_muted(field, confidence)
    elif saturation <= 0:
        tint = np.zeros_like(field)
    else:
        tint = _fog_paint(field, cover_lightness, confidence, saturation, lightness)

    tint_u8 = np.clip(tint, 0, 255).astype(np.uint8)
    if cols == 1 and rows == 1:
        rgb_t = (int(tint_u8[0, 0, 0]), int(tint_u8[0, 0, 1]), int(tint_u8[0, 0, 2]))
        out = Image.new("RGB", (bw, bh), rgb_t)
        out.info["_solid_rgb"] = rgb_t
        return out
    if (cols, rows) == (bw, bh):
        return Image.fromarray(tint_u8, "RGB")
    if _HAS_CV2:
        up = _cv2.resize(tint_u8, (bw, bh), interpolation=_cv2.INTER_CUBIC)
        out = Image.fromarray(up, "RGB")
        out.info["_rgb_arr"] = up
        return out
    return Image.fromarray(tint_u8, "RGB").resize((bw, bh), Image.Resampling.BICUBIC)


def _vignette_frost_band(
    image: Image.Image, box: tuple[int, int, int, int], ramp: Image.Image, blur: float
) -> None:
    """Blur the artwork inside one vignette band, in place, before it is tinted.

    ``ramp`` is the band's own alpha gradient.  Reusing it as the paste mask makes
    the blur strongest exactly where the darkening is and zero where the band
    fades out, so the frosted area has no visible seam against the sharp art below
    it.  The ramp is normalised first, so the blur reaches full strength at the
    poster's edge whatever vignette level is set — the two sliders stay
    independent rather than "low vignette" quietly capping the blur.

    Runs before the tint is composited so the tint lands on frosted art, and
    before every badge, logo, label and sash, none of which should be blurred.

    The blur *radius* grows with depth, rather than one full-strength blur being
    cross-faded in over the sharp art.  A cross-fade is a double exposure: half
    way down the band the eye sees the art's edges at half contrast laid over a
    smear, which reads as a ghost of the poster, not as haze.  Real fog softens
    progressively, so each pixel is interpolated between a short stack of radii
    (see _VIGNETTE_FROST_LEVELS) at its own depth.  Depth is the ramp squared, so
    the blur arrives later than the colour does — on the ramp itself, faces a
    third of the way into a band were already mush.
    """
    if blur <= 0:
        return
    x0, y0, x1, y1 = box
    radius = (x1 - x0) * _VIGNETTE_BLUR_MAX_RATIO * blur
    if radius < 0.5:
        return
    peak = ramp.getextrema()[1]
    if not peak:
        return
    depth = (np.asarray(ramp, dtype=np.float32) / peak) ** 2

    # Blur by reduction rather than running a wide Gaussian at full size: a box
    # downscale, a small Gaussian, then an upscale is indistinguishable at these
    # radii (max channel delta ~4/255) and roughly halves the cost at the default
    # blur.  PIL's Gaussian is a box approximation whose cost barely moves with
    # radius, so below a 3x reduction the resizes cost more than they save —
    # hence the threshold rather than always taking this path.  The upscale is
    # bilinear: the source is already a heavy blur, so bicubic's extra taps
    # change nothing visible (≤2/255) and cost a third of the band's time.
    band = image.crop(box)
    n    = len(_VIGNETTE_FROST_LEVELS)

    def _blurred(r: float, r0: int = 0, r1: int | None = None) -> np.ndarray:
        """The band blurred at radius r, rows r0:r1 only.  The blur itself always
        runs over the whole band so the rows kept see the same neighbourhood."""
        r1 = band.height if r1 is None else r1
        shrink = max(1, int(r / 4))
        if shrink > 2:
            small = band.resize((max(1, band.width // shrink), max(1, band.height // shrink)),
                                Image.Resampling.BOX)
            small = small.filter(ImageFilter.GaussianBlur(r / shrink))
            sy = small.height / band.height
            out = small.resize((band.width, r1 - r0), Image.Resampling.BILINEAR,
                               box=(0, r0 * sy, small.width, r1 * sy))
        else:
            out = band.filter(ImageFilter.GaussianBlur(r)).crop((0, r0, band.width, r1))
        return np.asarray(out, dtype=np.float32)

    pos = depth * (n - 1)
    lo  = np.minimum(pos.astype(np.int32), n - 2)
    if (depth == depth[:, :1]).all():
        # The bands' ramps are vertical, so depth is one value per row and each
        # blur level feeds only the rows whose depth sits either side of it — a
        # contiguous run, since the ramp is monotonic.  Upscaling just that run
        # of each level, instead of all of them across the whole band, is most of
        # this function's saving.
        lo   = lo[:, 0]
        frac = (pos[:, 0] - lo)[:, None, None]
        sharp = np.asarray(band, dtype=np.float32)
        a = np.empty_like(sharp)
        b = np.empty_like(sharp)
        for k in range(n):
            rows = np.nonzero((lo == k) | (lo == k - 1))[0]
            if rows.size == 0:
                continue
            r0, r1 = int(rows[0]), int(rows[-1]) + 1
            lvl = sharp[r0:r1] if k == 0 else _blurred(radius * _VIGNETTE_FROST_LEVELS[k], r0, r1)
            as_a = lo[r0:r1] == k
            as_b = lo[r0:r1] == k - 1
            a[r0:r1][as_a] = lvl[as_a]
            b[r0:r1][as_b] = lvl[as_b]
    else:
        # A ramp that varies along a row: every level everywhere, gathered per pixel.
        stack = np.stack([np.asarray(band, dtype=np.float32)]
                         + [_blurred(radius * f) for f in _VIGNETTE_FROST_LEVELS[1:]])
        frac = (pos - lo)[..., None]
        a = np.take_along_axis(stack, lo[None, ..., None], axis=0)[0]
        b = np.take_along_axis(stack, lo[None, ..., None] + 1, axis=0)[0]
    out = a + (b - a) * frac
    image.paste(Image.fromarray(np.clip(out + 0.5, 0, 255).astype(np.uint8)), (x0, y0))


def _vignette_fog_ramp(height: int, max_alpha: int, rising: bool) -> np.ndarray:
    """Alpha profile, as float, for a tinted band: smoothstep from the seam.

    ``rising`` is True for a band that deepens downward (the bottom one).  The
    plain black vignette keeps its own curves; this is only for the tinted one,
    where the join matters more because the band has a colour of its own.  Both
    black curves meet the art at a slope — the top is linear and the bottom's
    ease-out is at its *steepest* there — and a sudden onset of a coloured wash
    is exactly what the eye picks out as a line across the poster.  Smoothstep
    starts flat, so the fog arrives without an edge, and it keeps the same depth
    and the same peak, so the badges and labels over it are no less legible.
    """
    t = np.linspace(0.0, 1.0, height, dtype=np.float32)
    s = t if rising else 1.0 - t
    return s * s * (3.0 - 2.0 * s) * max_alpha


# Side of the square noise tile _dither_noise repeats across a band.  Caching
# noise per exact band shape held one float32 array per shape — up to 16 of
# them, ~36 MB each at 2000 px wide, and band shapes vary per poster — so a
# single worker kept ~0.5 GB of noise resident after a high-res burst.  One
# fixed tile costs 3 MB and its repeat is invisible at half a level.
_DITHER_TILE = 512


@lru_cache(maxsize=1)
def _dither_tile() -> np.ndarray:
    noise = np.random.default_rng(0).uniform(
        -0.5, 0.5, (_DITHER_TILE, _DITHER_TILE, 3)
    ).astype(np.float32)
    noise.flags.writeable = False
    return noise


def _dither_noise(shape: tuple[int, ...]) -> np.ndarray:
    """Half-a-level dither for _vignette_composite.  Seeded, so identical for a
    given band shape on every render; tiled from one cached block rather than
    drawn (or cached) per shape."""
    h, w, c = shape
    tile = _dither_tile()
    if h <= _DITHER_TILE and w <= _DITHER_TILE:
        return tile[:h, :w, :c]
    ry = (h + _DITHER_TILE - 1) // _DITHER_TILE
    rx = (w + _DITHER_TILE - 1) // _DITHER_TILE
    return np.tile(tile[:, :, :c], (ry, rx, 1))[:h, :w, :]


def _add_dither_inplace(rgb: np.ndarray) -> None:
    """Add _dither_noise(rgb.shape) to *rgb* in place, tiled directly from the
    512x512 cached block without allocating a tiled copy."""
    h, w, c = rgb.shape
    tile = _dither_tile()
    if h <= _DITHER_TILE and w <= _DITHER_TILE:
        rgb += tile[:h, :w, :c]
        return
    for y in range(0, h, _DITHER_TILE):
        yh = min(_DITHER_TILE, h - y)
        for x in range(0, w, _DITHER_TILE):
            xw = min(_DITHER_TILE, w - x)
            rgb[y:y + yh, x:x + xw, :] += tile[:yh, :xw, :c]


def _vignette_composite(
    image: Image.Image, y0: int, tint: Image.Image, alpha: np.ndarray
) -> None:
    """Lay a tint field over ``image`` from row ``y0`` at the ``alpha`` profile,
    in place, with the result dithered.

    A tinted band is a long, smooth gradient between two dark colours, which is
    the worst case for 8 bits: forty-odd distinct levels spread over hundreds of
    rows print as visible steps, and the webp encode then sharpens them into
    contour lines.  Half a level of noise before rounding trades the steps for
    grain too fine to see.  The noise is seeded so the same poster renders to the
    same bytes and keeps its cache entry and etag.
    """
    w, h = tint.size
    band = image.crop((0, y0, w, y0 + h))
    raw  = np.asarray(band)
    if _HAS_CV2 and band.mode == "RGBA":
        rgb = _cv2.cvtColor(raw, _cv2.COLOR_RGBA2RGB).astype(np.float32)
    else:
        rgb = raw[..., :3].astype(np.float32)
    solid = tint.info.get("_solid_rgb")
    if solid is not None:
        col = np.array(solid, dtype=np.float32).reshape(1, 1, 3)
    elif "_rgb_arr" in tint.info:
        col = tint.info["_rgb_arr"].astype(np.float32)
    else:
        col = np.asarray(tint if tint.mode == "RGB" else tint.convert("RGB"), dtype=np.float32)
    a    = (alpha.astype(np.float32, copy=False) / 255.0)[..., None]
    if a.ndim == 2:                                  # a per-row profile
        a = a[:, None, :]
    rgb *= (1.0 - a)
    rgb += col * a
    _add_dither_inplace(rgb)
    np.rint(rgb, out=rgb)
    np.clip(rgb, 0.0, 255.0, out=rgb)
    out_rgb = rgb.astype(np.uint8)
    if band.mode == "RGBA" and band.getchannel("A").getextrema()[0] < 255:
        out = raw.copy()
        out[..., :3] = out_rgb
        image.paste(Image.fromarray(out, "RGBA"), (0, y0))
    else:
        image.paste(Image.fromarray(out_rgb, "RGB"), (0, y0))


def _apply_tinted_vignette_band(
    image: Image.Image,
    box: tuple[int, int, int, int],
    ramp_1d: np.ndarray,
    alpha_1d: np.ndarray,
    tint: Image.Image,
    blur: float,
    level_amount: float,
) -> None:
    """Fused frost + luminance-level + dithered tint composite for one band.

    Performs the exact same three stages as _vignette_frost_band →
    _vignette_level_band → _vignette_composite, but in a single RGB float32
    pass with OpenCV blur/resize and zero intermediate RGBA PIL round-trips.
    """
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    if bw <= 0 or bh <= 0:
        return
    band = image.crop(box)
    raw = np.asarray(band)
    if _HAS_CV2 and band.mode == "RGBA":
        rgb_u8 = _cv2.cvtColor(raw, _cv2.COLOR_RGBA2RGB)
    elif band.mode == "RGB":
        rgb_u8 = raw
    else:
        rgb_u8 = np.asarray(band.convert("RGB"))
    ramp_f = ramp_1d.astype(np.float32, copy=False)
    peak = float(ramp_f.max()) if ramp_f.size else 0.0

    # 1. Progressive frost blur (contiguous slice accumulation, pyramid downscale)
    radius = (bw * _VIGNETTE_BLUR_MAX_RATIO * blur) if (blur > 0 and peak > 0) else 0.0
    if radius >= 0.5:
        depth = (ramp_f / peak) ** 2
        n = len(_VIGNETTE_FROST_LEVELS)
        pos = depth * (n - 1)
        lo = np.minimum(pos.astype(np.int32), n - 2)
        frac = (pos - lo)[:, None, None]
        one_minus_frac = 1.0 - frac
        rgb = np.zeros((bh, bw, 3), dtype=np.float32)
        # Keep the last downscaled source so successive 2x levels downscale
        # from the previous small image rather than the full band each time.
        pyr_img = rgb_u8
        pyr_w, pyr_h = bw, bh
        pil_band = None
        for k in range(n):
            as_a = lo == k
            as_b = lo == k - 1
            rows = np.flatnonzero(as_a | as_b)
            if rows.size == 0:
                continue
            r0, r1 = int(rows[0]), int(rows[-1]) + 1
            if k == 0:
                lvl = rgb_u8[r0:r1].astype(np.float32)
            else:
                r = radius * _VIGNETTE_FROST_LEVELS[k]
                shrink = max(1, int(r / 4))
                if _HAS_CV2:
                    if shrink >= 2:
                        sw, sh = max(1, bw // shrink), max(1, bh // shrink)
                        src_small = pyr_img if (sw <= pyr_w and sh <= pyr_h) else rgb_u8
                        if (sw, sh) != (src_small.shape[1], src_small.shape[0]):
                            small = _cv2.resize(src_small, (sw, sh), interpolation=_cv2.INTER_AREA)
                        else:
                            small = src_small
                        pyr_img, pyr_w, pyr_h = small, sw, sh
                        blurred = _cv2.GaussianBlur(small, (0, 0), r / shrink,
                                                    borderType=_cv2.BORDER_REPLICATE)
                        lvl = _cv2.resize(blurred, (bw, bh), interpolation=_cv2.INTER_LINEAR)[r0:r1].astype(np.float32)
                    else:
                        lvl = _cv2.GaussianBlur(rgb_u8, (0, 0), r,
                                                borderType=_cv2.BORDER_REPLICATE)[r0:r1].astype(np.float32)
                else:
                    if pil_band is None:
                        pil_band = Image.fromarray(rgb_u8, "RGB")
                    if shrink > 2:
                        small = pil_band.resize((max(1, bw // shrink), max(1, bh // shrink)),
                                                Image.Resampling.BOX)
                        small = small.filter(ImageFilter.GaussianBlur(r / shrink))
                        sy = small.height / bh
                        lvl = np.asarray(
                            small.resize((bw, r1 - r0), Image.Resampling.BILINEAR,
                                         box=(0, r0 * sy, small.width, r1 * sy)),
                            dtype=np.float32,
                        )
                    else:
                        lvl = np.asarray(
                            pil_band.filter(ImageFilter.GaussianBlur(r)).crop((0, r0, bw, r1)),
                            dtype=np.float32,
                        )
            # Monotonic ramps produce one contiguous slice for as_a and one for
            # as_b; using direct slices avoids fancy boolean-mask copies.
            a_idx = np.flatnonzero(as_a[r0:r1])
            b_idx = np.flatnonzero(as_b[r0:r1])
            if a_idx.size:
                a0, a1 = int(a_idx[0]), int(a_idx[-1]) + 1
                if a1 - a0 == a_idx.size:
                    # Multiply in-place when b_idx won't reuse these rows (disjoint!)
                    seg = lvl[a0:a1]
                    seg *= one_minus_frac[r0 + a0:r0 + a1]
                    rgb[r0 + a0:r0 + a1] += seg
                else:
                    ma = as_a[r0:r1]
                    rgb[r0:r1][ma] += lvl[ma] * one_minus_frac[r0:r1][ma]
            if b_idx.size:
                b0, b1 = int(b_idx[0]), int(b_idx[-1]) + 1
                if b1 - b0 == b_idx.size:
                    seg = lvl[b0:b1]
                    seg *= frac[r0 + b0:r0 + b1]
                    rgb[r0 + b0:r0 + b1] += seg
                else:
                    mb = as_b[r0:r1]
                    rgb[r0:r1][mb] += lvl[mb] * frac[r0:r1][mb]
    else:
        rgb = rgb_u8.astype(np.float32)

    # 2 + 3. Combine luminance levelling factor k_fac with (1 - a) on a single
    # channel so rgb is multiplied ONCE instead of twice, then add tinted fog
    # and in-place dither.
    a_1d = alpha_1d.astype(np.float32, copy=False) / 255.0
    if level_amount > 0 and peak > 0:
        l_radius = max(1.0, bw * _VIGNETTE_LEVEL_RADIUS)
        shrink = max(1, int(l_radius / 4))
        if _HAS_CV2:
            if shrink > 1:
                sw, sh = max(1, bw // shrink), max(1, bh // shrink)
                stride = 2 if shrink >= 6 else 1
                small_rgb = _cv2.resize(rgb[::stride, ::stride], (sw, sh),
                                        interpolation=_cv2.INTER_AREA)
            else:
                small_rgb = rgb
            # Rec. 601 luminance — matches PIL .convert("L"); linear so it
            # commutes with area-average downscaling.
            luma_s = (0.299 * small_rgb[..., 0]
                      + 0.587 * small_rgb[..., 1]
                      + 0.114 * small_rgb[..., 2]).astype(np.float32)
            luma_s = _cv2.GaussianBlur(luma_s, (0, 0), l_radius / shrink,
                                       borderType=_cv2.BORDER_REPLICATE)
            # Compute the smooth darkening curve on the small grid (~100x fewer
            # pixels), then upscale bilinearly once.
            bleed_s = (1.0 - peak / 255.0) * np.maximum(luma_s, 1e-3)
            k_s = np.clip(_VIGNETTE_ART_BLEED / bleed_s, _VIGNETTE_LEVEL_FLOOR, 1.0)
            k_s = 1.0 - (1.0 - k_s) * min(1.0, level_amount)
            k_fac = _cv2.resize(k_s, (bw, bh), interpolation=_cv2.INTER_LINEAR) if shrink > 1 else k_s
        else:
            luma_img = Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8), "RGB").convert("L")
            if shrink > 1:
                luma_img = luma_img.resize((max(1, bw // shrink), max(1, bh // shrink)),
                                           Image.Resampling.BOX)
            luma_img = luma_img.filter(ImageFilter.GaussianBlur(l_radius / shrink))
            luma = np.asarray(luma_img.resize((bw, bh), Image.Resampling.BILINEAR), dtype=np.float32)
            bleed = (1.0 - peak / 255.0) * np.maximum(luma, 1e-3)
            k_fac = np.clip(_VIGNETTE_ART_BLEED / bleed, _VIGNETTE_LEVEL_FLOOR, 1.0)
            k_fac = 1.0 - (1.0 - k_fac) * min(1.0, level_amount)
        # Apply vertical ramp and fold in (1 - a) in-place on the 1-channel weight.
        ramp_w = (ramp_f / peak)[:, None]
        k_fac -= 1.0
        k_fac *= ramp_w
        k_fac += 1.0
        k_fac *= (1.0 - a_1d)[:, None]
        rgb *= k_fac[:, :, None]
    else:
        rgb *= (1.0 - a_1d)[:, None, None]

    a = a_1d[:, None, None]
    solid = tint.info.get("_solid_rgb")
    if solid is not None:
        rgb += np.array(solid, dtype=np.float32).reshape(1, 1, 3) * a
    else:
        col = (tint.info["_rgb_arr"].astype(np.float32) if "_rgb_arr" in tint.info
               else np.asarray(tint if tint.mode == "RGB" else tint.convert("RGB"), dtype=np.float32))
        col *= a
        rgb += col
    _add_dither_inplace(rgb)
    np.rint(rgb, out=rgb)
    np.clip(rgb, 0.0, 255.0, out=rgb)
    out_rgb = rgb.astype(np.uint8)
    if band.mode == "RGBA" and band.getchannel("A").getextrema()[0] < 255:
        out = raw.copy()
        out[..., :3] = out_rgb
        image.paste(Image.fromarray(out, "RGBA"), (x0, y0))
    else:
        image.paste(Image.fromarray(out_rgb, "RGB"), (x0, y0))


# Genre-specific tint multipliers (R, G, B) for the fallback canvas.
# Applied to a dark base luminance of 10–18, so the dominant channel peaks
# around 30–55 at canvas midpoint — atmospheric rather than vivid.
# Names must match GENRE_MAP values exactly.
_GENRE_TINT: dict[str, tuple[float, float, float]] = {
    "Horror":      (3.2, 0.3, 0.3),   # deep blood red
    "Thriller":    (0.4, 2.2, 0.5),   # dark hunter green
    "Mystery":     (1.0, 0.3, 3.0),   # deep indigo
    "Sci-Fi":      (0.3, 1.2, 3.2),   # cold cyan-blue
    "Fantasy":     (1.6, 0.3, 3.0),   # purple-violet
    "Action":      (3.0, 0.8, 0.3),   # orange-red
    "Adventure":   (2.6, 1.5, 0.3),   # warm amber
    "Animation":   (0.4, 0.8, 3.2),   # electric blue
    "Comedy":      (2.6, 2.4, 0.3),   # golden yellow
    "Crime":       (2.4, 0.2, 0.2),   # dark crimson
    "Documentary": (0.3, 2.2, 2.4),   # teal
    "Drama":       (0.3, 0.3, 2.6),   # deep blue
    "Family":      (2.6, 1.2, 0.3),   # warm orange
    "History":     (2.2, 1.1, 0.3),   # sepia
    "Music":       (2.8, 0.3, 2.2),   # magenta
    "Romance":     (3.0, 0.3, 0.9),   # rose
    "Rom-Com":     (3.0, 0.3, 0.9),   # rose, as Romance
    "War":         (0.9, 1.6, 0.3),   # olive green
    "Western":     (2.8, 1.1, 0.2),   # burnt sienna
    "Kids":        (0.3, 1.1, 3.0),   # bright blue
    "Reality":     (2.4, 0.8, 0.3),   # orange
    "Soap":        (2.6, 0.3, 0.9),   # rose-pink
    "Talk":        (0.3, 1.6, 2.4),   # teal-blue
    "News":        (0.3, 0.5, 2.6),   # steel blue
}
_FALLBACK_DEFAULT_TINT = (1.0, 1.0, 1.4)   # neutral cool blue

# Display-only label shortenings.  Some genre names are too wide for the poster
# label strip; shortening them reads better than shrinking the font.  These map
# the genre name to its *printed* form only — the original genre key is still
# used for font / colour / background lookups.
_GENRE_LABEL_OVERRIDES: dict[str, str] = {
    "Documentary": "Doc",
}


def _make_landscape_canvas(genre_ids: list[int] | None = None) -> Image.Image:
    """The no-art canvas at 16:9 using the current request's dimensions."""
    return _make_fallback_canvas(
        genre_ids,
        size=landscape_canvas()
    )

def _make_fallback_canvas(genre_ids: list[int] | None = None,
                          size: tuple[int, int] | None = None) -> Image.Image:
    """
    Dark gradient canvas served when a title has no poster art on TMDB.

    Applies a genre-derived colour tint so the canvas feels atmospheric rather
    than generically dark.  The base luminance is 10–18 (very dark) so even the
    dominant channel stays below ~55 — readable against white text overlays.
    """
    # Resolve genre → tint by walking GENRE_PRIORITY so higher-priority genres
    # win when a title belongs to multiple genres (same order as the score label).
    tint = _FALLBACK_DEFAULT_TINT
    if genre_ids:
        gid_set = set(genre_ids)
        for gid in _cfg.GENRE_PRIORITY:
            if gid in gid_set:
                name = _cfg.GENRE_MAP.get(gid)
                if name and name in _GENRE_TINT:
                    tint = _GENRE_TINT[name]
                    break

    r_mult, g_mult, b_mult = tint
    W, H = size or poster_canvas()
    t    = np.linspace(0, np.pi, H, dtype=np.float32)
    # sin curve: peaks at midheight (~18), dark at top/bottom (~10)
    v    = (10 + 8 * np.sin(t)).astype(np.float32)
    arr  = np.zeros((H, W, 4), dtype=np.uint8)
    # Clamp BEFORE casting to uint8 — casting first would wrap mod-256 on
    # any value above 255, silently inverting colour for high-multiplier tints.
    arr[:, :, 0] = np.minimum(255, v * r_mult).astype(np.uint8)[:, np.newaxis]
    arr[:, :, 1] = np.minimum(255, v * g_mult).astype(np.uint8)[:, np.newaxis]
    arr[:, :, 2] = np.minimum(255, v * b_mult).astype(np.uint8)[:, np.newaxis]
    arr[:, :, 3] = 255
    return Image.fromarray(arr)


def _draw_combined_text_badge(
    image: Image.Image,
    tokens: list[str],
    *,
    x: int,
    y: int,
    font_size: int,
    min_score: int = 2,
    stacked: bool = False,
) -> None:
    """Minimalist quality badge: Resolution [sep] Visual Tag

    Horizontal layout: "4K  |  HDR"  — vertical pip coloured by source.
    Stacked layout:    "4K / HDR"    — horizontal rule coloured by source,
                       stacked like a division formula (for tight notch space).

    The separator colour encodes the source — gold for Remux, silver for Web.
    Nothing is drawn if resolution or source tokens are absent, or if the
    combined quality score is below *min_score*.
    """
    token_set = set(tokens)

    if tokens and _score_points(tokens) < min_score:
        return

    if "4K" in token_set:
        res = "4K"
    elif "1080P" in token_set:
        res = "HD"
    else:
        return

    if "REMUX" in token_set:
        sep_color = (255, 210,  60)   # gold
    elif "WEBDL" in token_set:
        sep_color = (192, 192, 200)   # silver
    else:
        return

    if "DV" in token_set:
        fmt = "DV"
    elif "HDR10+" in token_set:
        fmt = "HDR+"
    elif "HDR10" in token_set:
        fmt = "HDR"
    else:
        fmt = "SDR"

    try:
        font = ImageFont.truetype(os.path.join(_FONTS_DIR, "Inter-Bold.ttf"), font_size, layout_engine=ImageFont.Layout.BASIC)
    except IOError:
        font = ImageFont.load_default()

    draw = ImageDraw.Draw(image)
    ink  = (235, 235, 235, 255)

    if stacked:
        # Use textbbox so spacing is based on actual rendered glyph bounds,
        # not the full em-square (which includes invisible descender space and
        # would pin the line visually against the resolution text).
        b_res   = draw.textbbox((0, 0), res, font=font)
        b_fmt   = draw.textbbox((0, 0), fmt, font=font)
        w_res   = b_res[2] - b_res[0]
        w_fmt   = b_fmt[2] - b_fmt[0]
        h_res   = b_res[3] - b_res[1]   # actual glyph height, no dead space
        total_w = max(w_res, w_fmt)
        line_h  = max(2, font_size // 12)
        v_gap   = max(4, font_size // 5)

        # Resolution — draw so its visual top sits at y
        res_x = x + (total_w - w_res) // 2 - b_res[0]
        res_y = y - b_res[1]
        draw.text((res_x, res_y), res, font=font, fill=ink)

        # Horizontal rule — v_gap below the actual glyph bottom
        ly = y + h_res + v_gap
        draw.rounded_rectangle(
            [x, ly, x + total_w, ly + line_h],
            radius=line_h // 2,
            fill=sep_color,
        )

        # Visual tag — v_gap below the rule, aligned to its own visual top
        fmt_x = x + (total_w - w_fmt) // 2 - b_fmt[0]
        fmt_y = ly + line_h + v_gap - b_fmt[1]
        draw.text((fmt_x, fmt_y), fmt, font=font, fill=ink)

    else:
        pip_gap = int(font_size * 0.55)
        pip_w   = max(3, int(font_size * 0.15))
        pip_h   = int(font_size * 1.3)
        pip_cy  = y + round(font_size * 0.60)

        cx = x
        draw.text((cx, y), res, font=font, fill=ink)
        cx += round(draw.textlength(res, font=font)) + pip_gap
        _draw_solid_pip(image, x=cx, y_center=pip_cy, width=pip_w, height=pip_h, color=sep_color)
        cx += pip_w + pip_gap
        draw.text((cx, y), fmt, font=font, fill=ink)


# Each legacy style's height (badge_height) at a graphic group's default size,
# so a group left at its default draws the badge at the old mode's default.
_LEGACY_HEIGHTS = {"notch": 20, "bookmark": 30, "row": 32, "combined": 28, "quality_age": 36, "age": 36}
# Faint glow below this alpha is left outside the badge's box, so the row
# spaces it by what reads rather than by its halo.
_LEGACY_INK_ALPHA = 24


def _legacy_height(style: str, unit_h: int) -> int:
    """The old badge_height a legacy badge draws at in a row ``unit_h`` tall."""
    return max(6, round(_LEGACY_HEIGHTS[style] * unit_h / (graphic_badges.DEFAULT_SIZE * 1.5)))


def _legacy_shows(style: str, tokens: list[str], min_score: int) -> bool:
    """The old modes' own gates: the notch and bookmark draw (silver) with no
    quality found, but not under the minimum; the age styles always."""
    if style in ("age", "quality_age", "combined"):
        return True
    if style == "row":
        return bool(tokens) and _score_points(tokens) >= min_score
    return not tokens or _score_points(tokens) >= min_score


def _legacy_badge(cfg: "RequestConfig", tokens: list[str], age_rating: int | None):
    """The legacy slot's maker for graphic_badges.row_items: the badge the
    old display mode drew, at a row height, cropped to what it drew.  The
    bookmark isn't a row item (see _draw_legacy_bookmark)."""
    style = cfg.badge_legacy_style
    if style == "bookmark" or not _legacy_shows(style, tokens, cfg.badge_min_score):
        return None

    def make(unit_h: int) -> Image.Image | None:
        h = _legacy_height(style, unit_h)
        canvas = Image.new("RGBA", (h * 24, h * 5), (0, 0, 0, 0))
        x, y = h, h
        rx, ry = x / canvas.width, y / canvas.height
        if style in ("quality_age", "age"):
            if age_rating is None:
                return None
            shown = (tokens if not tokens or _score_points(tokens) >= cfg.badge_min_score else [])
            draw_quality_age_badge(canvas, age_rating, [] if style == "age" else shown,
                                   anchor_x_ratio=rx, anchor_y_ratio=ry, badge_height=h,
                                   always_silver=style == "age")
        elif style == "notch":
            # The pill's width was a share of the poster's; kept in step with its height.
            bar_w = max(3, round(h * 0.2))
            draw_tier_bar(canvas, tokens, anchor_x_ratio=rx, anchor_y_ratio=ry,
                          bar_w_ratio=(bar_w + 0.5) / canvas.width, bar_height=h)
        elif style == "row":
            allowed = ("4K", "1080P", "REMUX", "WEBDL", "DV", "HDR10+", "HDR10")
            items: list[BadgeItem] = [
                (get_resized_badge(t, h), _cfg.QUALITY_LABELS.get(t, t))
                for t in tokens if t in allowed]
            if not items:
                return None
            render_badges_left(canvas, items, x_start=x, y_top=y, badge_height=h,
                               badge_gap=max(1, round(_cfg.BADGE_GAP * h / _LEGACY_HEIGHTS["row"])))
        elif style == "combined":
            _draw_combined_text_badge(canvas, tokens, x=x, y=y, font_size=h,
                                      min_score=cfg.badge_min_score,
                                      stacked=cfg.combined_badge_stacked)
        box = canvas.getchannel("A").point(lambda v: 255 if v >= _LEGACY_INK_ALPHA else 0).getbbox()
        if box is None:
            return None
        im = canvas.crop(box)
        im.info["legacy"] = True
        return im

    return make


def _legacy_bookmark_corner(group: "graphic_badges.Group", chip_right: bool) -> tuple[str, bool]:
    """(side, bottom) of the corner a bookmark in ``group`` hangs from: its
    anchor's corner; beside the chip or the logo, the top corner the notch or
    sash leaves free (``chip_right``); at a custom spot, the nearest corner."""
    if group.xy is not None:
        return ("right" if group.xy[0] >= 0.5 else "left"), group.xy[1] > 0.5
    if group.anchor in ("tl", "tr", "bl", "br"):
        return ("right" if group.anchor[1] == "r" else "left"), group.anchor[0] == "b"
    return ("right" if chip_right else "left"), False


def _draw_legacy_bookmark(image: Image.Image, cfg: "RequestConfig", groups: list,
                          tokens: list[str], unit_of, chip_right: bool) -> list:
    """Hang a bookmark-style legacy badge in its group's corner, before the
    groups are laid out so they keep clear of it, and return the groups
    without it.  ``unit_of(group)`` is the group's row height."""
    out = []
    for group in groups:
        if "legacy" in group.slots and cfg.badge_legacy_style == "bookmark":
            if _legacy_shows("bookmark", tokens, cfg.badge_min_score):
                side, bottom = _legacy_bookmark_corner(group, chip_right)
                draw_quality_corner_bookmark(image, tokens, side=side, bottom=bottom,
                                             bookmark_size=_legacy_height("bookmark", unit_of(group)))
            slots = tuple(s for s in group.slots if s != "legacy")
            if not slots:
                continue
            group = dataclasses.replace(group, slots=slots)
        out.append(group)
    return out


def build_poster(image: Image.Image, score: int | str, genre: str, cfg: "RequestConfig",
                 *args, **kwargs) -> Image.Image:
    """Composite the overlays onto *image*.  Sizes are floored in 500-wide units
    and scaled to the canvas (pxscale), so a large poster is the 500 one
    enlarged rather than one whose every element rounds a little differently.
    Labels are drawn in cfg's label font (fonts.label_font_scope)."""
    with pxscale.render_scale(image.width), fonts.label_font_scope(cfg.label_font, cfg.label_lang):
        return _build_poster(image, score, genre, cfg, *args, **kwargs)


def _apply_art_gain(image: Image.Image, gain: float) -> Image.Image:
    """*image* with its colour channels multiplied by *gain*; alpha untouched.
    At 1.0 (the default) the image itself comes back, unchanged."""
    if gain >= 1.0:
        return image
    lut = [round(v * gain) for v in range(256)]
    bands = image.split()
    return Image.merge(image.mode, [
        band if name == "A" else band.point(lut)
        for name, band in zip(image.getbands(), bands)
    ])


def _build_poster(
    image: Image.Image,
    score: int | str,
    genre: str,
    cfg: RequestConfig,
    logo: Image.Image | None = None,
    fallback_title: str | None = None,
    discovery_meta: DiscoveryMeta | None = None,
    quality_tokens: list[str] | None = None,
    release_year: str | None = None,
    age_rating: int | None = None,
    no_poster: bool = False,
    has_burned_in_text: bool = False,
    certification: str | None = None,
    badge_logos: tuple = (None, None),   # (network, studio) graphic_badges.Logo, or None each
    ratings: dict | None = None,         # per-provider scores, for rating badges
    media_kind: str | None = None,       # "movie" | "series" | "anime", for the ribbon's label
    cinema_run: "graphic_badges.CinemaRun | None" = None,   # the cinema badge's facts
) -> Image.Image:

    # Before anything samples the art (vignette colours, frost, contrast
    # checks), so everything drawn over it is chosen against what is shown.
    image = _apply_art_gain(image, cfg.art_gain)
    width, height = image.size
    # The cinema disc rides with the logos into row_items.  A frosted one
    # takes the frost colour, which isn't sampled yet: it is laid out as the
    # plain disc, the same size, until it is.
    badge_logos = (*badge_logos[:2], graphic_badges.cinema_ink(cfg.badge_cinema_style, cinema_run),
                   _legacy_badge(cfg, quality_tokens or [], age_rating))

    # An "auto" notch takes its side from where the graphic badges go, so
    # resolve it before anything reads the position.
    # "auto" spreads the chip's group across to the corner; "auto_hug" keeps it
    # against the chip, leaving the corner to whatever the client draws there.
    _auto_notch = {"auto": "spread", "auto_hug": "hug"}.get(cfg.sash_badge_pos)
    if _auto_notch:
        cfg = dataclasses.replace(cfg, sash_badge_pos=_auto_notch_pos(
            cfg, quality_tokens or [], certification, age_rating, badge_logos))

    # Greyscale the base art to flag "not available".  Overlays drawn afterwards
    # (sashes, badges, ratings, logo) stay in colour.  Two independent triggers:
    #   - cinema_greyscale: title still in cinemas / production (release_status,
    #     so implicitly gated on the release-status sash being enabled, unless
    #     cinema_greyscale_without_sash).
    #   - greyscale_no_quality: no stream quality was found.  Only meaningful
    #     when wait_for_quality is on (otherwise tokens may just not be fetched
    #     yet), so it's gated on it.
    _greyscaled = _greyscale_wanted(cfg, discovery_meta, quality_tokens, cfg.cinema_greyscale)
    if _greyscaled:
        image = ImageOps.grayscale(image).convert("RGBA")
    if logo and cfg.greyscale_logo and _greyscale_wanted(cfg, discovery_meta, quality_tokens, True):
        logo = greyscale_rgba(logo)

    draw = ImageDraw.Draw(image)

    # Printed form of the genre.  Translate the canonical English name when a
    # translation exists for the request language; otherwise keep the English
    # path including the space-saving override (e.g. "Documentary" → "Doc").
    _genre_tr = translate_genre(genre, cfg.label_lang)
    if _genre_tr != genre:
        genre_label = _genre_tr
    else:
        genre_label = _GENRE_LABEL_OVERRIDES.get(genre, genre)

    if cfg.hide_genre:
        genre_label = ""
    # Only the label reads release_year below, so blanking it here reads
    # exactly like a title with no year — every layout already closes up
    # around a missing one.
    if cfg.hide_year:
        release_year = None
    elif release_year:
        # In the labels' own digits where the language has them (Arabic).
        release_year = native_digits(str(release_year), cfg.label_lang)

    # Resolve the info-sash pick once, regardless of whether the diagonal sash
    # itself is rendered independently.
    #
    # When greyscale is active on an unreleased title (Cinema / Production),
    # force the release-status slot to the front so its badge always wins — that
    # tells the user the poster is greyscale because it's unavailable, rather
    # than a title whose art happens to be black & white.
    _sash_priority = cfg.sash_priority
    if (cfg.cinema_greyscale and discovery_meta is not None
            and discovery_meta.release_status in ("Cinema", "Production")):
        _status = discovery_meta.release_status.lower()
        if _status in _sash_priority or "release_status" in _sash_priority:
            _sash_priority = [s for s in _sash_priority if s in ("release_status", _status)] + [s for s in _sash_priority if s not in ("release_status", _status)]
    # A trending rank drawn as a number or ribbon is its own mark, so the sash
    # skips the trending slots and shows the next label in the list.
    _rank = None
    if cfg.trending_style != "sash" and discovery_meta is not None:
        _rank = shown_trending_rank(discovery_meta, _sash_priority)
        _sash_priority = [s for s in _sash_priority if s not in TRENDING_SLOTS]
    if _rank is not None:
        cfg = _sash_beside_rank(cfg)
    sash_result = (
        pick_sash(discovery_meta, _sash_priority)
        if discovery_meta is not None
        else None
    )
    # Resolved here rather than at the draw site because the top vignette needs it
    # too — see the top gradient below.
    _sash_shown = cfg.sash_mode != "hidden" and sash_result is not None

    _slider_amount = min(1.0, max(0.0, cfg.vignette_color_saturation) / _VIGNETTE_SAT_FULL)
    # How hard the band is being asked to wash the art out, for the levelling pass.
    # Both sliders ask for it — colour lays a tint over the art, blur melts it — so
    # the stronger of the two drives it, and a poster is levelled the same whether
    # the wash it is under is a vivid tint or a heavy frost.
    _level_amount  = max(_slider_amount, min(1.0, max(0.0, cfg.vignette_color_blur)))

    # A sash or notch sits on top of the top vignette, and tinting that band lifts
    # it toward the sash's own colour — which is sampled from the same art, so the
    # two converge and the label stops reading. The top band therefore stays plain
    # black whenever one is shown; the bottom band is unaffected. Same reasoning as
    # the existing "Vignette Only On Sash" option, which also lets the sash decide
    # what the top of the poster does.
    #
    # Burned-in text is the other case that has to opt out. The tinted vignette
    # frosts the art it sits on (see _vignette_frost_band), and it knows to leave
    # OUR logo alone because we composite that afterwards — but a poster whose
    # title is baked into the artwork has no separate layer to protect, so the
    # blur lands squarely on the title and smears it into an unreadable mush.
    # Text detection has already told us which posters those are, so when it
    # confirms burned-in text both bands fall back to plain black. Only a
    # confirmed detection counts: has_burned_in_text is False both for a clean
    # poster and for one that was never scanned, and an unscanned poster should
    # keep the tint it has always had rather than be penalised for the gap.
    #
    # And so does art we greyscaled ourselves (still in cinemas, or no quality
    # found).  There is no colour left to take, so every such poster fell to the
    # same fallback blue — a row of unavailable titles all wearing one identical
    # overlay.  The greyscale is the message; the plain black vignette leaves it
    # alone.
    _top_enabled    = (cfg.vignette_poster_color_top and not _sash_shown
                       and not has_burned_in_text and not _greyscaled)
    _bottom_enabled = (cfg.vignette_poster_color_bottom and not has_burned_in_text
                       and not _greyscaled)
    # What colour a tinted band actually *paints*, kept for the frosted notch to
    # match if it is asked to (see _frost_tint below).  Read off the band's own
    # tint field at its deepest row rather than taken from the sample the hue was
    # picked from: those two share a hue and nothing else.  The sample is the art's
    # own colour — a bright sky blue at V 0.88 — while the band lays down that hue
    # at the tint's Value and Saturation, which at any setting is a dark shade of
    # it, and lower saturation makes it darker still.  Matching the sample gave a
    # notch far brighter and more colourful than the band beside it.  The top
    # band's is preferred when both are tinted, since that is the one a notch sits
    # on.
    _vignette_shown: tuple[float, float, float] | None = None

    def _band_paint(field: Image.Image, deepest_row: int) -> tuple[float, float, float]:
        """Mean colour along a tint field's peak-alpha edge — what the eye sees
        where the band is strongest, before the art bleeding through lightens it."""
        solid = field.info.get("_solid_rgb")
        if solid is not None:
            return tuple(float(c) for c in solid)
        row = np.asarray(field if field.mode == "RGB" else field.convert("RGB"),
                         dtype=np.float32)[deepest_row]
        return tuple(float(c) for c in row.mean(axis=0))

    # --- Band geometry ---
    # Strength is one of four presets (off / low / medium / high) per band — see
    # _TOP_GRADIENT_LEVELS / _BOTTOM_GRADIENT_LEVELS for the (height_ratio,
    # max_alpha) tuple each level uses.  An unknown level is treated as "high"
    # rather than skipped, so a typo in a URL can't silently disable a vignette
    # (which would break badge and label legibility).  Both bands are resolved
    # before either is painted because a tinted pair picks one colour between
    # them — see the shared pick below.
    _tg_preset: tuple[float, int] | None
    if cfg.top_gradient == "custom" and cfg.top_gradient_opacity is not None and cfg.top_gradient_height is not None:
        _tg_preset = (cfg.top_gradient_height, _gradient_alpha(cfg.top_gradient_opacity))
    else:
        _tg_preset = _TOP_GRADIENT_LEVELS.get(cfg.top_gradient, _TOP_GRADIENT_LEVELS["high"])
    if cfg.bottom_gradient == "custom" and cfg.bottom_gradient_opacity is not None and cfg.bottom_gradient_height is not None:
        _bg_preset = (cfg.bottom_gradient_height, _gradient_alpha(cfg.bottom_gradient_opacity))
    else:
        _bg_preset = _BOTTOM_GRADIENT_LEVELS.get(cfg.bottom_gradient, _BOTTOM_GRADIENT_LEVELS["high"])
    if cfg.top_vignette_sash_only and sash_result is None and _rank is None:
        _tg_preset = None

    # A tinted band is a coloured fog and uses the smoothstep profile (see
    # _vignette_fog_ramp); a black one keeps its legacy curve, so an untinted
    # poster renders exactly as it always has.  Same depth and peak either way.
    _top_tinted    = _tg_preset is not None and _top_enabled
    _bottom_tinted = _bg_preset is not None and _bottom_enabled

    # Determine early whether frosted elements need the whole-poster dominant
    # colour so we can sample it *before* gradients darken the image without
    # copying the entire canvas when no tinted vignette needs a full snapshot.
    _notch_frosted = _sash_shown and cfg.sash_mode == "notch" and cfg.sash_badge_style == "frosted"
    _sash_poster   = _sash_shown and cfg.sash_mode == "sash" and cfg.sash_poster_color
    _bar_style = cfg.bar_style
    if cfg.hide_rating:
        _bar_style = {"rating_frosted": "frosted", "rating_black": "pure_black"}.get(_bar_style, _bar_style)
    _bar_frosted   = cfg.rating_display_mode == 4 and _bar_style in ("frosted", "rating_frosted")
    _ribbon_frosted = (_rank is not None and cfg.trending_style == "ribbon"
                       and cfg.trending_ribbon_style == "frosted")
    _score_bar_frosted = (cfg.rating_display_mode == 1 and not cfg.hide_rating
                          and cfg.score_color_mode == SCORE_COLOR_FROSTED)
    _want_frost_tint = (
        _bar_frosted or _notch_frosted or _sash_poster or _ribbon_frosted or _score_bar_frosted
        or (cinema_run is not None and graphic_badges.wants_frost(cfg.badge_cinema_style))
        or (cfg.badge_display_mode == 7 and graphic_badges.chips_want_frost(
            cfg, bool(quality_tokens) and _score_points(quality_tokens) >= cfg.badge_min_score))
    )
    # Sample pre-vignette colour now; only copy the full canvas when a tinted
    # band actually needs un-graded band pixels (after the other band paints).
    _frost_color_src = image.copy() if (_top_tinted or _bottom_tinted) else None
    _pre_frost_tint: tuple[float, float, float] | None = (
        dominant_frost_rgb(image) if (_want_frost_tint and _frost_color_src is None) else None
    )

    def _band_overlay(alpha: np.ndarray) -> Image.Image:
        return Image.fromarray(
            np.broadcast_to(alpha.astype(np.uint8)[:, np.newaxis], (len(alpha), width)).copy(),
        )

    if _tg_preset is not None:
        top_height_ratio, top_max_alpha = _tg_preset
        top_height = max(1, int(height * top_height_ratio))
        if _top_tinted:
            top_alpha = _vignette_fog_ramp(top_height, top_max_alpha, rising=False)
            top_ramp_1d = np.round(top_alpha).astype(np.uint8)
        else:
            t_top = np.linspace(0, 1, top_height, dtype=np.float32)
            top_overlay = _band_overlay((1 - t_top) * top_max_alpha)
    if _bg_preset is not None:
        bottom_height_ratio, bottom_max_alpha = _bg_preset
        bottom_height = max(1, int(height * bottom_height_ratio))
        bottom_start  = height - bottom_height
        if _bottom_tinted:
            if cfg.bottom_gradient_curve > 0:
                # The chosen shape in place of the fog's smoothstep.
                t_bot = np.linspace(0, 1, bottom_height, dtype=np.float32)
                bottom_alpha = (1 - (1 - t_bot) ** cfg.bottom_gradient_curve) * bottom_max_alpha
            else:
                bottom_alpha = _vignette_fog_ramp(bottom_height, bottom_max_alpha, rising=True)
            bottom_ramp_1d = np.round(bottom_alpha).astype(np.uint8)
        else:
            t_bot = np.linspace(0, 1, bottom_height, dtype=np.float32)
            curve = cfg.bottom_gradient_curve or _BOTTOM_GRADIENT_CURVE
            bottom_overlay = _band_overlay(
                (1 - (1 - t_bot) ** curve) * bottom_max_alpha)

    # One colour for both tinted bands: the most confident of each band's own
    # pick (which is the whole-poster pick unless its seam found a better one).
    # The two bands are one atmosphere, and picking per band let a poster wear
    # two unrelated colours top and bottom — or, where one seam's pick scored
    # low, a near-black top over a fully coloured bottom.  A tie goes to the
    # bottom band: it is the larger, and the one the labels sit on.
    _fog_colour = None
    _fog_picks = []
    if _bottom_tinted or _top_tinted:
        _rgb64 = _downsample_rgb_64(_frost_color_src)
        _faces = _fog_faces(_frost_color_src, _rgb64=_rgb64)
        _whole_prof = _fog_profile(_frost_color_src, _faces, _rgb64=_rgb64)
        if _bottom_tinted:
            # The art the bottom band covers, plus the seam above it.
            _fog_picks.append(_fog_pick(
                _frost_color_src,
                (0, max(0, bottom_start - int(height * _VIGNETTE_SEAM_H)), width, height),
                cfg.vignette_color_local, cfg.vignette_color_ramp, _faces,
                _whole=_whole_prof,
            ))
        if _top_tinted:
            _fog_picks.append(_fog_pick(
                _frost_color_src,
                (0, 0, width, min(height, top_height + int(height * _VIGNETTE_SEAM_H))),
                cfg.vignette_color_local, cfg.vignette_color_ramp, _faces,
                _whole=_whole_prof,
            ))
    _fog_picks = [p for p in _fog_picks if p[0] is not None]
    if _fog_picks:
        _fog_colour = max(_fog_picks, key=lambda p: p[1])
    _top_tinted    = _top_tinted and _fog_colour is not None
    _bottom_tinted = _bottom_tinted and _fog_colour is not None

    # --- TOP GRADIENT (vectorised) ---
    # Darkens the top of the poster so the age-rating numeral and quality
    # badges stay legible over bright art.
    if _tg_preset is not None:
        # Black by default; a poster-coloured vignette swaps in a tint field
        # sampled from the art under this band, over frosted and levelled art.
        if _top_tinted:
            _t_tint, _t_conf, _t_second, _t_cover = _fog_colour
            top_tinted = _vignette_tint_band(
                _frost_color_src, (0, 0, width, top_height), _t_tint, _t_conf,
                cfg.vignette_color_saturation, cfg.vignette_color_blur, _t_second,
                cfg.vignette_color_lightness, cover_lightness=_t_cover,
                style=cfg.vignette_color_style,
            )
            if _t_conf >= _VIGNETTE_MATCH_MIN_CONF and _slider_amount > 0:
                # Top band: strongest at the poster's edge, so row 0.
                _vignette_shown = _band_paint(top_tinted, 0)
            _apply_tinted_vignette_band(
                image, (0, 0, width, top_height), top_ramp_1d, top_alpha,
                top_tinted, cfg.vignette_color_blur, _level_amount,
            )
        else:
            top_tinted = Image.new("RGBA", (width, top_height), (0, 0, 0, 0))
            top_tinted.putalpha(top_overlay if not _top_enabled else _band_overlay(top_ramp_1d))
            image.paste(top_tinted, (0, 0), mask=top_tinted)

    # --- BOTTOM GRADIENT (vectorised) ---
    # The previous auto-softening for Minimalist / Compact modes is dropped now
    # that the user can pick the level themselves; if you'd like the lighter
    # fade those modes used to get for free, pick "medium".
    if _bg_preset is not None:
        if _bottom_tinted:
            _b_tint, _b_conf, _b_second, _b_cover = _fog_colour
            bottom_tinted = _vignette_tint_band(
                _frost_color_src, (0, bottom_start, width, height), _b_tint, _b_conf,
                cfg.vignette_color_saturation, cfg.vignette_color_blur, _b_second,
                cfg.vignette_color_lightness, cover_lightness=_b_cover,
                style=cfg.vignette_color_style,
            )
            if _vignette_shown is None and _b_conf >= _VIGNETTE_MATCH_MIN_CONF and _slider_amount > 0:
                # Bottom band: strongest at the poster's edge, so the last row.
                _vignette_shown = _band_paint(bottom_tinted, -1)
            _apply_tinted_vignette_band(
                image, (0, bottom_start, width, height), bottom_ramp_1d, bottom_alpha,
                bottom_tinted, cfg.vignette_color_blur, _level_amount,
            )
        else:
            bottom_tinted = Image.new("RGBA", (width, bottom_height), (0, 0, 0, 0))
            bottom_tinted.putalpha(bottom_overlay if not _bottom_enabled else _band_overlay(bottom_ramp_1d))
            image.paste(bottom_tinted, (0, bottom_start), mask=bottom_tinted)

    # --- Badge / quality overlay ---
    mode   = cfg.badge_display_mode
    tokens = quality_tokens or []
    # A frosted notch on the left owns that corner, and these modes are all
    # anchored from the left.  Draw them on a clear layer and set the result
    # the same distance in from the right instead: none of them sample the
    # poster, so the layer holds exactly what they would have drawn.
    _mirror_quality = (mode in (1, 2, 3, 4, 5) and cfg.sash_mode == "notch"
                       and _sash_holds_left(cfg))
    _qtarget = Image.new("RGBA", image.size, (0, 0, 0, 0)) if _mirror_quality else image

    if mode == 1:
        # If quality is below the threshold, strip the quality tokens so the
        # badge renders silver/default rather than a misleadingly coloured tier.
        _tokens_1 = (
            tokens
            if (not tokens or _score_points(tokens) >= cfg.badge_min_score)
            else []
        )
        draw_quality_age_badge(
            _qtarget,
            age_rating,
            _tokens_1,
            anchor_x_ratio=cfg.badge_anchor_x,
            anchor_y_ratio=cfg.badge_anchor_y,
            badge_height=cfg.badge_height,
        )

    elif mode == 3:
        # Age rating only — always silver, no quality dependency
        draw_quality_age_badge(
            _qtarget,
            age_rating,
            [],
            anchor_x_ratio=cfg.badge_anchor_x,
            anchor_y_ratio=cfg.badge_anchor_y,
            badge_height=cfg.badge_height,
            always_silver=True,
        )

    elif mode == 4:
        # Accent bar — small vertical pill in tier colour, no text
        if not tokens or _score_points(tokens) >= cfg.badge_min_score:
            draw_tier_bar(
                _qtarget,
                tokens,
                anchor_x_ratio=cfg.badge_anchor_x,
                anchor_y_ratio=cfg.badge_anchor_y,
                bar_height=cfg.badge_height,
            )

    elif mode == 6:
        # Corner bookmark — top-left and coloured by tier, unless a left-hand
        # diagonal sash or frosted chip owns that corner.  Decided by the config, not by whether
        # this title drew a sash, so the mark doesn't hop corners across a row.
        if not tokens or _score_points(tokens) >= cfg.badge_min_score:
            draw_quality_corner_bookmark(
                _qtarget,
                tokens,
                bookmark_size=cfg.badge_height,
                side="right" if _sash_holds_left(cfg) else "left",
            )

    elif mode == 2:
        allowed_tokens  = {"4K", "1080P", "REMUX", "WEBDL", "DV", "HDR10+", "HDR10"}
        filtered_tokens = [t for t in tokens if t in allowed_tokens]

        if filtered_tokens and _score_points(tokens) >= cfg.badge_min_score:
            bx = pxi(width  * cfg.badge_anchor_x)
            by = pxi(height * cfg.badge_anchor_y)

            badge_items: list[BadgeItem] = [
                (get_resized_badge(token, cfg.badge_height), _cfg.QUALITY_LABELS.get(token, token))
                for token in filtered_tokens
            ]

            render_badges_left(
                _qtarget, badge_items,
                x_start=bx, y_top=by,
                badge_height=cfg.badge_height,
                badge_gap=cfg.badge_gap,
            )

    elif mode == 5:
        _draw_combined_text_badge(
            _qtarget, tokens,
            x=pxi(width  * cfg.badge_anchor_x),
            y=pxi(height * cfg.badge_anchor_y),
            font_size=cfg.badge_height,
            min_score=cfg.badge_min_score,
            stacked=cfg.combined_badge_stacked,
        )

    if _mirror_quality and (_qbox := _qtarget.getbbox()) is not None:
        _ql, _qt, _qr, _qb = _qbox
        image.alpha_composite(_qtarget.crop(_qbox), (width - _qr, _qt))

    # The graphic badge groups place themselves in whatever the logo, rating
    # and sash leave free, found by comparing the canvas before and after them.
    _before_overlays = np.array(image) if cfg.badge_display_mode == 7 else None
    # Groups placed above or below the logo need to know where it landed,
    # which varies with each logo's shape — measured by what the logo step
    # changed rather than re-derived from composite_logo's sizing rules.
    _logo_groups = _before_overlays is not None and any(
        g.anchor in graphic_badges.LOGO_ANCHORS
        for g in graphic_badges.cfg_groups(cfg))
    _logo_box = None

    # --- Logo / fallback title ---
    if logo:
        _logo_box = composite_logo(
            image, logo,
            max_w_ratio=cfg.logo_max_w_ratio,
            max_h_ratio=cfg.logo_max_h_ratio,
            bottom_ratio=cfg.logo_bottom_ratio,
            bottom_anchor=cfg.logo_bottom_anchor,
            shadow=cfg.logo_shadow,
            punch=cfg.logo_punch,
            fit=cfg.logo_fit,
            measure_box=_logo_groups,
        )
    elif fallback_title:
        # ── Genre-aware font selection ────────────────────────────────────────
        # Titles are bucketed by genre and rendered in a thematically matching
        # font so different content categories feel distinct.
        #
        # Bucket → font mapping:
        #   Horror / Thriller / Mystery  → Creepster  (gothic, unsettling)
        #   Action / Sci-Fi / Adventure  → Bebas Neue (bold, cinematic)
        #   Comedy / Animation / Family  → Pacifico   (friendly, rounded)
        #   Drama / Romance / History    → Playfair   (elegant, literary)
        #   Crime / War / Documentary    → Oswald     (authoritative, strong)
        #   Default                      → NotoSerif  (neutral, readable)
        _GENRE_FONTS: dict[str, str] = {
            "Horror":           "Creepster-Regular.ttf",
            "Thriller":         "Creepster-Regular.ttf",
            "Mystery":          "Creepster-Regular.ttf",
            "Action":           "BebasNeue-Bold.ttf",
            "Sci-Fi":           "BebasNeue-Bold.ttf",
            "Adventure":        "BebasNeue-Bold.ttf",
            "Fantasy":          "BebasNeue-Bold.ttf",
            "Western":          "BebasNeue-Bold.ttf",
            "Comedy":           "Pacifico-Regular.ttf",
            "Animation":        "Pacifico-Regular.ttf",
            "Family":           "Pacifico-Regular.ttf",
            "Drama":            "PlayfairDisplay-Bold.ttf",
            "Romance":          "PlayfairDisplay-Bold.ttf",
            "Rom-Com":          "PlayfairDisplay-Bold.ttf",
            "History":          "PlayfairDisplay-Bold.ttf",
            "Music":            "PlayfairDisplay-Bold.ttf",
            "Crime":            "Oswald-Bold.ttf",
            "War":              "Oswald-Bold.ttf",
            "Documentary":      "Oswald-Bold.ttf",
        }
        _font_file = _GENRE_FONTS.get(genre, "NotoSerif-Bold.ttf")

        # Fallback-title rendering, sized to fill the SAME envelope a logo fills
        # (cfg.logo_max_w_ratio width × logo_max_h_ratio height) so a text title
        # looks as substantial as a logo would — short titles like "SELF-HELP"
        # grow to fill the width instead of being pinned tiny by a char-count
        # heuristic.  The logo size ratios therefore tune the fallback text too.
        max_w          = max(1, int(width * cfg.logo_max_w_ratio))
        # LOGO_ABS_MAX_H is a 750-tall cap; it scales with the canvas.
        max_h          = max(1, min(int(height * cfg.logo_max_h_ratio), LOGO_ABS_MAX_H * height // _cfg.POSTER_HEIGHT))
        MIN_FONT_SIZE  = 22
        MAX_LINES      = 2
        # A title the genre font has no glyphs for (a Hebrew one) takes the
        # first label font that has them.
        FONT_PATH      = fonts.font_for_text(os.path.join(_FONTS_DIR, _font_file), fallback_title)

        def _bbox(text: str, current_font):
            # Memoised for the title font; anything else (the load_default()
            # fallback) is measured directly.
            if getattr(current_font, "path", None) == FONT_PATH:
                return _text_bbox(FONT_PATH, current_font.size, text)
            return draw.textbbox((0, 0), text, font=current_font)

        def _line_width(text: str, current_font) -> int:
            bbox = _bbox(text, current_font)
            return int(bbox[2] - bbox[0])

        def _wrap_lines(text: str, current_font) -> list[str]:
            """Greedy word-wrap: each line packs as many words as fit within max_w."""
            words = text.split()
            if not words:
                return []
            lines: list[str] = []
            current: list[str] = []
            for word in words:
                candidate = " ".join(current + [word])
                if _line_width(candidate, current_font) <= max_w or not current:
                    current.append(word)
                else:
                    lines.append(" ".join(current))
                    current = [word]
            if current:
                lines.append(" ".join(current))
            return lines

        def _measure_block(lines_to_measure: list[str], current_font, line_gap: int) -> tuple[int, int, list[tuple[str, tuple[int, int, int, int]]]]:
            # Wrapped in reading order, measured and drawn in visual order.
            line_boxes = [
                (line, _bbox(line, current_font))
                for line in map(visual, lines_to_measure)
            ]
            if not line_boxes:
                return 0, 0, []
            widths = [bbox[2] - bbox[0] for _, bbox in line_boxes]
            heights = [bbox[3] - bbox[1] for _, bbox in line_boxes]
            block_w = max(widths)
            block_h = sum(heights) + line_gap * (len(line_boxes) - 1)
            return block_w, block_h, line_boxes

        # Pick the largest font whose wrapped block fits the logo envelope: scan
        # high to low and take the first fit. Text fallbacks use the same hard
        # width/height envelope as image logos, including the absolute height cap
        # and bottom-anchor baseline semantics.
        _sizes = list(range(int(height * 0.26), 7, -2))

        def _widest_word(current_font) -> int:
            """Width of the widest single word at this size (0 for empty input)."""
            return max(
                (_line_width(word, current_font) for word in fallback_title.split()),
                default=0,
            )

        def _first_viable_index() -> int:
            """Index into _sizes of the largest size not ruled out on width alone.

            _wrap_lines places a word on a line even when it alone exceeds max_w
            (the `or not current` branch), so any size whose widest word overflows
            is guaranteed to produce a block wider than max_w and fail the test
            below.  Unlike the full fit test — which is *not* monotone, because a
            larger font can push a word onto line two and make the block narrower
            — single-word width rises monotonically with size, so the first
            viable size can be found by bisection.  Skipping straight to it avoids
            measuring dozens of oversized candidates that cannot possibly fit,
            which used to dominate the cost of rendering a text fallback.
            """
            lo, hi, first = 0, len(_sizes) - 1, 0
            while lo <= hi:
                mid = (lo + hi) // 2
                _fs = _sizes[mid]
                if _widest_word(_load_font(FONT_PATH, _fs)) + max(2, int(_fs * 0.04)) <= max_w:
                    first, hi = mid, mid - 1
                else:
                    lo = mid + 1
            return first

        try:
            font_size = MIN_FONT_SIZE
            font      = _load_font(FONT_PATH, font_size)
            lines     = _wrap_lines(fallback_title, font)
            shadow_offset = max(2, int(font_size * 0.04))
            block_w, block_h, line_boxes = _measure_block(
                lines, font, max(1, int(font_size * 0.12))
            )
            for _fs in _sizes[_first_viable_index():]:
                _f  = _load_font(FONT_PATH, _fs)
                _ls = _wrap_lines(fallback_title, _f)
                if len(_ls) > MAX_LINES:
                    continue
                _gap = max(1, int(_fs * 0.12))
                _shadow = max(2, int(_fs * 0.04))
                _block_w, _block_h, _line_boxes = _measure_block(_ls, _f, _gap)
                if _block_w + _shadow <= max_w and _block_h + _shadow <= max_h:
                    font, font_size, lines = _f, _fs, _ls
                    shadow_offset = _shadow
                    block_w, block_h, line_boxes = _block_w, _block_h, _line_boxes
                    break
        except OSError:
            font      = ImageFont.load_default()
            font_size = MIN_FONT_SIZE
            lines     = [fallback_title]
            shadow_offset = max(2, int(font_size * 0.04))
            block_w, block_h, line_boxes = _measure_block(lines, font, max(1, int(font_size * 0.12)))

        if lines and line_boxes:
            layer_w = max(1, int(np.ceil(block_w + shadow_offset)))
            layer_h = max(1, int(np.ceil(block_h + shadow_offset)))
            text_layer = Image.new("RGBA", (layer_w, layer_h), (0, 0, 0, 0))
            layer_draw = ImageDraw.Draw(text_layer)

            cursor_y = 0
            line_gap = max(1, int(font_size * 0.12))
            for line, bbox in line_boxes:
                line_w = bbox[2] - bbox[0]
                line_h = bbox[3] - bbox[1]
                tx = (block_w - line_w) / 2 - bbox[0]
                ty = cursor_y - bbox[1]
                layer_draw.text((tx + shadow_offset, ty + shadow_offset), line, font=font, fill=(0, 0, 0, 180))
                layer_draw.text((tx, ty),                                  line, font=font, fill=(255, 255, 255, 255))
                cursor_y += line_h + line_gap

            scale = min(max_w / text_layer.width, max_h / text_layer.height, 1.0)
            if scale < 1.0:
                text_layer = text_layer.resize(
                    (max(1, int(text_layer.width * scale)), max(1, int(text_layer.height * scale))),
                    Image.Resampling.LANCZOS,
                )

            logo_x = round((width - text_layer.width) / 2)
            if cfg.logo_bottom_anchor:
                baseline = height - int(height * cfg.logo_bottom_ratio)
                logo_y = baseline - text_layer.height
            else:
                centre_y = logo_centre_y(height, cfg.logo_bottom_ratio)
                logo_y = int(centre_y - text_layer.height / 2)
            logo_drop_shadow(image, text_layer, logo_x, logo_y, cfg.logo_shadow)
            if _logo_groups:
                _logo_box = paste_measured(image, text_layer, logo_x, logo_y)
            else:
                image.paste(text_layer, (logo_x, logo_y), text_layer)


    if not _logo_groups:
        _logo_box = None

    # --- Frosted tint colour -------------------------------------------------
    # Every frosted element (rating bar, notch badge, poster-coloured sash) tints
    # from ONE whole-poster colour sample, taken from the un-graded artwork. Since
    # they all draw from the same sample they always match automatically — so the
    # bar simply adopts the notch's colour (and, below, its saturation) whenever a
    # frosted notch is shown, with no separate "match" toggle needed.
    _frost_matched = (
        cfg.notch_vignette_color and _notch_frosted and _vignette_shown is not None
    )
    if _frost_matched:
        _frost_tint: tuple[float, float, float] | None = _vignette_shown
    elif _want_frost_tint:
        _frost_tint = _pre_frost_tint if _pre_frost_tint is not None else dominant_frost_rgb(_frost_color_src)
    else:
        _frost_tint = None
    # Matching gets its own mode rather than the saturation slider or plain
    # reference.  The slider turns a poster colour into a pastel that is not that
    # colour any more; reference keeps the saturation but lifts the Value to make
    # the panel light, and since chroma is S x V that alone hands a dark muted band
    # back as a bright one.  "match" holds chroma where the band had it.  The two
    # controls are mutually exclusive in the configurator for the same reason.
    _frost_ref: bool | str = "match" if _frost_matched else cfg.frost_reference
    # One saturation for every frosted element: a frosted notch owns it (its slider
    # lives in the sash panel); otherwise the rating bar's slider drives it. Sharing
    # it keeps the bar and any sash/notch identical.
    _frost_sat = cfg.sash_badge_frost_saturation if _notch_frosted else cfg.bar_frost_saturation

    # --- Rating / genre label ---
    # Rating badges stand in for the ★ and the weighted score wherever a mode
    # prints one; a title with a score from none of the chosen providers keeps
    # the weighted score, so it isn't left bare.
    # rating_badge_max caps how many are drawn: the first that many the title
    # has a score from, so the later sites stand in for missing ones.
    _rb_items = (rating_badges.entries(ratings, cfg.rating_badges, score)
                 if cfg.rating_badges and not cfg.hide_rating else [])
    if cfg.rating_badge_max:
        _rb_items = _rb_items[:cfg.rating_badge_max]

    def _rb_run(font_size: float, out_of_10: bool, measure, budget: float, lead: float = 0.0) -> list[tuple]:
        """The badges as a run, dropping providers off the end until it fits
        in *budget* beside *lead* px of other text."""
        n = len(_rb_items)
        while True:
            run = rating_badges.rating_run(_rb_items[:n], font_size, cfg.rating_badge_scale, out_of_10,
                                           cfg.rating_badge_style)
            if n <= 1 or lead + rating_badges.run_width(run, measure) <= budget:
                return run
            n -= 1

    # Greyscale Rating: whatever the rating draws below is greyed after.
    _before_rating = (image.copy() if cfg.rating_display_mode != 0 and cfg.greyscale_rating
                      and _greyscale_wanted(cfg, discovery_meta, quality_tokens, True) else None)
    if cfg.rating_display_mode != 0:

        if cfg.rating_display_mode == 1:
            font_size = px(width * cfg.accent_bar_font_size_ratio)
            # Label suffix is configurable: append year, append sash text, or
            # append both joined by " · ".  Missing data degrades gracefully —
            # if "sash" is requested but no sash triggered, we just show the
            # genre; if "both" but only one is present, we show whichever did.
            #
            # The separator immediately before the sash text becomes "★" when
            # the sash is a winner (sash_type == "win") rather than "·".  Same
            # disambiguation trick used by Compact mode — festival wins and
            # nominees can share their label text, so without this they'd be
            # indistinguishable here.
            _append_year = cfg.accent_bar_append_mode in (0, 2)
            _append_sash = cfg.accent_bar_append_mode in (1, 2)
            _sash_text_for_label, _sash_type_for_label = (
                sash_result if (_append_sash and sash_result) else (None, None)
            )

            _pre = {"genre": genre_label, "year": str(release_year) if (_append_year and release_year) else None}
            _pre_sash = [_pre[k] for k in _meta_sorted(cfg, ("genre", "year")) if _pre[k]]
            _label_main = " · ".join(_pre_sash)

            if _sash_text_for_label:
                label = _label_main + " · " + translate_sash(_sash_text_for_label, cfg.label_lang) if _label_main else translate_sash(_sash_text_for_label, cfg.label_lang)
            else:
                label = _label_main
            label = visual(label)
            rating_cy = height * cfg.accent_bar_y_offset
            # Genre, year and a sash label together can outrun the poster,
            # in any language; the line shrinks to fit rather than clip.
            font_size = fonts.fit_label_size(label, font_size, width * 0.92)

            try:
                font_meta = fonts.label_font(font_size)
            except IOError:
                font_meta = ImageFont.load_default()

            tx, ty = _text_center(draw, label, font_meta, width / 2, rating_cy)  # type: ignore
            draw.text(
                (tx, ty - px(font_size * 0.10)),
                label,
                font=font_meta,
                fill=(*cfg.rating_text_color, 255) if cfg.rating_text_color else (200, 200, 200, 255),
            )
            # The accent bar IS the rating in this mode — there is no number to
            # drop, so hiding the rating means not drawing the bar at all, and
            # the label above it is left to stand on its own.
            _score_colors = (frosted_score_colors(_frost_tint, _frost_sat, _frost_ref)
                             if _score_bar_frosted and _frost_tint is not None else None)
            if not cfg.hide_rating and cfg.accent_bar_style == "edge":
                # Landscape's Rating Bar, raised by the client's crop inset
                # so a client that trims the bottom edge doesn't trim it.
                from landscape import draw_edge_score_bar
                # Its glow blur counts in bar heights, which already scale
                # with the canvas: undo the pixel scaling _scale_render_cfg gave it.
                draw_edge_score_bar(image, score, cfg, bottom=height - px(height * cfg.bar_bottom_inset),
                                    glow_blur=cfg.score_glow_blur / pxscale.scale(),
                                    colors=_score_colors)
            elif not cfg.hide_rating:
                if cfg.score_glow_color == "match":
                    _glow_color = "match"
                elif len(cfg.score_glow_color) == 6:
                    _glow_color = tuple(int(cfg.score_glow_color[i:i+2], 16) for i in (0, 2, 4))
                else:
                    _glow_color = None
                draw_score_bar(
                    image, score,
                    bottom_margin=px(height * cfg.accent_bar_bottom_ratio),
                    glow_threshold=cfg.score_glow_threshold,
                    glow_blur=cfg.score_glow_blur,
                    glow_alpha=cfg.score_glow_alpha,
                    glow_color=_glow_color,
                    color_mode=cfg.score_color_mode,
                    custom_palette=cfg.score_custom_palette,
                    colors=_score_colors,
                )

        elif cfg.rating_display_mode == 2:
            font_size = px(width * cfg.numeric_score_font_size_ratio)
            # Score formatting:
            #   out of 100 (default): "87", "100", "N/A"
            #   out of 10:            "8.7", "8.0" (always one decimal), "10"
            #                         (no decimal — already two glyphs wide)
            # Non-numeric scores ("N/A") pass through unchanged in either mode.
            if cfg.score_out_of_10 and isinstance(score, (int, float)):
                _score_text = "10" if score >= 100 else f"{score / 10:.1f}"
            else:
                _score_text = str(score)
            # The whole label is the score and its star here, so hiding the
            # rating leaves the genre alone — and nothing at all when the genre
            # is hidden too, which is a valid way to ask for a bare poster.
            # A missing score reads the same way: "★ N/A" says nothing the
            # absence of a star doesn't.
            _rating_first = _meta_sorted(cfg, ("genre", "rating"))[0] == "rating"
            if cfg.hide_rating or score in ("N/A", None):
                label = genre_label
            elif genre_label and _rating_first:
                label = f"★ {_score_text} · {genre_label}"
            elif genre_label:
                label = f"{genre_label} ★ {_score_text}"
            else:
                label = f"★ {_score_text}"
            rating_cy = height * cfg.numeric_score_y_offset
            label = visual(label)
            # A long translated genre ("Sayansi ya kubuni") shrinks to fit
            # the width rating badges get, rather than running off the edges.
            font_size = fonts.fit_label_size(label, font_size, width * 0.92)

            try:
                font_meta = fonts.label_font(font_size)
            except IOError:
                font_meta = ImageFont.load_default()

            _fill = (*cfg.rating_text_color, 255) if cfg.rating_text_color else (200, 200, 200, 255)
            if _rb_items:
                # Genre, then each provider's badge and score where "★ 87" was.
                def _measure(text: str) -> float:
                    return draw.textlength(text, font=font_meta)
                if genre_label and _rating_first:
                    _tail = [("gap", font_size * 0.48), ("text", visual(genre_label))]
                    _run = _rb_run(font_size, cfg.score_out_of_10, _measure, width * 0.92,
                                   rating_badges.run_width(_tail, _measure)) + _tail
                else:
                    _lead = [("text", visual(genre_label)), ("gap", font_size * 0.48)] if genre_label else []
                    _run = _lead + _rb_run(font_size, cfg.score_out_of_10, _measure, width * 0.92,
                                           rating_badges.run_width(_lead, _measure))
                _, ty = _text_center(draw, "0", font_meta, width / 2, rating_cy)  # type: ignore
                rating_badges.draw_run(image, draw, _run,
                                       (width - rating_badges.run_width(_run, _measure)) / 2,
                                       ty - px(font_size * 0.10), font_meta, _fill, _measure)
            elif label:
                tx, ty = _text_center(draw, label, font_meta, width / 2, rating_cy)  # type: ignore
                draw.text(
                    (tx, ty - px(font_size * 0.10)),
                    label,
                    font=font_meta,
                    fill=_fill,
                )

        elif cfg.rating_display_mode == 3:
            font_size = px(width * cfg.minimalist_mode_font_size_ratio)

            try:
                font_meta = fonts.label_font(font_size)
            except IOError:
                font_meta = ImageFont.load_default()
            # The line is laid out with widths measured at the 500-wide font
            # size and scaled up: hinted advances don't scale exactly (a word at
            # size 60 isn't quite twice its width at 30), which moved each
            # segment a pixel or two.  The glyphs are still drawn at full size.
            _k = pxscale.scale()
            try:
                _font_ref = font_meta if _k == 1.0 else fonts.label_font(font_size / _k)
            except IOError:
                _font_ref, _k = font_meta, 1.0

            def _tl(text) -> float:
                if isinstance(text, list):   # a rating badge run
                    return rating_badges.run_width(text, _tl)
                return draw.textlength(text, font=_font_ref) * _k

            y = pxr(height * cfg.minimalist_mode_font_y_offset)
            right_edge = width - px(width * cfg.minimalist_mode_font_x_offset)
            _ink = (*cfg.rating_text_color, 255) if cfg.rating_text_color else (235, 235, 235, 255)

            # Segments, each tagged with the ROLE of the separator that precedes
            # it.  The role says what the separator divides; the configured
            # style says what it is drawn as.  Keeping those apart is what lets
            # every mode's separator be restyled without the layout knowing:
            #   "field"  — between two plain fields (genre | year).  Text colour.
            #   "rfield" — the same slot in Year mode, where the separator IS
            #              the rating: it takes the score's colour, because
            #              nothing else in that layout shows the score at all.
            #   "rating" — immediately before a printed score.  Defaults to the
            #              ★, which labels the number rather than dividing it
            #              off, but can be a plain separator instead.
            # Mode 0 ("Year"):   genre [rfield] year
            # Mode 1 ("Rating"): genre [rating] score
            # Mode 2 ("Both"):   genre [field] year [rating] score
            # Mode 3 ("Split"):  genre [field] year .................... score
            #   The same left-hand group as Both with the score moved to the
            #   opposite margin, where it needs nothing to say what it is — a
            #   separator earns its place between things that would otherwise
            #   run together, and nothing runs together across a poster's width.
            # Hiding the rating reads exactly like having no score: every
            # layout below already knows how to close up around a missing one,
            # so there is nothing mode-specific to do beyond saying so.
            _has_score = score not in ("N/A", None) and not cfg.hide_rating
            # Score formatting matches the other modes: out of 100 by default,
            # one decimal out of 10 ("8.7"), with a bare "10" at the top.
            if _has_score and cfg.minimalist_score_out_of_10:
                _score_str = "10" if int(score) >= 100 else f"{int(score) / 10:.1f}"
            else:
                _score_str = str(score)
            left_parts: list[tuple[str, str | None]] = []
            # With rating badges the printed score is a run of badge + score
            # pairs, the first badge standing where the ★ (or other rating
            # separator) was: the "badge" role is only the gap before it.
            # Year mode prints no score, so it has nothing to put them on.
            _score_seg, _score_sep = _score_str, "rating"
            if _rb_items:
                # Filled in below, once the rest of the line is known.
                _has_score = True
                _score_seg, _score_sep = [], "badge"
            # What each layout prints, then in meta_order's order.  Year
            # mode prints the score only with no year to colour the separator
            # before, as Rating mode would print it.
            _mode = cfg.minimalist_append_mode
            _segs: dict = {}
            if genre_label:
                _segs["genre"] = visual(genre_label)
            if release_year and _mode in (0, 2, 3):
                _segs["year"] = str(release_year)
            if _has_score and (_mode in (1, 2, 3) or (_mode == 0 and not release_year and cfg.hide_year)):
                _segs["rating"] = _score_seg
            _keys = _meta_sorted(cfg, [k for k in META_FIELDS if k in _segs])

            def _chain(keys: list[str]) -> list[tuple]:
                out = []
                for i, k in enumerate(keys):
                    seg = _segs[k]
                    if i == 0:
                        sep = None
                        # A score leading the line has nothing before it to be
                        # its ★, so it carries one of its own.
                        # Bullet + Star / Bar + Star labels it even alone, as on landscape.
                        if (k == "rating" and isinstance(seg, str) and (
                                cfg.minimalist_rating_separator in ("bullet_star", "pip_star")
                                or (len(keys) > 1 and cfg.minimalist_rating_separator == "star"))):
                            seg = f"★ {seg}"
                    elif k == "rating":
                        sep = _score_sep
                        # Bullet + Star / Bar + Star: the separator divides,
                        # the ★ labels the score (a badge run labels itself).
                        if isinstance(seg, str) and cfg.minimalist_rating_separator in ("bullet_star", "pip_star"):
                            seg = f"★ {seg}"
                    elif _mode == 0 and {k, keys[i - 1]} == {"genre", "year"}:
                        # Year mode carries the score in the separator's colour, so
                        # that slot has to drop back to a plain field separator when
                        # the rating is hidden — otherwise the one cue this layout
                        # shows the score with would survive the switch.
                        sep = "field" if cfg.hide_rating else "rfield"
                    else:
                        sep = "field"
                    out.append((seg, sep))
                return out

            if _mode == 3:   # Split: the score on the far margin, left unless it comes first
                _group = [k for k in _keys if k != "rating"]
                # Alone, it has no separator; Bullet + Star / Bar + Star still labels it.
                _lone = _segs.get("rating")
                if isinstance(_lone, str) and cfg.minimalist_rating_separator in ("bullet_star", "pip_star"):
                    _lone = f"★ {_lone}"
                if "rating" in _segs and _keys[0] == "rating" and _group:
                    left_parts, parts = [(_lone, None)], _chain(_group)
                else:
                    left_parts = _chain(_group)
                    parts = [(_lone, None)] if "rating" in _segs else []
            else:
                parts = _chain(_keys)

            pip_gap = px(font_size * 0.55)
            pip_w   = max(fixed(4), px(font_size * 0.18))
            if isinstance(_score_seg, list) and _has_score:
                _lead = sum(_tl(seg) + (2 * pip_gap + pip_w if sep else 0)
                            for seg, sep in parts + left_parts if seg is not _score_seg)
                _score_seg[:] = _rb_run(font_size, cfg.minimalist_score_out_of_10, _tl,
                                        width - 2 * (width - right_edge) - pip_gap, _lead)
            pip_h   = px(font_size * 1.4)
            pip_cy  = pxr(y + font_size * 0.60)

            # Style resolution.  The two field roles share one setting because
            # they are the same slot in different layouts; the rating role has
            # its own, since the ★ only makes sense in front of a number and
            # would be nonsense between a genre and a year.  A glyph reserves
            # its own width where the bar has a fixed one, so the choice has to
            # reach the layout below and not just the drawing.
            _SEP_GLYPH = {"pip": None, "bullet": "•", "star": "★", "bullet_star": "•", "pip_star": None}

            def _sep_style(role: str) -> str:
                return (cfg.minimalist_rating_separator if role == "rating"
                        else cfg.minimalist_separator)

            def _sep_glyph(role: str) -> str | None:
                # Unknown styles fall back to the bar rather than raising: this
                # runs per poster, and a bad value is a config problem, not a
                # reason to fail the render.
                return _SEP_GLYPH.get(_sep_style(role))

            def _sep_width(role: str) -> float:
                glyph = _sep_glyph(role)
                return pip_w if glyph is None else _tl(glyph)

            def _score_int(value) -> "int | None":
                try:
                    return max(0, min(int(value), 100))
                except (TypeError, ValueError):
                    return None

            # Lay out right-to-left: each segment, with its separator to its left.
            ops    = []   # (kind, x[, text]); kind in text|field|rfield|rating
            cursor = right_edge
            for i in range(len(parts) - 1, -1, -1):
                seg, sep = parts[i]
                seg_x = px(cursor - _tl(seg))
                ops.append(("text", seg_x, seg))
                cursor = seg_x
                if sep == "badge":
                    cursor -= pip_gap
                elif sep:
                    cursor -= pip_gap
                    sep_w  = _sep_width(sep)
                    sep_x  = cursor - sep_w
                    ops.append((sep, sep_x))
                    cursor = sep_x - pip_gap

            # Optional centre anchor.  The logo above is centred on the poster,
            # so the metadata line can be too; the x offset then stops being a
            # right margin and simply stops applying.  The loop above leaves
            # `cursor` on the group's left edge, so its exact drawn extent is
            # known here and the whole thing can just be slid into the middle —
            # measured after layout rather than predicted before it, because the
            # per-segment rounding above would otherwise push the result a pixel
            # or two off centre.  Split is excluded: its two groups are DEFINED
            # by the opposite margins they hang off, so there is no single group
            # left to centre, and the option is hidden in the configurator.
            if cfg.minimalist_center and cfg.minimalist_append_mode != 3 and ops:
                _shift = pxr(width / 2 - (cursor + right_edge) / 2)
                ops = [(op[0], op[1] + _shift, *op[2:]) for op in ops]

            # ...and the split mode's left-hand group the same way but forwards,
            # off the opposite margin, so the two groups sit symmetrically.
            cursor = width - right_edge
            for seg, sep in left_parts:
                if sep == "badge":
                    cursor += pip_gap
                elif sep:
                    cursor += pip_gap
                    ops.append((sep, px(cursor)))
                    cursor += _sep_width(sep) + pip_gap
                ops.append(("text", px(cursor), seg))
                cursor += _tl(seg)

            for op in ops:
                kind, ox = op[0], op[1]
                if kind == "text":
                    if isinstance(op[2], list):
                        rating_badges.draw_run(image, draw, op[2], ox, y, font_meta, _ink, _tl)
                    else:
                        draw.text((ox, y), op[2], font=font_meta, fill=_ink)
                    continue

                glyph = _sep_glyph(kind)
                if kind == "rfield":
                    # The rating shown as a colour.  Both shapes take the same
                    # score lookup.  With no score to colour them with they are
                    # drawn a neutral mid-light grey — a text-coloured mark in
                    # this slot would read as a rating rather than as the
                    # absence of one, and black vanishes on dark art.  Kept
                    # clear of the Metal palette's grey (<50) and silver tiers.
                    _sc = _score_int(score)
                    _fill = (175, 175, 175) if _sc is None else score_color_for_mode(
                        _sc, cfg.score_color_mode, cfg.score_custom_palette)[0]
                else:
                    # Unless this separator is carrying the rating in Year
                    # mode, it belongs to the metadata line and follows that
                    # line's configured (or default) text colour.
                    _fill = _ink[:3]

                if glyph is None:
                    _draw_solid_pip(image, x=ox, y_center=pip_cy,
                                    width=pip_w, height=pip_h, color=_fill)
                else:
                    draw.text((ox, y), glyph, font=font_meta, fill=(*_fill, 255))

        elif cfg.rating_display_mode == 4:
            # Frosted bar — centred dot-separated label at the bottom.
            # Format: Year · Genre · ★ Rating  (omit any missing field)
            _has_score = score not in ("N/A", None) and not cfg.hide_rating
            if _has_score:
                if cfg.bar_score_out_of_10:
                    _score_str = "10" if int(score) >= 100 else f"{int(score) / 10:.1f}"
                else:
                    _score_str = str(score)
            else:
                _score_str = ""
            _year_str  = str(release_year) if release_year else ""
            _bar_sash, _ = sash_result if sash_result else (None, None)
            _fields = {"year": _year_str, "genre": genre_label or "",
                       "rating": f"★ {_score_str}" if _score_str else ""}
            _bar_keys = {"rating_year": ("year", "genre", "rating"), "rating": ("genre", "rating"),
                         "year": ("year", "genre")}.get(cfg.bar_append)
            if _bar_keys:
                _bar_keys = _meta_sorted(cfg, _bar_keys)
                _parts = [_fields[k] for k in _bar_keys]
            else:  # "sash"
                _parts = [genre_label or "", translate_sash(_bar_sash, cfg.label_lang) if _bar_sash else ""]
            _parts = [p for p in _parts if p]
            _sep = "  ·  " if len(_parts) <= 2 else " · "
            # Rating badges take the "★ score" part's place, after the rest
            # of the label: the year and genre keep their room and the badges
            # get what is left (Hide Year / Hide Genre make more).  With
            # nothing else on the bar they are spread evenly across it
            # instead of bunched in the middle.  Only where the label would
            # have carried the score.
            _bar_run = None
            if _rb_items and cfg.bar_append in ("rating_year", "rating"):
                _lead_parts = [p for p in _parts if not p.startswith("★ ")]
                _lead_sep = "  ·  " if len(_lead_parts) + 1 <= 2 else " · "
                _bar_run = rating_badges.bar_center_run(
                    _rb_items, visual(_lead_sep.join(_lead_parts)) if _lead_parts else "",
                    bool(_bar_keys) and _bar_keys[0] == "rating",
                    cfg.rating_badge_scale, cfg.bar_score_out_of_10, cfg.rating_badge_style)
            image = draw_frosted_bar(
                image,
                left_text   = "",
                center_text = _sep.join(_parts),
                right_text  = "",
                bar_height_ratio = cfg.bar_height_ratio,
                font_size_ratio  = cfg.bar_font_size_ratio,
                frost_opacity    = cfg.bar_frost_opacity,
                frost_saturation = _frost_sat,
                frost_reference  = _frost_ref,
                bottom_inset     = cfg.bar_bottom_inset,
                style            = _bar_style,
                score            = score if _has_score else None,
                fill_color       = bar_fill_color(
                    _bar_style, cfg.bar_accent,
                    int(score) if score not in ("N/A", None) else None, cfg.score_custom_palette),
                tint_rgb         = _frost_tint,
                text_color       = cfg.rating_text_color,
                center_run       = _bar_run,
                in_place         = True,
            )

    if _before_rating is not None:
        greyscale_drawn(image, _before_rating, full=_greyscaled)
        draw = ImageDraw.Draw(image)

    # The band a rank numeral sits in, before the sash draws, to find what
    # the sash took of it.
    _before_rank = None
    if (_rank is not None and cfg.trending_style == "number"
            and cfg.sash_mode != "hidden" and sash_result is not None):
        _before_rank = np.asarray(image)[:trending_rank.number_box(image.width, cfg.trending_scale)[1]].copy()

    # A numeral that hangs under the notch goes wherever the notch was drawn
    # (centred, a fixed side chip, or one an auto notch moved), so what the
    # notch drew is measured rather than worked out again.
    _pre_notch = None
    if (_rank is not None and _rank_centered(cfg) and cfg.sash_mode == "notch"
            and not cfg.sash_badge_pos.startswith("edge_") and sash_result is not None):
        _pre_notch = np.asarray(image.convert("RGB"))[:round(image.height * _NOTCH_SEARCH_H)].copy()

    # With the art, logo and rating all greyed, the sash and rank mark go grey
    # too, so nothing on an unavailable title is left in colour.
    _before_marks = (image.copy() if _greyscaled and cfg.greyscale_logo and cfg.greyscale_rating
                     and (_rank is not None or (cfg.sash_mode != "hidden" and sash_result is not None))
                     else None)

    # --- Discovery sash / badge ---
    if cfg.sash_mode != "hidden" and sash_result is not None:
        label, sash_type = sash_result
        _is_star  = cfg.sash_winner_star and sash_type == "win"
        _label_tr = translate_sash(label, cfg.label_lang)
        if cfg.sash_mode == "notch":
            image = draw_award_badge(image, _label_tr, sash_type=sash_type,
                                     size_ratio_w=cfg.sash_badge_size_w,
                                     size_ratio_h=cfg.sash_badge_size_h,
                                     notch_style=cfg.sash_badge_style,
                                     notch_inset=cfg.sash_badge_inset,
                                     notch_pad_ratio=cfg.sash_badge_pad,
                                     font_size_ratio=cfg.sash_badge_font_ratio,
                                     frost_opacity=cfg.sash_badge_frost_opacity,
                                     frost_saturation=cfg.sash_badge_frost_saturation,
                                     frost_reference=_frost_ref,
                                     tint_rgb=_frost_tint,
                                     star=_is_star,
                                     text_color=cfg.sash_text_color,
                                     position=cfg.sash_badge_pos,
                                     body_opacity=cfg.sash_badge_opacity,
                                     chip_offset=cfg.sash_chip_y,
                                     chip_offset_x=cfg.sash_chip_x,
                                     edge_y=cfg.sash_edge_y,
                                     in_place=True)
        else:  # "sash" — diagonal
            _poster_color = _frost_tint if cfg.sash_poster_color else None
            image = draw_award_sash(image, _label_tr, sash_type=sash_type, muted=cfg.muted,
                                    length_ratio=cfg.sash_length_ratio,
                                    height_ratio=cfg.sash_height_ratio,
                                    poster_color=_poster_color,
                                    frost_saturation=_frost_sat,
                                    frost_reference=_frost_ref,
                                    star=_is_star,
                                    text_color=cfg.sash_text_color,
                                    side=cfg.sash_side,
                                    in_place=True)

    # --- Trending rank mark ---
    # After the sash, so the numeral can shrink to clear a notch beside it.
    if _rank is not None:
        _pre_rank = np.asarray(image) if _before_overlays is not None else None
        _notch_box = None
        if _pre_notch is not None:
            # A side chip says where it is; its soft shadow, measured, would
            # count on bright art and not on dark, moving the numeral with it.
            _notch_box = image.info.pop(_awards_mod.CHIP_BOX_KEY, None) or _changed_box(
                _pre_notch, np.asarray(image.convert("RGB"))[:_pre_notch.shape[0]])
        image, _rank_print = _draw_trending_rank(image, cfg, _rank, _before_rank, media_kind,
                                                 frost=(_frost_tint, _frost_ref),
                                                 notch_box=_notch_box)
        if _before_overlays is not None:
            _claim_footprint(_before_overlays, _pre_rank, np.asarray(image), *_rank_print)
    if _before_marks is not None:
        greyscale_drawn(image, _before_marks, full=True)

    # --- Graphic badge groups ---
    # Drawn last because they lay themselves out around everything else.
    if _before_overlays is not None:
        if cinema_run is not None and _frost_tint is not None and graphic_badges.wants_frost(cfg.badge_cinema_style):
            badge_logos = (*badge_logos[:2], graphic_badges.cinema_ink(
                cfg.badge_cinema_style, cinema_run,
                _frosted_tint(*_frost_tint, saturation=_frost_sat, reference=_frost_ref),
                cfg.sash_badge_frost_opacity), *badge_logos[3:])
        # Frosted chips take the frosted notch's opacity, so the two read as one glass.
        _looks = graphic_badges.chip_looks(
            cfg,
            _frosted_tint(*_frost_tint, saturation=_frost_sat, reference=_frost_ref)
            if _frost_tint is not None else None,
            cfg.sash_badge_frost_opacity)
        _draw_graphic_badges(image, cfg, quality_tokens or [], certification, age_rating,
                             _before_overlays, spread_beside_chip=_auto_notch, logo_box=_logo_box,
                             logos=badge_logos, looks=_looks)

    return image


def _rank_on_right(cfg: "RequestConfig") -> bool:
    """Whether the trending rank mark takes the top-right corner."""
    return cfg.trending_side == "right"


# How far down the poster to look for what the notch drew.
_NOTCH_SEARCH_H = 0.3


def _changed_box(before: np.ndarray, after: np.ndarray) -> "tuple[int, int, int, int] | None":
    """(left, top, right, bottom) of the pixels that differ visibly between
    two same-sized RGB arrays, or None when none do."""
    diff = np.abs(after.astype(np.int16) - before.astype(np.int16)).max(axis=2) > 12
    rows, cols = np.flatnonzero(diff.any(axis=1)), np.flatnonzero(diff.any(axis=0))
    if rows.size == 0:
        return None
    return int(cols[0]), int(rows[0]), int(cols[-1]) + 1, int(rows[-1]) + 1


def _rank_centered(cfg: "RequestConfig") -> bool:
    """Whether the rank numeral hangs centred, under the notch."""
    return cfg.trending_side == "center" and cfg.trending_style == "number"


def _sash_beside_rank(cfg: "RequestConfig") -> "RequestConfig":
    """The config the sash draws with on a poster showing a rank mark, per
    cfg.trending_sash: unchanged, hidden, or moved to the corner the mark
    leaves free — the diagonal sash to that corner, the notch (centred or
    not) to a side chip there."""
    if cfg.trending_sash == "hide":
        return dataclasses.replace(cfg, sash_mode="hidden")
    if _rank_centered(cfg):
        # Under the notch, so it leaves both corners free: nothing to move.
        return cfg
    if cfg.trending_sash == "opposite":
        free = "left" if _rank_on_right(cfg) else "right"
        if cfg.sash_mode == "sash":
            return dataclasses.replace(cfg, sash_side=free)
        if cfg.sash_mode == "notch" and not cfg.sash_badge_pos.startswith("edge_"):
            # An edge notch is clear of both top corners already.
            return dataclasses.replace(cfg, sash_badge_pos=free)
    return cfg


def _draw_trending_rank(image: Image.Image, cfg: "RequestConfig", rank: int,
                        before: np.ndarray | None, media_kind: str | None = None,
                        frost: tuple = (None, False),
                        notch_box: "tuple[int, int, int, int] | None" = None) -> Image.Image:
    """Draw the rank as cfg.trending_style's mark.  *before* is the numeral's
    band as it was before the sash drew; the numeral shrinks to clear
    whatever the sash put there, such as a centred notch.  *media_kind* picks
    the ribbon's label; without one the ribbon goes unlabelled.  *frost* is
    the (tint, reference) every frosted element shares; a frosted ribbon
    takes its opacity and saturation from its own settings."""
    right = _rank_on_right(cfg)
    if cfg.trending_style == "ribbon":
        label = None
        if cfg.trending_label and media_kind in trending_rank.KIND_LABELS:
            label = upper_label(translate_sash(trending_rank.KIND_LABELS[media_kind],
                                               cfg.label_lang), cfg.label_lang)
        top_inset = round(image.height * cfg.sash_badge_inset)
        footprint = trending_rank.ribbon_footprint(image.width, rank, right=right, label=bool(label),
                                                   scale=cfg.trending_scale,
                                                   corner=cfg.trending_corner, top_inset=top_inset)
        return trending_rank.draw_rank_ribbon(image, rank, right=right, label=label,
                                              scale=cfg.trending_scale,
                                              corner=cfg.trending_corner,
                                              style=cfg.trending_ribbon_style,
                                              tint_rgb=frost[0],
                                              frost_opacity=cfg.trending_frost_opacity,
                                              frost_saturation=cfg.trending_frost_saturation,
                                              frost_reference=frost[1],
                                              text_color=cfg.sash_text_color,
                                              top_inset=top_inset,
                                              in_place=True), footprint
    if _rank_centered(cfg):
        # Under the notch (*notch_box*, what it drew), centred on it a small
        # gap below, or with trending_align=edge lined up with a side chip's
        # outer edge; with no notch drawn (a sash, an edge notch, none) at the
        # top centre, at the corner numeral's height.
        w = image.width
        top = round(trending_rank.number_box(w, cfg.trending_scale)[0])
        center_x, align = None, "center"
        if notch_box is not None:
            top = max(top, round(notch_box[3] + 0.025 * w))
            center_x = (notch_box[0] + notch_box[2]) / 2
            # A chip is told from a centred notch by where it was drawn, so
            # an Auto notch that moved aside on this poster counts too.
            if cfg.trending_align == "edge" and abs(center_x - w / 2) > 0.05 * w:
                align = "left" if center_x < w / 2 else "right"
                center_x = notch_box[0] if align == "left" else notch_box[2]
        footprint = trending_rank.number_footprint(w, rank, scale=cfg.trending_scale,
                                                   top=top, center_x=center_x, align=align)
        return trending_rank.draw_rank_number(image, rank, scale=cfg.trending_scale,
                                              top=top, center_x=center_x, align=align,
                                              in_place=True), footprint
    max_w = None
    if before is not None:
        w = image.width
        inset, bottom = trending_rank.number_box(w, cfg.trending_scale)
        cols = _occupied_cols(np.asarray(image), before, inset, bottom)
        cols = cols[:w - inset][::-1] if right else cols[inset:]
        taken = np.flatnonzero(cols)
        if taken.size:
            max_w = max(1.0, taken[0] - 0.03 * w)
    footprint = trending_rank.number_footprint(image.width, rank, right=right, max_w=max_w,
                                               scale=cfg.trending_scale)
    return trending_rank.draw_rank_number(image, rank, right=right, max_w=max_w,
                                          scale=cfg.trending_scale, in_place=True), footprint


def _claim_footprint(before: np.ndarray, pre: np.ndarray, post: np.ndarray,
                     body: tuple[int, int, int, int], extent: tuple[int, int, int, int]) -> None:
    """Make the graphic badges see a mark by its known *body*, not by what
    its drawing changed.  Measured by change, a dark ribbon on dark art and
    its soft shadow on bright art register differently, and a badge beneath
    it lands nearer or further from one poster to the next.

    *before* is the badges' reference canvas, edited in place: across the
    mark's *extent* (*pre* and *post* being the canvas either side of the
    mark), what only the mark changed is written back as unchanged, and its
    *body* is then marked taken outright, however little it changed the art."""
    h, w = before.shape[:2]
    x0, y0, x1, y1 = max(0, extent[0]), max(0, extent[1]), min(w, extent[2]), min(h, extent[3])
    if x1 > x0 and y1 > y0:
        ref, was, now = before[y0:y1, x0:x1], pre[y0:y1, x0:x1, :3], post[y0:y1, x0:x1]
        untouched = (np.abs(was.astype(np.int16) - ref[..., :3]).sum(axis=2) <= _OCCUPIED_DELTA)
        ref[untouched] = now[untouched]
    x0, y0, x1, y1 = max(0, body[0]), max(0, body[1]), min(w, body[2]), min(h, body[3])
    if x1 > x0 and y1 > y0:
        # The opposite extreme of each channel: a change well past _OCCUPIED_DELTA.
        now = post[y0:y1, x0:x1]
        before[y0:y1, x0:x1] = np.where(now > 127, 0, 255).astype(before.dtype)


# A pixel the overlays changed by more than this (summed over RGB) is taken.
_OCCUPIED_DELTA = 30


def _occupied_mask_rows(now: np.ndarray, before: np.ndarray, y0: int, y1: int) -> np.ndarray:
    """Boolean (y1 - y0, W) mask of pixels changed beyond _OCCUPIED_DELTA."""
    if y1 <= y0:
        return np.zeros((0, now.shape[1]), dtype=bool)
    if _HAS_CV2:
        diff = _cv2.absdiff(now[y0:y1, :, :3], before[y0:y1, :, :3])
        return diff.sum(axis=2, dtype=np.uint16) > _OCCUPIED_DELTA
    band = now[y0:y1, :, :3].astype(np.int16) - before[y0:y1, :, :3]
    return np.abs(band).sum(axis=2) > _OCCUPIED_DELTA


def _occupied_cols(now: np.ndarray, before: np.ndarray, y0: int, y1: int) -> np.ndarray:
    """Columns of rows y0..y1 the overlays drew on since ``before`` — the
    logo, rating, sash and any group already placed.  Only the rows a group
    is trying are compared."""
    return _occupied_mask_rows(now, before, y0, y1).any(axis=0)


def _group_anchor(cfg: "RequestConfig", anchor: str) -> tuple[bool, bool]:
    """(top, right) for a group anchor.  "chip" is the top corner the sash or
    chip leaves free: opposite a side chip or diagonal sash, else top right."""
    if anchor != "chip":
        return anchor[0] == "t", anchor[1] == "r"
    if cfg.sash_mode == "notch" and cfg.sash_badge_pos == "right":
        return True, False
    if cfg.sash_mode == "sash":
        return True, cfg.sash_side == "left"
    return True, True


def greyscale_rgba(img: Image.Image) -> Image.Image:
    """*img* in greyscale, its alpha kept (a logo drawn over greyed art)."""
    img = img.convert("RGBA")
    grey = ImageOps.grayscale(img).convert("RGBA")
    grey.putalpha(img.getchannel("A"))
    return grey


# How far a pixel has to move to count as wholly drawn, 0-255: below it a
# pixel is greyed in proportion, so a faint glow tail over colour art greys
# only as much as the glow is there.
_DRAWN_FULL = 48


def greyscale_drawn(image: Image.Image, before: Image.Image, full: bool = False) -> None:
    """Grey, in place, what was drawn on *image* since *before* (a copy of
    it): Greyscale Rating's rating, whatever shape it took.  Each pixel goes
    grey as far as the drawing changed it, so solid fills go wholly grey and
    the art under a soft glow keeps most of its colour.  *full* greys every
    pixel drawn on wholly, for art that is grey already: there is no colour
    under a faint edge to keep, only the drawing's own."""
    after = np.asarray(image.convert("RGBA"), dtype=np.int16)
    prior = np.asarray(before.convert("RGBA"), dtype=np.int16)
    moved = np.abs(after[..., :3] - prior[..., :3]).max(axis=2)
    rows = np.where(moved.any(axis=1))[0]
    if not len(rows):
        return
    y0, y1 = int(rows[0]), int(rows[-1]) + 1
    part = after[y0:y1].astype(np.float32)
    w = ((moved[y0:y1] > 0) if full else np.minimum(1.0, moved[y0:y1] / _DRAWN_FULL))[..., None]
    lum = (part[..., 0] * 299 + part[..., 1] * 587 + part[..., 2] * 114)[..., None] / 1000
    part[..., :3] = part[..., :3] * (1 - w) + lum * w
    image.paste(Image.fromarray(np.clip(part, 0, 255).astype(np.uint8), "RGBA"), (0, y0))


def _greyscale_wanted(cfg: "RequestConfig", discovery_meta, quality_tokens: list[str] | None,
                      cinema_on: bool, quality_shown: bool | None = None) -> bool:
    """Whether to greyscale the art (see build_poster), for either shape.
    ``cinema_on`` is the shape's own cinema switch (cinema_greyscale, or
    landscape_greyscale); ``quality_shown`` whether this render draws quality
    at all (portrait's _uses_quality by default)."""
    cinema = (cinema_on and discovery_meta is not None
              and discovery_meta.release_status in ("Cinema", "Production"))
    # Override: if a real digital source (Web / Remux) was found, the title is
    # actually available — keep it in colour despite the cinema/production status.
    if (cinema and cfg.cinema_greyscale_skip_if_available and quality_tokens
            and any(t in ("WEBDL", "REMUX") for t in quality_tokens)):
        cinema = False
    if quality_shown is None:
        quality_shown = _uses_quality(cfg)
    no_quality = (cfg.greyscale_no_quality and cfg.wait_for_quality and not quality_tokens
                  and quality_shown)
    return cinema or no_quality


def _certificate(facts: dict | None, country: str) -> str | None:
    """The age certificate the "cert" slot draws for *country*, from a
    title's badge facts; None for the age fallback.  Facts cached before every
    country was kept carry the US certificate alone (fetch_badge_facts fetches
    them again for any other country)."""
    if not facts:
        return None
    if "certs" in facts:
        return (facts.get("certs") or {}).get(country)
    return certifications.display("US", facts.get("cert")) if country == "US" else None


def _auto_notch_pos(cfg: "RequestConfig", tokens: list[str], certification: str | None,
                    age_rating: int | None, logos: tuple = (None, None)) -> str:
    """Where an "auto" notch goes on this title: beside the graphic badges
    along the top when there are any — to the right of a top-left group, the
    left of a top-right one (or of a "chip" group, which then takes the right)
    — and centred when the top carries none, so the poster doesn't look empty.
    Every notch style has side positions."""
    if not (cfg.sash_mode == "notch" and cfg.badge_display_mode == 7):
        return "center"
    show_quality = bool(tokens) and _score_points(tokens) >= cfg.badge_min_score
    left = right = beside = False
    for group in graphic_badges.cfg_groups(cfg):
        if ("legacy" in group.slots and cfg.badge_legacy_style == "bookmark"
                and _legacy_shows("bookmark", tokens, cfg.badge_min_score)):
            # It hangs in a top corner, as a top group there would sit.
            side, bottom = _legacy_bookmark_corner(group, True)
            if not bottom:
                if group.xy is None and group.anchor not in ("tl", "tr"):
                    beside = True
                elif side == "left":
                    left = True
                else:
                    right = True
        # Whether it draws anything is all that matters here; any size will do.
        if not graphic_badges.row_items(tokens, certification, age_rating, 20,
                                        group.slots, show_quality, *logos)[:group.max_items]:
            continue
        if group.xy is not None:
            # A custom group only counts if it sits up in the notch's band.
            if group.xy[1] < 0.15:
                left, right = left or group.xy[0] < 0.5, right or group.xy[0] >= 0.5
        elif group.anchor == "tl":
            left = True
        elif group.anchor == "tr":
            right = True
        elif group.anchor == "chip":
            beside = True
    if left and right:
        return "center"
    if left:
        return "right"
    if right or beside:
        return "left"
    return "center"


def _draw_graphic_badges(image: Image.Image, cfg: "RequestConfig", tokens: list[str],
                         certification: str | None, age_rating: int | None,
                         before: np.ndarray, spread_beside_chip: str | None = None,
                         logo_box: tuple[int, int, int, int] | None = None,
                         logos: tuple = (None, None), looks: dict | None = None) -> None:
    """Each graphic badge group as a row at its anchor, in the space the other
    overlays left.  ``looks`` (graphic_badges.chip_looks) frosts the quality
    marks, certificate and logos.

    ``spread_beside_chip`` (an auto notch that became a side chip) lays a
    "chip" group out from the chip instead: "spread" fills the space beside
    it — equal gaps from the chip to each badge, the last on the margin, the
    group's spacing then only the least they may be — and "hug" starts the
    row right against the chip at the group's spacing, growing outwards, so
    the far corner stays clear for the badges clients draw there.

    Top groups sit on the side chip's centre line (the notch's own line when
    it is centred), bottom groups on the bottom margin.  Where the corner is
    taken, a group slides away from the edge until its first badge fits;
    whatever doesn't fit beside that is dropped from the end of the group."""
    width, height = image.size
    margin = pxi(width * awards_side_margin)
    # Kept from the chip, the rating and other groups; fixed, so packing a
    # group's badges tight doesn't also push it up against its neighbours.
    clear = pxi(width * 0.028)
    show_quality = bool(tokens) and _score_points(tokens) >= cfg.badge_min_score
    looks = looks or {}

    # An edge notch leaves the top to the groups: they take the side chip's
    # line where it would be, unmoved.
    _edge = cfg.sash_mode == "notch" and cfg.sash_badge_pos.startswith("edge_")
    band_top, band_h = side_chip_band(width, height, cfg.sash_badge_size_h, cfg.sash_badge_font_ratio,
                                      cfg.sash_badge_pad,
                                      cfg.sash_badge_inset + (0.0 if _edge else cfg.sash_chip_y))
    top_line = band_top + band_h / 2
    if cfg.sash_mode == "notch" and cfg.sash_badge_pos not in ("left", "right") and not _edge:
        # A centred notch hangs from the top edge; share its line.
        _, badge_h, _, _ = notch_heights(height, cfg.sash_badge_size_h, cfg.sash_badge_font_ratio,
                                         cfg.sash_badge_pad)
        notch_y = max(-badge_h, px(height * cfg.sash_badge_inset))
        top_line = (max(0, notch_y) + notch_y + badge_h) / 2

    groups = _draw_legacy_bookmark(image, cfg, graphic_badges.cfg_groups(cfg), tokens,
                                   lambda g: max(8, round(g.size * 1.5 * height / 750)),
                                   chip_right=_sash_holds_left(cfg))
    for group in groups:
        g_unit = max(8, round(group.size * 1.5 * height / 750))
        g_gap = px(width * group.spacing)
        def build(logo_scale: float, _g=group, _unit=g_unit) -> list:
            return graphic_badges.row_items(tokens, certification, age_rating, _unit,
                                            _g.slots, show_quality, *logos,
                                            logo_scale=logo_scale, **looks)[:_g.max_items]
        items = build(cfg.badge_logo_scale)
        if not items:
            continue
        if group.xy is not None:
            _draw_custom_group(image, items, group.xy, group.align, g_gap)
            continue
        now = np.asarray(image)
        if group.anchor in graphic_badges.LOGO_ANCHORS:
            _draw_logo_group(image, now, before, items, group.anchor, logo_box,
                             margin, clear, g_gap, g_unit, move=cfg.badge_overflow != "hide")
            continue
        half = max(im.height for _, im in items) / 2 + clear / 2
        _occ_rows = np.zeros((height, width), dtype=bool)
        _occ_done = np.zeros(height, dtype=bool)

        def band_cols(cy: float) -> np.ndarray:
            y0, y1 = max(0, int(cy - half)), min(height, int(cy + half) + 1)
            if y1 <= y0:
                return np.zeros(width, dtype=bool)
            missing = np.flatnonzero(~_occ_done[y0:y1])
            if missing.size:
                u0, u1 = y0 + int(missing[0]), y0 + int(missing[-1]) + 1
                _occ_rows[u0:u1] = _occupied_mask_rows(now, before, u0, u1)
                _occ_done[u0:u1] = True
            return _occ_rows[y0:y1].any(axis=0)

        top, right = _group_anchor(cfg, group.anchor)
        beside_chip = (spread_beside_chip and group.anchor == "chip" and cfg.sash_mode == "notch"
                       and cfg.sash_badge_pos in ("left", "right"))
        if (beside_chip and spread_beside_chip == "hug"
                and _hug_chip(image, items, band_cols(top_line), right, top_line, margin, g_gap)):
            continue
        if (beside_chip and spread_beside_chip == "spread"
                and _spread_beside_chip(
                    image,
                    lambda unit, _g=group: graphic_badges.row_items(
                        tokens, certification, age_rating, unit, _g.slots, show_quality,
                        *logos, logo_scale=cfg.badge_logo_scale, **looks)[:_g.max_items],
                    band_cols(top_line), right, top_line, margin, g_gap,
                    unit=g_unit, max_unit=band_h)):
            continue
        # A logo standing taller than the row keeps inside the bottom margin.
        start = top_line if top else height - margin - max(g_unit, max(im.height for _, im in items)) / 2
        if graphic_badges.has_logo(items):
            # On its own line with the logo shrunk a little, rather than moved.
            shrunk = graphic_badges.fit_shrinking(
                build, graphic_badges.free_run(band_cols(start), right, margin) - clear,
                g_gap, cfg.badge_logo_scale)
            if shrunk:
                row_w = graphic_badges.row_width(shrunk, g_gap)
                graphic_badges.draw_row(image, shrunk, center_y=start, gap=g_gap,
                                        left_x=width - margin - row_w if right else margin)
                continue
        # As far as the canvas goes: a crowded corner (a top logo, the sash and
        # another group stacked there) pushes a row a long way down, and a row
        # that runs out of room is dropped without a word.
        limit = (height - half - start) if top else (start - half)
        if cfg.badge_overflow == "hide":
            limit = 0.0   # its own line or nowhere: what doesn't fit is dropped
        step = max(2, g_unit // 3)
        offset = 0.0
        def fits(off: float) -> list:
            cy = start + off if top else start - off
            budget = graphic_badges.free_run(band_cols(cy), right, margin) - clear
            return graphic_badges.fit(items, budget, g_gap)

        # The first line that takes the whole row.  Settling for the first
        # line with room for any of it cut a row short against the edge of
        # a logo's shadow, a few pixels above a line with room for all of it;
        # only when no line has that does the row lose badges, on the line
        # that keeps the most.
        best: tuple[float, list] | None = None
        while offset <= limit:
            fitted = fits(offset)
            if len(fitted) == len(items):
                break
            if fitted and (best is None or len(fitted) > len(best[1])):
                best = (offset, fitted)
            offset += step
        else:
            if best is None:
                continue
            offset, fitted = best
        if offset > 0:
            # Stepped past the first line with room: walk back to it, so
            # the gap to whatever is above (a ribbon, say) is the same on
            # every poster rather than anywhere up to a step wider.  The
            # same number of badges must still fit.
            lo, hi = max(0.0, offset - step), offset
            while hi - lo > 1:
                mid = (lo + hi) / 2
                if len(fits(mid)) >= len(fitted):
                    hi = mid
                else:
                    lo = mid
            offset = hi
            fitted = fits(offset)
        cy = start + offset if top else start - offset
        row_w = graphic_badges.row_width(fitted, g_gap)
        graphic_badges.draw_row(image, fitted, center_y=cy, gap=g_gap,
                                left_x=width - margin - row_w if right else margin)


def _draw_logo_group(image: Image.Image, now: np.ndarray, before: np.ndarray, items: list,
                     anchor: str, logo_box: tuple[int, int, int, int] | None,
                     margin: int, clear: int, gap: int, unit_h: int, move: bool = True) -> None:
    """A group centred on the logo, just above or just below it.  Where that
    line is taken (the rating under the logo, say), it moves further away —
    up for above, down for below — and drops badges that still don't fit;
    with ``move`` off (badge_overflow=hide) it drops them on its own line.
    With no logo drawn (original art carries its own title) it sits at the
    bottom, centred."""
    width, height = image.size
    row_h = max(im.height for _, im in items)
    half = row_h / 2 + clear / 2
    if logo_box is None:
        cx, start, direction = width / 2, height - margin - row_h / 2, -1
    else:
        cx = (logo_box[0] + logo_box[2]) / 2
        if anchor == "above_logo":
            start, direction = logo_box[1] - clear - row_h / 2, -1
        else:
            start, direction = logo_box[3] + clear + row_h / 2, 1
    step = max(2, unit_h // 3)
    cy = start
    while row_h / 2 <= cy <= height - row_h / 2:
        cols = _occupied_cols(now, before, max(0, int(cy - half)), min(height, int(cy + half) + 1))
        # The widest row centred on the logo that meets nothing either side.
        c = int(round(cx))
        reach = min(graphic_badges.free_run(cols[:c], right=True, margin=0),
                    graphic_badges.free_run(cols[c:], right=False, margin=0),
                    c - margin, width - margin - c)
        fitted = graphic_badges.fit(items, 2 * reach - 2 * clear, gap)
        if fitted:
            row_w = graphic_badges.row_width(fitted, gap)
            graphic_badges.draw_row(image, fitted, gap=gap, center_y=cy,
                                    left_x=int(round(cx - row_w / 2)))
            return
        if not move:
            return
        cy += direction * step


def _hug_chip(image: Image.Image, items: list, cols: np.ndarray, right: bool,
              center_y: float, margin: int, gap: int) -> bool:
    """A group started right against the side chip, one ``gap`` off it, and
    growing away from it — badges that would run past the far margin drop from
    the end.  False (the usual layout) when no chip was drawn on this poster."""
    width = image.width
    free = graphic_badges.free_run(cols, right, margin)
    if free >= width - 2 * margin:
        return False
    fitted = graphic_badges.fit(items, free - gap, gap)
    if not fitted:
        return False
    row_w = graphic_badges.row_width(fitted, gap)
    chip_edge = width - margin - free if right else margin + free
    # A row that nearly fills the run spreads into the rest: the slack shared
    # out across its gaps (the one off the chip included), each at most
    # _HUG_MAX_GAP times the set gap.  A short row stays packed against the
    # chip, which is the point of the mode.
    slack = free - gap - row_w
    if row_w >= _HUG_FILL * (free - gap) and slack > 0:
        step = min(gap + slack / len(fitted), gap * _HUG_MAX_GAP)
        spread_w = row_w + (step - gap) * (len(fitted) - 1)
        x = chip_edge + step if right else chip_edge - step - spread_w
        graphic_badges.draw_row(image, fitted, left_x=int(round(x)), center_y=center_y, gap=step)
        return True
    left_x = chip_edge + gap if right else chip_edge - gap - row_w
    graphic_badges.draw_row(image, fitted, left_x=int(left_x), center_y=center_y, gap=gap)
    return True


# How full a hugging row must be before it spreads into the slack, and how far
# its gaps may then grow, as a multiple of the group's spacing.
_HUG_FILL = 0.7
_HUG_MAX_GAP = 2.5


# How far a group beside an auto chip may shrink below its set size before it
# starts dropping badges instead, and grow above it where there's room.  Growth
# is kept modest so badges in a catalog row stay close to one size, and never
# outgrows the chip itself.
_SPREAD_MIN_SCALE = 0.7
_SPREAD_MAX_SCALE = 1.2


def _spread_beside_chip(image: Image.Image, build, cols: np.ndarray, right: bool,
                        center_y: float, margin: int, min_gap: int,
                        unit: int, max_unit: int) -> bool:
    """Fill the space between the side chip and the far margin with the
    group: badges sized to take up that space — grown up to _SPREAD_MAX_SCALE
    of the group's size (and never past the chip's height) where there's room,
    shrunk to _SPREAD_MIN_SCALE before any is dropped where there isn't — then
    laid out with the
    same gap before each, the last one on the margin.

    ``build(unit)`` makes the group's items at a row height.  False — leaving
    the group to the usual layout — when there's no chip on this poster (no
    label drew one) or not even the first badge fits at the smallest size."""
    width = image.width
    free = graphic_badges.free_run(cols, right, margin)
    if free >= width - 2 * margin:
        return False
    lo = max(8, round(unit * _SPREAD_MIN_SCALE))
    hi = max(lo, min(round(unit * _SPREAD_MAX_SCALE), max(unit, max_unit)))
    items = build(unit)
    count = len(items)
    while count:
        # Every badge needs at least min_gap before it, the first included,
        # so that much of the space is spoken for; the badges get the rest.
        room = free - count * min_gap
        base = sum(im.width for _, im in items[:count])
        size = max(lo, min(hi, int(unit * room / base))) if base else lo
        # Widths don't scale exactly with height (box padding, rounding), so
        # step down until the set really fits.
        while size >= lo:
            fitted = build(size)[:count]
            if sum(im.width for _, im in fitted) <= room:
                break
            size -= 1
        else:
            count -= 1
            continue
        total = sum(im.width for _, im in fitted)
        gap = (free - total) / count
        x = (width - margin - free + gap) if right else margin
        for _, im in fitted:
            graphic_badges.draw_row(image, [("", im)], left_x=int(round(x)), center_y=center_y, gap=0)
            x += im.width + gap
        return True
    return False


def _draw_custom_group(image: Image.Image, items: list, xy: tuple[float, float],
                       align: str, gap: int) -> None:
    """A group at a custom position: exactly where it was put, whatever is
    there (that is the point of placing it by hand — to dodge something the
    client draws, which the canvas can't see).  ``align`` puts the row's left
    edge, centre or right edge at x.  Badges drop from the end only where the
    row would run off the poster."""
    width, height = image.size
    px, cy = xy[0] * width, xy[1] * height
    budget = {"l": width - px, "r": px}.get(align, width)
    fitted = graphic_badges.fit(items, int(budget), gap)
    if not fitted:
        return
    row_w = graphic_badges.row_width(fitted, gap)
    left = {"l": px, "r": px - row_w}.get(align, px - row_w / 2)
    half_h = max(im.height for _, im in fitted) / 2
    graphic_badges.draw_row(image, fitted, gap=gap,
                            left_x=int(round(min(max(0, left), width - row_w))),
                            center_y=min(max(half_h, cy), height - half_h))


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

def prune_rating_state(now: float) -> tuple[int, int]:
    """Drop rating back-off entries that have expired, and the failure counters
    left behind by ones that already went.  Returns how many of each.

    Both dicts are keyed by (imdb_id, API key) and are written and cleared
    together everywhere a request touches them: a failure sets the counter and
    the back-off, an expiry on access deletes both, a success clears both.  Only
    this sweep could separate them, by deleting an expired back-off and leaving
    its counter — which is why the counters are swept by *absence* of a back-off
    rather than against the list just expired.  That also collects anything
    stranded before this function existed, without which a long-lived instance
    keeps a counter for every title that ever failed a rating fetch and was never
    asked for again.
    """
    expired = [k for k, v in _rating_backoff.items() if v <= now]
    for k in expired:
        del _rating_backoff[k]
    orphans = [k for k in _rating_fail_count if k not in _rating_backoff]
    for k in orphans:
        del _rating_fail_count[k]
    # Keyed by MDBList key, which a request can supply: cooled-down keys whose
    # window has passed, and quota snapshots of keys that aren't the server's
    # once their window rolled over, would otherwise pile up one per key seen.
    for k in [k for k, v in _mdblist_key_cooldown.items() if v <= now]:
        del _mdblist_key_cooldown[k]
    for k in [k for k, q in MDBLIST_QUOTA.items()
              if k not in _cfg.SERVER_MDBLIST_KEYS and not q.is_current()]:
        del MDBLIST_QUOTA[k]
    return len(expired), len(orphans)


async def _cache_prune_loop() -> None:
    """Periodically prune expired rows from all cache tables."""
    # Wait a few minutes after startup before the first run so the service
    # is fully warmed before taking the SQLite write lock.
    await asyncio.sleep(300)
    while True:
        logger.info("Running scheduled cache prune")
        await asyncio.get_running_loop().run_in_executor(None, prune_caches)

        expired, orphans = prune_rating_state(asyncio.get_running_loop().time())
        if expired or orphans:
            logger.debug(
                f"Pruned {expired} expired rating backoff entries "
                f"and {orphans} stranded failure counters"
            )

        await asyncio.sleep(6 * 3600)   # every 6 hours


async def _run_cache_warm_cycle(client: httpx.AsyncClient) -> None:
    """
    Pre-populate the TMDB metadata, poster/backdrop image, and logo caches,
    plus the MDBList rating/award cache, for currently-trending titles — so
    the first real requests for them don't all hit upstream APIs/CDNs at
    once. The poster/backdrop + logo downloads are the slowest, most
    bandwidth-heavy part of a real request and the most likely to cause a
    burst-traffic pile-up against a stale cache, so every processed
    candidate gets the same default art fetched as a real view would.

    If CACHE_WARM_CATALOG_URLS is set, the catalogs exposed by those addon
    manifests are fetched first (the same way a Stremio client would when a
    user opens that catalog) and warmed ahead of trending/popular/
    supplemental, capped at CACHE_WARM_CATALOG_MAX_ITEMS items per catalog.

    Single pass over a ranked, deduped candidate list (catalog, then
    trending, then popular, then supplemental — top rated / now playing /
    on the air): walks until the TMDB metadata budget is spent or the
    candidate list is exhausted. Titles whose MDBList rating is stale are
    collected on the way and fetched after the walk, in bulk (200 to a
    request, grouped by id route and type), falling back to one call per
    title when bulk is unavailable, for as long as the MDBList budget allows.
    Both budgets only count actual cache-miss metadata/rating API calls —
    entries already warm (including images and logos) cost nothing.

    If CACHE_WARM_QUALITY_ENABLED is set, also pre-fetches quality badge
    data (resolution/source/HDR tokens) for every processed candidate via
    the configured quality source (series default to S01E01). This is off
    by default — see the config comment for why.
    """
    global _mdblist_semaphore, _mdblist_active_key_idx, _quality_bg_semaphore

    if not _cfg.SERVER_TMDB_KEY:
        logger.info("Cache warm: skipped — no server TMDB key configured")
        return

    tmdb_budget    = max(0, _cfg.CACHE_WARM_TMDB_BUDGET)
    mdblist_budget = max(0, _cfg.CACHE_WARM_MDBLIST_BUDGET)
    if tmdb_budget == 0:
        logger.info("Cache warm: skipped — CACHE_WARM_TMDB_BUDGET is 0")
        return

    effective_mdblist_key = _resolve_mdblist_key("") if _cfg.SERVER_MDBLIST_KEYS else None
    if not effective_mdblist_key:
        mdblist_budget = 0

    # Mix three sources: trending (volatile, day/week hot list), popular
    # (broad, slow-moving catalogue staples), and supplemental (top rated /
    # now playing / on the air — acclaimed and currently-airing titles that
    # trending and popular tend to miss). Split the target list across the
    # three so warming covers "what's hot right now", "what people steadily
    # watch", and "what's airing/acclaimed". Each source is independently
    # ranked/deduped; the combined list is deduped again here so a title
    # appearing in multiple sources only costs one slot. The list is sized by
    # the TMDB budget alone: an MDBList call is a bulk request for up to 200
    # titles, so the MDBList budget says nothing about how many titles to walk.
    target_total  = tmdb_budget
    trending_target    = (target_total * 4 + 9) // 10  # ~40%
    popular_target     = (target_total * 3 + 9) // 10  # ~30%
    supplemental_target = target_total - trending_target - popular_target  # ~30%

    catalog_candidates, trending_candidates, popular_candidates, supplemental_candidates = await asyncio.gather(
        fetch_catalog_candidates(
            client, _cfg.CACHE_WARM_CATALOG_URLS, _cfg.SERVER_TMDB_KEY,
            max_items_per_catalog=_cfg.CACHE_WARM_CATALOG_MAX_ITEMS,
        ),
        fetch_trending_candidates(client, _cfg.SERVER_TMDB_KEY, max_items=trending_target),
        fetch_popular_candidates(client, _cfg.SERVER_TMDB_KEY, max_items=popular_target),
        fetch_supplemental_candidates(client, _cfg.SERVER_TMDB_KEY, max_items=supplemental_target),
    )

    # Catalog candidates come first so a user-requested catalog is warmed
    # ahead of generic trending/popular/supplemental within the shared budgets.
    seen: set[tuple[str, str]] = set()
    candidates: list[dict] = []
    for item in catalog_candidates + trending_candidates + popular_candidates + supplemental_candidates:
        key = (item["media_type"], item["tmdb_id"])
        if key in seen:
            continue
        seen.add(key)
        candidates.append(item)

    logger.info(
        f"Cache warm: starting cycle — {len(candidates)} candidates "
        f"({len(catalog_candidates)} catalog, {len(trending_candidates)} trending, "
        f"{len(popular_candidates)} popular, {len(supplemental_candidates)} supplemental, "
        f"{len(catalog_candidates) + len(trending_candidates) + len(popular_candidates) + len(supplemental_candidates) - len(candidates)} overlap), "
        f"tmdb_budget={tmdb_budget}, mdblist_budget={mdblist_budget}"
    )

    if _mdblist_semaphore is None:
        _mdblist_semaphore = asyncio.Semaphore(_cfg.MDBLIST_CONCURRENCY)

    tmdb_calls      = 0
    mdblist_calls   = 0
    # Titles whose rating is stale, fetched in bulk once the walk is done.
    pending_ratings: list[dict] = []
    mdblist_bulk_requests = 0
    mdblist_bulk_titles   = 0
    quality_calls   = 0
    # Burst 429/503s the warmer has run into this cycle. The next fetch sleeps
    # through the pause, so one is just a delay; a run of them means the
    # address is saturated by something else (or MDBList is down) and the
    # budget is better kept for the next cycle.
    burst_pauses    = 0
    detection_calls = 0
    titles_seen     = 0

    # Text-detection scans (~400ms each) are pipelined: queue a scan and keep
    # processing later candidates' metadata/image/rating work while it runs,
    # only blocking once _DETECTION_PIPELINE_DEPTH scans are in flight. The
    # existing TEXTLESS_DETECTION_CONCURRENCY semaphore still caps how many
    # actually run at once — this just stops the loop from idling while they do.
    _pending_detections: list[asyncio.Task] = []
    _detection_pipeline_depth = _cfg.TEXTLESS_DETECTION_CONCURRENCY + 1

    # The language a default request reads its metadata and logo under; "en"
    # here filled rows nobody asks for on an instance set to another language.
    _warm_lang = _cfg.DEFAULT_LOGO_LANGUAGE or "en"

    for candidate in candidates:
        if tmdb_calls >= tmdb_budget:
            break

        tmdb_id    = candidate["tmdb_id"]
        media_type = candidate["media_type"]
        endpoint   = "tv" if media_type in ("tv", "series") else "movie"

        metadata_cache_key = tmdb_metadata_cache_key(endpoint, tmdb_id, _warm_lang)
        cached_meta = get_cached_tmdb_metadata(metadata_cache_key)

        if cached_meta is None:
            try:
                genre_ids, is_textless, logos, release_year, _title, poster_path, backdrop_path, tmdb_data = (
                    await _coalesced_fetch_poster_metadata(client, tmdb_id, _cfg.SERVER_TMDB_KEY, media_type, _warm_lang)
                )
            except Exception as exc:
                logger.warning(f"Cache warm: TMDB metadata fetch failed for {media_type}/{tmdb_id}: {exc}")
                continue
            tmdb_calls += 1
            imdb_id           = tmdb_data.get("imdb_id")
            original_language = tmdb_data.get("original_language")
            original_title    = tmdb_data.get("original_title")
            vote_count        = tmdb_data.get("vote_count")
            title             = _title
        else:
            genre_ids         = cached_meta.get("genre_ids", [])
            imdb_id           = cached_meta.get("imdb_id")
            is_textless       = cached_meta.get("is_textless", False)
            logos             = cached_meta.get("logos", [])
            poster_path       = cached_meta.get("poster_path")
            backdrop_path     = cached_meta.get("backdrop_path")
            original_language = cached_meta.get("original_language")
            release_year      = cached_meta.get("release_year")
            original_title    = cached_meta.get("original_title")
            vote_count        = cached_meta.get("vote_count")
            title             = cached_meta.get("title")

        titles_seen += 1

        # Pre-fetch the poster/backdrop image and (when applicable) the logo
        # this title would render with by default — the slow, bandwidth-heavy
        # part of a real request. fetch_poster_image/fetch_backdrop_image/
        # fetch_logo each check their own disk cache first and skip the
        # download when already warm, so this is cheap in steady state.
        # Mirrors the default poster-endpoint art selection (textless poster,
        # else backdrop fallback, else text-bearing poster) but skips the
        # CPU-heavy text-detection rescue path and original-art mode, which
        # are per-request preferences rather than the common default.
        _use_backdrop = bool(backdrop_path) and (poster_path is None or not is_textless)
        try:
            if _use_backdrop:
                await fetch_backdrop_image(client, tmdb_id, backdrop_path, avoid_text=False)
                _logo_textless = True
            elif poster_path:
                await fetch_poster_image(client, tmdb_id, media_type, poster_path)
                _logo_textless = is_textless
            else:
                _logo_textless = False

            if _logo_textless and logos:
                await fetch_logo(
                    client, logos, _warm_lang,
                    imdb_id=imdb_id,
                    original_language=original_language,
                    logo_priority="native_original",
                )
        except Exception as exc:
            logger.warning(f"Cache warm: image/logo fetch failed for {media_type}/{tmdb_id}: {exc}")

        # Pre-run burned-in-text detection on the textless art selected above —
        # the same scan a real /poster request would trigger on first view, and
        # by far the slowest per-request step (~400ms cold). Mirrors the
        # /poster cache-key scheme exactly (source tag + crop version + conf +
        # detector signature) so a warmed result is a hit on the real request.
        # Unlike /poster, no vote-count gate: warming happens off the request
        # path, so every textless title gets resolved up front.
        if _cfg.TEXTLESS_TEXT_DETECTION and is_textless and (_use_backdrop or poster_path):
            try:
                from text_detect import DETECT_RES_SIG

                if _use_backdrop:
                    _det_src = f"bd:{backdrop_path}:{_CROP_VERSION}:plain"
                    _image_cache_key = backdrop_image_cache_key(tmdb_id, backdrop_path, False)
                    _det_source = "backdrop"
                else:
                    _det_src = f"ps:{poster_path}"
                    _image_cache_key = poster_image_cache_key(tmdb_id, media_type, poster_path)
                    _det_source = "poster"

                _det_key = f"{_det_src}|conf={_cfg.PPOCR_BOX_THRESHOLD}:{DETECT_RES_SIG}"
                if get_cached_text_detection(_det_key) is None:
                    _det_image = await asyncio.get_running_loop().run_in_executor(
                        None, _load_detection_image, _image_cache_key
                    )
                    if _det_image is not None:
                        _text_titles = tuple(dict.fromkeys(
                            value for value in (title, original_title) if value
                        ))
                        _pending_detections.append(_start_text_detection(
                            _det_key,
                            _det_image,
                            title=_text_titles,
                            source=_det_source,
                            tmdb_id=tmdb_id,
                            vote_count=vote_count,
                            source_key=_det_src,
                            media_type=media_type,
                            image_path=poster_path,
                            foreground=False,
                        ))
                        detection_calls += 1
                        if len(_pending_detections) >= _detection_pipeline_depth:
                            _done, _pending = await asyncio.wait(
                                _pending_detections, return_when=asyncio.FIRST_COMPLETED
                            )
                            _pending_detections = list(_pending)
            except Exception as exc:
                logger.warning(f"Cache warm: text detection failed for {media_type}/{tmdb_id}: {exc}")

        # Optionally pre-fetch quality badge data (resolution/source/HDR) via
        # the configured quality source. Series default to S01E01 — the warm
        # cycle has no concept of "which episode", so this is a best-effort
        # warm of the most commonly requested entry point. Off by default;
        # see CACHE_WARM_QUALITY_ENABLED for why.
        if _cfg.CACHE_WARM_QUALITY_ENABLED and imdb_id:
            if quality_source_configured() and _quality_backoff_remaining() <= 0:
                if get_cached_quality(imdb_id, release_year) is None:
                    if _quality_bg_semaphore is None:
                        _quality_bg_semaphore = asyncio.Semaphore(_cfg.QUALITY_BG_CONCURRENCY)
                    try:
                        async with _quality_bg_semaphore:
                            q_result = await _with_retry(
                                fetch_quality,
                                client, imdb_id, media_type, 1, 1, release_year,
                            )
                        quality_calls += 1
                        _record_quality_result(q_result, imdb_id)
                        if q_result is QUALITY_PENDING:
                            # Still counts as a warm: the lookup registered the
                            # title with QualiCache, which now queues it.
                            logger.debug(f"Cache warm: quality pending for {imdb_id}")
                        elif not isinstance(q_result, list):
                            logger.warning(f"Cache warm: quality fetch failed for {imdb_id}")
                    except Exception as exc:
                        quality_calls += 1
                        _record_quality_result(FETCH_FAILED)
                        logger.warning(f"Cache warm: quality fetch failed for {imdb_id}: {exc}")

        if mdblist_budget <= 0:
            continue

        # Warm under exactly the identity /poster reads, or the row is written
        # where nothing looks for it. A title TMDB has no IMDb link for is warmed
        # through the TMDB route rather than skipped.
        warm_canonical_id = _canonical_rating_id(imdb_id or "", "", tmdb_id)
        if get_cached_rating(warm_canonical_id) is not None:
            continue  # rating already fresh — nothing to do

        # Collected now, fetched after the walk: in bulk, 200 titles to the
        # request, grouped by route and type.
        pending_ratings.append({
            "canonical_id": warm_canonical_id,
            "provider":     "imdb" if imdb_id else "tmdb",
            "media_id":     str(imdb_id or tmdb_id),
            "mdb_type":     "show" if media_type in ("tv", "series") else "movie",
            "media_type":   media_type,
            "tmdb_id":      tmdb_id,
            "genre_ids":    genre_ids,
        })

    async def _store_warm_rating(item: dict, result) -> None:
        ratings_dict, genre, rel, keywords, age_rating = result
        award_wins, award_noms = parse_mdblist_awards(
            keywords, tmdb_id=item["tmdb_id"], media_type=item["media_type"])
        kw_names = {(kw.get("name") or "").lower().strip() for kw in keywords}
        await _db_call(
            set_cached_rating,
            item["canonical_id"],
            ratings_dict if isinstance(ratings_dict, dict) else {},
            genre or "Unknown",
            rel,
            award_wins,
            award_noms,
            awards_fetched=True,
            festival_keyword=match_festival_keyword(kw_names),
            age_rating=age_rating,
            is_cult=bool({"cult-classic", "cult-film"} & kw_names),
            is_true_story="based-on-true-story" in kw_names,
            is_metacritic="metacritic-must-see" in kw_names,
        )

    def _warm_key() -> str | None:
        """The key the next warm request may spend, or None to stop warming.

        The quota is per day, not per second, and the warmer shares it with
        real requests. Stop spending a key before it is drained so the rest
        of the day still renders ratings. A key live traffic has already put
        on cooldown is skipped the same way. When a sibling key still has
        room, warming moves to it."""
        nonlocal effective_mdblist_key, mdblist_budget
        _warm_now = asyncio.get_running_loop().time()
        _key = _warm_mdblist_key_with_quota(
            effective_mdblist_key, _warm_now, _cfg.CACHE_WARM_MDBLIST_RESERVE
        )
        if _key is None:
            logger.info(
                f"Cache warm: no MDBList key with quota above the reserve "
                f"({_cfg.CACHE_WARM_MDBLIST_RESERVE}) or off cooldown — "
                f"stopping MDBList warming for this cycle after {mdblist_calls} calls"
            )
            mdblist_budget = mdblist_calls
            return None
        if _key != effective_mdblist_key:
            logger.info(
                f"Cache warm: MDBList {_mdblist_server_key_label(effective_mdblist_key)} at its "
                f"quota reserve or cooling down — warming continues on "
                f"{_mdblist_server_key_label(_key)}"
            )
            effective_mdblist_key = _key
        return _key

    def _on_rate_limited(label: str, key: str, result, canonical_id: str | None = None) -> None:
        nonlocal burst_pauses, mdblist_budget, effective_mdblist_key
        backoff_secs, replacement = _mark_mdblist_rate_limit(canonical_id, key, result)
        if not result.quota_exhausted:
            burst_pauses += 1
            logger.warning(
                f"Cache warm: MDBList burst limit hit on {label}; "
                f"pausing MDBList calls for {backoff_secs:.0f}s"
            )
            if burst_pauses >= _CACHE_WARM_MAX_BURST_PAUSES:
                logger.warning(
                    f"Cache warm: MDBList burst limit hit {burst_pauses} times this cycle "
                    "— stopping MDBList warming for this cycle"
                )
                mdblist_budget = mdblist_calls
            return  # titles stay uncached; the next fetch waits out the pause
        logger.warning(
            f"Cache warm: MDBList rate-limited on {label}; "
            f"key cooling down for {backoff_secs:.0f}s"
        )
        if replacement:
            effective_mdblist_key = replacement
        else:
            logger.info("Cache warm: no healthy MDBList key remains — stopping MDBList warming for this cycle")
            mdblist_budget = mdblist_calls  # stop further MDBList attempts

    def _count_bulk_request() -> None:
        """fetch_ratings_bulk's per-POST callback: a call can send several."""
        nonlocal mdblist_calls, mdblist_bulk_requests
        mdblist_calls += 1
        mdblist_bulk_requests += 1

    async def _warm_single(item: dict) -> None:
        """One title by the single call — bulk's fall-back."""
        nonlocal mdblist_calls, mdblist_budget
        _key = _warm_key()
        if _key is None:
            return
        await asyncio.sleep(0.25)
        async with _mdblist_outbound():
            result = await fetch_rating(
                client, _key, item["genre_ids"], item["media_type"],
                media_id=item["media_id"], provider=item["provider"],
            )
        mdblist_calls += 1
        if isinstance(result, _RateLimited):
            _on_rate_limited(item["canonical_id"], _key, result, item["canonical_id"])
            return
        if result is FETCH_FAILED:
            logger.warning(f"Cache warm: MDBList fetch failed for {item['canonical_id']} — stopping MDBList warming for this cycle")
            mdblist_budget = mdblist_calls  # stop further MDBList attempts
            return
        await _store_warm_rating(item, result)

    _groups: dict[tuple[str, str], list[dict]] = {}
    for _item in pending_ratings:
        _groups.setdefault((_item["provider"], _item["mdb_type"]), []).append(_item)
    for (_provider, _mdb_type), _items in _groups.items():
        for _i in range(0, len(_items), MDBLIST_BULK_MAX_IDS):
            if mdblist_calls >= mdblist_budget:
                break
            _chunk = _items[_i:_i + MDBLIST_BULK_MAX_IDS]
            if not mdblist_bulk_available():
                for _item in _chunk:
                    if mdblist_calls >= mdblist_budget:
                        break
                    await _warm_single(_item)
                continue
            _key = _warm_key()
            if _key is None:
                break
            _label = f"bulk {_provider}/{_mdb_type} ({len(_chunk)} titles)"
            async with _mdblist_outbound():
                result = await fetch_ratings_bulk(
                    client, _key, _provider, _mdb_type,
                    [it["media_id"] for it in _chunk],
                    genre_ids={it["media_id"]: it["genre_ids"] for it in _chunk},
                    on_request=_count_bulk_request,
                )
            if not isinstance(result, dict):
                result = {it["media_id"]: result for it in _chunk}
            # One refusal stops the call, so at most one _RateLimited is in it.
            _limited = next((a for a in result.values() if isinstance(a, _RateLimited)), None)
            if _limited is not None:
                _on_rate_limited(_label, _key, _limited)
            _fallback: list[dict] = []
            for _item in _chunk:
                _answer = result.get(_item["media_id"], FETCH_FAILED)
                if isinstance(_answer, tuple):
                    await _store_warm_rating(_item, _answer)
                    mdblist_bulk_titles += 1
                elif _answer is FETCH_FAILED:
                    _fallback.append(_item)
                # A rate-limited title stays uncached; the next fetch waits out the pause.
            if _fallback:
                # Bulk is now off for a while (or the network failed): what it
                # didn't answer goes the old way, one title per call, within budget.
                logger.warning(
                    f"Cache warm: MDBList {_label} failed for {len(_fallback)} titles "
                    "— falling back to single calls"
                )
                for _item in _fallback:
                    if mdblist_calls >= mdblist_budget:
                        break
                    await _warm_single(_item)

    if _pending_detections:
        await asyncio.gather(*_pending_detections, return_exceptions=True)

    _quota_note = ""
    if effective_mdblist_key:
        _quota_left = mdblist_quota_remaining(effective_mdblist_key)
        if _quota_left is not None:
            _quota_note = f", {_quota_left} MDBList daily requests left on the active key"
    logger.info(
        f"Cache warm: cycle complete — {titles_seen} titles processed, "
        f"{tmdb_calls} TMDB calls, {mdblist_calls} MDBList calls "
        f"({mdblist_bulk_requests} bulk, {mdblist_bulk_titles} titles rated in bulk), "
        f"{quality_calls} quality calls, {detection_calls} text-detection scans{_quota_note}"
    )


_CACHE_WARM_LAST_RUN_KEY = "cache_warm_last_run"
# Wait this long after startup before the very first-ever cycle, so it
# doesn't compete with other startup warm-up work (text detection model,
# genre backgrounds, etc.).
_CACHE_WARM_STARTUP_GRACE_SECS = 60
# When a restart finds the cycle already overdue, still wait this long before
# running — avoids hammering startup with warming work on a crash-loop.
_CACHE_WARM_MIN_WAIT_SECS = 60


def _format_local(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _seconds_until_next_hour(target_hour: float, now: float | None = None) -> float:
    """Seconds from `now` until the next occurrence of `target_hour` (0-24,
    local time, may be fractional e.g. 4.5 for 4:30am). Always returns a
    positive value — if `target_hour` is the current hour, rolls to tomorrow.
    """
    if now is None:
        now = time.time()
    local = time.localtime(now)
    midnight = now - (local.tm_hour * 3600 + local.tm_min * 60 + local.tm_sec)
    target = midnight + target_hour * 3600
    if target <= now:
        target += 86400
    return target - now

# Credentials are never persisted to the poster cache. They are stripped before
# storage; the background regeneration cycle re-supplies the server-side keys,
# and the instance's current access key (see _replay_query) — a stored one
# would stop passing the gate the moment the operator rotated ACCESS_KEY.
_UNCACHEABLE_PARAMS = {"tmdb_key", "mdblist_key", "access_key"}


def _sanitize_request_params(query: str) -> str:
    """Drop user API keys from a stored query string, preserving order."""
    if not query:
        return query
    kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True)
            if k not in _UNCACHEABLE_PARAMS]
    return urlencode(kept)


def _replay_query(stored: str) -> str:
    """A stored request's query as the regeneration replay sends it: with the
    current access key, whatever key (if any) rows written before keys were
    stripped still carry."""
    query = _sanitize_request_params(stored)
    if _cfg.ACCESS_KEY:
        key = urlencode({"access_key": _cfg.ACCESS_KEY})
        query = f"{query}&{key}" if query else key
    return query


async def _run_trending_fetch_cycle(client: httpx.AsyncClient) -> None:
    """Replace any trending snapshot that is due, then re-render the cached
    posters of every title in the old or new list.

    The snapshot is only replaced when it has expired, and posters showing a
    rank expire with it, so after a refresh every cached copy of a ranked
    poster is already out of date and the re-render just brings them back
    warm.  A cycle that finds both snapshots current (a restart, or a request
    that refreshed first) re-renders nothing: the posters it would redo are
    still correct.  The same check makes this safe to run in every worker.
    """
    logger.info("Starting scheduled trending fetch cycle")
    # Lists visitors picked are kept warm while they are in use (below); the
    # picks gone quiet are rebuilt when next asked for, and dropped after a
    # while.
    await asyncio.to_thread(prune_trending_choices, _TRENDING_CHOICE_MAX_AGE)
    # Which Streaming Top 10 charts there are, before the picks of them are
    # told apart below.
    await top10_charts.refresh_availability(client)

    # Build the set of trending (tmdb_id, type) pairs. TV titles are cached under
    # both "tv" and "series" (Stremio uses "series"), so include both variants.
    # Keeping the media type prevents a movie and a TV show that share a numeric
    # TMDB id from cross-triggering each other's regeneration.
    trending_pairs: set[tuple[str, str]] = set()
    anime_keys: set[str] = set()
    for endpoint in _trending_endpoints():
        if endpoint not in ANIME_ENDPOINTS and not (_cfg.SERVER_TMDB_KEY or trending_source_url(endpoint)):
            continue
        before = get_cached_trending_snapshot_entry(endpoint, include_stale=True)
        try:
            after = await ensure_trending_snapshot(client, _cfg.SERVER_TMDB_KEY, endpoint)
        except Exception as exc:
            logger.error(f"Trending fetch: {endpoint} snapshot refresh failed: {exc}")
            continue
        if after is None:
            logger.warning(f"Trending fetch: no {endpoint} snapshot this cycle")
            continue
        if before is not None and before[1] == after[1]:
            logger.info(f"Trending fetch: {endpoint} snapshot still current, nothing to re-render")
            continue
        ids = set(after[0]) | (set(before[0]) if before else set())
        types = ("tv", "series") if trending_kind(endpoint) == "tv" else ("movie",)
        if endpoint in ANIME_ENDPOINTS:
            # Any anime poster carries these ranks: by its AniList entry, its
            # Kitsu one, or its TMDB title (see invalidate_trending_turnover).
            anilist = {int(k.split(":", 1)[1]) for k in ids if k.startswith("anilist:")}
            anime_keys.update(f"anilist:{a}" for a in anilist)
            kitsu, tmdb_tv, tmdb_movie = anime_ids.ids_for_anilist(anilist)
            anime_keys.update(f"kitsu:{k}" for k in kitsu)
            ids = {k for k in ids if not k.startswith("anilist:")} | {
                str(t) for t in (tmdb_tv if types[0] == "tv" else tmdb_movie)}
        trending_pairs.update((tid, mt) for tid in ids for mt in types)
    # Before the replay below: a pick's rebuild sets its turnover aside too.
    await _refresh_requested_trending_lists(client)
    # The composites of titles whose rank changed were deleted when the new
    # snapshot was written (invalidate_trending_turnover), so the scan below
    # can't find them; their requests were set aside for this replay.
    turnover = pop_trending_turnover_replay()
    if not trending_pairs and not anime_keys and not turnover:
        return

    regenerated_count = await _regenerate_cached_posters(
        # TMDB-ranked keys match from the tail, since anime keys carry extra
        # leading segments; AniList-ranked ones by the "anilist:<id>" they lead
        # with.
        lambda parts: (
            (parts[-3], parts[-2]) in trending_pairs
            or ":".join(parts[:2]) in anime_keys
        ),
        log_prefix="Trending fetch",
        replay=turnover,
    )
    logger.info(f"Trending fetch cycle completed. Regenerated {regenerated_count} posters.")


# A list a visitor picked that nobody has asked for in this long is deleted.
_TRENDING_CHOICE_MAX_AGE = 7 * 86400
# One asked for within this long is refreshed by the trending loop, so the
# catalog request after it expires isn't the one kept waiting on the rebuild.
_TRENDING_CHOICE_WARM_SECS = 2 * 86400
# Between those refreshes: most picks are MDBList pages, which throttle a
# burst from one address.
_TRENDING_CHOICE_REFRESH_GAP = 1.5


def _warm_trending_choices() -> "list[tuple[str, str, trending_lists.TrendingLists]]":
    """(key, endpoint, lists) of each visitor's list the loop keeps warm: one
    asked for lately that the menu still offers.  The anime lists first, as
    the movie and TV lists are built against them."""
    if not _cfg.TRENDING_LIST_CHOICE:
        return []
    out = []
    for key in requested_trending_lists(time.time() - _TRENDING_CHOICE_WARM_SECS):
        endpoint, lists = trending_lists.from_key(key)
        if endpoint not in trending_lists.ENDPOINTS or lists.key(endpoint) != key:
            continue
        if not trending_lists.offered(endpoint, lists.source(endpoint)):
            continue
        out.append((key, endpoint, lists))
    return sorted(out, key=lambda c: (c[1] not in ANIME_ENDPOINTS, c[0]))


async def _refresh_requested_trending_lists(client: httpx.AsyncClient) -> None:
    """Rebuild each warm visitor's list that is due, one at a time."""
    for key, endpoint, lists in await asyncio.to_thread(_warm_trending_choices):
        if await asyncio.to_thread(get_cached_trending_snapshot_entry, key,
                                   trending_source_signature(endpoint, lists)):
            continue
        try:
            entry = await ensure_trending_snapshot(client, _cfg.SERVER_TMDB_KEY, endpoint, lists,
                                                   note_request=False)
        except Exception as exc:
            logger.error(f"Trending fetch: {key} refresh failed: {exc}")
        else:
            if entry is None:
                logger.warning(f"Trending fetch: no {key} snapshot this cycle")
        # The gap is for the public pages (MDBList's), not TMDB or AniList.
        if lists.url(endpoint).startswith(("http://", "https://")):
            await asyncio.sleep(_TRENDING_CHOICE_REFRESH_GAP)


def _trending_endpoints() -> tuple[str, ...]:
    """The snapshots the trending loop keeps current.  Anime is ranked on its
    own lists only for the trending catalogs addon."""
    # Anime first: the movie and TV lists leave off what is on the anime ones.
    return (*ANIME_ENDPOINTS, "movie", "tv") if _cfg.TRENDING_CATALOGS_ENABLED else ("movie", "tv")


def _seconds_until_trending_due() -> float:
    """How long the trending loop sleeps: until the earliest snapshot expires.

    With TRENDING_FETCH_TIME set that is the next fetch time.  Without it, it
    is the snapshot's own expiry rather than a fixed day from whenever the
    container started, so the loop refreshes at the moment the ranked posters
    run out.  A snapshot already past due (the last refresh failed) is retried
    within the hour; requests also retry it on their own.
    """
    now = time.time()
    expiries = []
    for endpoint in _trending_endpoints():
        entry = get_cached_trending_snapshot_entry(endpoint, include_stale=True)
        if entry is not None:
            expiries.append(entry[1])
        elif endpoint in ANIME_ENDPOINTS or _cfg.SERVER_TMDB_KEY or trending_source_url(endpoint):
            # A list that has never been read (its first read failed) is as
            # past due as one whose refresh failed.
            expiries.append(now)
    for key, _endpoint, _lists in _warm_trending_choices():
        entry = get_cached_trending_snapshot_entry(key, include_stale=True)
        if entry is not None:
            expiries.append(entry[1])
    due = min(expiries) if expiries else now + 86400
    if due <= now:
        due = now + 3600
    scheduled = next_trending_fetch_at(now)
    if scheduled is not None:
        due = min(due, scheduled)
    # A second past the boundary: waking a moment early would find the snapshot
    # still current and skip the refresh.
    return max(60.0, due - now + 1.0)


async def _regenerate_cached_posters(matches, *, log_prefix: str, replay: dict[str, str] | None = None) -> int:
    """Drop and re-render every cached composite whose key *matches*.

    *matches* is given the ``:``-split cache key.  Replaying the stored
    request through an in-process client re-renders with whatever fact
    changed (trending rank, watchlist membership) and re-caches the result.
    *replay* adds ``{cache_key: request_params}`` of composites already
    deleted (the trending turnover's), which *matches* is not asked about.
    Returns the number of posters regenerated.
    """
    def _collect() -> dict[str, str]:
        # Keys only: the primary-key index covers them, where reading
        # request_params (stored after the image blob) walks every blob's
        # overflow pages.  The params are then read for the matches alone.
        db = get_db()
        wanted = []
        for (cache_key,) in db.execute("SELECT cache_key FROM final_poster_cache"):
            parts = cache_key.split(":")
            if len(parts) >= 4 and matches(parts):
                wanted.append(cache_key)
        found = {}
        for cache_key in wanted:
            row = db.execute("SELECT request_params FROM final_poster_cache WHERE cache_key = ?",
                             (cache_key,)).fetchone()
            if row and row[0]:
                found[cache_key] = row[0]
        return found

    try:
        rows = await _db_call(_collect)
    except Exception as exc:
        logger.error(f"{log_prefix}: failed to query cache: {exc}")
        return 0
    for cache_key, req_params_str in (replay or {}).items():
        if req_params_str:
            rows.setdefault(cache_key, req_params_str)

    regenerated_count = 0
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as local_client:
        for cache_key, req_params_str in rows.items():
            logger.info(f"{log_prefix}: regenerating poster for {cache_key}")
            try:
                # Delete first so the replay misses the cache and re-renders
                # instead of serving the stale composite.
                await _db_call(delete_cached_final_poster, cache_key)
                resp = await local_client.get(f"/poster?{_replay_query(req_params_str)}")
                if resp.status_code >= 400:
                    logger.warning(f"{log_prefix}: regenerate for {cache_key} returned HTTP {resp.status_code}")
                else:
                    regenerated_count += 1
            except Exception as exc:
                logger.error(f"{log_prefix}: failed to regenerate poster {cache_key}: {exc}")
    return regenerated_count


async def _on_watchlist_change(changed: "watchlist.SnapshotDiff") -> None:
    """Re-render the cached composites of titles that entered or left the
    watchlist, so the marker appears (or goes) without waiting out the
    composite TTL.  Titles never rendered are simply rendered fresh later.

    A composite key is ``<canonical_id>:<tmdb_id>:<type>:<hash>`` — or, for
    anime, ``<ns>:<id>:<imdb>:<tmdb_id>:<type>:<hash>`` — so the media type
    and TMDB id are read from the tail and the IMDb id is whichever segment
    looks like one.
    """
    def _matches(parts: list[str]) -> bool:
        tmdb_id, media_type = parts[-3], parts[-2]
        if (tmdb_id, watchlist.normalise_kind(media_type)) in changed.tmdb:
            return True
        return any(seg in changed.imdb for seg in parts[:-3] if seg.startswith("tt"))

    count = await _regenerate_cached_posters(_matches, log_prefix="Watchlist")
    logger.info(f"Watchlist: regenerated {count} cached posters for {len(changed.imdb) + len(changed.tmdb)} changed keys")


async def _trending_fetch_loop() -> None:
    """Refresh the trending snapshots when they fall due and re-render the
    cached posters that show a rank."""
    # First run immediately on startup
    await asyncio.sleep(10)
    try:
        if _HTTP_CLIENT is not None:
            await _run_trending_fetch_cycle(_HTTP_CLIENT)
    except Exception as exc:
        logger.error(f"Trending fetch: startup cycle failed: {exc}")

    while True:
        wait = _seconds_until_trending_due()
        logger.info(f"Trending fetch: next cycle scheduled in {wait / 3600:.1f} hours")
        await asyncio.sleep(wait)
        try:
            if _HTTP_CLIENT is not None:
                await _run_trending_fetch_cycle(_HTTP_CLIENT)
        except Exception as exc:
            logger.error(f"Trending fetch: cycle failed: {exc}")


async def _cache_warm_loop(digital_release_ready: asyncio.Event | None = None) -> None:
    """
    Periodically warm the TMDB metadata/image and MDBList rating caches for
    trending + popular titles.

    The last completed cycle's timestamp is persisted (app_state table) so a
    container restart within CACHE_WARM_INTERVAL_HOURS of the last run
    doesn't immediately re-run the whole cycle — it instead waits out the
    remainder of the interval. The very first run ever uses a short startup
    grace period instead.

    If CACHE_WARM_AT_HOUR is set, steady-state cycles (after the first) are
    instead scheduled for the next occurrence of that local hour-of-day,
    rather than exactly CACHE_WARM_INTERVAL_HOURS after the previous run.

    On the very first cycle, also wait (briefly) for the digital-release
    (movieleaks) sync to finish first, so the two startup background jobs
    don't both hammer external APIs at the same time.
    """
    if not _cfg.CACHE_WARM_ENABLED:
        return

    interval_secs = max(1.0, _cfg.CACHE_WARM_INTERVAL_HOURS) * 3600

    last_run_raw = get_app_state(_CACHE_WARM_LAST_RUN_KEY)
    if last_run_raw is not None:
        try:
            last_run = float(last_run_raw)
        except ValueError:
            last_run = None
    else:
        last_run = None

    if last_run is None:
        wait = float(_CACHE_WARM_STARTUP_GRACE_SECS)
    elif _cfg.CACHE_WARM_AT_HOUR is not None:
        wait = max(_CACHE_WARM_MIN_WAIT_SECS, _seconds_until_next_hour(_cfg.CACHE_WARM_AT_HOUR))
    else:
        wait = max(_CACHE_WARM_MIN_WAIT_SECS, (last_run + interval_secs) - time.time())

    first_cycle = True
    while True:
        logger.info(
            f"Cache warm: next cycle scheduled for {_format_local(time.time() + wait)} "
            f"(in {wait / 60:.1f} min)"
        )
        await asyncio.sleep(wait)
        if first_cycle and digital_release_ready is not None and not digital_release_ready.is_set():
            try:
                await asyncio.wait_for(digital_release_ready.wait(), timeout=120)
            except asyncio.TimeoutError:
                logger.warning(
                    "Cache warm: digital release sync didn't finish within 120s — proceeding anyway"
                )
        first_cycle = False
        try:
            if _HTTP_CLIENT is not None:
                await _run_cache_warm_cycle(_HTTP_CLIENT)
                set_app_state(_CACHE_WARM_LAST_RUN_KEY, str(time.time()))
            else:
                logger.warning("Cache warm: HTTP client not ready — skipping this cycle")
        except Exception as exc:
            logger.error(f"Cache warm: cycle failed: {exc}")
        if _cfg.CACHE_WARM_AT_HOUR is not None:
            wait = max(_CACHE_WARM_MIN_WAIT_SECS, _seconds_until_next_hour(_cfg.CACHE_WARM_AT_HOUR))
        else:
            wait = interval_secs


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _HTTP_CLIENT, _configurator_html, _render_assets_signature
    global _background_detection_queue, _background_detection_task
    init_db()
    logger.info(f"Cache initialised (composite TTL {_cfg.COMPOSITE_CACHE_TTL}s / "
                f"{_cfg.COMPOSITE_CACHE_TTL / 86400:.1f}d)")
    imdb_dataset.init_db()
    anime_ids.init_db()
    if _cfg.ACCESS_KEY and len(_cfg.ACCESS_KEY) < _ACCESS_KEY_MIN_LEN:
        logger.warning(
            f"ACCESS_KEY is shorter than {_ACCESS_KEY_MIN_LEN} characters, short enough to "
            "guess online; wrong keys now lock the address out for a while. Use a longer key."
        )
    if imdb_dataset.is_enabled():
        logger.info(
            f"IMDb local dataset enabled (refresh every {_cfg.IMDB_DATASET_REFRESH_HOURS}h, "
            f"{imdb_dataset.row_count()} titles currently loaded)"
        )
    _HTTP_CLIENT = _make_http_client()
    logger.info("HTTP client initialised")
    # Warn on quality source misconfiguration
    _quality_source = active_quality_source()
    if _cfg.QUALITY_SOURCE not in QUALITY_SOURCES:
        logger.warning(
            f"Unknown QUALITY_SOURCE={_cfg.QUALITY_SOURCE!r} — expected one of "
            f"{', '.join(QUALITY_SOURCES)}; defaulting to aiostreams behaviour."
        )
    elif _quality_source != "aiostreams" and (bool(_cfg.AIOSTREAMS_URL) or bool(_cfg.AIOSTREAMS_AUTH)):
        logger.warning(
            f"QUALITY_SOURCE={_quality_source} but AIOSTREAMS_URL/AIOSTREAMS_AUTH are also set — "
            f"{_quality_source} will be used; AIOSTREAMS settings are ignored. "
            "Unset AIOSTREAMS_URL and AIOSTREAMS_AUTH to silence this warning."
        )
    if _quality_source == "scraper" and not _cfg.SCRAPER_URL:
        logger.warning("QUALITY_SOURCE=scraper but SCRAPER_URL is not set — quality fetching is disabled.")
    if _quality_source == "qualicache" and not _cfg.QUALICACHE_URL:
        logger.warning("QUALITY_SOURCE=qualicache but QUALICACHE_URL is not set — quality fetching is disabled.")
    if _quality_source == "qualicache" and _cfg.QUALICACHE_URL:
        if _cfg.QUALICACHE_MIN_TRUST_RAW not in _cfg.QUALICACHE_MIN_TRUST_VALUES:
            logger.warning(
                f"Unknown QUALICACHE_MIN_TRUST={_cfg.QUALICACHE_MIN_TRUST_RAW!r} — "
                "expected high, medium, or low; defaulting to medium."
            )
        logger.info(
            f"Quality source: QualiCache at {_cfg.QUALICACHE_URL} "
            f"(minimum trust: {_cfg.QUALICACHE_MIN_TRUST})"
        )
    if not _cfg.CDN_CACHE_TTL_VALID:
        logger.warning(
            f"Unknown CDN_CACHE_TTL={_cfg._CDN_CACHE_TTL_RAW!r} — expected a number of "
            'seconds or "auto"; sending no Cache-Control.'
        )
    _configurator_html = _load_configurator_html()
    load_languages()   # poster-output translations (English fallback if absent)
    _render_assets_signature = _compute_render_assets_signature()

    async def _upgrade_custom_fonts():
        try:
            n = await asyncio.to_thread(custom_fonts.upgrade)
            if n:
                logger.info(f"Custom fonts: {n} prepared again for the current label symbols")
        except Exception as exc:
            logger.warning(f"Custom font upgrade skipped: {exc}")
    # Held in the lifespan frame, which lives as long as the app.
    _font_upgrade_task = asyncio.create_task(_upgrade_custom_fonts())  # noqa: F841
    # Quota snapshots are per process and start empty; read the real usage so
    # the warmer's reserve and the dashboard are right straight after a restart.
    _mdblist_quota_task = asyncio.create_task(_refresh_server_mdblist_quotas(force=True))  # noqa: F841
    # Count the genre fallback backgrounds without decoding them.  These are only
    # used when a title has no usable art at all, so warming the whole set into
    # memory cost ~172 MB resident for a path most requests never touch; they now
    # load on demand into a bounded LRU (see _load_genre_background).  The count
    # still logs, because "no art found" is worth telling the operator about.
    try:
        _available = 0
        for _style in _GENRE_BG_STYLES:
            _sdir = os.path.join(_GENRE_BG_DIR, _style)
            if not os.path.isdir(_sdir):
                continue
            _available += sum(
                1 for _fn in os.listdir(_sdir) if _fn.lower().endswith(".png")
            )
        if _available:
            logger.info(
                f"Genre backgrounds available: {_available} entries "
                f"(loaded on demand, cache limit {_GENRE_BG_CACHE_MAX})"
            )
        else:
            logger.info("No genre background art found — using gradient fallbacks")
    except Exception as exc:
        logger.warning(f"Genre background scan skipped: {exc}")
    # Burned-in-text detection: fetch + load PP-OCRv5 Mobile in the background so
    # the first textless request isn't blocked by the one-time ~4.6 MB
    # download.  On by default; skipped when the operator has opted out.
    if _cfg.TEXTLESS_TEXT_DETECTION:
        _background_detection_queue = asyncio.Queue()
        _background_detection_task = asyncio.create_task(
            _background_text_detection_worker()
        )

        async def _warm_text_detector():
            try:
                from text_detect import text_detection_status, warm_model
                ok = await asyncio.get_running_loop().run_in_executor(_get_detect_executor(), warm_model)
                log = logger.info if ok else logger.warning
                log(f"Burned-in-text detection: {text_detection_status()}")
            except Exception as exc:
                logger.warning(f"PP-OCR warm-up failed: {exc}")
        _spawn_background(_warm_text_detector())

    try:
        from tvdb import tvdb_status
        logger.info(f"TVDB fallback art source: {tvdb_status()}")
    except Exception as exc:
        logger.warning(f"TVDB status check failed: {exc}")

    background_task = asyncio.create_task(_run_background_jobs())
    imdb_dataset_task = asyncio.create_task(imdb_dataset_refresh_loop(_HTTP_CLIENT))
    # A new mapping can put a title on an anime list and a TMDB one at once.
    anime_ids_task = asyncio.create_task(anime_ids.anime_id_map_refresh_loop(
        _HTTP_CLIENT, on_refresh=_expire_overlapping_lists))
    yield
    background_task.cancel()
    imdb_dataset_task.cancel()
    anime_ids_task.cancel()
    if _background_detection_task is not None:
        _background_detection_task.cancel()
    # Await the cancelled tasks so their finally: blocks finish unwinding
    # before we close the HTTP client they may still be using.
    with suppress(asyncio.CancelledError):
        await background_task
    with suppress(asyncio.CancelledError):
        await imdb_dataset_task
    with suppress(asyncio.CancelledError):
        await anime_ids_task
    if _background_detection_task is not None:
        with suppress(asyncio.CancelledError):
            await _background_detection_task
        _background_detection_task = None
    _background_detection_queue = None
    _background_detection_keys.clear()
    _shutdown_detect_executor()
    await _HTTP_CLIENT.aclose()
    logger.info("HTTP client closed")


# The jobs that write shared state — prune, the digital-release poll, cache
# warming, the trending refresh, the watchlist and its SIMKL link flow — run in
# one worker.  With WORKERS>1 each worker used to run its own copy: the warmers
# walked the same candidates in step (N times the MDBList and TMDB calls, and
# N times the burst rate against MDBList's per-IP limit), every worker fetched
# and regenerated trending, and each ran its own SIMKL device flow, issuing
# its own code.  The worker holding an exclusive flock on the cache volume
# runs them; the lock goes with the process, so when that worker dies another
# takes over within _BACKGROUND_LOCK_RETRY.  (The IMDb dataset and anime-id
# refreshes elect a runner per interval themselves, so every worker starts
# those.)
_BACKGROUND_LOCK_RETRY = 60.0


def _try_background_lock():
    """The open lock file when this worker now holds the lock, None when
    another does.  A volume that can't hold the lock file (or a filesystem
    without flock) degrades to every worker running the jobs, as before,
    rather than none."""
    path = os.path.join(os.path.dirname(os.path.abspath(_cfg.DB_PATH)), ".background.lock")
    try:
        fh = open(path, "a")
    except OSError as exc:
        logger.warning(f"Background jobs: no lock file ({exc}); running them in this worker")
        return True
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    except OSError as exc:
        fh.close()
        logger.warning(f"Background jobs: cannot lock ({exc}); running them in this worker")
        return True
    return fh


async def _run_background_jobs() -> None:
    lock = _try_background_lock()
    follower = None
    if lock is None:
        logger.info("Background jobs: another worker runs them")
        # This worker still renders watchlist markers from the shared snapshot.
        follower = asyncio.create_task(watchlist.follow_persisted_loop())
        while lock is None:
            await asyncio.sleep(_BACKGROUND_LOCK_RETRY)
            lock = _try_background_lock()
        follower.cancel()
        with suppress(asyncio.CancelledError):
            await follower
        logger.info("Background jobs: taking them over")
    ready = asyncio.Event()
    tasks = [
        asyncio.create_task(_cache_prune_loop()),
        asyncio.create_task(digital_release_poll_loop(_HTTP_CLIENT, ready)),
        asyncio.create_task(_cache_warm_loop(ready)),
        asyncio.create_task(_trending_fetch_loop()),
        asyncio.create_task(watchlist.watchlist_refresh_loop(_HTTP_CLIENT, _on_watchlist_change)),
        asyncio.create_task(art_overrides.remote_sync_loop(_HTTP_CLIENT)),
        asyncio.create_task(box_office.prewarm_loop(_HTTP_CLIENT)),
    ]
    try:
        # A loop that ends (a disabled feature returns at once) or fails
        # leaves the others running.
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task
        if lock is not True:
            lock.close()


app = FastAPI(lifespan=lifespan)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_FONTS_DIR = os.path.join(BASE_DIR, "fonts")


# Font objects are immutable once built and re-parsing the TTF per size adds up
# fast in the fallback-title fit loop, which probes many sizes for one title.
# Shared across render threads, matching what quality.py and age_badge.py
# already do with their own font caches.
def _load_font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return _load_font_in(path, size, fonts.shaping())


@lru_cache(maxsize=256)
def _load_font_in(path: str, size: int, shaped: bool) -> ImageFont.FreeTypeFont:
    return fonts.truetype(path, size, shaped)


# The fallback title's fit loop measures the same strings over and over — each
# final line was already measured while wrapping, each word while ruling sizes
# out — and a re-render measures them all again.  Layout is ~135 us a call and
# was a tenth of build_poster, so bboxes are kept by (font file, size, text).
# Any RGB/RGBA draw measures in the same "L" font mode as the poster's own.
_MEASURE_DRAW = ImageDraw.Draw(Image.new("RGBA", (1, 1)))


def _text_bbox(font_path: str, size: int, text: str) -> tuple[float, float, float, float]:
    return _text_bbox_in(font_path, size, text, fonts.shaping())


@lru_cache(maxsize=16384)
def _text_bbox_in(font_path: str, size: int, text: str, shaped: bool) -> tuple[float, float, float, float]:
    return _MEASURE_DRAW.textbbox((0, 0), text, font=_load_font_in(font_path, size, shaped))


def _encode_poster(img: Image.Image) -> bytes:
    """Encode a finished composite in the configured output format."""
    buf = io.BytesIO()
    if _cfg.IMAGE_FORMAT == "webp":
        img.convert("RGB").save(buf, format="WEBP", quality=_cfg.WEBP_QUALITY, method=_cfg.WEBP_METHOD)
    else:
        img.convert("RGB").save(buf, format=_cfg.IMAGE_FORMAT.upper(), quality=_cfg.JPEG_QUALITY)
    return buf.getvalue()


# ── Genre fallback backgrounds ────────────────────────────────────────────
# Atmospheric 500x750 PNGs (procedurally generated by genre_backgrounds.py, or
# hand-made overrides dropped into the same folder) used as the base for no-art
# fallback posters instead of the flat gradient.  Cached in memory; a *copy* is
# returned per request because build_poster draws onto the base.
_GENRE_BG_DIR = os.path.join(BASE_DIR, "static", "genre_bg")
# Two interchangeable fallback-background sets, chosen per request via
# fallback_bg_style: "minimal" (procedural textured) or "photoreal" (hand-made
# photographic art that blends with real posters).
_GENRE_BG_STYLES = ("minimal", "photoreal")
# Bounded LRU, keyed "style/genre", holding decoded RGBA at canvas size.
#
# Both bounds matter.  Decoded, the full set is ~172 MB (the photoreal art ships
# at 1024x1536, 6 MB each as RGBA), and it used to be loaded in full at startup
# and held forever — a permanent cost for a path that only fires when a title has
# no usable art at all.  Capping the cache keeps the resident set to the handful
# of genres a given library actually hits; entries are cheap to reload (one PNG
# decode) on the rare miss.
_GENRE_BG_CACHE_MAX = 8
_GENRE_BG_BORROWS = {"Rom-Com": "Romance"}
_genre_bg_cache: "OrderedDict[str, Image.Image | None]" = OrderedDict()


def _genre_bg_path(style: str, name: str) -> "str | None":
    """Filesystem path to a genre-background PNG, or None if it doesn't exist.
    A name that could leave the directory (a separator, "..") has none."""
    if not name or "/" in name or "\\" in name or ".." in name or "\0" in name:
        return None
    p = os.path.join(_GENRE_BG_DIR, style, f"{name}.png")
    return p if os.path.exists(p) else None


def _load_genre_background(genre: str, style: str = "minimal") -> "Image.Image | None":
    """Return a fresh RGBA copy of the genre fallback background for *style*, or
    None if none exists.  A missing image degrades gracefully: the style's
    default.png → the minimal set's genre/default → None (caller then renders the
    procedural gradient canvas).  So selecting a not-yet-populated style never
    breaks — it just falls back to minimal.

    The returned canvas is always the request's poster_canvas().  build_poster
    takes its geometry from the canvas it is handed, so returning the photoreal
    art at its native 1024x1536 made those fallbacks render at a different size
    from every other poster — and paid a 4x encode for the privilege."""
    if style not in _GENRE_BG_STYLES:
        style = "minimal"
    canvas = poster_canvas()
    key = f"{style}/{genre}/{canvas[0]}x{canvas[1]}"
    if key in _genre_bg_cache:
        _genre_bg_cache.move_to_end(key)
    else:
        # A derived genre has no art of its own and borrows its parent's.
        art_genre = _GENRE_BG_BORROWS.get(genre, genre)
        path = (
            _genre_bg_path(style, art_genre)
            or _genre_bg_path(style, "default")
            or (_genre_bg_path("minimal", art_genre) if style != "minimal" else None)
            or _genre_bg_path("minimal", "default")
        )
        try:
            _genre_bg_cache[key] = (
                _normalise_fallback_canvas(Image.open(path), canvas) if path else None
            )
        except Exception:
            _genre_bg_cache[key] = None
        while len(_genre_bg_cache) > _GENRE_BG_CACHE_MAX:
            _evicted = _genre_bg_cache.popitem(last=False)[1]
            if _evicted is not None:
                _evicted.close()
    base = _genre_bg_cache[key]
    return base.copy() if base is not None else None


def _normalise_fallback_canvas(image: Image.Image,
                               size: tuple[int, int] | None = None) -> Image.Image:
    """Fit-cover a fallback background to the poster canvas, as RGBA.

    Fit-cover rather than a plain resize so a background authored at some other
    aspect ratio is centre-cropped instead of squashed.  The shipped art is
    already 2:3, for which this is just the resize."""
    target_w, target_h = size or (_cfg.POSTER_WIDTH, _cfg.POSTER_HEIGHT)
    src_w, src_h = image.size
    if (src_w, src_h) != (target_w, target_h):
        scale = max(target_w / src_w, target_h / src_h)
        new_w, new_h = round(src_w * scale), round(src_h * scale)
        image = image.resize((new_w, new_h), Image.Resampling.LANCZOS)
        left, top = round((new_w - target_w) / 2), round((new_h - target_h) / 2)
        image = image.crop((left, top, left + target_w, top + target_h))
    return image.convert("RGBA")


app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
app.include_router(_admin.router)


class _ClientIpMiddleware:
    """Publishes the client's address (after uvicorn's proxy-header handling)
    to _key_ok, which the endpoints call without their Request.  Plain ASGI:
    a BaseHTTPMiddleware wraps every response body, poster bytes included,
    in a stream and runs the endpoint in a second task.  (The Server header
    is dropped by uvicorn's --no-server-header in entrypoint.sh; overwriting
    it here only ever added a second one beside uvicorn's.)"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        token = _request_client_ip.set(client[0] if client else None)
        try:
            await self.app(scope, receive, send)
        finally:
            _request_client_ip.reset(token)


class _ParamAliasMiddleware:
    """Spells out a poster URL's short setting names (param_aliases) before
    routing, so everything after (the endpoint's parameters, the render
    settings, the composite cache key, the stored request a cached poster is
    re-rendered from) sees one spelling, whichever the URL used.  Plain ASGI,
    as _ClientIpMiddleware is, and only on /poster: the other endpoints'
    parameters are not settings."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        # endswith: under a root_path the path carries the prefix.
        if (scope["type"] == "http" and scope.get("path", "").endswith("/poster")
                and scope.get("query_string")):
            pairs = parse_qsl(scope["query_string"].decode("utf-8", "replace"), keep_blank_values=True)
            if param_aliases.needs_expand(pairs):
                scope = {**scope, "query_string": urlencode(param_aliases.expand(pairs)).encode("ascii")}
        await self.app(scope, receive, send)


app.add_middleware(_ParamAliasMiddleware)
app.add_middleware(_ClientIpMiddleware)
app.add_middleware(log_store.RequestIdMiddleware)


# ---------------------------------------------------------------------------
# Server capability endpoint
# ---------------------------------------------------------------------------

# Parameters the configurator must always send, whatever their value.  The
# first four are identity and authentication rather than render settings, and
# primary_client is the one setting that *changes other defaults* — the client
# profile picks the two edge insets, so the defaults below are only meaningful
# alongside it.
_NEVER_OMITTED_PARAMS = frozenset({
    "tmdb_id", "imdb_id", "type", "stremio_id", "anilist_id", "kitsu_id",
    "access_key", "tmdb_key", "mdblist_key", "primary_client", "quality",
    "bar_bottom_inset", "sash_badge_inset",
})


def _render_param_defaults(shape: str = "portrait") -> dict:
    """Every render setting's default value, keyed by its query-parameter name.

    ``shape`` picks the defaults for that layout: landscape seeds a few shared
    settings differently (see _LANDSCAPE_DEFAULTS), and the configurator must
    omit and seed against the set the server will actually use for that URL.

    Read straight off a freshly built RequestConfig rather than restated here,
    because the whole point is that the configurator can drop a parameter it
    knows the server would have chosen anyway — and a default duplicated in
    JavaScript is a default that drifts.  When it drifts, the configurator omits
    a parameter believing it is the default, the server picks something else,
    and the poster silently changes.

    The two client-profile insets are excluded: their default depends on
    primary_client, so there is no single answer to publish.
    """
    cfg = RequestConfig()
    if shape == "landscape":
        _apply_landscape_defaults(cfg)
    defaults: dict = {}
    for spec in dataclasses.fields(cfg):
        if spec.name in _NEVER_OMITTED_PARAMS:
            continue
        value = getattr(cfg, spec.name)
        if isinstance(value, (list, tuple)):
            value = ",".join(str(v) for v in value)
        if isinstance(value, (str, int, float, bool)) or value is None:
            defaults[spec.name] = value
    return defaults


# ---------------------------------------------------------------------------
# Trending catalogs addon
#
# A catalog-only Stremio addon serving the snapshots behind the Trending sashes,
# for a metadata addon (AIOMetadata's custom manifest import) or a client to
# install.  The row order and the "#N Today" labels come from the same snapshot
# and expire together, so the numbers match the row.  The access key, when one
# is set, rides in the path: AIOMetadata builds page URLs by swapping the
# trailing ".json" for "/skip=N.json", which a query string would break.
# ---------------------------------------------------------------------------

# (catalog id, Stremio type, snapshot, name)
_TRENDING_CATALOGS = (
    ("pp.trending.movie", "movie", "movie", "Trending Movies"),
    ("pp.trending.series", "series", "tv", "Trending Series"),
    ("pp.trending.anime", "series", "anime", "Trending Anime"),
    ("pp.trending.anime.movie", "movie", "anime_movie", "Trending Anime Movies"),
)
_TMDB_POSTER_BASE = "https://image.tmdb.org/t/p/w500"
# A landscape row's art when no poster settings ride in the URL: TMDB's
# backdrop, at the size its 16:9 tiles need.
_TMDB_BACKDROP_BASE = "https://image.tmdb.org/t/p/w780"
# A catalog item's "background": clients draw it full width behind a hero or
# a details page, so a size up from a row's landscape art.
_TMDB_BACKGROUND_BASE = "https://image.tmdb.org/t/p/w1280"
_ADDON_HEADERS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*"}


def _trending_addon_guard(key: str | None) -> None:
    if not _cfg.TRENDING_CATALOGS_ENABLED:
        raise HTTPException(status_code=404, detail="Trending catalogs are not enabled")
    if not _key_ok(key):
        raise HTTPException(status_code=403, detail="Unauthorized")


def _trending_catalog_specs(
    lists: "trending_lists.TrendingLists", names: "dict[str, dict[str, str]] | None" = None,
) -> "list[tuple[str, str, str, str, str]]":
    """(catalog id, Stremio type, list, source, name) of each catalog *lists*
    picks: one per source picked for a list, its ranking one first.  The
    operator's source keeps the list's plain id, so an install that picks
    nothing has the catalogs it always had; another source's id names it
    ("pp.trending.movie.imdb"), whatever else was picked beside it.

    A name the operator gave a list's source in the dashboard (*names*,
    trending_names' {list: {source: name}}, read when not passed) stands in
    for the generated one, notes and all."""
    if names is None:
        names = trending_names.load()
    out = []
    langs = dict(trending_lists.LANGUAGES)
    for cid, ctype, endpoint, name in _TRENDING_CATALOGS:
        picks = lists.catalogs(endpoint)
        # A row cut down to some languages says which.
        lang_note = ""
        if lists.langs and endpoint not in ANIME_ENDPOINTS:
            lang_note = (" · " + ", ".join(langs[c] for c in lists.langs) if len(lists.langs) <= 2
                         else f" · {len(lists.langs)} Languages")
        for source in picks:
            plain = source == trending_lists.default_source(endpoint)
            out.append((
                cid if plain else f"{cid}.{source}", ctype, endpoint, source,
                names.get(endpoint, {}).get(source)
                or (name if plain and len(picks) == 1
                    else f"{name} · {trending_lists.source_name(endpoint, source)}") + lang_note,
            ))
    return out


def _trending_catalog_name_rows() -> "list[dict]":
    """The dashboard's catalog-name editor: every catalog the menu offers, as
    {list, source, id, name (as generated alone), offered}.  Streaming Top
    10's per-country charts are left to the editor's search (see
    top10_charts.caps), apart from any already named."""
    names = trending_names.load()
    rows = []
    for cid, ctype, endpoint, base_name in _TRENDING_CATALOGS:
        default = trending_lists.default_source(endpoint)
        sources = [s for s, _n in trending_lists.menu(endpoint)]
        sources += [s for s in names.get(endpoint, {}) if s not in sources]
        for source in sources:
            plain = source == default
            rows.append({
                "list": endpoint, "source": source,
                "id": cid if plain else f"{cid}.{source}",
                "source_name": trending_lists.source_name(endpoint, source),
                "name": base_name if plain else f"{base_name} · {trending_lists.source_name(endpoint, source)}",
                "offered": trending_lists.offered(endpoint, source),
            })
    return rows


def _resolve_trending_catalog(cid: str, ctype: str) -> "tuple[str, str] | None":
    """(list, source) a catalog id names, or None.  Read from the id alone,
    so a page URL a client built works whatever the manifest it came from."""
    for base, base_type, endpoint, _name in sorted(_TRENDING_CATALOGS, key=lambda c: -len(c[0])):
        if base_type != ctype:
            continue
        if cid == base:
            return endpoint, trending_lists.default_source(endpoint)
        if cid.startswith(base + "."):
            # Only what a visitor may pick: with TRENDING_LIST_CHOICE off,
            # none but the operator's own list is built for anyone.
            source = cid[len(base) + 1:]
            if trending_lists.offered(endpoint, source):
                return endpoint, source
    return None


def _trending_addon_manifest(base: str, lists: "trending_lists.TrendingLists | None" = None) -> dict:
    lists = lists or trending_lists.default()
    specs = _trending_catalog_specs(lists)
    if not specs:
        # A pick of no catalog at all: an addon with none is one clients
        # refuse, so it gets the operator's.
        specs = _trending_catalog_specs(trending_lists.default())
    return {
        "id": "community.postersplus.trending",
        "version": "1.1.0",
        "name": "Posters+ Trending",
        # Absolute: Stremio resolves the logo on its own, not against the
        # manifest's URL.  /static is public, so no access key rides on it.
        "logo": f"{base}/static/trending-logo.png",
        "description": (
            "The trending lists behind the Posters+ Trending sashes, so a row's "
            "order matches the \"#N Today\" on its posters."
        ),
        "resources": ["catalog"],
        "types": ["movie", "series"],
        "catalogs": [
            {"type": ctype, "id": cid, "name": name, "extra": [{"name": "skip"}]}
            for cid, ctype, _endpoint, _source, name in specs
        ],
        "behaviorHints": {"configurable": False},
    }


# Poster settings travel in the addon URL as one "cfg-<base64url query>" path
# segment, so a client that installs the addon directly gets posters rendered
# with its own settings.  These are identity, not settings: each item supplies
# its own, and the access key has its own segment.
_ADDON_CFG_PREFIX = "cfg-"
_ADDON_CFG_MAX = 8192
_ADDON_CFG_IDENTITY = frozenset({
    "tmdb_id", "imdb_id", "type", "stremio_id", "anilist_id", "kitsu_id",
    "mal_id", "access_key", "shape",
})


def _decode_addon_cfg(segment: str) -> list[tuple[str, str]]:
    """The poster settings a "cfg-" segment carries, identity params dropped."""
    raw = segment[len(_ADDON_CFG_PREFIX):]
    if len(raw) > _ADDON_CFG_MAX:
        raise HTTPException(status_code=414, detail="Addon config too long")
    try:
        query = base64.b64decode(
            raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True,
        ).decode("ascii")
    except Exception:
        raise HTTPException(status_code=400, detail="Unreadable addon config")
    return [(k, v) for k, v in param_aliases.expand(parse_qsl(query, keep_blank_values=True))
            if k not in _ADDON_CFG_IDENTITY]


# On a response built from _public_base without PUBLIC_URL set.
_FORWARDED_VARY = "Host, X-Forwarded-Host, X-Forwarded-Proto"
_VALID_HOST_RE = re.compile(
    r"^(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)(?::\d{1,5})?$"
)


def _public_base(request: Request) -> str:
    """The address the client reached us on, for poster URLs handed back to it.

    PUBLIC_URL when the operator set one.  Otherwise the forwarded headers:
    behind a reverse proxy the request itself looks like plain http on an
    internal host.  Both scheme and host are validated so forged forwarded
    headers cannot inject arbitrary schemes, paths, or userinfo into catalog
    poster URLs.  The response also carries a Vary on them (see trending_addon).
    """
    if _cfg.PUBLIC_URL:
        return _cfg.PUBLIC_URL
    raw_proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip().lower()
    proto = raw_proto if raw_proto in ("http", "https") else (
        request.url.scheme if request.url.scheme in ("http", "https") else "http"
    )
    host = ""
    for candidate in (
        (request.headers.get("x-forwarded-host") or "").split(",")[0].strip(),
        (request.headers.get("host") or "").split(",")[0].strip(),
        request.url.netloc,
    ):
        if candidate and _VALID_HOST_RE.fullmatch(candidate):
            host = candidate
            break
    if not host:
        host = request.url.netloc or "localhost"
    return f"{proto}://{host}"


def _addon_poster_url(
    base: str, cfg: list[tuple[str, str]], key: str | None,
    endpoint: str, ctype: str, entry_id: str, imdb_id: str | None,
    shape: str | None = None, version: str | None = None,
) -> str:
    if entry_id.startswith("anilist:"):
        ids = [("stremio_id", entry_id)]
    else:
        ids = [("tmdb_id", entry_id)] + ([("imdb_id", imdb_id)] if imdb_id else [])
    ids.append(("type", ctype))
    if shape:
        ids.append(("shape", shape))
    if key:
        ids.append(("access_key", key))
    if version:
        # The list the row was cut from.  Unread by the render: a new list
        # is a new URL, so a client holding last list's image (its rank
        # baked in) for its max-age fetches this one's instead.
        ids.append((_LIST_VERSION_PARAM, version))
    # ":" and "," are legal in a query unescaped, and three characters each
    # escaped: the weight and badge lists are full of them.
    return f"{base}/poster?{urlencode(ids + param_aliases.shorten(cfg), safe=':,')}"


_BACKDROP_OPT_OUT_VALUES = frozenset({"off", "false", "0", "none"})


def _addon_uses_backdrop(cfg: list[tuple[str, str]]) -> bool:
    """Whether a trending catalog carrying *cfg* should point each item's
    ``background`` at /backdrop so the catalog matches /backdrop and
    /poster?shape=backdrop (preventing an initial-backdrop swap in clients)."""
    if _cfg.BACKDROP_MODE == "off":
        return False
    bd_delivery = (dict(cfg).get("backdrop_delivery") or "").strip().lower()
    return bd_delivery not in _BACKDROP_OPT_OUT_VALUES


def _addon_backdrop_url(
    base: str, cfg: list[tuple[str, str]], key: str | None,
    ctype: str, entry_id: str, imdb_id: str | None,
) -> str:
    """Build the /backdrop URL matching *cfg* for a trending catalog item."""
    if entry_id.startswith("anilist:"):
        ids = [("stremio_id", entry_id)]
    else:
        ids = [("tmdb_id", entry_id)] + ([("imdb_id", imdb_id)] if imdb_id else [])
    ids.append(("type", ctype))
    if key:
        ids.append(("access_key", key))

    cfg_map = dict(cfg)
    params: list[tuple[str, str]] = []
    tmdb_key = (cfg_map.get("tmdb_key") or "").strip()
    if tmdb_key:
        params.append(("tmdb_key", tmdb_key))
    delivery = (cfg_map.get("backdrop_delivery") or "").strip().lower()
    if delivery:
        params.append(("delivery", delivery))
    resolution = (cfg_map.get("backdrop_resolution") or "").strip().lower()
    if resolution and resolution != "original":
        params.append(("resolution", resolution))
    art = (cfg_map.get("art") or cfg_map.get("landscape_art") or "").strip().lower()
    if art and art != "textless":
        params.append(("art", art))
    lang = (cfg_map.get("lang") or cfg_map.get("logo_language") or "").strip()
    if lang:
        params.append(("lang", lang))
    for src_key in (
        "source",
        "landscape_art_source",
        "landscape_art_source_movie",
        "landscape_art_source_tv",
        "landscape_art_source_anime",
    ):
        src_val = (cfg_map.get(src_key) or "").strip().lower()
        if src_val and src_val != "tmdb":
            params.append((src_key, src_val))
    pick = (cfg_map.get("pick") or cfg_map.get("landscape_poster_pick") or "").strip().lower()
    if pick == "random":
        params.append(("pick", "random"))
    apa = (cfg_map.get("anime_provider_art") or cfg_map.get("landscape_anime_provider_art") or "").strip().lower()
    if apa == "kitsu":
        params.append(("anime_provider_art", "kitsu"))

    return f"{base}/backdrop?{urlencode(ids + params, safe=':,')}"


_LIST_VERSION_PARAM = "rv"
# How long a client may hold a trending catalog's response.
_CATALOG_MAX_AGE = 600


def _list_version(rankings: dict[str, int]) -> str:
    """A short id of a trending list's order: changes whenever a rank does."""
    order = "|".join(sorted(rankings, key=rankings.get))
    return hashlib.sha256(order.encode()).hexdigest()[:10]


# How long a trending catalog waits on an AniList row's TMDB backdrop.  An
# unmapped title goes through the resolver (AniList, then TMDB, each allowed
# 15 s), and a catalog row that never needed the network before must not hang
# a client on a slow AniList: past this the row keeps its AniList banner and
# the lookup finishes in the background, cached for the next request.
_ANIME_BACKDROP_WAIT = 4.0


async def _anime_trending_backdrop(
    client: httpx.AsyncClient, entry_id: str, kind: str, sem: asyncio.Semaphore,
) -> str | None:
    """The TMDB backdrop of an AniList trending row's title, or None.

    Preferred over the row's AniList banner: that is a ~4.7:1 strip, which a
    hero (tall on a phone, 16:9 on a TV) has to zoom far into.  A later season
    maps to its parent show, so this is the show's backdrop rather than the
    season's, as AIOMetadata's anime metas give.  An entry the mapping lacks
    goes through the same resolver its poster renders use, which caches."""
    raw = entry_id.split(":", 1)[1]
    if not (raw.isascii() and raw.isdigit()):
        return None
    anilist_id = int(raw)
    mapped = anime_ids.lookup("anilist", anilist_id, kind)
    async with sem:
        try:
            if not anime_resolve._usable(mapped, kind):
                mapped = await anime_resolve.resolve(
                    client, "anilist", anilist_id, kind, _cfg.SERVER_TMDB_KEY)
            if not (mapped and mapped.tmdb_id):
                return None
            (_g, _t, _l, _y, _n, _p, backdrop_path, _d) = await _coalesced_fetch_poster_metadata(
                client, mapped.tmdb_id, _cfg.SERVER_TMDB_KEY, kind, _cfg.DEFAULT_LOGO_LANGUAGE,
            )
        except Exception as exc:
            logger.warning(f"Trending catalog: no TMDB backdrop for {entry_id}: {exc}")
            return None
    return backdrop_path or None


async def _trending_catalog_meta(
    client: httpx.AsyncClient, entry_id: str, ctype: str, endpoint: str,
    details: dict, sem: asyncio.Semaphore,
    poster_cfg: "tuple[str, list, str | None] | None" = None,
    version: str | None = None,
    landscape: bool = False,
) -> dict:
    """One catalog item.  An IMDb id where we have one, since every client and
    metadata addon understands it; otherwise the namespaced TMDB id.  An
    AniList row is its Kitsu entry ("kitsu:<id>"), as AIOMetadata's own anime
    catalogs hand out: stream addons and Nuvio's watch history know Kitsu ids
    and not AniList's, and a film's id is the one streams are asked for.  Each
    season keeps its own entry, which an IMDb id would fold into the show.
    "anilist:<id>" stays where the mapping has no Kitsu id.

    *poster_cfg* is (base, settings, access key) when the addon URL carried
    poster settings: the item's poster, and its landscape poster, are then
    Posters+ renders of it.

    *landscape* is a row the visitor asked for in landscape (the "sh-"
    segment): its poster is then 16:9 art and says so in posterShape, since a
    client lays a row out by its items' shape and most never read
    landscapePoster.  That is the landscape render where there are poster
    settings, else the title's backdrop; a title with no backdrop keeps its
    portrait poster, still marked as one, rather than have it cropped.

    Every item carries the title's backdrop as "background", whatever the
    row's shape: a client's hero or featured slot draws it full width, and
    with none falls back to the 2:3 poster (Nuvio's hero zoomed a Posters+
    portrait, rank ribbon and all, across the screen).  The landscape render
    is no stand-in, since a hero draws its own title over the art."""
    detail = details.get(entry_id) or {}
    # AniList's rows are "anilist:<id>"; everything else (an anime list from a
    # custom source too) is a TMDB id of the list's kind.
    by_anilist = entry_id.startswith("anilist:")
    kind = trending_kind(endpoint)
    use_backdrop_url = (
        poster_cfg is not None
        and _addon_uses_backdrop(poster_cfg[1])
        and not (by_anilist and not _cfg.ANIME_SOURCES_ENABLED)
    )
    if by_anilist and _cfg.SERVER_TMDB_KEY and not use_backdrop_url:
        lookup = _spawn_background(_anime_trending_backdrop(client, entry_id, kind, sem))
        try:
            tmdb_backdrop = await asyncio.wait_for(asyncio.shield(lookup), _ANIME_BACKDROP_WAIT)
        except asyncio.TimeoutError:
            tmdb_backdrop = None
        if tmdb_backdrop:
            detail = {**detail, "backdrop": tmdb_backdrop}
    want_backdrop = not use_backdrop_url and not detail.get("backdrop")
    if (not by_anilist and _cfg.SERVER_TMDB_KEY
            and (want_backdrop or (not (detail.get("name") and detail.get("poster"))
                                   and (poster_cfg is None or not detail.get("name"))))):
        # A snapshot written before details were stored (or a source whose
        # rows carry no title, or no art, as MDBList's) has only ids.
        # Replacing it early would move ranks under posters already cached, so
        # fill the gaps from the TMDB metadata the poster renders cache anyway.
        async with sem:
            try:
                (_g, _t, _l, year, title, poster_path, backdrop_path, _d) = await _coalesced_fetch_poster_metadata(
                    client, entry_id, _cfg.SERVER_TMDB_KEY, kind, _cfg.DEFAULT_LOGO_LANGUAGE,
                )
                # Gaps only: what the list's own row says stays.
                detail = {**{k: v for k, v in {
                    "name": title, "year": year, "poster": poster_path, "backdrop": backdrop_path,
                }.items() if v}, **detail}
            except Exception as exc:
                logger.warning(f"Trending catalog: no TMDB details for {endpoint} {entry_id}: {exc}")
    imdb_id = None
    if by_anilist:
        anilist_id = entry_id.split(":", 1)[1]
        kitsu_id = (anime_ids.kitsu_for_anilist(int(anilist_id))
                    if anilist_id.isascii() and anilist_id.isdigit() else None)
        meta_id = f"kitsu:{kitsu_id}" if kitsu_id else entry_id
    else:
        imdb_id = detail.get("imdb_id")
        if not imdb_id and _cfg.SERVER_TMDB_KEY:
            async with sem:
                try:
                    imdb_id = await resolve_tmdb_to_imdb(client, entry_id, kind, _cfg.SERVER_TMDB_KEY)
                except IdResolveError:
                    imdb_id = None
        meta_id = imdb_id or f"tmdb:{entry_id}"
    landscape_url = None
    if poster_cfg is not None:
        base, settings, key = poster_cfg
        poster = _addon_poster_url(base, settings, key, endpoint, ctype, entry_id, imdb_id,
                                   version=version)
        # The same settings drawn 16:9, for clients that lay a row out in
        # landscape (Nuvio reads it from here, as AIOMetadata supplies it).
        landscape_url = _addon_poster_url(
            base, settings, key, endpoint, ctype, entry_id, imdb_id, shape="landscape",
            version=version,
        )
    else:
        poster = detail.get("poster")
        if poster and poster.startswith("/"):
            poster = _TMDB_POSTER_BASE + poster
    shape = "poster"
    backdrop = detail.get("backdrop")
    if use_backdrop_url:
        base, settings, key = poster_cfg
        background = _addon_backdrop_url(base, settings, key, ctype, entry_id, imdb_id)
    else:
        background = (_TMDB_BACKGROUND_BASE + backdrop if backdrop and backdrop.startswith("/")
                      else backdrop)
    if landscape:
        art = landscape_url or (_TMDB_BACKDROP_BASE + backdrop
                                if backdrop and backdrop.startswith("/") else backdrop)
        if art:
            poster, shape = art, "landscape"
    meta = {
        "id": meta_id,
        "type": ctype,
        "name": detail.get("name") or meta_id,
        "poster": poster,
        "landscapePoster": landscape_url,
        "background": background,
        "posterShape": shape,
        "releaseInfo": detail.get("year"),
    }
    return {k: v for k, v in meta.items() if v}


# The sash order the configurator's "Trending only" writes into an addon's
# settings (TRENDING_ONLY_PRIORITY in configurator.html).
_TRENDING_ONLY_PRIORITY = "trending,trending_broad"


def _trending_only_landscape(settings: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Settings whose sash order is "Trending only" with the landscape order
    made the same.  Addons installed before the configurator set both carry
    the visitor's own landscape_sash_priority, which a landscape render reads
    first, so their landscape posters showed some other sash or none."""
    if dict(settings).get("sash_priority") != _TRENDING_ONLY_PRIORITY:
        return settings
    return ([(k, v) for k, v in settings if k != "landscape_sash_priority"]
            + [("landscape_sash_priority", _TRENDING_ONLY_PRIORITY)])


async def _trending_catalog(
    key: str | None, ctype: str, cid: str, extra: str | None,
    poster_cfg: "tuple[str, list, str | None] | None" = None,
    lists: "trending_lists.TrendingLists | None" = None,
    landscape_catalogs: "frozenset[str]" = frozenset(),
) -> JSONResponse:
    spec = _resolve_trending_catalog(cid, ctype)
    if spec is None:
        raise HTTPException(status_code=404, detail="Unknown catalog")
    endpoint, source = spec
    extras = dict(parse_qsl(extra or "", keep_blank_values=True))
    try:
        skip = max(0, int(extras.get("skip") or 0))
    except ValueError:
        skip = 0

    landscape = endpoint in landscape_catalogs or f"{endpoint}:{source}" in landscape_catalogs
    # This catalog's own list: its source, ranked as the posters in it are.
    lists = (lists or trending_lists.default()).for_catalog(endpoint, source)
    if poster_cfg is not None:
        base, settings, poster_key = poster_cfg
        settings = [(k, v) for k, v in settings if k != trending_lists.PARAM]
        settings = _trending_only_landscape(settings)
        if lists.token():
            settings.append((trending_lists.PARAM, lists.token()))
        poster_cfg = (base, settings, poster_key)
    entry = await ensure_trending_snapshot(_HTTP_CLIENT, _cfg.SERVER_TMDB_KEY, endpoint, lists)
    if entry is None:
        # Nothing to rank against right now; ask to be retried soon.
        return JSONResponse({"metas": []}, headers={**_ADDON_HEADERS, "Cache-Control": "public, max-age=300"})
    rankings, expires_at = entry

    # The whole ranked list at skip=0: a metadata addon caches what one request
    # returns, so every page it cuts from that comes from one snapshot.  Rank N
    # is item N, matching the label on its poster.
    limit = max(_cfg.TRENDING_FETCH_COUNT, _cfg.TRENDING_BROAD_FETCH_COUNT)
    ordered = [entry_id for entry_id, _rank in sorted(rankings.items(), key=lambda kv: kv[1])][:limit]
    ordered = ordered[skip:]
    details = get_cached_trending_details(lists.key(endpoint))
    # Every poster URL names the list it was cut from (see _addon_poster_url).
    version = _list_version(rankings)
    sem = asyncio.Semaphore(8)
    metas = await asyncio.gather(*(
        _trending_catalog_meta(_HTTP_CLIENT, entry_id, ctype, endpoint, details, sem, poster_cfg,
                               version, landscape=landscape)
        for entry_id in ordered
    ))
    # Two AniList entries can map to one Kitsu entry; a client keys a row's
    # items by id, so the later one keeps its AniList id rather than being
    # dropped, which would put item N out of step with rank N.
    seen: set[str] = set()
    for entry_id, meta in zip(ordered, metas):
        if meta["id"] in seen and entry_id.startswith("anilist:"):
            meta["id"] = entry_id
        seen.add(meta["id"])
    # Cached no longer than the snapshot, like the posters that print its ranks,
    # and not long either way: a list can be rebuilt before it expires (an
    # anime list or the id mapping moving a title onto it), and a client
    # holding the old row would fetch its posters with the new ranks.
    max_age = max(0, min(int(expires_at - time.time()), _CATALOG_MAX_AGE))
    return JSONResponse(
        {"metas": list(metas)},
        headers={**_ADDON_HEADERS, "Cache-Control": f"public, max-age={max_age}"},
    )


# The visitor's pick of lists rides in its own "tl-<trending_list>" segment
# (see trending_lists), apart from the poster settings: a metadata addon
# that draws the posters itself is sent no "cfg-" segment, and its rows must
# still be the lists the visitor picked.
_ADDON_LISTS_PREFIX = "tl-"

# The catalogs whose rows are landscape ride in an "sh-" segment of their own,
# written like trending_list: "sh-m:tmdb.imdb,t:tmdb" is the Movies catalogs
# from TMDB and IMDb and the Series one from TMDB.  A bare letter is every
# catalog of that list ("sh-mt").  Kept apart from the other segments so the
# choice reaches a metadata addon sent neither poster settings nor lists.  What
# it doesn't know is ignored, so an old URL never breaks.
_ADDON_SHAPE_PREFIX = "sh-"
_ADDON_SHAPE_LETTERS = {"m": "movie", "t": "tv", "a": "anime", "f": "anime_movie"}


def _addon_landscape_catalogs(segment: "str | None") -> "frozenset[str]":
    """The catalogs an "sh-" segment names as landscape: "<list>" for every
    catalog of a list, "<list>:<source>" for one."""
    if not segment:
        return frozenset()
    out = set()
    for part in segment[len(_ADDON_SHAPE_PREFIX):].lower()[:1200].split(","):
        letters, sep, sources = part.strip().partition(":")
        if not sep:
            out.update(_ADDON_SHAPE_LETTERS[ch] for ch in letters if ch in _ADDON_SHAPE_LETTERS)
        elif letters in _ADDON_SHAPE_LETTERS:
            endpoint = _ADDON_SHAPE_LETTERS[letters]
            out.update(f"{endpoint}:{s.strip()}" for s in sources.split(".") if s.strip())
    return frozenset(out)


@app.get("/trending/{rest:path}")
async def trending_addon(rest: str, request: Request):
    """Every addon path: an optional access key segment, an optional "tl-"
    lists segment, an optional "sh-" landscape segment and an optional "cfg-"
    settings segment, then manifest.json
    or catalog/<type>/<id>[/<extra>].json.  Parsed by hand because any
    leading segment may be absent."""
    segs = rest.split("/")
    if segs[-1] == "manifest.json":
        prefix, tail = segs[:-1], None
    elif "catalog" in segs[:4]:
        at = segs.index("catalog")
        prefix, tail = segs[:at], segs[at + 1:]
    else:
        raise HTTPException(status_code=404, detail="Not Found")

    key = cfg_seg = lists_seg = shape_seg = None
    for seg in prefix:
        if seg.startswith(_ADDON_CFG_PREFIX) and cfg_seg is None:
            cfg_seg = seg
        elif seg.startswith(_ADDON_LISTS_PREFIX) and lists_seg is None:
            lists_seg = seg
        elif seg.startswith(_ADDON_SHAPE_PREFIX) and shape_seg is None:
            shape_seg = seg
        elif key is None and seg and not seg.startswith(
                (_ADDON_CFG_PREFIX, _ADDON_LISTS_PREFIX, _ADDON_SHAPE_PREFIX)):
            key = seg
        else:
            raise HTTPException(status_code=404, detail="Not Found")
    _trending_addon_guard(key)

    settings = _decode_addon_cfg(cfg_seg) if cfg_seg is not None else None
    # The lists segment, else a trending_list among the poster settings.
    lists = trending_lists.parse(
        lists_seg[len(_ADDON_LISTS_PREFIX):] if lists_seg is not None
        else dict(settings or []).get(trending_lists.PARAM))

    if tail is None:
        response = JSONResponse(_trending_addon_manifest(_public_base(request), lists), headers=_ADDON_HEADERS)
        if not _cfg.PUBLIC_URL:
            response.headers["Vary"] = _FORWARDED_VARY
        return response

    if len(tail) == 2 and tail[1].endswith(".json"):
        ctype, cid, extra = tail[0], tail[1][:-5], None
    elif len(tail) == 3 and tail[2].endswith(".json"):
        ctype, cid, extra = tail[0], tail[1], tail[2][:-5]
    else:
        raise HTTPException(status_code=404, detail="Not Found")

    poster_cfg = None
    if settings is not None:
        # The posters rank on the list the row was cut from, whatever the
        # settings said (see _trending_catalog).
        poster_cfg = (_public_base(request), settings, key)
    response = await _trending_catalog(key, ctype, cid, extra, poster_cfg, lists,
                                       _addon_landscape_catalogs(shape_seg))
    if poster_cfg is not None and not _cfg.PUBLIC_URL:
        response.headers["Vary"] = _FORWARDED_VARY
    return response


@app.get("/trending-top10")
async def trending_top10(access_key: str = ""):
    """The trending Configure dialog's Streaming Top 10 picker: each country's services and the
    lists each can be a catalog of.  Apart from /server-caps, as it is read
    only when the picker opens."""
    if not _configurator_key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    if _HTTP_CLIENT is not None:
        await top10_charts.refresh_availability(_HTTP_CLIENT)
    menu = top10_charts.caps()
    if menu is None:
        raise HTTPException(status_code=404, detail="Streaming Top 10 is off on this instance")
    return JSONResponse(menu, headers={"Cache-Control": "public, max-age=3600"})


@app.get("/server-caps")
async def server_caps(request: Request, access_key: str = ""):
    if not _configurator_key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    next_refresh_hours = None
    _now = time.time()
    _next_fetch = next_trending_fetch_at(_now)
    if _next_fetch is not None:
        next_refresh_hours = round((_next_fetch - _now) / 3600, 1)

    return {
        "access_key_required":   bool(_cfg.ACCESS_KEY),
        "public_share_origin":   _cfg.PUBLIC_SHARE_ORIGIN,
        # Behind the operator's own login the page is handed the key rather
        # than carrying it in its URL (CONFIGURATOR_EXTERNAL_AUTH).
        **({"access_key": _cfg.ACCESS_KEY}
           if _cfg.CONFIGURATOR_EXTERNAL_AUTH and _cfg.ACCESS_KEY else {}),
        # Operator opt-in, and only when there is a dashboard to link to.
        "admin_link":            _cfg.SHOW_ADMIN_LINK and _admin.enabled(),
        "tmdb_key_set":          bool(_cfg.SERVER_TMDB_KEY),
        "mdblist_key_set":       bool(_cfg.SERVER_MDBLIST_KEYS),
        "mdblist_key_count":     len(_cfg.SERVER_MDBLIST_KEYS),
        "aiostreams_configured": bool(_cfg.AIOSTREAMS_URL and _cfg.AIOSTREAMS_AUTH),
        "quality_source":        active_quality_source(),
        "quality_configured":    quality_source_configured(),
        "trending_fetch_count":  _cfg.TRENDING_FETCH_COUNT,
        "trending_fetch_time":   _cfg.TRENDING_FETCH_TIME,
        "trending_fetch_timezone": _cfg.TRENDING_FETCH_TIMEZONE,
        "trending_next_refresh_hours": next_refresh_hours,
        "trending_catalogs_enabled": _cfg.TRENDING_CATALOGS_ENABLED,
        # The lists a visitor may pick from (trending_list=, the trending Configure dialog).
        "trending_lists":        trending_lists.caps(),
        "watchlist":             watchlist.status(),
        # Lets the configurator leave out any parameter already at its default.
        # A generated URL was running ~1500 characters, most of it restating
        # defaults, against metadata clients that truncate at 2000.
        "param_defaults":        _render_param_defaults(),
        "param_defaults_landscape": _render_param_defaults("landscape"),
        "never_omitted_params":  sorted(_NEVER_OMITTED_PARAMS),
        # Short spellings of the settings for generated URLs (param_aliases).
        "param_aliases":         param_aliases.ALIASES,
        "weight_source_aliases": param_aliases.WEIGHT_SOURCES,
        # Which settings also take a landscape_-prefixed per-shape value, and
        # which of those a landscape render never reads from the plain name.
        "landscape_split_params": [*_LANDSCAPE_SPLIT_PARAMS, *_LANDSCAPE_OWN_PARAMS],
        "landscape_own_params":   list(_LANDSCAPE_OWN_PARAMS),
        "sash_priority_default": list(_cfg.SASH_PRIORITY),
        "sash_priority_diff_seed": _SASH_DIFF_SEED,
        # Older seeds' orders, so the configurator imports a URL saved with
        # one the way the server reads it.
        "sash_priority_diff_bases": {k: list(v) for k, v in _SASH_DIFF_BASES.items()},
        "imdb_dataset_enabled":  imdb_dataset.is_enabled(),
        "imdb_dataset_titles":   imdb_dataset.row_count(),
        # Offered beside the built-in sources in the weights and rating badges.
        "custom_rating_sources": [{"id": k, "name": v["name"]} for k, v in _cfg.CUSTOM_RATING_SOURCES.items()],
        # Largest resolution= / landscape_resolution= the configurator may offer;
        # at the default canvas width each control stays hidden.
        "max_poster_resolution":    max(_cfg.MAX_POSTER_RESOLUTION, _cfg.POSTER_WIDTH),
        "max_landscape_resolution": max(_cfg.MAX_LANDSCAPE_RESOLUTION, _cfg.LANDSCAPE_WIDTH),
        "backdrop_mode":            _cfg.BACKDROP_MODE,
        "max_backdrop_resolution":  _cfg.MAX_BACKDROP_RESOLUTION,
        "preview_at_resolution": bool(_cfg.PREVIEW_AT_RESOLUTION),
        "fanart_posters":        bool(_cfg.FANART_POSTERS and _cfg.FANART_API_KEY),
        "tvdb_posters":          tvdb.poster_source_enabled(),
        "cinemeta_posters":      bool(_cfg.CINEMETA_ENABLED),
        "random_posters":        bool(_cfg.RANDOM_POSTERS),
        # Requests by AniList/Kitsu/MAL id, for Anime Provider Source.
        "anime_sources":         bool(_cfg.ANIME_SOURCES_ENABLED),
        # The preview's "edit this title's artwork" shortcut into the dashboard.
        # Off unless the operator turns it on: on a public instance it would
        # only point visitors at a login they can't pass.
        "artwork_edit_link":     _admin.enabled() and _artwork_edit_link_on(),
        # The preview's Report button (REPORTS_ENABLED), hidden while the
        # per-address limits can't tell visitors apart.
        "reports":               _reports_open(request),
        "report_categories":     reports.CATEGORIES,
        # The operator's own presets, shown beside the shipped ones.
        "operator_presets":      presets.public_list(),
        # The operator's own label fonts (dashboard Fonts), for the Font list.
        "custom_fonts":          custom_fonts.public_list(),
    }


def _reports_open(request: Request) -> bool:
    """Whether this request may file reports.  Records how its address came
    through the proxy, which the dashboard reports on."""
    if not (_cfg.REPORTS_ENABLED and _admin.enabled()):
        return False
    state = reports.forwarding_state(request.client.host if request.client else None, request.headers)
    reports.note_forwarding(state)
    return state != "untrusted"


_REPORT_MAX_BODY = 16_384


@app.post("/report")
async def report_poster(request: Request, access_key: str = ""):
    """A user's report on the poster in their live preview.  Body: {media_type,
    tmdb_id, imdb_id, title, category, note, url}; url is the preview's poster
    URL, kept without any key so the operator can see what they saw."""
    if not (_cfg.REPORTS_ENABLED and _admin.enabled()):
        raise HTTPException(status_code=404, detail="Reports are off on this instance")
    if not _configurator_key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    if not _reports_open(request):
        raise HTTPException(status_code=503, detail="Reports are paused on this instance")
    # application/json only: another site can make a visitor's browser send
    # a text/plain or form POST without asking, but not a JSON one (that
    # needs a CORS preflight, which this server never grants).
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="Body must be application/json")
    # Counted as it arrives: a chunked body has no Content-Length to check.
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > _REPORT_MAX_BODY:
            raise HTTPException(status_code=413, detail="Report too large")
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Body must be JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    text = lambda k: str(body.get(k) or "")[:reports.MAX_PARAMS]
    try:
        reports.submit(
            reporter=reports.reporter_id(request.client.host if request.client else None),
            media_type=text("media_type"), tmdb_id=text("tmdb_id"), imdb_id=text("imdb_id"),
            title=text("title"), category=text("category"), note=text("note"),
            params=reports.clean_params(text("url")),
        )
    except reports.ReportError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message)
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Configurator HTML
# ---------------------------------------------------------------------------

_configurator_html: str | None = None
# Strong ETag for the configurator HTML — short hash of its bytes so the
# browser can revalidate cheaply.  Without this, browsers heuristically
# cache the page and keep serving stale HTML after a container rebuild,
# which is what made sliders / dropdowns drift out of sync with the new
# defaults until a manual Reset.
_configurator_etag: str | None = None
# "3": photoreal genre fallback backgrounds now render at the poster canvas size
#      rather than their native 1024x1536, so previously cached oversized
#      composites must be re-rendered.
# "4": the tinted vignette no longer frosts posters with confirmed burned-in
#      text, so composites cached with a blurred-over title must be re-rendered.
# "5": mode 6 adds a tier-coloured bookmark at the poster top-left corner.
# "6": the mode 6 bookmark is redrawn with rounded tips and a curved inner edge,
#      so composites cached with the old hard-edged triangle look stale.
# "7": landscape layout retuned — shallower band, larger shadowed info pill,
#      logo no longer capped by the band, wide logos preferred — so every
#      landscape composite cached before it is the old layout.
# "8": the diagonal sash is drawn straight onto the corner instead of as a
#      rotated strip, and the frost/notch blurs upscale bilinearly — sub-pixel
#      differences only, but bumped so clients pick up the faster renderer.
# "9": the sash is drawn by Skia at 1x and the frosted notch at 1x — label
#      glyphs are anti-aliased differently, so cached composites are re-drawn.
# "10": black logos on a dark background are lightened per pixel (accents
#      kept) instead of flattened to white, and landscape logos get it too.
_RENDER_CACHE_VERSION = "10"


# Targeted invalidation, for drawing changes that only some posters show.
#
# Bumping _RENDER_CACHE_VERSION re-renders every composite on the instance,
# which on a public one is a lot of work to redo for a change that most
# posters don't show.  A revision here names the posters it changes instead:
#   applies(cfg)      — the settings it touches.  Checked on every cache hit
#                       with nothing but the parsed config, so a request no
#                       revision applies to pays nothing extra.
#   stale(cfg, facts) — whether a poster cached before the revision drew
#                       something it changes.  *facts* is what the render
#                       recorded about itself (_render_facts); None for a
#                       composite cached before facts were recorded, which
#                       the revision decides about on its own terms.
# A composite cached at an older revision that both say yes to is treated as a
# miss and re-rendered; everything else keeps its entry.  Each composite stores
# the revision it was made at, so it is only ever checked against revisions
# newer than itself.  A revision that needs a fact nobody records yet has to
# add it to _render_facts too — every poster cached before then reads as not
# having it.
#
# Use _RENDER_CACHE_VERSION for a change that alters every poster; add a
# revision here when it can say which ones.  Revisions are append-only: rev
# numbers are compared, so never renumber or remove one.
@dataclass(frozen=True)
class _RenderRevision:
    rev: int
    applies: Callable[["RequestConfig"], bool]
    stale: Callable[["RequestConfig", "dict | None"], bool]


def _score_unrated(facts: "dict | None") -> bool:
    """The poster was drawn with no score to show, and the rating not hidden."""
    return (facts is not None
            and not facts.get("rating_hidden")
            and "score" in facts and facts["score"] in ("N/A", None))


_RENDER_REVISIONS: "tuple[_RenderRevision, ...]" = (
    # 1: Clean mode shows the bare genre instead of "★ N/A", and Minimalist's
    #    Year mode draws its rating separator black instead of leaving a gap.
    #    Only unrated posters change.  Composites from before facts were
    #    recorded are kept: they can't say whether they were unrated, and
    #    re-rendering every Clean and Minimalist poster to find out costs more
    #    than letting the few unrated ones age out with the composite TTL.
    _RenderRevision(
        rev=1,
        applies=lambda cfg: cfg.shape != "landscape" and not cfg.hide_rating and (
            cfg.rating_display_mode == 2
            or (cfg.rating_display_mode == 3 and cfg.minimalist_append_mode == 0)
        ),
        stale=lambda cfg, facts: _score_unrated(facts),
    ),
    # 3: Overlays on canvases above 500 wide are floored in 500-wide units and
    #    scaled up (pxscale) instead of rounding at their own size, so a large
    #    poster is the 500 one enlarged.  500-wide composites are unchanged
    #    (verified pixel-identical); every larger one re-renders.  (2 was a
    #    frosted-notch revision that turned out not to change anything and was
    #    folded into this one; it is skipped so composites stamped 2 re-render.)
    _RenderRevision(
        rev=3,
        applies=lambda cfg: cfg.poster_width != _cfg.POSTER_WIDTH,
        stale=lambda cfg, facts: True,
    ),
    # 4: Black / silver / gold notches honour sash_badge_pos (side chip, auto)
    #    like the frosted one.  Only a URL naming a position for those styles
    #    changes, and the configurator never wrote one, so this is rarely hit.
    _RenderRevision(
        rev=4,
        applies=lambda cfg: (cfg.sash_mode == "notch" and cfg.sash_badge_style != "frosted"
                             and cfg.sash_badge_pos != "center"),
        stale=lambda cfg, facts: True,
    ),
    # 5: Rating badges redrawn round (IMDb, TMDB, MyAnimeList, AniList, Kitsu,
    #    Roger Ebert's thumbs-up) or as rounded squares (Letterboxd).  Only
    #    posters asking for badges drew any.
    _RenderRevision(
        rev=5,
        applies=lambda cfg: bool(cfg.rating_badges) and cfg.shape != "landscape",
        stale=lambda cfg, facts: True,
    ),
    # 6: Letterboxd's and Trakt's badges are round too.
    _RenderRevision(
        rev=6,
        applies=lambda cfg: cfg.shape != "landscape" and bool(
            {"letterboxd", "trakt"} & set(cfg.rating_badges.split(","))),
        stale=lambda cfg, facts: True,
    ),
    # 7: AniList and Kitsu scores for every anime title (_fill_anime_scores),
    #    and MyAnimeList badges to one decimal.  Only posters that show or
    #    weight one of them can differ.
    _RenderRevision(
        rev=7,
        applies=lambda cfg: cfg.shape != "landscape" and bool(
            _anime_sources_wanted(cfg, (cfg.movie_weights, cfg.tv_weights,
                                        cfg.anime_movie_weights, cfg.anime_tv_weights))
            or "myanimelist" in cfg.rating_badges.split(",")),
        stale=lambda cfg, facts: True,
    ),    # 8: The Bar puts rating badges after its year and genre again, in the
    #    room those leave, instead of spreading them across the whole bar.
    _RenderRevision(
        rev=8,
        applies=lambda cfg: (cfg.shape != "landscape" and cfg.rating_display_mode == 4
                             and bool(cfg.rating_badges)),
        stale=lambda cfg, facts: True,
    ),    # 9: ...with no "·" before the first badge, which already reads as one.
    _RenderRevision(
        rev=9,
        applies=lambda cfg: (cfg.shape != "landscape" and cfg.rating_display_mode == 4
                             and bool(cfg.rating_badges)),
        stale=lambda cfg, facts: True,
    ),    # 10: A little more room between each rating badge and its score.
    _RenderRevision(
        rev=10,
        applies=lambda cfg: cfg.shape != "landscape" and bool(cfg.rating_badges),
        stale=lambda cfg, facts: True,
    ),    # 11: Badges alone on the Bar are spread evenly across it.
    _RenderRevision(
        rev=11,
        applies=lambda cfg: (cfg.shape != "landscape" and cfg.rating_display_mode == 4
                             and bool(cfg.rating_badges)),
        stale=lambda cfg, facts: True,
    ),    # 12: Mono badges lose the lettered tomato's stray "™".
    _RenderRevision(
        rev=12,
        applies=lambda cfg: (cfg.shape != "landscape" and bool(cfg.rating_badges)
                             and cfg.rating_badge_style == "mono"),
        stale=lambda cfg, facts: True,
    ),    # 13: Clean sets its first badge a little closer to the genre.
    _RenderRevision(
        rev=13,
        applies=lambda cfg: (cfg.shape != "landscape" and cfg.rating_display_mode == 2
                             and bool(cfg.rating_badges)),
        stale=lambda cfg, facts: True,
    ),    # 14: The Posters+ badge's "+" centred on the P instead of raised.
    _RenderRevision(
        rev=14,
        applies=lambda cfg: cfg.shape != "landscape" and "pplus" in cfg.rating_badges.split(","),
        stale=lambda cfg, facts: True,
    ),    # 15: The Posters+ badge is the P alone.
    _RenderRevision(
        rev=15,
        applies=lambda cfg: cfg.shape != "landscape" and "pplus" in cfg.rating_badges.split(","),
        stale=lambda cfg, facts: True,
    ),    # 16: The cinema badge is a disc (home date, popcorn or clapper) in
    #    place of the coloured popcorn.
    _RenderRevision(
        rev=16,
        applies=lambda cfg: any("cinema" in g.slots for g in graphic_badges.cfg_groups(cfg)),
        stale=lambda cfg, facts: True,
    ),
    # 17: Hebrew labels, drawn in Rubik and right to left.  Before the
    #     language file, a Hebrew poster drew its labels in English.
    _RenderRevision(
        rev=17,
        applies=lambda cfg: cfg.logo_language.split("-", 1)[0] == "he",
        stale=lambda cfg, facts: True,
    ),
    # 18: Graphic badges under a trending number or ribbon sit a fixed gap
    #     below it on every poster, and frosted quality chips and cinema discs
    #     take the frosted notch's opacity.  Badges elsewhere only move where
    #     a group slid past something, which a rank mark is by far the most
    #     common case of, so only these re-render.
    _RenderRevision(
        rev=18,
        applies=lambda cfg: cfg.shape != "landscape" and cfg.badge_display_mode == 7 and (
            cfg.trending_style != "sash"
            or graphic_badges.wants_frost(cfg.badge_quality_style)
            or graphic_badges.wants_frost(cfg.badge_cinema_style)),
        stale=lambda cfg, facts: True,
    ),
    # 19: Landscape fetches the AniList and Kitsu scores its rating badges
    #     show (_fill_anime_scores).  It used to decide by portrait's rating
    #     mode, which a landscape URL never sends, so those badges were left
    #     off every anime landscape not requested by that site's own id.
    _RenderRevision(
        rev=19,
        applies=lambda cfg: (cfg.shape == "landscape" and _shows_rating_badges(cfg)
                             and bool(set(cfg.rating_badges.split(",")) & set(_ANIME_FILL_SOURCES))),
        stale=lambda cfg, facts: True,
    ),
    # 22: Network and studio logos are sized by their ink as well as their
    #     shape, in a box a little taller than the row that shrinks for a heavy
    #     logo, and a solid logo's lettering is cut out by contrast with its
    #     own colour (an orange or yellow block was faded or lost its
    #     lettering; a part reaching the logo's edge, Fox Kids' X, was cut as
    #     if it were; a multicolour block, SBT's wheel, lost its dark hues and
    #     kept half its lettering; an emblem over a wordmark, Toei's cat, was
    #     never cut at all; Fox Kids takes FOX's logo and HBO its black one;
    #     more studios on the list, picked in the list's order), so every
    #     poster with a network or studio slot re-renders.  (20 to 28 were this
    #     change's earlier tunings; skipped so composites stamped with them
    #     re-render.)
    _RenderRevision(
        rev=29,
        applies=lambda cfg: ((cfg.badge_display_mode == 7 if cfg.shape != "landscape"
                              else cfg.landscape_graphic_badges)
                             and any(slot in ("network", "studio")
                                     for g in graphic_badges.cfg_groups(cfg) for slot in g.slots)),
        stale=lambda cfg, facts: True,
    ),
    # 30: Arabic, Persian and Urdu labels, joined and right to left (raqm),
    #     in Almarai, with Arabic or Persian digits for Arabic and Persian.
    #     Before the language files these posters drew their labels in
    #     English.  (original_labels is new, so its posters have new keys.)
    _RenderRevision(
        rev=30,
        applies=lambda cfg: cfg.logo_language.split("-", 1)[0] in ("ar", "fa", "ur"),
        stale=lambda cfg, facts: True,
    ),
    # 31: Clean, Bar and the accent bar shrink a label too wide for the
    #     poster instead of running it off the edges: a long translated genre
    #     ("Документальный ★ 79"), or the accent bar's genre, year and sash
    #     in any language.  Only those posters can have had one.
    _RenderRevision(
        rev=31,
        applies=lambda cfg: cfg.shape != "landscape" and (
            (cfg.rating_display_mode == 1 and cfg.accent_bar_append_mode in (1, 2))
            or (cfg.rating_display_mode in (2, 4)
                and cfg.logo_language.split("-", 1)[0] != "en"
                and has_language(cfg.logo_language))),
        stale=lambda cfg, facts: True,
    ),
    # 32: Arabic-script badge and sash text is centred on its line: the nudge
    #     tuned for Latin capitals had left it below the middle.  Posters in
    #     Arabic, Persian or Urdu, or that original_labels can switch to them.
    _RenderRevision(
        rev=32,
        applies=lambda cfg: (cfg.logo_language.split("-", 1)[0] in ("ar", "fa", "ur")
                             or bool({"ar", "fa", "ur"} & set(cfg.original_labels.split(",")))),
        stale=lambda cfg, facts: True,
    ),
    # 33: Landscape frosted graphic badges (quality chips, cinema disc) take
    #     the landscape badges' glass Opacity and Colour Saturation, not the
    #     portrait notch's hidden ones.
    _RenderRevision(
        rev=33,
        applies=lambda cfg: (cfg.shape == "landscape" and cfg.landscape_graphic_badges
                             and (graphic_badges.wants_frost(cfg.badge_quality_style)
                                  or graphic_badges.wants_frost(cfg.badge_cinema_style))),
        stale=lambda cfg, facts: True,
    ),
    # 34: Hide Rating on landscape's Rating Bar hides only the printed score;
    #     the bar along the bottom edge is drawn again.
    _RenderRevision(
        rev=34,
        applies=lambda cfg: (cfg.shape == "landscape" and cfg.hide_rating
                             and cfg.landscape_rating_mode == "rating_bar"),
        stale=lambda cfg, facts: True,
    ),
)
_RENDER_REVISION = max((r.rev for r in _RENDER_REVISIONS), default=0)


def _render_facts(score, render_cfg: "RequestConfig") -> dict:
    """What a render drew, as far as _RENDER_REVISIONS needs to know, stored
    with its composite.  Kept to plain JSON values."""
    return {
        "score": score if isinstance(score, (int, str)) or score is None else str(score),
        "rating_hidden": bool(render_cfg.hide_rating),
    }


def _revisions_applying(cfg: "RequestConfig") -> "list[_RenderRevision]":
    return [r for r in _RENDER_REVISIONS if r.applies(cfg)]


def _composite_is_stale(
    revisions: "list[_RenderRevision]", cfg: "RequestConfig",
    cached_rev: int, facts: "dict | None",
) -> "int | None":
    """The revision a cached composite is out of date for, or None if it is
    current."""
    for r in revisions:
        if r.rev > cached_rev and r.stale(cfg, facts):
            return r.rev
    return None

# How far ahead of TMDB's scheduled digital date an r/movieleaks post is still
# believed (see _leak_confirmed in get_poster).  Genuine early releases beat the
# published date by days; a post further ahead than this is far likelier a fake
# or a telesync than a web release.
_LEAK_LEAD_DAYS = 14
_render_assets_signature = "startup"
# path -> (size, mtime_ns, content digest), so a recompute (each sash-list
# save) only re-reads the files that were touched since.
_asset_digests: dict[str, tuple[int, int, bytes]] = {}


def _asset_file_digest(path: str) -> bytes | None:
    try:
        stat = os.stat(path)
        cached = _asset_digests.get(path)
        if cached is not None and cached[:2] == (stat.st_size, stat.st_mtime_ns):
            return cached[2]
        with open(path, "rb") as asset_file:
            content = hashlib.file_digest(asset_file, "sha256").digest()
    except OSError:
        return None
    _asset_digests[path] = (stat.st_size, stat.st_mtime_ns, content)
    return content


def _compute_render_assets_signature() -> str:
    """Busts every composite when a language file, genre background, the
    sash lists or the sash label overrides change.  By content, not mtime:
    every image build checks the repo out afresh, which restamps every file,
    so an mtime signature
    re-rendered every cached poster on each update whether or not an asset
    had changed."""
    digest = hashlib.sha256()
    roots = (
        os.path.join(BASE_DIR, "languages"),
        os.path.join(BASE_DIR, "static", "genre_bg"),
    )
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            # os.walk's order is the filesystem's; sorted, so two copies of
            # the same tree always hash the same.
            dirnames.sort()
            for filename in sorted(filenames):
                path = os.path.join(dirpath, filename)
                content = _asset_file_digest(path)
                if content is None:
                    continue
                digest.update(os.path.relpath(path, BASE_DIR).encode())
                digest.update(content)
    for override_path in (discovery.override_path(), i18n.sash_override_path()):
        try:
            with open(override_path, "rb") as override_file:
                digest.update(override_file.read())
        except OSError:
            pass
    return digest.hexdigest()[:16]


def _server_render_signature() -> str:
    global _render_assets_signature
    # The dashboard's sash-list and sash-label editors rewrite their files on
    # one worker; the others notice here and re-render under the new ones.
    # Both are checked every time (|, not or), so neither waits on the other.
    if discovery.refresh_overrides() | i18n.refresh_sash_overrides():
        _render_assets_signature = _compute_render_assets_signature()
    return "|".join((
        f"render={_RENDER_CACHE_VERSION}",
        f"format={_cfg.IMAGE_FORMAT}",
        # Include both quality knobs so a change to either busts the render
        # cache regardless of which format is currently active.
        f"jpeg={_cfg.JPEG_QUALITY}",
        f"webp={_cfg.WEBP_QUALITY}",
        f"contrast={int(_cfg.LOGO_CONTRAST_RESCUE)}",
        f"stretch={int(_cfg.LOGO_STRETCH_DISABLED)}:{_cfg.LOGO_STRETCH_FACTOR:g}",
        f"assets={_render_assets_signature}",
        # Enabling the watchlist changes what a title can render, so flipping
        # it busts composites once; membership changes are handled by targeted
        # regeneration, not the key.  Unset keeps every existing entry.
        *((f"wl={watchlist.source_mode()}",) if watchlist.is_enabled() else ()),
        # The genre order picks labels, backgrounds and fonts, so a new
        # order — the operator's, or a changed default — re-renders once.
        f"gp={_genre_order_signature()}",
    ))


def _with_mdblist_tv_horror(genre_ids: list[int], tmdb_id: str) -> list[int]:
    """A TMDB TV show's genres with Horror as MDBList has it, when MDBList has
    answered for the show; the cached guess (tmdb._tv_is_horror) otherwise.
    TMDB itself never files a show under Horror, so the 27 is only ever ours."""
    verdict = mdblist_tv_horror(tmdb_id)
    if verdict is None:
        return genre_ids
    ids = [gid for gid in genre_ids if gid != 27]
    return ids + [27] if verdict else ids


def _genre_order_signature() -> str:
    raw = ",".join(map(str, _cfg.GENRE_PRIORITY)) + "|" + ",".join(map(str, _cfg.ANIME_GENRE_PRIORITY))
    return hashlib.sha256(raw.encode()).hexdigest()[:8]


_admin_html_cache: str | None = None


def _load_admin_html() -> str:
    """admin.html, read once per process — it carries no server-side
    substitutions, so there is nothing to refresh."""
    global _admin_html_cache
    if _admin_html_cache is None:
        html_path = os.path.join(os.path.dirname(__file__), "admin.html")
        try:
            with open(html_path, "r", encoding="utf-8") as f:
                _admin_html_cache = f.read()
        except FileNotFoundError:
            return "<h1>Admin dashboard not found</h1><p>Place admin.html alongside main.py</p>"
    return _admin_html_cache



def _load_configurator_html() -> str:
    global _configurator_etag
    html_path = os.path.join(os.path.dirname(__file__), "configurator.html")
    try:
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read()

        content = content.replace("{{TRENDING_FETCH_COUNT}}", str(_cfg.TRENDING_FETCH_COUNT))
        content = content.replace("{{TRENDING_FETCH_COUNT_PLUS_ONE}}", str(_cfg.TRENDING_FETCH_COUNT + 1))
        content = content.replace("{{TRENDING_BROAD_FETCH_COUNT}}", str(_cfg.TRENDING_BROAD_FETCH_COUNT))
        content = content.replace("{{BLOCKBUSTER_TOP_N}}", str(_cfg.BLOCKBUSTER_TOP_N))

        _configurator_etag = '"' + hashlib.md5(content.encode("utf-8")).hexdigest()[:16] + '"'
        return content
    except FileNotFoundError:
        _configurator_etag = '"missing"'
        return "<h1>Configurator not found</h1><p>Place configurator.html alongside main.py</p>"


@app.get("/health")
async def health_check():
    """Lightweight liveness probe — no auth required, used by Docker healthcheck."""
    return {"status": "ok"}


@app.get("/stats")
async def stats(access_key: str = ""):
    """
    Operator diagnostics: cache row counts / sizes plus live runtime state
    (in-flight renders, background quality fetches, MDBList key cooldowns).
    Gated behind the access key when one is configured.
    """
    if not _key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    return await _build_stats()


# get_cache_stats() sums every composite's size: a scan of the whole table
# (tens of ms warm, seconds cold on a GB-sized cache).  The admin overview
# polls it every 15 s, so it runs off the loop and is reused for a while.
_CACHE_STATS_TTL = 30.0
_cache_stats_cached: "tuple[float, dict] | None" = None


async def _cache_stats_memo() -> dict:
    global _cache_stats_cached
    now = time.monotonic()
    if _cache_stats_cached is None or now - _cache_stats_cached[0] > _CACHE_STATS_TTL:
        _cache_stats_cached = (now, await _db_call(get_cache_stats))
    return _cache_stats_cached[1]


# Loop time each server key's quota was last read from MDBList's /user. The
# overview polls every 15 s; a minute keeps the figure close to live without a
# call per poll (the read is free, but still a request on the IP's burst limit).
_MDBLIST_ACCOUNT_REFRESH_SECS = 60.0
_mdblist_account_read_at: dict[str, float] = {}


async def _refresh_server_mdblist_quotas(force: bool = False) -> None:
    """Read every server key's daily usage from MDBList so it is known for keys
    this worker hasn't used since it started (see refresh_mdblist_quota_from_account)."""
    if _HTTP_CLIENT is None:
        return
    now = asyncio.get_running_loop().time()
    if _mdblist_ip_pause_remaining(now) > 0:
        return
    due = [k for k in _cfg.SERVER_MDBLIST_KEYS
           if force or now - _mdblist_account_read_at.get(k, float("-inf")) >= _MDBLIST_ACCOUNT_REFRESH_SECS]
    for k in due:
        _mdblist_account_read_at[k] = now
    if due:
        await asyncio.gather(*(refresh_mdblist_quota_from_account(_HTTP_CLIENT, k) for k in due))


async def _build_stats() -> dict:
    """The /stats payload; also the admin dashboard's overview."""
    await _refresh_server_mdblist_quotas()
    now = asyncio.get_running_loop().time()
    keys = _cfg.SERVER_MDBLIST_KEYS
    mdblist_keys = []
    for i, k in enumerate(keys):
        cd = _mdblist_key_cooldown.get(k, 0.0)
        quota = MDBLIST_QUOTA.get(k)
        mdblist_keys.append({
            "index":         i + 1,
            "active":        i == (_mdblist_active_key_idx % len(keys)),
            "cooling_down":  now < cd,
            "cooldown_secs": max(0, round(cd - now)),
            # Daily quota as last reported by MDBList; None until the key has
            # made a request this window.
            "daily_limit":     quota.limit if quota and quota.is_current() else None,
            "daily_remaining": mdblist_quota_remaining(k),
            "quota_reset_at":  quota.reset_at if quota and quota.is_current() else None,
        })

    _cache_warm_last = get_app_state(_CACHE_WARM_LAST_RUN_KEY)
    return {
        "version": _cfg.APP_VERSION,
        "cache":   await _cache_stats_memo(),
        # Surfaced here rather than only on /server-caps because a failed or
        # silently stale dataset refresh is otherwise invisible outside the
        # container logs.
        "imdb_dataset": imdb_dataset.status(),
        "anime_id_map": anime_ids.status(),
        "watchlist": watchlist.status(),
        "trending": {
            "fetch_time":     _cfg.TRENDING_FETCH_TIME or None,
            "timezone":       _cfg.TRENDING_FETCH_TIMEZONE,
            "source_movie":   bool(_cfg.TRENDING_SOURCE_MOVIE),
            "source_tv":      bool(_cfg.TRENDING_SOURCE_TV),
            "source_anime":   bool(_cfg.TRENDING_SOURCE_ANIME),
            "source_anime_movie": bool(_cfg.TRENDING_SOURCE_ANIME_MOVIE),
        },
        "cache_warm": {
            "enabled":        _cfg.CACHE_WARM_ENABLED,
            "interval_hours": _cfg.CACHE_WARM_INTERVAL_HOURS,
            "last_run":       int(float(_cache_warm_last)) if _cache_warm_last else None,
        },
        "quality": {
            "source":         active_quality_source(),
            "configured":     quality_source_configured(),
        },
        "text_detection": _cfg.TEXTLESS_TEXT_DETECTION,
        "tmdb_key_set":   bool(_cfg.SERVER_TMDB_KEY),
        "tvdb_key_set":   bool(_cfg.SERVER_TVDB_KEY),
        "runtime": {
            "renders_in_flight":        len(_render_inflight),
            # Fresh renders holding a slot vs parked waiting for one. A queue
            # that never drains means POSTER_RENDER_CONCURRENCY is too low for
            # the machine; a pool of PoolTimeouts with an empty queue means the
            # HTTP pool, not admission, is the bottleneck.
            "renders_active":           _active_poster_renders,
            "renders_queued":           _renders_queued,
            "render_slots":             _cfg.POSTER_RENDER_CONCURRENCY,
            "quality_fetches_in_flight": len(_quality_bg_inflight),
            "quality_source_backoff_secs": round(_quality_backoff_remaining(now)),
            "rating_fetches_in_flight":  len(_rating_fetch_inflight),
            "rating_backoff_titles":     len({imdb_id for imdb_id, _ in _rating_backoff}),
            "rating_backoff_entries":    len(_rating_backoff),
            # Should track the line above: a persistent gap means counters are
            # outliving their back-off entries again.
            "rating_fail_counters":      len(_rating_fail_count),
            "mdblist_keys":              mdblist_keys,
            # Seconds left on the per-IP burst pause (0 when none). Non-zero
            # here with daily_remaining still high is the burst limit, not the
            # quota — see MDBLIST_MIN_INTERVAL.
            "mdblist_burst_pause_secs":  round(_mdblist_ip_pause_remaining(now)),
            "mdblist_min_interval":      _cfg.MDBLIST_MIN_INTERVAL,
            "composite_cache_disabled":  _cfg.DISABLE_COMPOSITE_CACHE,
            "svg_logo_support":          svg_logo_supported(),
        },
    }


async def _admin_simkl_unlink() -> dict:
    """The admin dashboard's unlink: forget the SIMKL grant, then re-render
    the posters that carried the marker — the second half needs main's
    cache, so it is handed over rather than imported."""
    result = await watchlist.simkl_unlink(_HTTP_CLIENT)
    changed = result.pop("changed")
    if changed:
        await _on_watchlist_change(changed)
    return result


_admin.register(_build_stats, _load_admin_html, _admin_simkl_unlink)


# ---------------------------------------------------------------------------
# Dashboard → Artwork: the operator picks a title's poster and logo for the
# whole instance (see art_overrides).  Here rather than in admin.py because
# it needs the HTTP client, the TMDB key and the metadata fetch; the key
# check is admin.py's.  Candidates come back as paths plus thumbnail urls the
# page loads straight from the providers' CDNs, so browsing costs this server
# a few API calls and no image downloads; an image is fetched only once a
# render needs it.
# ---------------------------------------------------------------------------

_TMDB_IMG = "https://image.tmdb.org/t/p"
_ARTWORK_EDIT_LINK_KEY = "artwork_edit_link"


def _artwork_edit_link_on() -> bool:
    return get_app_state(_ARTWORK_EDIT_LINK_KEY) == "1"


def _art_media_type(value: str) -> str:
    if value not in ("movie", "tv", "series"):
        raise HTTPException(status_code=400, detail="media_type must be movie or tv")
    return art_overrides.media_kind(value)


def _art_client_and_key() -> tuple[httpx.AsyncClient, str]:
    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    if not _cfg.SERVER_TMDB_KEY:
        raise HTTPException(status_code=400, detail="The Artwork view needs the server's TMDB key")
    return _HTTP_CLIENT, _cfg.SERVER_TMDB_KEY


def _tmdb_art_item(image: dict, kind: str) -> dict:
    path = image.get("file_path") or ""
    if kind == "logos":
        thumb = f"{_TMDB_IMG}/{'original' if path.lower().endswith('.svg') else 'w300'}{path}"
    elif kind == "backdrops":
        thumb = f"{_TMDB_IMG}/w300{path}"
    else:
        thumb = f"{_TMDB_IMG}/w185{path}"
    language = image.get("iso_639_1") or None
    region = image.get("iso_3166_1") or ""
    if language and region:
        language = f"{language}-{region.lower()}"
    return {
        "path": path, "thumb": thumb, "language": language,
        "score": round(float(image.get("vote_average") or 0), 2),
        "votes": image.get("vote_count") or 0,
        "width": image.get("width"), "height": image.get("height"),
    }


def _default_logo_path(logos: list[dict], language: str, original_language: str | None) -> str | None:
    """The TMDB logo a default-config request in *language* gets (Metahub and
    TVDB, the later fallbacks, aren't looked up for the page)."""
    for step in logo_language_steps(language, original_language, "native_original"):
        if step == "metahub" or not logo_step_available(logos, step):
            continue
        matching = [
            lg for lg in logos
            if ((lg.get("iso_639_1") in (None, "")) if step == "null"
                else _image_matches_language(lg, step))
            and lg.get("file_path", "").lower().endswith((".png", ".svg"))
        ]
        matching.sort(key=lambda lg: lg.get("vote_average", 0) or 0, reverse=True)
        return matching[0]["file_path"] if matching else None
    return None


@app.get("/admin/api/art/search")
async def admin_art_search(request: Request, q: str = "",
                           x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    q = q.strip()
    if not q or len(q) > 200:
        raise HTTPException(status_code=400, detail="Query missing or too long")
    client, key = _art_client_and_key()
    resp = await _proxy_tmdb_get(
        "https://api.themoviedb.org/3/search/multi",
        {"api_key": key, "query": q, "include_adult": "false", "page": "1"},
    )
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"TMDB search returned {resp.status_code}")
    results = []
    for r in (resp.json().get("results") or []):
        if r.get("media_type") not in ("movie", "tv"):
            continue
        date = r.get("release_date") or r.get("first_air_date") or ""
        results.append({
            "tmdb_id": str(r["id"]),
            "media_type": r["media_type"],
            "title": r.get("title") or r.get("name") or "",
            "year": date[:4],
            "thumb": f"{_TMDB_IMG}/w92{r['poster_path']}" if r.get("poster_path") else None,
            "overridden": art_overrides.for_title(r["media_type"], str(r["id"])) is not None,
        })
    return _admin._json({"results": results})


@app.get("/admin/api/logs/title")
async def admin_logs_title(request: Request, media_type: str = "", tmdb_id: str = "",
                           imdb_id: str = "", tvdb_id: str = "",
                           x_admin_key: str = Header(default="")):
    """Every id a title goes by, for the Logs view's title filter: picked from
    the search (TMDB id) or clicked in a log line (IMDb or TVDB id)."""
    await _admin._authorise(request, x_admin_key)
    client, key = _art_client_and_key()
    ids = {"imdb_id": imdb_id.strip() or None, "tvdb_id": tvdb_id.strip() or None}
    if not tmdb_id and (ids["imdb_id"] or ids["tvdb_id"]):
        if ids["imdb_id"]:
            _check_imdb_id(ids["imdb_id"])
            ext, source = ids["imdb_id"], "imdb_id"
        else:
            if not ids["tvdb_id"].isdigit() or len(ids["tvdb_id"]) > 10:
                raise HTTPException(status_code=400, detail="Invalid tvdb_id")
            ext, source = ids["tvdb_id"], "tvdb_id"
        resp = await _proxy_tmdb_get(f"https://api.themoviedb.org/3/find/{ext}",
                                     {"api_key": key, "external_source": source})
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"TMDB lookup of {ext} returned {resp.status_code}")
        found = resp.json()
        for kind, field in (("movie", "movie_results"), ("tv", "tv_results")):
            if found.get(field):
                media_type, tmdb_id = kind, str(found[field][0]["id"])
                break
        else:
            # TMDB doesn't know it; the id alone still filters.
            return _admin._json({**ids, "tmdb_id": None, "media_type": media_type or None,
                                 "title": None, "year": None, "thumb": None})
    media_type = _art_media_type(media_type)
    _check_tmdb_id(tmdb_id)
    resp = await _proxy_tmdb_get(f"https://api.themoviedb.org/3/{media_type}/{tmdb_id}",
                                 {"api_key": key, "append_to_response": "external_ids"})
    if resp.status_code != 200:
        raise HTTPException(status_code=404 if resp.status_code == 404 else 502,
                            detail=f"TMDB returned {resp.status_code} for {media_type}/{tmdb_id}")
    d = resp.json()
    ext = d.get("external_ids") or {}
    date = d.get("release_date") or d.get("first_air_date") or ""
    return _admin._json({
        "media_type": media_type,
        "tmdb_id": str(d.get("id") or tmdb_id),
        "imdb_id": ext.get("imdb_id") or d.get("imdb_id") or ids["imdb_id"],
        "tvdb_id": str(ext["tvdb_id"]) if ext.get("tvdb_id") else ids["tvdb_id"],
        "title": d.get("title") or d.get("name") or "",
        "year": date[:4],
        "thumb": f"{_TMDB_IMG}/w92{d['poster_path']}" if d.get("poster_path") else None,
    })


@app.get("/admin/api/art/title")
async def admin_art_title(request: Request, media_type: str, tmdb_id: str,
                          language: str = "en", x_admin_key: str = Header(default="")):
    """Everything the picker shows for one title: what a default-config
    request in *language* gets today, every candidate per provider, and the
    title's overrides."""
    await _admin._authorise(request, x_admin_key)
    media_type = _art_media_type(media_type)
    _check_tmdb_id(tmdb_id)
    language = _clean_language(language, "en") or "en"
    client, key = _art_client_and_key()

    (_, is_textless, logos, year, title, poster_path, backdrop_path, tmdb_data) = (
        await _coalesced_fetch_poster_metadata(client, tmdb_id, key, media_type, language)
    )
    imdb_id = tmdb_data.get("imdb_id")
    original_language = tmdb_data.get("original_language")

    images_resp = await _proxy_tmdb_get(
        f"https://api.themoviedb.org/3/{media_type}/{tmdb_id}/images", {"api_key": key},
    )
    images = images_resp.json() if images_resp.status_code == 200 else {}

    def _safe(coro_result, name):
        if isinstance(coro_result, Exception):
            logger.warning(f"Artwork view: {name} candidates failed for {tmdb_id}: {coro_result}")
            return {"posters": [], "logos": [], "backdrops": [], "error": str(coro_result)[:200]}
        return coro_result

    fanart_c, tvdb_c = await asyncio.gather(
        fanart.artwork_candidates(client, media_type=media_type, tmdb_id=tmdb_id, imdb_id=imdb_id),
        tvdb.artwork_candidates(client, media_type=media_type, tmdb_id=tmdb_id, imdb_id=imdb_id),
        return_exceptions=True,
    )
    candidates = {
        "tmdb": {
            kind: [_tmdb_art_item(i, kind) for i in (images.get(kind) or []) if i.get("file_path")]
            for kind in ("posters", "logos", "backdrops")
        },
        "fanart": _safe(fanart_c, "fanart.tv"),
        "tvdb": _safe(tvdb_c, "TVDB"),
    }

    plangs = tmdb_data.get("poster_langs") or {}
    orig_order = image_language_order(language, original_language, "native_original")
    orig_default = next((plangs[lang] for lang in orig_order if plangs.get(lang)), None) \
        or tmdb_data.get("original_poster_path")
    # Landscape original art: TMDB's best text-bearing backdrop in the first
    # language of the order that has one (the render takes the best of the
    # languages it fetched, which is close enough to show here).
    text_backdrops = sorted(
        (b for b in (images.get("backdrops") or []) if b.get("iso_639_1")),
        key=lambda b: -(b.get("vote_average") or 0))
    ls_orig_default = next(
        (b["file_path"] for lang in orig_order for b in text_backdrops
         if _image_matches_language(b, lang)), None) or tmdb_data.get("text_backdrop_path")
    return _admin._json({
        "media_type": media_type,
        "tmdb_id": tmdb_id,
        "title": title,
        "year": year,
        "language": language,
        "original_language": original_language,
        "current": {
            "textless": (
                {"path": poster_path, "kind": "poster"} if poster_path and is_textless
                else {"path": backdrop_path, "kind": "backdrop"} if backdrop_path
                else {"path": poster_path, "kind": "poster"} if poster_path
                else None
            ),
            "original": {"path": orig_default, "kind": "poster"} if orig_default else None,
            "logo": (lambda p: {"path": p, "kind": "logo"} if p else None)(
                _default_logo_path(logos, language, original_language)),
            "landscape": {"path": backdrop_path, "kind": "backdrop"} if backdrop_path else None,
            "landscape_original": {"path": ls_orig_default, "kind": "backdrop"} if ls_orig_default else None,
        },
        "candidates": candidates,
        "providers": {
            "fanart": bool(_cfg.FANART_API_KEY),
            "tvdb": tvdb.tvdb_enabled(),
        },
        # Which sources users can pick, so the page can say an override for
        # an unoffered source would never be used.
        "offered_sources": {
            "tmdb": True,
            "fanart": fanart.fanart_enabled(),
            "tvdb": tvdb.poster_source_enabled(),
            "cinemeta": bool(_cfg.CINEMETA_ENABLED),
        },
        "overrides": art_overrides.title_overrides(media_type, tmdb_id),
        "remote_overrides": art_overrides.remote_title_overrides(media_type, tmdb_id),
        "edit_link": _artwork_edit_link_on(),
        # For the page's live preview (<img> can't send the admin header).
        # The access key is in every poster URL an instance hands out, so the
        # operator seeing it here gives nothing away.
        "access_key": _cfg.ACCESS_KEY or "",
    })


@app.put("/admin/api/art/edit-link")
async def admin_art_edit_link(request: Request, x_admin_key: str = Header(default="")):
    """Body: {"enabled": bool}.  Applies at once: the configurator reads it
    from /server-caps when it loads."""
    await _admin._authorise(request, x_admin_key)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Body must be JSON")
    enabled = bool(isinstance(body, dict) and body.get("enabled") is True)
    set_app_state(_ARTWORK_EDIT_LINK_KEY, "1" if enabled else "0")
    return _admin._json({"enabled": enabled})


@app.get("/admin/api/art/overrides")
async def admin_art_overrides(request: Request, x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    return _admin._json({"titles": art_overrides.list_overrides(),
                         "remote": art_overrides.remote_state()})


def _art_set(fields: dict, path: str) -> dict:
    try:
        override = art_overrides.set_override(
            _art_media_type(str(fields.get("media_type") or "")),
            str(fields.get("tmdb_id") or ""),
            str(fields.get("slot") or ""),
            fields.get("language"),
            path,
            fields.get("sources") if isinstance(fields.get("sources"), list) else None,
            str(fields.get("title") or ""),
            fields.get("crop") if isinstance(fields.get("crop"), dict) else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _admin._json({"override": override.as_dict()})


async def _art_store(data: bytes, slot: str) -> str:
    if slot not in art_overrides.SLOTS:
        raise HTTPException(status_code=400, detail="bad slot")
    try:
        return await asyncio.to_thread(
            art_overrides.store_custom_image, data, kind=art_overrides.image_kind(slot))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.put("/admin/api/art/override")
async def admin_art_set(request: Request, x_admin_key: str = Header(default="")):
    """Body: {media_type, tmdb_id, slot, language, sources, title} and either
    a candidate's "path" or a "url" to any image, which is downloaded now and
    kept (ThePosterDB's download links, say)."""
    await _admin._authorise(request, x_admin_key)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Body must be JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    url = str(body.get("url") or "").strip()
    if not url:
        return _art_set(body, str(body.get("path") or ""))
    if len(url) > 2048:
        raise HTTPException(status_code=400, detail="Link too long")
    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    # Checked before the download so a bad title or slot costs nothing.
    _art_media_type(str(body.get("media_type") or ""))
    _check_tmdb_id(str(body.get("tmdb_id") or ""))
    try:
        data = await art_overrides.download_custom_url(_HTTP_CLIENT, url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Couldn't use that link: {exc}")
    logger.info(f"Artwork: downloaded {len(data)} bytes from {sanitise_source_url(url)}")
    return _art_set(body, await _art_store(data, str(body.get("slot") or "")))


@app.post("/admin/api/art/upload")
async def admin_art_upload(request: Request, media_type: str, tmdb_id: str, slot: str,
                           language: str | None = None, sources: str = "",
                           title: str = "", x_admin_key: str = Header(default="")):
    """The image file itself as the request body; the rest as query
    parameters (sources comma-separated)."""
    await _admin._authorise(request, x_admin_key)
    _art_media_type(media_type)
    _check_tmdb_id(tmdb_id)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > art_overrides.MAX_CUSTOM_BYTES:
        raise HTTPException(status_code=413, detail="The image is too large")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > art_overrides.MAX_CUSTOM_BYTES:
            raise HTTPException(status_code=413, detail="The image is too large")
        chunks.append(chunk)
    path = await _art_store(b"".join(chunks), slot)
    return _art_set({
        "media_type": media_type, "tmdb_id": tmdb_id, "slot": slot, "language": language,
        "sources": [x for x in sources.split(",") if x], "title": title,
    }, path)


@app.get("/art-overrides/export.json")
async def art_overrides_export(request: Request):
    """Every artwork override, for instances that follow this one (see
    art_overrides, "Sharing").  Only with ART_OVERRIDES_SHARE on."""
    if not _cfg.ART_OVERRIDES_SHARE:
        raise HTTPException(status_code=404, detail="Not Found")
    data = await asyncio.to_thread(art_overrides.export)
    etag = data["rev"]
    headers = {"Cache-Control": "public, max-age=300", "Access-Control-Allow-Origin": "*"}
    if etag:
        headers["ETag"] = f'"{etag}"'
        sent = (request.headers.get("if-none-match") or "").removeprefix("W/").strip('"')
        if sent == etag:
            return Response(status_code=304, headers=headers)
    return JSONResponse(data, headers=headers)


@app.get("/custom-art/{name}")
async def custom_art(name: str):
    """An operator's pasted or uploaded image, for the dashboard's
    thumbnails.  Names are content hashes, so it never changes."""
    path = art_overrides.CUSTOM_PREFIX + name
    data = await asyncio.to_thread(art_overrides.custom_art_bytes, path)
    if data is None:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(
        content=data, media_type="image/png" if name.endswith(".png") else "image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable",
                 "X-Content-Type-Options": "nosniff"},
    )


@app.delete("/admin/api/art/override")
async def admin_art_clear(request: Request, media_type: str, tmdb_id: str,
                          slot: str | None = None, language: str | None = None,
                          x_admin_key: str = Header(default="")):
    """Without slot, every override for the title; with slot and no
    language, that slot's; with both, the one."""
    await _admin._authorise(request, x_admin_key)
    media_type = _art_media_type(media_type)
    _check_tmdb_id(tmdb_id)
    if slot is not None and slot not in art_overrides.SLOTS:
        raise HTTPException(status_code=400, detail="bad slot")
    try:
        removed = art_overrides.clear_override(media_type, tmdb_id, slot, language)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _admin._json({"removed": removed})


# ---------------------------------------------------------------------------
# Operator presets: the instance's own looks in the configurator's Load preset
# gallery.  Everyone who can open the configurator reads them (/server-caps),
# so presets.py keeps only settings: keys and title ids never get stored.

_PRESET_MAX_BODY = 32_768


async def _preset_body(request: Request) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > _PRESET_MAX_BODY:
            raise HTTPException(status_code=413, detail="Body too large")
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Body must be JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    return body


def _presets_payload() -> dict:
    return {
        "presets": presets.public_list(),
        "max": presets.MAX_PRESETS,
        # For the dashboard's render previews (<img> can't send the admin
        # header); it is in every poster URL the instance hands out.
        "access_key": _cfg.ACCESS_KEY or "",
        "tmdb": bool(_cfg.SERVER_TMDB_KEY),
    }


@app.get("/admin/api/presets")
async def admin_presets(request: Request, x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    return _admin._json(_presets_payload())


@app.put("/admin/api/presets")
async def admin_presets_save(request: Request, x_admin_key: str = Header(default="")):
    """Body: {id?, name, description, params, image?}.  No id adds one;
    params is a poster URL or its query string."""
    await _admin._authorise(request, x_admin_key)
    body = await _preset_body(request)
    try:
        await asyncio.to_thread(presets.save, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save the preset: {exc}")
    logger.info(f"Admin: preset saved ({presets.clean_text(body.get('name'), 60)!r})")
    return _admin._json(_presets_payload())


@app.put("/admin/api/presets/order")
async def admin_presets_order(request: Request, x_admin_key: str = Header(default="")):
    """Body: {"ids": [...]}."""
    await _admin._authorise(request, x_admin_key)
    ids = (await _preset_body(request)).get("ids")
    if not isinstance(ids, list):
        raise HTTPException(status_code=400, detail="ids must be a list")
    await asyncio.to_thread(presets.reorder, ids[:presets.MAX_PRESETS])
    return _admin._json(_presets_payload())


@app.delete("/admin/api/presets")
async def admin_presets_delete(request: Request, id: str, x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    await asyncio.to_thread(presets.delete, id)
    return _admin._json(_presets_payload())


@app.post("/admin/api/presets/image")
async def admin_presets_image(request: Request, x_admin_key: str = Header(default="")):
    """The image file itself as the body.  Returns {"image": name} to save
    with the preset."""
    await _admin._authorise(request, x_admin_key)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > presets.MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="The image is too large")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > presets.MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="The image is too large")
        chunks.append(chunk)
    try:
        name = await asyncio.to_thread(presets.store_image, b"".join(chunks))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not store the image: {exc}")
    return _admin._json({"image": name, "url": f"/preset-art/{name}"})


# ---------------------------------------------------------------------------
# Operator fonts: label fonts uploaded in the dashboard (custom_fonts), for
# fonts Posters+ can't ship.  Everyone who can open the configurator can pick
# them.
# ---------------------------------------------------------------------------

def _fonts_payload() -> dict:
    return {
        "fonts": custom_fonts.admin_list(),
        "max": custom_fonts.MAX_FONTS,
        "max_bytes": custom_fonts.MAX_FONT_BYTES,
        # For the dashboard's sample renders (<img> can't send the admin
        # header); it is in every poster URL the instance hands out.
        "access_key": _cfg.ACCESS_KEY or "",
    }


@app.get("/admin/api/fonts")
async def admin_fonts(request: Request, x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    return _admin._json(_fonts_payload())


@app.post("/admin/api/fonts")
async def admin_fonts_upload(request: Request, name: str, x_admin_key: str = Header(default="")):
    """The .ttf or .otf file itself as the body; its display name as a query
    parameter.  A name already in use replaces that font."""
    await _admin._authorise(request, x_admin_key)
    try:
        custom_fonts.key_for(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > custom_fonts.MAX_FONT_BYTES:
        raise HTTPException(status_code=413, detail="The font is too large")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > custom_fonts.MAX_FONT_BYTES:
            raise HTTPException(status_code=413, detail="The font is too large")
        chunks.append(chunk)
    try:
        entry = await asyncio.to_thread(custom_fonts.store, b"".join(chunks), name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Couldn't use that font: {exc}")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not store the font: {exc}")
    logger.info(f"Admin: font uploaded as {entry['key']} ({entry['family']!r}, {', '.join(entry['notes']) or 'as is'})")
    return _admin._json(_fonts_payload())


@app.delete("/admin/api/fonts")
async def admin_fonts_delete(request: Request, key: str, x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    try:
        removed = await asyncio.to_thread(custom_fonts.delete, key)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not delete the font: {exc}")
    if removed:
        logger.info(f"Admin: font {key} deleted")
    return _admin._json(_fonts_payload())


@app.get("/preset-art/{name}")
async def preset_art(name: str):
    data = await asyncio.to_thread(presets.image_bytes, name)
    if data is None:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(
        content=data, media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable",
                 "X-Content-Type-Options": "nosniff"},
    )


# ---------------------------------------------------------------------------
# Sash lists: the notable studios, directors and cast behind those sashes,
# edited from the dashboard instead of by hand in discovery_overrides.json.
# ---------------------------------------------------------------------------

_SASH_SECTIONS = discovery.SECTIONS
# (section, name) -> the TMDB entity the editor shows beside a list entry.
# Per process and unbounded in principle, but it only ever holds names that
# were on a list or looked up by the operator.
_sash_lookup_cache: dict[tuple[str, str], dict] = {}
_SASH_LOOKUP_MAX = 150


def _sash_section(value: str) -> str:
    if value not in _SASH_SECTIONS:
        raise HTTPException(status_code=400, detail="section must be studios, directors or cast")
    return value


def _sash_person_item(r: dict) -> dict:
    known = [k.get("title") or k.get("name") or "" for k in (r.get("known_for") or [])]
    return {
        "id": r.get("id"),
        "name": r.get("name") or "",
        "thumb": f"{_TMDB_IMG}/w185{r['profile_path']}" if r.get("profile_path") else None,
        "department": r.get("known_for_department") or "",
        "known_for": [k for k in known if k][:3],
        "popularity": round(float(r.get("popularity") or 0), 1),
    }


def _sash_company_item(r: dict) -> dict:
    return {
        "id": r.get("id"),
        "name": r.get("name") or "",
        "thumb": f"{_TMDB_IMG}/w185{r['logo_path']}" if r.get("logo_path") else None,
        "country": r.get("origin_country") or "",
    }


async def _sash_tmdb_search(section: str, q: str) -> list[dict]:
    _, key = _art_client_and_key()
    kind = "company" if section == "studios" else "person"
    resp = await _proxy_tmdb_get(
        f"https://api.themoviedb.org/3/search/{kind}",
        {"api_key": key, "query": q, "include_adult": "false", "page": "1"},
    )
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"TMDB search returned {resp.status_code}")
    results = resp.json().get("results") or []
    if kind == "company":
        # Logo'd companies first: TMDB keeps many stub entries under a
        # famous name, and the one with a logo is nearly always the one
        # credited.  Otherwise TMDB's order.
        items = [_sash_company_item(r) for r in results]
        return sorted(items, key=lambda i: i["thumb"] is None)
    items = [_sash_person_item(r) for r in results]
    want = "Directing" if section == "directors" else "Acting"
    return sorted(items, key=lambda i: i["department"] != want)


@app.get("/admin/api/trending-names")
async def admin_trending_names(request: Request, x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    return _admin._json({
        "enabled": _cfg.TRENDING_CATALOGS_ENABLED,
        "names": trending_names.load(),
        "catalogs": _trending_catalog_name_rows(),
        "lists": {endpoint: {"id": cid, "name": name} for cid, _t, endpoint, name in _TRENDING_CATALOGS},
        "top10": top10_charts.caps(),
        "max_length": trending_names.MAX_NAME_LENGTH,
    })


@app.put("/admin/api/trending-names")
async def admin_trending_names_save(request: Request, x_admin_key: str = Header(default="")):
    """Body: {"names": {list: {source: name}}}, the whole set: a catalog
    left out (or blank) goes back to its generated name."""
    await _admin._authorise(request, x_admin_key)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON")
    try:
        names = trending_names.validate(
            body.get("names") if isinstance(body, dict) else None, trending_lists.ENDPOINTS)
        trending_names.save(names)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save the names: {exc}")
    logger.info(f"Admin: trending catalog names saved ({sum(map(len, names.values()))} set)")
    return _admin._json({"names": names, "catalogs": _trending_catalog_name_rows()})


@app.get("/admin/api/sash-lists")
async def admin_sash_lists(request: Request, x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    return _admin._json({
        "sections": discovery.current_lists(),
        "path": discovery.override_path(),
        "writable": discovery.override_writable(),
        "max_label": discovery.MAX_LABEL_LENGTH,
        "tmdb": bool(_cfg.SERVER_TMDB_KEY),
    })


@app.put("/admin/api/sash-lists")
async def admin_sash_lists_save(request: Request, x_admin_key: str = Header(default="")):
    """Body: {"changes": {section: [{"name", "label"}, ...] | null}}.  A list
    replaces that section; null returns it to the built-in list."""
    global _render_assets_signature
    await _admin._authorise(request, x_admin_key)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON")
    changes = body.get("changes") if isinstance(body, dict) else None
    if not isinstance(changes, dict) or not changes:
        raise HTTPException(status_code=400, detail="No changes supplied")
    parsed: dict[str, dict[str, str] | None] = {}
    for section, entries in changes.items():
        _sash_section(section)
        try:
            parsed[section] = None if entries is None else discovery.validate_entries(entries)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"{section}: {exc}")
    if not discovery.override_writable():
        raise HTTPException(status_code=500, detail=f"{discovery.override_path()} is not writable")
    try:
        discovery.save_sections(parsed)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not write the lists: {exc}")
    _render_assets_signature = _compute_render_assets_signature()
    logger.info(f"Admin: sash lists saved ({', '.join(sorted(parsed))})")
    return _admin._json({"sections": discovery.current_lists()})


@app.get("/admin/api/sash-lists/search")
async def admin_sash_search(request: Request, section: str, q: str = "",
                            x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    section = _sash_section(section)
    q = q.strip()
    if not q or len(q) > 200:
        raise HTTPException(status_code=400, detail="Query missing or too long")
    return _admin._json({"results": await _sash_tmdb_search(section, q)})


@app.post("/admin/api/sash-lists/lookup")
async def admin_sash_lookup(request: Request, x_admin_key: str = Header(default="")):
    """Body: {"section", "names": [...]}.  The TMDB entity each name matches,
    for the list's thumbnails — and, since the lists match credits by exact
    name, whether TMDB has anyone by that exact name at all."""
    await _admin._authorise(request, x_admin_key)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON")
    section = _sash_section(str((body or {}).get("section") or ""))
    names = (body or {}).get("names")
    if not isinstance(names, list) or len(names) > _SASH_LOOKUP_MAX:
        raise HTTPException(status_code=400, detail=f"names must be a list of at most {_SASH_LOOKUP_MAX}")
    names = [str(n)[:discovery.MAX_NAME_LENGTH] for n in names if str(n).strip()]
    sem = asyncio.Semaphore(6)

    async def one(name: str) -> None:
        if (section, name) in _sash_lookup_cache:
            return
        async with sem:
            try:
                results = await _sash_tmdb_search(section, name)
            except HTTPException:
                return
        exact = [r for r in results if r["name"] == name]
        pick = (exact or results or [None])[0]
        _sash_lookup_cache[(section, name)] = {
            "exact": bool(exact),
            "match": pick,
        }

    await asyncio.gather(*(one(n) for n in dict.fromkeys(names)))
    return _admin._json({
        "found": {n: _sash_lookup_cache[(section, n)] for n in names if (section, n) in _sash_lookup_cache},
    })


@app.get("/admin/api/sash-labels")
async def admin_sash_labels(request: Request, x_admin_key: str = Header(default="")):
    await _admin._authorise(request, x_admin_key)
    return _admin._json({
        **i18n.sash_override_state(),
        "path": i18n.sash_override_path(),
        "writable": i18n.sash_override_writable(),
    })


@app.put("/admin/api/sash-labels")
async def admin_sash_labels_save(request: Request, x_admin_key: str = Header(default="")):
    """Body: {"overrides": {lang: {key: text}}}, the whole file: a language
    or key left out goes back to the bundled label."""
    global _render_assets_signature
    await _admin._authorise(request, x_admin_key)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON")
    try:
        overrides = i18n.validate_sash_overrides(body.get("overrides") if isinstance(body, dict) else None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not i18n.sash_override_writable():
        raise HTTPException(status_code=500, detail=f"{i18n.sash_override_path()} is not writable")
    try:
        i18n.save_sash_overrides(overrides)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not write the labels: {exc}")
    _render_assets_signature = _compute_render_assets_signature()
    logger.info(f"Admin: sash labels saved ({sum(map(len, overrides.values()))} across {sorted(overrides) or 'no languages'})")
    return _admin._json({"overrides": i18n.sash_override_state()["overrides"]})


# TMDB genre name → id, used only by the debug canvas preview below.
_DEBUG_GENRE_IDS = {
    "Action": 28, "Adventure": 12, "Animation": 16, "Comedy": 35, "Crime": 80,
    "Documentary": 99, "Drama": 18, "Family": 10751, "Fantasy": 14, "History": 36,
    "Horror": 27, "Music": 10402, "Mystery": 9648, "Romance": 10749,
    "Sci-Fi": 878, "Thriller": 53, "War": 10752, "Western": 37,
    "Rom-Com": _cfg.ROMCOM_GENRE_ID,
}
_DEBUG_CANVAS_TTL = 300.0
_DEBUG_CANVAS_MAX_ENTRIES = 128
_debug_canvas_cache: dict[tuple[str, str, str, str, str], tuple[float, bytes]] = {}


@app.get("/debug/canvas")
async def debug_canvas(genre: str = "Action", title: str = "Sample Title",
                       style: str = "minimal", year: str = "2024",
                       score: str = "84", access_key: str = ""):
    """
    Render a no-art fallback card exactly as a poster-less title would: the genre
    fallback background (minimal or photoreal set) with the genre-aware title and
    the usual rating label composited on top.  Lets you eyeball any genre/style
    without hunting for a title that happens to lack poster art.
    """
    if not _key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    if len(title) > 200:
        raise HTTPException(status_code=400, detail="Title too long")
    if len(year) > 16 or len(score) > 8 or len(style) > 32:
        raise HTTPException(status_code=400, detail="Parameter too long")
    if genre not in _DEBUG_GENRE_IDS:
        # Only a genre with a background: the name becomes a file path.
        genre = "Action"
    cache_key = (genre, title, style, year, score)
    now = asyncio.get_running_loop().time()
    cached = _debug_canvas_cache.get(cache_key)
    if cached is not None and now - cached[0] <= _DEBUG_CANVAS_TTL:
        return Response(
            content=cached[1], media_type=f"image/{_cfg.IMAGE_FORMAT}",
            headers={"Cache-Control": "private, max-age=300"},
        )
    gid = _DEBUG_GENRE_IDS.get(genre)
    # Loaded here, on the loop, like the poster pipeline does: the background
    # cache is not safe to share with executor threads.
    canvas = _load_genre_background(genre, style)
    if canvas is None:
        canvas = _make_fallback_canvas([gid] if gid else None).convert("RGBA")
    cfg = RequestConfig()
    _score = int(score) if score.isascii() and score.isdigit() else "—"

    def _render() -> bytes:
        return _encode_poster(build_poster(canvas, _score, genre, cfg, fallback_title=title,
                                           release_year=(year or None), no_poster=True))

    # A full composite, so it takes a render slot and runs off the loop like a
    # /poster render: on an open instance this endpoint is as reachable as that,
    # so it queues no longer than one either (POSTER_RENDER_QUEUE_TIMEOUT).
    sem = _get_render_semaphore()
    if not await _acquire_render_slot(sem):
        return _render_busy_response()
    try:
        data = await asyncio.get_running_loop().run_in_executor(None, _render)
    finally:
        sem.release()
    if cache_key not in _debug_canvas_cache and len(_debug_canvas_cache) >= _DEBUG_CANVAS_MAX_ENTRIES:
        oldest = min(_debug_canvas_cache, key=lambda key: _debug_canvas_cache[key][0])
        _debug_canvas_cache.pop(oldest, None)
    _debug_canvas_cache[cache_key] = (now, data)
    return Response(
        content=data, media_type=f"image/{_cfg.IMAGE_FORMAT}",
        headers={"Cache-Control": "private, max-age=300"},
    )


@app.get("/debug/fallback-gallery", response_class=HTMLResponse)
async def fallback_gallery(style: str = "minimal", access_key: str = ""):
    """
    Self-contained gallery of every genre's no-art fallback card (live
    /debug/canvas renders), so an operator can review the fallback backgrounds +
    genre fonts at a glance and compare the minimal vs photoreal sets.  Gated
    behind the access key when configured.
    """
    if not _configurator_key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized. Provide ?access_key=<key>")
    if style not in _GENRE_BG_STYLES:
        style = "minimal"
    # Carried into the tile and tab links only where it is needed, and always
    # URL-encoded: this page is served from the configurator's origin, so an
    # echoed key that could close the attribute was a script injection there.
    _ak = f"&access_key={quote(access_key, safe='')}" if _cfg.ACCESS_KEY and access_key else ""

    # Every genre that has a background (covers the full genre map + any future
    # additions), derived from the minimal set so the gallery is never stale.
    try:
        _genres = sorted(
            f[:-4] for f in os.listdir(os.path.join(_GENRE_BG_DIR, "minimal"))
            if f.lower().endswith(".png") and f[:-4].lower() != "default"
        )
    except OSError:
        _genres = sorted(_DEBUG_GENRE_IDS)

    tiles = "".join(
        f'<figure><img loading="lazy" src="'
        + _html_escape(f"/debug/canvas?genre={quote(g)}&title={quote(g)}&style={style}{_ak}")
        + f'" alt="{_html_escape(g)}"><figcaption>{_html_escape(g)}</figcaption></figure>'
        for g in _genres
    )
    _tabs = "".join(
        f'<a class="{"on" if s == style else ""}" '
        f'href="{_html_escape(f"/debug/fallback-gallery?style={s}{_ak}")}">{s.capitalize()}</a>'
        for s in _GENRE_BG_STYLES
    )
    html = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fallback art preview</title>
<style>
  body {{ margin:0; background:#0e0e10; color:#e8e8ea;
         font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }}
  header {{ padding:18px 20px; border-bottom:1px solid #2a2a2e;
           display:flex; align-items:center; gap:16px; flex-wrap:wrap; }}
  h1 {{ font-size:18px; margin:0; }} p {{ color:#9a9aa0; margin:0; font-size:13px; }}
  .tabs a {{ display:inline-block; padding:5px 12px; margin-right:6px; border-radius:8px;
            font-size:13px; text-decoration:none; color:#c7c7cc; background:#1c1c20;
            border:1px solid #2a2a2e; }}
  .tabs a.on {{ background:#3a3a44; color:#fff; border-color:#4a4a56; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(170px,1fr));
           gap:16px; padding:20px; }}
  figure {{ margin:0; }}
  img {{ width:100%; border-radius:10px; display:block; background:#1a1a1d; }}
  figcaption {{ text-align:center; padding-top:8px; font-size:13px; color:#c7c7cc; }}
</style></head><body>
<header>
  <h1>Fallback art preview</h1>
  <div class="tabs">{_tabs}</div>
  <p>Live no-art render for every genre — {len(_genres)} genres, "{style}" set.</p>
</header>
<div class="grid">{tiles}</div></body></html>"""
    return HTMLResponse(content=html, headers=_CONFIGURATOR_PAGE_HEADERS)


_FRAME_ORIGIN_RE = re.compile(r"https?://(?:\*\.)?[A-Za-z0-9.-]+(?::\d{1,5})?")


def _configurator_page_headers() -> dict[str, str]:
    """Headers for the configurator's pages.  The page keeps the user's API
    keys (localStorage) and the access key, so other sites may not frame it
    unless CONFIGURATOR_FRAME_ANCESTORS names them; base-uri and object-src
    take away the cheap ways an injected tag would reach further.  No script
    policy: the page's script is inline, so one would have to allow it."""
    ancestors = ["'self'"]
    for token in _cfg.CONFIGURATOR_FRAME_ANCESTORS.replace(",", " ").split():
        token = token.rstrip("/")
        if token == "*" or _FRAME_ORIGIN_RE.fullmatch(token):
            ancestors.append(token)
        else:
            logger.warning(f"CONFIGURATOR_FRAME_ANCESTORS: ignoring {token!r}, not an origin like https://home.example.com")
    return {
        "Content-Security-Policy": f"frame-ancestors {' '.join(ancestors)}; base-uri 'self'; object-src 'none'",
        "X-Content-Type-Options": "nosniff",
        # The page's address carries ?access_key=; this keeps it to our own requests.
        "Referrer-Policy": "same-origin",
    }


_CONFIGURATOR_PAGE_HEADERS = _configurator_page_headers()


@app.get("/", response_class=HTMLResponse)
async def get_configurator(request: Request, access_key: str = "", reload: str = ""):
    if not _configurator_key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized. Provide ?access_key=<key>")
    # ?reload=1 re-reads configurator.html from disk — useful while iterating on
    # the UI without restarting the container.  Gated on ADMIN_KEY (X-Admin-Key)
    # so public-instance visitors cannot trigger repeated disk reads / hashing.
    global _configurator_html
    if reload:
        await _admin._authorise(request, request.headers.get("x-admin-key", ""))
        _configurator_html = _load_configurator_html()
        logger.info("Configurator HTML reloaded from disk")

    if _configurator_html is None:
        _load_configurator_html()  # populates the global

    # 304 short-circuit when the browser's cached copy still matches —
    # saves the 130 KB body re-download on every navigation while still
    # forcing a fresh fetch as soon as the file's contents change.
    _cache_headers = {
        "Cache-Control": "no-cache, must-revalidate",
        "ETag":          _configurator_etag or '""',
        **_CONFIGURATOR_PAGE_HEADERS,
    }
    if (
        _configurator_etag
        and request.headers.get("if-none-match") == _configurator_etag
    ):
        return Response(status_code=304, headers=_cache_headers)

    return HTMLResponse(
        content=_configurator_html or _load_configurator_html(),
        headers=_cache_headers,
    )


# ---------------------------------------------------------------------------
# Search endpoint
# ---------------------------------------------------------------------------

@app.get("/search")
async def search_proxy(
    q: str,
    tmdb_key: str = "",
    access_key: str = "",
):
    if not _configurator_key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    if len(q) > 200:
        raise HTTPException(status_code=400, detail="Query too long")

    effective_key = _resolve_tmdb_key(tmdb_key)
    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    if not effective_key and not _cfg.CINEMETA_ENABLED:
        raise HTTPException(status_code=400, detail="No TMDB API key available")
    # Kitsu alongside, for the anime seasons and titles TMDB lists none of
    # (anime_search.py); its failure only leaves them out.
    anime_task = (asyncio.create_task(anime_search.kitsu_search(_HTTP_CLIENT, q))
                  if anime_search.enabled() else None)
    try:
        if not effective_key:
            # No key anywhere: search Cinemeta instead, which needs none.
            # Results are shaped like TMDB's so the configurator reads them
            # unchanged — `id` is null (Cinemeta's catalogue carries no TMDB
            # id; /resolve-tmdb finds one on selection) and the poster is an
            # absolute url.
            data = {"results": await cinemeta.search(_HTTP_CLIENT, q), "source": "cinemeta"}
        else:
            resp = await _proxy_tmdb_get(
                "https://api.themoviedb.org/3/search/multi",
                {
                    "api_key": effective_key,
                    "query": q,
                    "include_adult": "false",
                    "page": "1",
                },
            )
            if resp.status_code != 200 or anime_task is None:
                return Response(content=resp.content, media_type="application/json",
                                status_code=resp.status_code)
            try:
                data = resp.json()
            except ValueError:
                return Response(content=resp.content, media_type="application/json")
    except BaseException:
        if anime_task is not None:
            anime_task.cancel()
        raise
    if anime_task is not None:
        data["results"] = anime_search.merge(data.get("results") or [],
                                             await anime_search.kitsu_entries(anime_task), q)
    return data


async def _proxy_tmdb_get(url: str, params: dict) -> httpx.Response:
    """A TMDB call the configurator makes through us; an upstream that times
    out or can't be reached is a 504 / 502, not a 500 of ours."""
    try:
        return await _HTTP_CLIENT.get(url, params=params)
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="TMDB timed out")
    except httpx.HTTPError as exc:
        logger.warning(f"TMDB request failed: {type(exc).__name__}")
        raise HTTPException(status_code=502, detail="TMDB unreachable")


@app.get("/resolve-imdb")
async def resolve_imdb(
    tmdb_id: str,
    type: str = "movie",
    tmdb_key: str = "",
    access_key: str = "",
):
    if not _configurator_key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")

    _check_tmdb_id(tmdb_id)
    _check_type(type)

    effective_key = _resolve_tmdb_key(tmdb_key)
    if not effective_key:
        raise HTTPException(status_code=400, detail="No TMDB API key available")

    endpoint = (
        f"https://api.themoviedb.org/3/tv/{tmdb_id}/external_ids"
        if type == "tv"
        else f"https://api.themoviedb.org/3/movie/{tmdb_id}/external_ids"
    )

    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    resp = await _proxy_tmdb_get(endpoint, {"api_key": effective_key})
    return Response(content=resp.content, media_type="application/json", status_code=resp.status_code)


@app.get("/resolve-tmdb")
async def resolve_tmdb(
    imdb_id: str,
    type: str = "movie",
    tmdb_key: str = "",
    access_key: str = "",
):
    """The TMDB id for an IMDb id, for the configurator's key-less search:
    TMDB's /find with a key, Cinemeta's moviedb_id without.  ``tmdb_id`` is
    null when neither knows one; the title still renders from its IMDb id."""
    if not _configurator_key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    _check_imdb_id(imdb_id)
    _check_type(type)
    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    try:
        resolved = await resolve_imdb_to_tmdb(
            _HTTP_CLIENT, imdb_id, type, _resolve_tmdb_key(tmdb_key) or None,
        )
    except IdResolveError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "imdb_id": imdb_id,
        "tmdb_id": resolved["tmdb_id"] if resolved else None,
        "media_type": resolved["media_type"] if resolved else type,
    }


# ---------------------------------------------------------------------------
# Logo endpoint
# ---------------------------------------------------------------------------

@app.get("/logo")
async def get_logo(
    tmdb_id: str = "",
    type: str = "movie",
    lang: str = "en",
    imdb_id: str | None = None,
    access_key: str = "",
    tmdb_key: str = "",
):
    """
    Return the best available logo PNG for a title.

    Checks the local file cache first (same cache the poster endpoint uses),
    then falls through to TMDB and Metahub as needed.  No rendering is applied —
    callers receive the original PNG exactly as stored.

    Either id identifies the title, as on /poster. Without a TMDB key (or when
    TMDB has no record for the IMDb id) the Metahub logo is the only source.
    """
    if not _key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")

    _check_type(type)
    lang = _clean_language(lang, "en") or "en"
    tmdb_id = _normalise_optional_id(tmdb_id, "tmdb_id")
    imdb_id = _normalise_optional_id(imdb_id, "imdb_id")
    if tmdb_id:
        _check_tmdb_id(tmdb_id)
    if imdb_id:
        _check_imdb_id(imdb_id)
    if not tmdb_id and not imdb_id:
        raise HTTPException(
            status_code=400,
            detail="Missing required parameter: /logo needs tmdb_id or imdb_id.",
        )

    effective_tmdb_key = _resolve_tmdb_key((tmdb_key or "").strip())
    tmdb_id, type, use_cinemeta, imdb_id, _ = await _settle_title_identity(
        tmdb_id, imdb_id, type, effective_tmdb_key
    )
    media_type = "tv" if type in ("tv", "series") else "movie"
    effective_lang = (lang or "en").strip() or "en"

    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    client = _HTTP_CLIENT

    if use_cinemeta:
        logos, tmdb_data = [], {"imdb_id": imdb_id}
    else:
        _, _, logos, _, _, _, _, tmdb_data = await _coalesced_fetch_poster_metadata(
            client, tmdb_id, effective_tmdb_key, media_type, effective_lang
        )

    # Use imdb_id from metadata if not supplied — needed for Metahub fallback
    effective_imdb_id = imdb_id or tmdb_data.get("imdb_id") or None
    original_language = tmdb_data.get("original_language")

    logo_image = None
    _logo_override = art_overrides.pick_logo(
        None if use_cinemeta else art_overrides.for_title(media_type, tmdb_id),
        logo_language_steps(effective_lang, original_language, "native_original"),
        lambda step: logo_step_available(logos, step),
    )
    if _logo_override is not None:
        try:
            logo_image = await fetch_logo_image(client, _logo_override.path)
        except Exception as exc:
            logger.warning(f"Operator logo for {tmdb_id} failed ({exc}) — using the usual pick")
    if logo_image is None:
        logo_image = await fetch_logo(
            client, logos, effective_lang,
            imdb_id=effective_imdb_id,
            original_language=original_language,
        )

    if logo_image is None:
        raise HTTPException(status_code=404, detail="No logo available")

    def _encode() -> bytes:
        buf = io.BytesIO()
        logo_image.save(buf, format="PNG")
        return buf.getvalue()

    return Response(
        content=await asyncio.to_thread(_encode),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=2592000"},
    )


# ---------------------------------------------------------------------------
# Poster endpoint
# ---------------------------------------------------------------------------

def _poster_etag(body: bytes) -> str:
    """Derive a poster's validator from the bytes actually being served.

    This used to be the composite cache key, which is a pure function of the
    ids, the render params and the server signature — nothing in it describes
    the *content*.  Trending rank, release status and the sash they drive all
    turn over without touching any of those, so a re-render stored under the
    same key inherited the same validator: the client revalidated, matched,
    took a 304 and kept the superseded poster for as long as it kept asking.
    A validator has to be a function of what it validates.
    """
    return f'"{hashlib.blake2b(body, digest_size=16).hexdigest()}"'


def _apply_poster_cache_headers(
    response: Response,
    provisional: bool,
    etag: str | None = None,
    expires_at: int | None = None,
) -> None:
    """Attach the validator and freshness headers a poster response has earned.

    *provisional* marks a render the pipeline itself declined to keep: quality
    is still being fetched, OCR is queued, MDBlist just failed.  Leaving those
    out of the composite cache only helps if the render is not held anywhere
    else either.  A content-derived validator no longer lets a client revalidate
    its badge-less copy against the finished composite and keep it — the two
    hash differently — but nothing stops a CDN from storing the provisional
    bytes and serving them to everyone for the full TTL, which is the worse half
    of the same bug.

    A provisional render therefore ships no validator.  One the composite
    cache declined to keep (*expires_at* None) also asks not to be stored; one
    it kept for PROVISIONAL_CACHE_TTL may be held by a client or CDN that long
    and no longer, as its *expires_at* is that close.
    """
    if provisional and expires_at is None:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        return
    if provisional:
        etag = None

    if etag is not None:
        response.headers["ETag"] = etag
    if _cfg.DISABLE_COMPOSITE_CACHE:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        return

    remaining = None
    if expires_at is not None:
        remaining = max(0, int(expires_at) - int(time.time()))

    if _cfg.CDN_CACHE_TTL_AUTO:
        max_age = remaining
    elif _cfg.CDN_CACHE_TTL > 0:
        max_age = _cfg.CDN_CACHE_TTL if remaining is None else min(_cfg.CDN_CACHE_TTL, remaining)
    else:
        max_age = None
    if provisional and max_age is None:
        # Always bounded: with no Cache-Control a client may keep the
        # incomplete poster on its own terms.
        max_age = remaining

    if max_age:
        response.headers["Cache-Control"] = f"public, max-age={max_age}"
    elif max_age == 0:
        response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"


def _poster_response(
    request: Request,
    body: bytes,
    final_cache_key: str | None,
    provisional: bool,
    expires_at: int | None = None,
) -> Response:
    """Return the 200 — or the 304 — a finished poster body has earned.

    Every path that hands poster bytes back goes through here (composite hit,
    coalesced render, fresh render) so the validator is computed one way and the
    conditional request is answered one way.  *final_cache_key* only gates
    whether a validator is offered at all: a quality= override is a one-off that
    never enters the composite cache and has nothing to revalidate against.

    The 304 carries the same headers as the 200 it stands in for.  A bare 304
    leaves the client's stored freshness untouched (RFC 9111 §4.3.4 updates the
    stored headers from whatever the 304 carries), so the poster would keep
    whatever max-age it was first served with no matter how the TTL moved on.
    """
    etag = None
    if final_cache_key is not None and not provisional:
        etag = _poster_etag(body)
        if request.headers.get("if-none-match") == etag:
            not_modified = Response(status_code=304)
            _apply_poster_cache_headers(
                not_modified, provisional, etag=etag, expires_at=expires_at
            )
            return not_modified

    response = Response(content=body, media_type=f"image/{_cfg.IMAGE_FORMAT}")
    _apply_poster_cache_headers(response, provisional, etag=etag, expires_at=expires_at)
    return response


async def get_poster(
    request: Request,
    tmdb_id: str = "",
    imdb_id: str = "",
    anilist_id: str = "",
    kitsu_id: str = "",
    stremio_id: str = "",
    mal_id: str = "",
    type: str = "movie",
    quality: str = "",
    season: int = 1,
    episode: int = 1,
    access_key: str = "",
    mdblist_key: str = "",
    tmdb_key: str = "",
    show_award_sash: str | None = None,
    badge_display_mode: str | None = None,
    show_quality_badges: str | None = None,
    rating_display_mode: str | None = None,
    accent_bar_font_size_ratio: str | None = None,
    numeric_score_font_size_ratio: str | None = None,
    accent_bar_y_offset: str | None = None,
    numeric_score_y_offset: str | None = None,
    minimalist_mode_font_size_ratio: str | None = None,
    minimalist_mode_font_x_offset: str | None = None,
    minimalist_mode_font_y_offset: str | None = None,
    score_glow_threshold: str | None = None,
    score_glow_blur: str | None = None,
    score_glow_alpha: str | None = None,
    logo_max_w_ratio: str | None = None,
    logo_max_h_ratio: str | None = None,
    logo_bottom_ratio: str | None = None,
    badge_height: str | None = None,
    badge_gap: str | None = None,
    badge_anchor_x: str | None = None,
    badge_anchor_y: str | None = None,
    movie_weights: str | None = None,
    tv_weights: str | None = None,
    anime_movie_weights: str | None = None,
    anime_tv_weights: str | None = None,
    logo_language: str | None = None,
    sash_priority: str | None = None,
    muted: str | None = None,
    textless: str | None = None,
    score_color_mode: str | None = None,
    shape: str | None = None,
    landscape_art: str | None = None,
    badge_pos: str | None = None,
    debug: str | None = None,
    nocache: str | None = None,
):
    if not _key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized, your access key is not valid for this instance.")

    _check_type(type)
    # Forward Nuvio "{shape}" backdrop requests to /backdrop whenever this
    # instance has BACKDROP_MODE enabled, unless the URL explicitly opted out
    # with backdrop_delivery=off (short bdl=off).  When BACKDROP_MODE=off or
    # opted out, _normalise_shape refuses "backdrop" with 400 so Nuvio keeps
    # the addon's own backdrop art.
    if (shape or "").strip().lower() == "backdrop":
        _bd_delivery = (request.query_params.get("backdrop_delivery") or "").strip().lower()
        if _cfg.BACKDROP_MODE != "off" and _bd_delivery not in _BACKDROP_OPT_OUT_VALUES:
            return await get_backdrop(
                request,
                delivery_override=_bd_delivery,
                resolution_override=request.query_params.get("backdrop_resolution") or "",
            )
    # Refused here rather than inside build_request_config so a square request
    # costs nothing: it is answered before any id resolution or metadata fetch.
    shape = _normalise_shape(shape)

    # Done before anything reads imdb_id — the composite cache key is built from
    # it further down, and a literal "{imdb_id?}" baked into cache keys would
    # fragment the cache per client build.  tmdb_id gets the same reading: now
    # that an IMDb id alone renders, a client that leaves "{tmdb_id}" verbatim
    # for a title it has no TMDB id for is asking for the IMDb path, not
    # reporting a malformed id.
    imdb_id = _normalise_optional_id(imdb_id, "imdb_id")
    tmdb_id = _normalise_optional_id(tmdb_id, "tmdb_id")

    # An Up Next row's synthetic id is unwrapped first, so the rest of the
    # request sees the show's id exactly as a plain catalogue row sends it.
    stremio_id = _unwrap_stremio_id(stremio_id)

    # AIOMetadata's "{id}" is the raw Stremio meta id, and for an ordinary title
    # that IS the IMDb id ("tt0903747"). Generated templates no longer send
    # imdb_id — a required placeholder with no value nulls the whole url — so
    # when a template carries {id} and nothing else identifies the title to
    # IMDb, take it from there. Request-supplied and available before any
    # metadata fetch, so unlike an id discovered from TMDB later it is safe to
    # key the cache on: it makes the row shared with every other client that
    # sends an IMDb id, rather than a second row under the tmdb: form.
    #
    # Parsed here rather than in _resolve_anime_request because that returns
    # early when anime sources are disabled, and this is not an anime concern.
    if not imdb_id and stremio_id:
        _stremio_hint = stremio_id.strip()
        if _IMDB_ID_RE.match(_stremio_hint):
            imdb_id = _stremio_hint
    # Likewise a "tmdb:<id>" {id} names the TMDB entry when no tmdb_id came
    # with it — Nuvio fills {tmdb_id?} from one, but not from a wrapped one.
    if not tmdb_id and stremio_id:
        _tmdb_hint = _TMDB_STREMIO_ID_RE.match(stremio_id.strip())
        if _tmdb_hint:
            tmdb_id = _tmdb_hint.group(1)

    # -----------------------------------------------------------------------
    # Anime-native ids (AniList / Kitsu).
    #
    # A client that can supply one — AIOMetadata and similar advanced metadata
    # providers — gets art, titles, genres and a community score straight from
    # the anime provider, with no id conversion anywhere. Clients that only
    # speak imdb/tmdb/tvdb pass neither param and take the unchanged TMDB path.
    #
    # The anime id governs the ART and the metadata spine only. AIOMetadata
    # sends tmdb_id and imdb_id alongside it whenever it has them, and those are
    # worth keeping: MDBList ratings, awards, keywords, age rating and digital
    # release are all IMDb-keyed, and trending and movie release status are
    # TMDB-keyed. Discarding them leaves the info sash with nothing to say
    # beyond the foreign-language label. So enrichment still runs on whatever
    # ids the client supplied; only the art comes from the anime provider.
    #
    # `canonical_id` is the identity for the rating cache table: the IMDb id
    # when there is one (so the row is shared with the ordinary path), else the
    # "<namespace>:<id>" anime form, which can't collide with a bare TMDB id or
    # a tt-prefixed IMDb id. See _canonical_rating_id(); the stream id sent to
    # quality sources is resolved separately, after metadata.
    # -----------------------------------------------------------------------
    # Whether the TMDB id is the client's; one resolved from the IMDb id may
    # name an entry TMDB has deleted since (see the title-404 handler below).
    _tmdb_id_sent = bool(tmdb_id)
    anime_namespace, anime_id = _resolve_anime_request(anilist_id, kitsu_id, stremio_id, mal_id)
    if anime_namespace is None and not tmdb_id:
        _kitsu_match = await _imdb_id_as_anime(imdb_id, type, tmdb_key)
        if _kitsu_match is not None:
            # Rendered the way a kitsu: id is, IMDb id and all.
            anime_namespace, anime_id, imdb_id = "kitsu", _kitsu_match, ""
    is_anime = anime_namespace is not None
    anime_key = anime.namespaced_id(anime_namespace, anime_id) if is_anime else ""
    # True when Cinemeta (not TMDB) is the art and metadata spine for this
    # request — no TMDB key, or TMDB has no record for the IMDb id. Set by
    # _resolve_title_identity on the ordinary path; never for anime.
    use_cinemeta = False

    if is_anime:
        # A client that resolves its own pattern from the catalogue item's meta
        # id can only send the anime id — Nuvio's turns "kitsu:7442" into a
        # kitsu_id and nothing else — where AIOMetadata sends tmdb_id and
        # imdb_id alongside it. Without them there is no logo, no landscape
        # backdrop (the providers ship neither) and no IMDb/TMDB enrichment,
        # so fill in whatever the community mapping has. Only ever fills a
        # gap: an id the client did send is kept, as it is the client's own
        # answer for this item.
        if not tmdb_id or not imdb_id:
            _mapped = anime_ids.lookup(anime_namespace, anime_id, type)
            if (_mapped is not None and _mapped.tmdb_id and not tmdb_id
                    and tmdb_id_gone(_mapped.tmdb_id, type) and _HTTP_CLIENT is not None):
                # The mapping still names a TMDB entry TMDB has deleted (a
                # duplicate merged into another): the IMDb id beside it, as
                # for any request, else a fresh look by name below.
                _alt = None
                if _mapped.imdb_id:
                    try:
                        _alt = await resolve_imdb_to_tmdb(
                            _HTTP_CLIENT, _mapped.imdb_id, type, _resolve_tmdb_key(tmdb_key))
                    except IdResolveError:
                        _alt = None
                _alt_id = _alt["tmdb_id"] if _alt and _alt["tmdb_id"] != _mapped.tmdb_id else None
                _mapped = anime_ids.MappedIds(_alt_id, _mapped.imdb_id)
            if (_mapped is None or not _mapped.tmdb_id) and not tmdb_id and _HTTP_CLIENT is not None:
                # New releases reach the mapping weeks late: a later season
                # via its prequel, a new show by an exact TMDB name match.
                _found = await anime_resolve.resolve(
                    _HTTP_CLIENT, anime_namespace, anime_id, type, _resolve_tmdb_key(tmdb_key))
                if _found is not None:
                    _mapped = anime_ids.MappedIds(
                        _found.tmdb_id, (_mapped.imdb_id if _mapped else None) or _found.imdb_id)
            if _mapped is not None:
                tmdb_id = tmdb_id or _mapped.tmdb_id or ""
                imdb_id = imdb_id or _mapped.imdb_id or ""
        # Both are optional on this path, but must still be well-formed if sent.
        if imdb_id:
            _check_imdb_id(imdb_id)
        if tmdb_id:
            _check_tmdb_id(tmdb_id)
        has_tmdb_id = bool(tmdb_id)
        # Downstream art fetching, log lines and detection keys are written in
        # terms of tmdb_id. Keep the real one when supplied (better cache keys,
        # and it re-enables the TMDB-only lookups); otherwise stand in the
        # anime id so those paths keep working without a second id threaded
        # through them.
        if not tmdb_id:
            tmdb_id = anime_key
        _imdb_link_unverified = False
    else:
        # Either id identifies the title. tmdb_id selects the artwork and the
        # metadata spine directly; an imdb_id on its own is resolved to one
        # (TMDB's /find with a key, Cinemeta's moviedb_id without) before
        # anything else looks at it, so the rest of the pipeline — and the
        # composite cache key — sees the same identity a client sending both
        # would have produced. imdb_id alongside tmdb_id is kept only when TMDB
        # links that TMDB id to it (_imdb_id_under_tmdb).
        #
        # Missing both is the one thing that can't render, and the 400 names
        # both so a template author knows either would do. Handing the empty
        # string to the format checks was worse: it reported a missing id as
        # malformed, and named whichever param happened to be checked first.
        if tmdb_id:
            _check_tmdb_id(tmdb_id)
        if imdb_id:
            _check_imdb_id(imdb_id)
        if not tmdb_id and not imdb_id:
            _tvdb_request_id = _parse_tvdb_stremio_id(stremio_id)
            if _tvdb_request_id is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Missing required parameter: /poster needs tmdb_id or imdb_id "
                        "(or a tt..., tmdb:... or tvdb:... stremio_id) to identify the title. "
                        "Sending both is best: tmdb_id selects the artwork and "
                        "metadata, imdb_id adds the IMDb-keyed enrichment (Metahub "
                        "logo fallback, digital-release detection, stream-quality badges)."
                    ),
                )
            tmdb_id, type, use_cinemeta = await _resolve_tvdb_identity(
                _tvdb_request_id, type, _resolve_tmdb_key(tmdb_key)
            )
            _imdb_link_unverified = False
        else:
            tmdb_id, type, use_cinemeta, imdb_id, _imdb_link_unverified = (
                await _settle_title_identity(tmdb_id, imdb_id, type, _resolve_tmdb_key(tmdb_key))
            )
        has_tmdb_id = _TMDB_ID_RE.match(tmdb_id) is not None

    canonical_id = _canonical_rating_id(imdb_id, anime_key, tmdb_id)
    # A later season or cour asked for by its anime id: its TMDB and IMDb ids
    # are the whole show's, so a MyAnimeList, AniList or Kitsu score reached
    # through them is season 1's (see _fill_anime_scores).
    _anime_later_season = is_anime and (
        not anime_ids.is_series_start(anime_namespace, anime_id)
        or anime_resolve.resolved_as_sequel(anime_namespace, anime_id, type))

    # The MDBList lookup route — what we ask upstream, as opposed to what we key
    # the cache on. MDBList serves the same record under /imdb/… and /tmdb/…, so
    # a title with no IMDb id still has ratings, awards, keywords and an age
    # rating available; it just has to be asked for by its TMDB id.
    #
    # Anime takes the TMDB route too.  It was once kept off it, to spare a
    # catalogue that only ever showed the provider's score MDBList's awards
    # and sashes; but mapped anime reach MDBList by IMDb id anyway, so all the
    # exclusion still did was leave the TMDB-only ones (a new show, an
    # AIOMetadata URL without imdb_id) with no IMDb/TMDB/RT scores while the
    # same title by TMDB id had them.  The provider's own score is merged in
    # either way.
    if imdb_id:
        rating_provider, rating_media_id = "imdb", imdb_id
    elif has_tmdb_id:
        rating_provider, rating_media_id = "tmdb", tmdb_id
    else:
        rating_provider, rating_media_id = None, None

    # -----------------------------------------------------------------------
    # Single-user mode: check for a cached final poster first.
    # The cache key includes imdb_id and type; quality is intentionally
    # excluded because in single-user mode the quality tokens come from
    # AIOStreams (not from query params) and are themselves cached per-title.
    # If the caller passes an explicit quality= override this bypass is
    # skipped so they always get the exact poster they asked for.
    # -----------------------------------------------------------------------
    effective_tmdb_key    = _resolve_tmdb_key(tmdb_key)
    effective_mdblist_key = _resolve_mdblist_key(mdblist_key)

    # Only null the key when the request has no MDBList-resolvable identity at
    # all — that makes every downstream MDBList gate (cooldown, back-off,
    # coalescing, the fetch itself) skip naturally rather than needing a branch
    # at each one.
    #
    # This used to trigger on a missing IMDb id, which quietly made the lookup
    # unreachable for TMDB-only titles no matter how the fetch itself was
    # routed. It is now the absence of a route: an anime request that carries
    # neither an IMDb id nor a TMDB id. When AIOMetadata does send an IMDb id
    # alongside the anime id, the normal fetch runs and the provider score is
    # merged into its result, so the sash gets awards, keywords and an age
    # rating too.
    if rating_media_id is None:
        effective_mdblist_key = None

    # An anime request gets its art and metadata from the provider, so a TMDB
    # key is optional there even when a tmdb_id is supplied — it only unlocks
    # the extra TMDB-keyed lookups (trending, movie release status). The same
    # holds for a Cinemeta-spined request, which is how a key-less instance
    # renders at all.
    if not effective_tmdb_key and not is_anime and not use_cinemeta:
        raise HTTPException(
            status_code=400,
            detail=_no_tmdb_key_detail(imdb_id),
        )

    raw_params = {
        k: v for k, v in request.query_params.items()
        if k not in (
            "tmdb_id", "imdb_id", "anilist_id", "kitsu_id", "stremio_id",
            # mal_id resolves to the provider id above. anidb_id isn't a
            # source (AniDB's API is heavily restricted), but AIOMetadata
            # templates carry the full placeholder set. Excluded so their
            # presence — substituted or not — can't fragment the composite
            # cache key across otherwise identical requests.
            "mal_id", "anidb_id",
            "mdblist_key", "tmdb_key", "type",
            "quality", "season", "episode", "access_key", "debug", "nocache",
            "share",  # Configurator import marker; never a render setting.
            _GONE_RETRY,  # The one retry after a deleted TMDB id; see below.
            # Replaced below by the canonical value, for the same reason the
            # ids above are normalised first: "poster", "portrait", a literal
            # "{shape}" and no shape at all are one render, and left raw they
            # would be four composite cache entries of it.
            "shape",
        )
    }
    if shape != "portrait":
        raw_params["shape"] = shape
    rcfg = build_request_config(raw_params)
    if rcfg.poster_width != _cfg.POSTER_WIDTH:
        # Every art fetch below reads it: the right TMDB size, its own cache
        # key, fitted to this canvas.  Scoped to this request's task.
        set_poster_canvas(rcfg.poster_width)
    if rcfg.shape == "landscape":
        set_landscape_canvas(rcfg.landscape_width)

    # Anime is essentially always Japanese, so the foreign-language slot says
    # nothing here — but ranked highly (a reasonable choice for live-action,
    # where it is a real signal) it would mask every sash below it on every
    # anime title. Demote it to last rather than dropping it, so a title with
    # nothing else to say still gets a label; a user who removed the slot
    # entirely keeps it removed.
    #
    # Applied to rcfg itself rather than at the pick_sash call sites because
    # build_poster derives its own ordering from cfg.sash_priority, and that is
    # the one that ends up on the rendered poster.
    if is_anime and "foreign" in rcfg.sash_priority:
        rcfg.sash_priority = (
            [s for s in rcfg.sash_priority if s != "foreign"] + ["foreign"]
        )

    # Anime Provider Source only touches titles requested by an anime id; on
    # any other request it is the default, so those share one composite.
    # TMDB, Fanart and TVDB skip a later season, cour or special too: it maps
    # to its whole TMDB series, whose art is the first season's, so it keeps
    # its own cover.
    if not is_anime or (
            rcfg.anime_provider_art in ("tmdb", "fanart", "tvdb") and type != "movie"
            and not anime_ids.is_series_start(anime_namespace, anime_id)):
        rcfg.anime_provider_art = "provider"
    # The landscape Kitsu cover likewise, and only where there is a TMDB
    # backdrop it replaces: an entry TMDB doesn't have already falls back to
    # its provider's own wide art.
    if not is_anime or not has_tmdb_id:
        rcfg.landscape_anime_provider_art = "provider"

    # Operator force-refresh: ?nocache=1 skips the composite cache READ so a fresh
    # render is produced (and re-cached), letting an operator invalidate a single
    # title without flushing the whole cache.  Only honoured when an ACCESS_KEY is
    # configured (and therefore already validated above) so open instances can't
    # be made to burn CPU on forced re-renders.
    _force_refresh = bool(
        nocache and nocache.strip().lower() in ("1", "true", "yes") and _cfg.ACCESS_KEY
    )
    # ?debug=1 answers with JSON about a fresh pass, so it reads no composite,
    # rides no render and publishes none (it never finishes one to share).
    _debug = bool(debug and debug.strip() in ("1", "true"))

    # ------------------------------------------------------------------
    # Final poster cache — keyed on imdb_id, type, and a short hash of
    # all rendering parameters so different visual configs don't collide.
    # An explicit quality= override is keyed in by its tokens (see
    # _quality_override).  Skipped for ?debug=1.
    # ------------------------------------------------------------------
    effective_movie_weights = rcfg.movie_weights or _cfg.MOVIE_WEIGHTS
    effective_tv_weights    = rcfg.tv_weights    or _cfg.TV_WEIGHTS
    # Anime weights are opt-in: a URL naming neither scores its anime with the
    # two sets above, exactly as it did before the anime parameters existed.
    effective_anime_movie_weights = rcfg.anime_movie_weights or effective_movie_weights
    effective_anime_tv_weights    = rcfg.anime_tv_weights    or effective_tv_weights

    _anime_fill_wanted = _anime_sources_wanted(rcfg, (
        effective_movie_weights, effective_tv_weights,
        effective_anime_movie_weights, effective_anime_tv_weights))

    # An explicit quality= override (the Plex/Jellyfin sync scripts', or
    # "NONE" for none) renders those tokens and fetches nothing.  It is keyed
    # into the composite by the tokens it parses to, so it is cached and
    # coalesced like any poster: skipping the cache for it let any value,
    # valid or not, force a full render per request.
    _quality_override = parse_quality(quality) if quality else None
    if not _cfg.DISABLE_COMPOSITE_CACHE and not _debug:
        # Server-side detection settings affect the rendered output but aren't URL
        # params, so fold a signature into the hash.  Toggling detection or
        # changing its thresholds then auto-busts stale composites (and leaves
        # cache keys unchanged when the feature is off — backward compatible).
        if _cfg.TEXTLESS_TEXT_DETECTION:
            from text_detect import DETECT_RES_SIG
            _detect_sig = (
                f"|td={_cfg.PPOCR_BOX_THRESHOLD}:{_cfg.TEXTLESS_DETECTION_MAX_VOTES}:{DETECT_RES_SIG}"
                # Default on, so only the off state is keyed: enabling it by
                # default doesn't bust every composite on upgrade.
                f"{'' if _cfg.TEXTLESS_BACKDROP_FALLBACK else '|tbf=0'}"
            )
        else:
            _detect_sig = ""
        _poster_selection_sig = (
            f"|ps={_cfg.TMDB_POSTER_MIN_VOTES}:"
            f"{_cfg.TMDB_POSTER_MAX_SCORE_DROP:g}"
        )
        _rating_policy_sig = (
            f"|rp={_cfg.RATING_MIN_VOTES}:"
            f"{int(rcfg.fallback_to_imdb)}"
        )
        # The IMDb dataset changes the rendered score exactly the way
        # RATING_MIN_VOTES does, so flipping IMDB_DATASET_ENABLED has to bust
        # composites the same way. Appended only when the feature is on, so
        # instances that never enable it keep every existing cache entry.
        #
        # is_ready() rather than is_enabled(): on the first-ever start the
        # feature is on but the table is empty until the download lands, and
        # posters rendered in that window would otherwise be cached at "N/A"
        # for the full composite TTL.
        _dataset_sig = (
            f"|imdbds={int(imdb_dataset.is_ready())}:{_cfg.IMDB_DATASET_MIN_VOTES}"
            if imdb_dataset.is_enabled()
            else ""
        )
        _server_sig = "|server=" + _server_render_signature()
        # A Cinemeta-spined render is different art from the TMDB render of the
        # same ids, so the two must not share a composite entry. Appended only
        # on that path, so every existing TMDB entry keeps its key.
        _spine_sig = "|art=cinemeta" if use_cinemeta else ""
        # A render made with no MDBList key has no score, awards, keywords or
        # age rating baked in, and is never provisional (there was nothing to
        # fail).  Keyed on its own so that adding a key later re-renders it
        # rather than serving "N/A" for the rest of a composite TTL — up to
        # 90 days for a Physical release.  Appended only when the key is
        # absent, so every keyed entry keeps its key.  Anime is exempt: its
        # score comes from the provider, key or no key.
        _mdb_sig = "|mdb=0" if (not effective_mdblist_key and not is_anime) else ""
        # Likewise for a TMDB key on the anime path.  An ordinary title without
        # a key is a Cinemeta-spined render and carries |art=cinemeta already,
        # but an anime title keeps its provider spine either way — the key only
        # decides whether TMDB's logo list (and backdrops, in landscape) come
        # with it.  Without this, anime composites rendered with the text
        # title would outlive the key being added.
        _tmdb_sig = "|tmdb=0" if (not effective_tmdb_key and is_anime) else ""
        # Anime scores became season-true (Jikan, a new season's own AniList
        # score) with the first season's as fallback, and a TMDB-id request
        # stopped taking a special for the first season; the marker moves
        # anime that draw or weight those scores off composites made before.
        _season_sig = "|as=2" if (_anime_fill_wanted and (
            is_anime or anime_ids.reverse_lookup(type, tmdb_id if has_tmdb_id else None,
                                                 imdb_id or None))) else ""
        # TMDB-only anime ask MDBList now; their composites drew without it.
        _anime_tmdb_sig = "|amt=1" if (is_anime and has_tmdb_id and not imdb_id) else ""
        _quality_sig = ("" if _quality_override is None
                        else "|q=" + ",".join(_quality_override))
        _params_hash = hashlib.sha256(
            (
                _render_config_signature(rcfg)
                + _quality_sig
                + _detect_sig
                + _poster_selection_sig
                + _rating_policy_sig
                + _dataset_sig
                + _server_sig
                + _spine_sig
                + _mdb_sig
                + _tmdb_sig
                + _season_sig
                + _anime_tmdb_sig
                # Which award lists (award_lists.py) the title is on: a list
                # update re-renders the posters it changes and no others (or,
                # for a request without an IMDb id, every one).
                + award_lists.signature(imdb_id or None)
            ).encode()
        ).hexdigest()[:16]
        # The anime key has to be part of this: the same imdb/tmdb pair renders
        # different art depending on whether an anime id came with it, so the
        # two must not share a composite cache entry.
        # Non-anime uses canonical_id rather than the raw imdb_id so a TMDB-only
        # title gets "tmdb:1698026:…" instead of a leading empty segment. For a
        # title that has an IMDb id the two are the same string, so existing
        # cache entries stay valid.
        final_cache_key = (
            f"{anime_key}:{imdb_id}:{tmdb_id}:{type}:{_params_hash}"
            if is_anime
            else f"{canonical_id}:{tmdb_id}:{type}:{_params_hash}"
        )
        _cached_entry = None
        # Before the in-memory lookup: an operator's art change made on another
        # worker drops this worker's copies of that title here, not only when
        # something renders.  A clock check, and one row every few seconds.
        art_overrides.refresh()
        if not _force_refresh:
            _cached_entry = get_cached_final_poster_l1(final_cache_key) or await _db_call(
                get_cached_final_poster_entry, final_cache_key
            )
        if _force_refresh:
            logger.info(f"Force refresh (nocache) for {final_cache_key} — bypassing cache read")
        # A hit may predate a drawing change it shows (_RENDER_REVISIONS).
        # Only looked into when a revision covers these settings at all, so
        # the common hit pays nothing for it.
        if _cached_entry is not None:
            _revisions = _revisions_applying(rcfg)
            if _revisions:
                _meta = get_cached_final_poster_render_meta_l1(final_cache_key) or await _db_call(
                    get_cached_final_poster_render_meta, final_cache_key
                )
                _stale_rev = _meta and _composite_is_stale(_revisions, rcfg, *_meta)
                if _stale_rev:
                    logger.info(f"Final poster cache stale for {final_cache_key} "
                                f"(render revision {_stale_rev}) — re-rendering")
                    _cached_entry = None
        if _cached_entry is not None:
            cached_jpeg, _cached_expires_at, *_rest = _cached_entry
            _cached_provisional = bool(_rest and _rest[0])
            logger.info(f"Final poster cache hit for {final_cache_key}"
                        + (" (provisional)" if _cached_provisional else ""))
            # A provisional render is kept only for PROVISIONAL_CACHE_TTL, and
            # is answered as one: no validator, a short max-age.
            return _poster_response(
                request, cached_jpeg, final_cache_key, _cached_provisional, _cached_expires_at
            )
    else:
        final_cache_key = None

    # ------------------------------------------------------------------
    # Request coalescing: if another request in this worker is already
    # rendering the same poster, await its result instead of duplicating
    # the pipeline.  ?debug=1 requests (final_cache_key=None) are always
    # rendered independently.
    #
    # Checked here, so a burst skips the rating bookkeeping below, and again
    # just before render admission, where this request publishes its own
    # future.  Publishing there rather than here means nothing can raise
    # between the future becoming visible and the try that resolves it; the
    # second check covers the rating wait in between.
    # ------------------------------------------------------------------
    _render_fut: "asyncio.Future[tuple[bytes, bool, int | None]] | None" = None
    if final_cache_key is not None:
        _coalesced = await _ride_inflight_render(request, final_cache_key)
        if _coalesced is not None:
            return _coalesced

    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    client = _HTTP_CLIENT

    # Declare globals that are both read and written in this function so Python
    # doesn't complain about use-before-global-declaration.
    global _mdblist_active_key_idx

    cached_rating = await _db_call(get_cached_rating, canonical_id)

    if cached_rating is not None:
        (
            cached_ratings_dict,
            cached_genre,
            cached_release_date,
            cached_award_wins,
            cached_award_noms,
            cached_awards_fetched,
            cached_festival_keyword,
            cached_age_rating,
            cached_is_cult,
            cached_is_true_story,
            cached_is_metacritic,
        ) = cached_rating
        # Globe / Emmy labels come from the TMDB id alone, so they are rebuilt
        # here rather than read back: a stored label outlives its own
        # correction, and rows written before movie and TV ids were kept in
        # separate namespaces carry an "Emmy Winner" for Back to the Future.
        cached_award_wins, cached_award_noms = reconcile_cached_awards(
            cached_award_wins, cached_award_noms, tmdb_id, type,
        )
    else:
        cached_ratings_dict     = None
        cached_genre            = None
        cached_release_date     = None
        cached_award_wins       = []
        cached_award_noms       = []
        cached_awards_fetched   = False
        cached_festival_keyword = None
        cached_age_rating       = None
        cached_is_cult          = False
        cached_is_true_story    = False
        cached_is_metacritic    = False

    release_date_for_quality_ttl = cached_release_date
    rating_already_cached        = cached_rating is not None

    # ------------------------------------------------------------------
    # Rating fetch coalescing + back-off
    #
    # Goal: ensure at most one MDBList call per canonical_id per worker at a
    # time, and suppress repeated failures with key-scoped cooldowns.
    #
    # Back-off check: if a recent fetch failed, skip that title-key pair
    # until its escalating retry delay expires.
    #
    # Coalescing: if another coroutine in this worker is already fetching
    # the same canonical_id, wait for its asyncio.Event, then re-read the DB.
    # If it succeeded we get the cached data for free; if it failed we
    # re-check the back-off (now set by the other coroutine) before
    # deciding whether to attempt our own call.
    # ------------------------------------------------------------------
    _rating_event_to_set: asyncio.Event | None = None
    _rating_backoff_active = False  # set when backoff nullifies the key; used to suppress final-poster caching
    _mdblist_unavailable_reason = "no API key configured"

    if not rating_already_cached and effective_mdblist_key:
        _loop_now = asyncio.get_running_loop().time()

        # Per-key cooldown: a cooling key, configured or request-supplied, hands
        # over to a healthy configured key; with none, the fetch is skipped.
        if effective_mdblist_key and _loop_now < _mdblist_key_cooldown.get(effective_mdblist_key, 0.0):
            _cooling_key = effective_mdblist_key
            _replacement = _next_mdblist_server_key(_cooling_key, _loop_now)
            if _replacement is not None:
                effective_mdblist_key = _replacement
                logger.info(
                    f"MDBList key rotated to key #{_mdblist_active_key_idx + 1} for {canonical_id}"
                )
            else:
                _remaining = _mdblist_key_cooldown.get(_cooling_key, 0.0) - _loop_now
                logger.debug(
                    f"Rating fetch for {canonical_id} skipped "
                    f"(selected MDBList key cooling down; {_remaining:.0f}s remaining)"
                )
                effective_mdblist_key = None
                _rating_backoff_active = True
                _mdblist_unavailable_reason = "selected key is cooling down"

        # Per-title and key backoff (network failures, or this title-key pair's last 429).
        if effective_mdblist_key:
            _retry_key = _rating_retry_key(canonical_id, effective_mdblist_key)
            _backoff_until = _rating_backoff.get(_retry_key)
            if _backoff_until is not None:
                if _loop_now < _backoff_until:
                    logger.debug(f"Rating fetch for {canonical_id} skipped (MDBList back-off active for selected key)")
                    effective_mdblist_key = None
                    _rating_backoff_active = True
                    _mdblist_unavailable_reason = "selected key is in back-off for this title"
                else:
                    del _rating_backoff[_retry_key]       # expired — allow a fresh attempt
                    _rating_fail_count.pop(_retry_key, None)  # reset escalation for clean slate

    if not rating_already_cached and effective_mdblist_key:
        _inflight_event = _rating_fetch_inflight.get(canonical_id)
        if _inflight_event is not None:
            # Another coroutine is mid-fetch — wait and piggyback on its result.
            logger.info(f"Rating fetch coalesced for {canonical_id} — awaiting in-flight fetch")
            await _inflight_event.wait()
            _refreshed = await _db_call(get_cached_rating, canonical_id)
            if _refreshed is not None:
                (
                    cached_ratings_dict,
                    cached_genre,
                    cached_release_date,
                    cached_award_wins,
                    cached_award_noms,
                    cached_awards_fetched,
                    cached_festival_keyword,
                    cached_age_rating,
                    cached_is_cult,
                    cached_is_true_story,
                    cached_is_metacritic,
                ) = _refreshed
                cached_award_wins, cached_award_noms = reconcile_cached_awards(
                    cached_award_wins, cached_award_noms, tmdb_id, type,
                )
                rating_already_cached        = True
                release_date_for_quality_ttl = cached_release_date
                logger.info(f"Rating coalesce succeeded for {canonical_id} — using cached result")
            else:
                # The owner already made the MDBList attempt for this title.
                # If it did not produce a cache row, do not launch a second
                # same-content request from a waiter in the same burst.
                logger.debug(
                    f"Rating fetch for {canonical_id} suppressed after coalescence "
                    "(owner did not cache rating)"
                )
                effective_mdblist_key = None
                _rating_backoff_active = True
                _mdblist_unavailable_reason = "coalesced fetch did not cache rating"
        else:
            # First request for this canonical_id — claim the fetch slot.
            _rating_event_to_set              = asyncio.Event()
            _rating_fetch_inflight[canonical_id] = _rating_event_to_set

    # A request with no MDBList route (anime carrying neither an IMDb nor a TMDB
    # id) nulls the key deliberately, so this would be noise rather than a warning.
    if not rating_already_cached and not effective_mdblist_key and rating_media_id:
        logger.warning(
            f"MDBList unavailable for {canonical_id}: {_mdblist_unavailable_reason} — "
            "poster will be served without rating/award data."
        )

    _anime_scores_pending = False

    async def _with_anime_scores(ratings):
        nonlocal _anime_scores_pending
        if not _anime_fill_wanted:
            return ratings
        # The request's own site's score is already in *ratings* when the
        # provider has one; asked for here too, a new season it hasn't scored
        # yet takes the first season's.
        ratings, pending = await _fill_anime_scores(
            client, ratings, _anime_fill_wanted,
            media_type=type, tmdb_id=tmdb_id if has_tmdb_id else None, imdb_id=effective_imdb_id,
            own=(anime_namespace, anime_id) if is_anime else None,
            later_season=_anime_later_season,
            own_mal_id=tmdb_data.get("anime_mal_id") if is_anime else None)
        _anime_scores_pending = _anime_scores_pending or pending
        return ratings

    _custom_ratings_missing = False

    async def _with_custom_ratings(ratings):
        # Only the sources this title's badges (by kind, as rating_badge_kinds
        # narrows them below) and weight set use.
        nonlocal _custom_ratings_missing
        _series = type in ("tv", "series")
        _kind = ("s" if _series else "f") if is_anime or is_anime_rated(ratings) else "t" if _series else "m"
        sources = custom_ratings.wanted(_cfg.CUSTOM_RATING_SOURCES, rating_badges.for_kind(
            rcfg.rating_badges, rcfg.rating_badge_kinds, _kind) if _shows_rating_badges(rcfg) else "",
            _weights_for(ratings) if _shows_rating_score(rcfg) else None)
        ratings, missing = await custom_ratings.merge(
            client, ratings, sources, media_type=type, imdb_id=effective_imdb_id,
            tmdb_id=tmdb_id if has_tmdb_id else None, title=title, year=release_year)
        _custom_ratings_missing = _custom_ratings_missing or missing
        return ratings

    def _weights_for(ratings: dict) -> dict:
        return _select_rating_weights(
            ratings, type, anime_native=is_anime,
            movie_weights=effective_movie_weights,
            tv_weights=effective_tv_weights,
            anime_movie_weights=effective_anime_movie_weights,
            anime_tv_weights=effective_anime_tv_weights,
        )

    # Secondary preferred language, only when the chosen priority actually uses it.
    _effective_secondary = (
        rcfg.logo_language_secondary
        if logo_priority_uses_custom(rcfg.logo_priority)
        else ""
    )

    if final_cache_key is not None:
        # Riding someone else's render (or cancelled while waiting for it),
        # this request will not fetch the rating it may have claimed above.
        try:
            _coalesced = await _ride_inflight_render(request, final_cache_key)
        except BaseException:
            if _rating_event_to_set is not None:
                _rating_event_to_set.set()
                _rating_fetch_inflight.pop(canonical_id, None)
            raise
        if _coalesced is not None:
            if _rating_event_to_set is not None:
                _rating_event_to_set.set()
                _rating_fetch_inflight.pop(canonical_id, None)
            return _coalesced
        # No await from here to the try below that resolves it.
        _render_fut = asyncio.get_running_loop().create_future()
        # Suppress asyncio's "Future exception was never retrieved" warning when
        # the render fails and no other request is coalesced onto this future.
        _render_fut.add_done_callback(
            lambda f: f.exception() if not f.cancelled() and f.exception() else None
        )
        _render_inflight[final_cache_key] = _render_fut

    # Render admission: everything above was cache lookups and coalescing
    # bookkeeping; from here on the request talks to upstream APIs and
    # composites, and only POSTER_RENDER_CONCURRENCY of those run at once.
    # Released in the finally block below.
    global _active_poster_renders, _renders_queued
    _render_sem = _get_render_semaphore()
    if _render_sem.locked():
        logger.debug(
            f"Render for tmdb_id={tmdb_id} queued: "
            f"{_cfg.POSTER_RENDER_CONCURRENCY} renders already in flight"
        )
    _renders_queued += 1
    try:
        _admitted = await _acquire_render_slot(_render_sem)
        if _admitted and await request.is_disconnected():
            # The client gave up while this waited its turn: rendering now
            # would only push the next poster further back.  Riders, if any,
            # render for themselves (they are still connected, or they would
            # not be waiting).
            _render_sem.release()
            _admitted = None
    except BaseException:
        # Cancelled while queued (shutdown, mostly). Nothing has been touched
        # yet, but the coalescing future was already published and anyone
        # riding it must not wait forever.
        _unpublish_render(final_cache_key, _render_fut)
        if _rating_event_to_set is not None:
            _rating_event_to_set.set()
            _rating_fetch_inflight.pop(canonical_id, None)
        raise
    finally:
        _renders_queued -= 1
    if not _admitted:
        # Turned away (or the client left): nothing touched yet beyond the
        # published future and the claimed rating fetch.
        if _admitted is False and _render_fut is not None and not _render_fut.done():
            _render_fut.set_exception(_RenderBusy(final_cache_key))
        _unpublish_render(final_cache_key, _render_fut)
        if _rating_event_to_set is not None:
            _rating_event_to_set.set()
            _rating_fetch_inflight.pop(canonical_id, None)
        if _admitted is False:
            return _render_busy_response()
        return Response(status_code=499, headers={"Cache-Control": "no-store"})
    _active_poster_renders += 1
    # Whether this request holds its render slot: given back while it waits on
    # a quality source (wait_for_quality), so the finally releases only a
    # slot it has.
    _slot_held = True
    # The IMDb id Metahub art was probed under, if any: a 404 on that art
    # forgets the probe (see the HTTPStatusError handler below).  It may be
    # TMDB's IMDb id, not one the request carried.
    _metahub_probe_id = None
    try:
        # True only while we are actually rendering the anime provider's cover
        # art, which is what the art-specific rules key off. Distinct from
        # is_anime, which stays true for a request that fell back to TMDB art.
        using_anime_art = False
        _anime_art_missing = False
        _cinemeta_missing = False
        _tmdb_tv_spine = False   # Horror comes from MDBList/keywords on this path only
        # Rom-Com is derived on TMDB's and the anime providers' genres only:
        # IMDb (Cinemeta) and TVDB put Romance on plain sitcoms (Friends).
        _derive_romcom = True
        if is_anime:
            # Neither provider ships title logos, so when a tmdb_id came with
            # the request pull TMDB's metadata alongside — purely for its logo
            # list, which is language-aware and has good anime coverage. The
            # art, title, genres, dates and score still come from the anime
            # provider. This is cached for a week and coalesced, so the
            # amortised cost is one extra call per title per week.
            _anime_meta, _logo_meta = await asyncio.gather(
                anime.fetch_anime_metadata(client, anime_namespace, anime_id),
                _coalesced_fetch_poster_metadata(
                    client, tmdb_id, effective_tmdb_key, type,
                    rcfg.logo_language, _effective_secondary,
                ) if (has_tmdb_id and effective_tmdb_key) else _resolved(None),
                return_exceptions=True,
            )
            if isinstance(_anime_meta, BaseException):
                logger.warning(f"Anime metadata fetch failed for {anime_key}: {_anime_meta}")
                _anime_meta = None
            # A failed logo lookup is never fatal — it just means no logo.
            if isinstance(_logo_meta, BaseException):
                logger.warning(f"TMDB logo lookup failed for {tmdb_id}: {_logo_meta}")
                if (isinstance(_logo_meta, httpx.HTTPStatusError)
                        and _is_tmdb_title_404(_logo_meta, "movie" if type == "movie" else "tv", tmdb_id)):
                    # Deleted on TMDB: the next request resolves past it.
                    mark_tmdb_id_gone(tmdb_id, type, imdb_id or None)
                _logo_meta = None

            using_anime_art = _anime_meta is not None
            if _anime_meta is None and _logo_meta is not None:
                # The provider has no entry, or was throttled or unreachable.
                # TMDB's metadata is already in hand (fetched for the logo), so
                # serve its art rather than dropping to a genre canvas — a
                # strictly better poster, and it degrades gracefully if the
                # provider has an outage. Rendering reverts to the normal TMDB
                # rules; only the anime-specific ART behaviour is skipped.
                logger.info(
                    f"No {anime_namespace} entry for {anime_key} — falling back to TMDB art"
                )
                _anime_meta = _logo_meta
                _anime_art_missing = True
            elif _anime_meta is None:
                # Nothing from either source — same genre canvas path a TMDB
                # title with no art takes.
                _anime_meta = anime.empty_metadata(anime_namespace)
                _anime_art_missing = True
            else:
                _anime_art_missing = False

            (
                genre_ids, is_textless, logos, release_year, title,
                poster_path, backdrop_path, tmdb_data,
            ) = _anime_meta
            if using_anime_art and _logo_meta is not None:
                logos = _logo_meta[2]
                if rcfg.shape == "landscape":
                    # Neither provider ships a backdrop — one cover image is
                    # all they have — so the landscape branch below had
                    # nothing to draw on and fell through to the genre
                    # canvas.  TMDB's backdrops are already in hand from the
                    # logo lookup; the cover stays the portrait art.
                    backdrop_path = _logo_meta[6]
                    tmdb_data = {
                        **tmdb_data,
                        "text_backdrop_path": _logo_meta[7].get("text_backdrop_path"),
                        # Its backdrop pools too, for landscape_poster_pick.
                        "poster_pools": _logo_meta[7].get("poster_pools"),
                    }
                # The providers carry no IMDb id; TMDB's, when the request came
                # without one, is what Metahub's background, MDBList's ratings
                # and the quality lookup go by, as for a mapped title.
                if not tmdb_data.get("imdb_id") and _logo_meta[7].get("imdb_id"):
                    tmdb_data = {**tmdb_data, "imdb_id": _logo_meta[7]["imdb_id"]}
            # The user's choice of poster for a title requested by an anime id
            # (anime_provider_art; the parser keeps landscape on "provider",
            # which draws TMDB's backdrops already).  Without a counterpart in
            # the mapping the requested provider's cover stays.
            _apa = rcfg.anime_provider_art
            if (using_anime_art and _apa in ("tmdb", "fanart", "tvdb")
                    and _logo_meta is not None and (_logo_meta[5] or _logo_meta[6])):
                # TMDB's art under the ordinary rules from here on (textless
                # pick, backdrop rescue, text scan, operator overrides, and
                # the fanart/TVDB source below); the provider stays the
                # metadata spine: title, genres, dates, score.
                is_textless, poster_path, backdrop_path = (
                    _logo_meta[1], _logo_meta[5], _logo_meta[6])
                tmdb_data = {**tmdb_data,
                             **{k: _logo_meta[7].get(k) for k in _TMDB_POSTER_ART_KEYS}}
                using_anime_art = False
                logger.info(f"{anime_key}: TMDB art for {tmdb_id} (anime_provider_art={_apa})")
            elif using_anime_art and _apa in anime.NAMESPACES and _apa != anime_namespace:
                if _apa == "kitsu":
                    _other_id = anime_ids.kitsu_for_anilist(anime_id)
                else:
                    # Kitsu folds some entries AniList keeps apart; only an
                    # unambiguous pair is taken.
                    _candidates = anime_ids.anilist_for_kitsu(anime_id)
                    _other_id = _candidates[0] if len(_candidates) == 1 else None
                _other = (await anime.fetch_anime_metadata(client, _apa, _other_id)
                          if _other_id is not None else None)
                if _other is not None and _other[5]:
                    poster_path = _other[5]
                    logger.info(f"{anime_key}: {_apa} cover from {_apa}:{_other_id}")
                elif _other_id is not None and not anime.known_miss(_apa, _other_id):
                    # Throttled or unreachable: the requested provider's cover
                    # for now, on a provisional render that asks again soon.
                    _anime_art_missing = True
        elif use_cinemeta:
            # Cinemeta is the spine: art, title, genres, dates and status all
            # come from its one document, shaped like a TMDB title with no
            # textless poster (see cinemeta.normalise), so the ordinary
            # backdrop-to-portrait, original-art and logo rules apply unchanged.
            _cm_meta = await cinemeta.fetch_cinemeta_metadata(client, imdb_id, type)
            if _cm_meta is None:
                # TVDB lists titles neither TMDB nor Cinemeta do (small
                # documentaries, parodies, web series), and a request carrying
                # only a tvdb: id lands here with no IMDb id at all.  Same
                # tuple shape, so nothing below needs to know.
                _cm_meta = await tvdb.fetch_tvdb_metadata(
                    client, media_type=type,
                    tvdb_id_hint=_parse_tvdb_stremio_id(tmdb_id),
                    imdb_id=imdb_id or None, language=rcfg.logo_language,
                )
            if _cm_meta is None:
                # No entry, or Cinemeta is unavailable — the genre canvas, and
                # the render is kept out of the composite cache (below) so an
                # outage isn't pinned for the cache TTL.
                logger.info(f"Cinemeta has nothing for {imdb_id or tmdb_id} — fallback canvas will be served")
                _cm_meta = cinemeta.empty_metadata()
                _cinemeta_missing = True
            (
                genre_ids, is_textless, logos, release_year, title,
                poster_path, backdrop_path, tmdb_data,
            ) = _cm_meta
            _derive_romcom = False
        else:
            genre_ids, is_textless, logos, release_year, title, poster_path, backdrop_path, tmdb_data = (
                await _coalesced_fetch_poster_metadata(
                    client, tmdb_id, effective_tmdb_key, type, rcfg.logo_language,
                    _effective_secondary,
                )
            )
            _tmdb_tv_spine = type in ("tv", "series")
            if _tmdb_tv_spine:
                genre_ids = _with_mdblist_tv_horror(genre_ids, tmdb_id)
        if _derive_romcom:
            genre_ids = _cfg.with_derived_genres(genre_ids)
        # Canonical IMDb id for downstream lookups (e.g. TVDB remoteid resolution):
        # the request param if supplied, else the one TMDB returned in external_ids.
        # Optional: TMDB returns imdb_id: null for titles it has no IMDb link for.
        effective_imdb_id = (imdb_id or "").strip() or tmdb_data.get("imdb_id") or None

        # ------------------------------------------------------------------
        # Quality tokens — cache checked exactly once here; fetch fn only writes.
        #
        # This runs *after* metadata on purpose. The id a quality source will
        # recognise is not always one the caller sent: for an ordinary title
        # whose URL carries no imdb_id, the IMDb id TMDB just returned is the
        # only thing Torrentio/Comet/AIOStreams/QualiCache can be asked about.
        # Resolving quality before metadata would have silently dropped the
        # badges from every normally-linked title the moment generated templates
        # stopped sending imdb_id.
        #
        # quality_id is None when nothing upstream would recognise the title —
        # then the lookup is skipped rather than issued in a form that can only
        # 404. An explicit quality= override needs no lookup and is unaffected.
        # ------------------------------------------------------------------
        quality_id = _quality_identity(imdb_id, anime_key, effective_imdb_id)

        if _quality_override is not None:
            quality_tokens = list(_quality_override)
            cached_tokens  = None
        elif quality_id is None:
            cached_tokens  = None
            quality_tokens = []
        else:
            cached_tokens  = get_cached_quality(quality_id, release_date_for_quality_ttl)
            quality_tokens = cached_tokens or []

        # A quality source is available when the backend QUALITY_SOURCE selects has
        # the settings it needs — AIOStreams URL + auth, SCRAPER_URL, or QUALICACHE_URL.
        _has_quality_source = quality_source_configured()
        _quality_cooldown_active = _has_quality_source and (
            _quality_backoff_remaining() > 0 or _quality_title_cooling(quality_id)
        )

        # The landscape renderer draws graphic badges and no other quality mode,
        # which _uses_quality knows: fetching tokens it would drop buys nothing
        # and costs plenty — wait_for_quality would block every landscape request
        # on a provider whose answer is thrown away, and a pending fetch would
        # keep the composite out of the cache.
        _is_landscape = rcfg.shape == "landscape"

        # Nothing on this poster shows quality (no badges, age rating only, or
        # graphic badges limited to certificate / network / studio): no fetch,
        # no wait, and nothing pending to keep the composite out of the cache.
        _wants_quality = _uses_quality(rcfg)
        quality_needs_fetch = (
            _wants_quality
            and _quality_override is None
            and quality_id is not None
            and cached_tokens is None
            and _has_quality_source
            and not _quality_cooldown_active
        )

        quality_pending = bool(
            _wants_quality
            and _quality_cooldown_active
            and quality_id is not None
            and cached_tokens is None
        )
        if quality_needs_fetch and not rcfg.wait_for_quality:
            # Fire-and-forget background fetch — poster is served immediately
            # without badges; the cache will be warm on the next request.
            # Torrentio, Comet and AIOStreams all accept an anime-native stream id
            # ("kitsu:12345:1") because that is exactly what Stremio sends them
            # for Kitsu-catalogue items, so that form passes straight through and
            # the quality badge keeps working without an IMDb id.
            if quality_id not in _quality_bg_inflight:
                _quality_bg_inflight.add(quality_id)
                _spawn_background(
                    _background_quality_fetch(
                        quality_id, type, season, episode,
                        release_date_for_quality_ttl,
                    )
                )
                logger.info(f"Quality fetch deferred to background for {quality_id}")
            else:
                logger.info(f"Quality background fetch already in progress for {quality_id}")
            quality_needs_fetch = False
            quality_pending = True
        _text_titles = tuple(dict.fromkeys(
            value for value in (title, tmdb_data.get("original_title")) if value
        ))

        # Resolve genre string from TMDB genre_ids immediately — this is always
        # available regardless of MDBlist status, so we can use it as a reliable
        # fallback if the rating fetch fails or is skipped entirely.
        _genre_priority = (
            _cfg.ANIME_GENRE_PRIORITY if is_anime else _cfg.GENRE_PRIORITY
        )
        _tmdb_genre = _cfg.genre_label(genre_ids, _genre_priority)

        # Backdrop fallback: when no null-language textless poster exists, use
        # the landscape backdrop cropped to portrait.  Backdrops are almost always
        # textless by design and TMDB coverage is near-universal, so this recovers
        # the vast majority of titles that would otherwise fall back to a textual
        # poster — OR, when no poster art exists at all, a genre-tinted canvas.
        #   poster missing entirely  → prefer backdrop over the canvas
        #   poster exists with text  → prefer backdrop over the text-burned poster
        # Random pick among TMDB's top textless posters.  Also the fallback
        # when fanart.tv (which picks its own, below) has nothing.  Rows cached
        # before pools existed keep the default pick until their weekly refresh.
        if (rcfg.poster_pick == "random" and is_textless
                and not using_anime_art and not use_cinemeta):
            _pool = (tmdb_data.get("poster_pools") or {}).get("textless") or []
            if len(_pool) > 1:
                poster_path = random.choice(_pool)
                logger.info(f"Random textless poster for {tmdb_id}: {poster_path}")

        _use_backdrop = bool(backdrop_path) and (poster_path is None or not is_textless)
        if _use_backdrop:
            logger.info(f"No textless poster for {tmdb_id} — using backdrop crop as portrait fallback")
            is_textless = True          # backdrop is textless; enable logo compositing

        # Original-art mode: serve a TMDB poster (title baked into the art) as-is.
        # Override the textless/backdrop selection, force is_textless=False so the
        # existing gates skip our logo, text detection and the backdrop rescue.
        # Poster language reuses logo_priority (there's no text fallback here).
        # "native" is the REQUEST's logo_language (selected from poster_langs at
        # render time, so it isn't baked to whatever language first cached this
        # title).  Both fall back to the primary poster; off if none exist.
        _plangs    = tmdb_data.get("poster_langs") or {}
        _p_default = tmdb_data.get("original_poster_path")
        _original_lang = tmdb_data.get("original_language") or ""
        _poster_language_order = image_language_order(
            rcfg.logo_language, _original_lang, rcfg.logo_priority, _effective_secondary
        )
        _ranked_langs = [language for language in _poster_language_order
                         if _plangs.get(language)]
        _ranked_posters = [_plangs[language] for language in _ranked_langs]
        # art_source only matters when the language that wins is English (or
        # none does) — the two TMDB English poster candidates (editorial
        # primary vs community top-rated) can differ meaningfully.  For other
        # languages TMDB has no separate "primary" concept so we always use the
        # vote-ranked poster regardless of art_source.
        _use_primary = (
            (not _ranked_langs or _ranked_langs[0] == "en")
            and rcfg.original_art_source == "primary"
        )
        if _use_primary:
            _orig_art = _p_default or next(iter(_ranked_posters), None)
        else:
            _orig_art = next(iter(_ranked_posters), None) or _p_default
        if rcfg.poster_pick == "random" and _ranked_langs:
            _pool = ((tmdb_data.get("poster_pools") or {}).get("langs") or {}).get(
                _ranked_langs[0]) or []
            if _pool:
                _orig_art = random.choice(_pool)
                logger.info(f"Random original-art poster for {tmdb_id}: {_orig_art}")
        _use_original_art = rcfg.use_original_art and bool(_orig_art)
        if _use_original_art:
            poster_path   = _orig_art
            is_textless   = False
            _use_backdrop = False
            logger.info(f"Original-art mode for {tmdb_id} — poster {poster_path} "
                        f"(priority={rcfg.logo_priority})")

        # fanart.tv poster source.  Textless mode swaps in a textless fanart.tv
        # poster and treats it like a TMDB textless one (our logo on top, text
        # scan, backdrop rescue); it wins over the backdrop fallback too.
        # Original-art mode swaps in a poster in the logo-priority language and
        # serves it as-is.  TMDB's pick stands when fanart has none.
        # Which source applies is chosen per media type, and for anime:
        # requested by anime id, or TMDB's Animation genre on a
        # Japanese-language original.
        _is_anime_title = is_anime or (16 in genre_ids and _original_lang == "ja")
        _poster_source = _source_for(rcfg, "poster_source", type, _is_anime_title)
        if is_anime and _apa in ("tmdb", "fanart", "tvdb"):
            # A title requested by an anime id on TMDB art (by choice, or as
            # the provider's fallback) takes the source picked for those.
            _poster_source = _apa
        _fanart_wanted = _poster_source == "fanart"
        if (_fanart_wanted and not using_anime_art
                and not use_cinemeta):
            from fanart import fanart_poster_url
            _fa_url = await fanart_poster_url(
                client, media_type=type, tmdb_id=tmdb_id, imdb_id=effective_imdb_id,
                random_top=rcfg.poster_pick == "random",
                languages=_poster_language_order if rcfg.use_original_art else None,
            )
            if _fa_url:
                poster_path       = _fa_url
                _use_backdrop     = False
                _use_original_art = rcfg.use_original_art
                is_textless       = not _use_original_art
                logger.info(f"fanart.tv poster for {tmdb_id}: {_fa_url}"
                            f"{' (original art)' if _use_original_art else ''}")

        # TVDB poster source: its best no-language poster (textless in
        # practice), treated like a TMDB textless one; or under original art
        # its best poster in the request's language order, served as-is.
        # TMDB's pick stands when TVDB has none.
        if (_poster_source == "tvdb" and not using_anime_art
                and not use_cinemeta):
            _tv_url = await tvdb.tvdb_poster_url(
                client, media_type=type, tmdb_id=tmdb_id, imdb_id=effective_imdb_id,
                languages=_poster_language_order if rcfg.use_original_art else None,
                random_top=rcfg.poster_pick == "random",
            )
            if _tv_url:
                poster_path       = _tv_url
                _use_backdrop     = False
                _use_original_art = rcfg.use_original_art
                is_textless       = not _use_original_art
                logger.info(f"TVDB poster for {tmdb_id}: {_tv_url}"
                            f"{' (original art)' if _use_original_art else ''}")

        # Cinemeta poster source: the Metahub poster Stremio shows for the
        # IMDb id.  It is the official one-sheet with the title baked in, so
        # it is offered under original art only (the parser drops it
        # otherwise) and served as-is like any original-art pick.  TMDB's
        # pick stands when there's no IMDb id or Metahub has no poster.
        _cinemeta_poster_used = False
        if (_poster_source == "cinemeta" and not using_anime_art
                and not use_cinemeta and effective_imdb_id
                and str(effective_imdb_id).startswith("tt")):
            _metahub_probe_id = effective_imdb_id
            _cm_has_poster, _ = await cinemeta.probe_art(client, effective_imdb_id)
            if _cm_has_poster:
                poster_path           = cinemeta.poster_url(effective_imdb_id)
                _use_backdrop         = False
                _use_original_art     = True
                is_textless           = False
                _cinemeta_poster_used = True
                logger.info(f"Cinemeta poster for {tmdb_id}: {poster_path}")

        # The operator's chosen art for this title (dashboard → Artwork) beats
        # every pick above — default, random, backdrop fallback, fanart.tv,
        # TVDB — for the poster sources the operator ticked.  A textless pick
        # is vouched for, so it skips the burned-in-text scan; an original-art
        # pick is served as-is.  Landscape draws from backdrops and anime
        # provider covers aren't from any of the three sources, so neither is
        # touched.  See art_overrides for the language rules.
        #
        # Cinemeta users: an original override ticked for Cinemeta replaces
        # the Metahub poster, and also beats a TMDB fallback (no IMDb id, or
        # Metahub has no poster); failing that, a fallback title takes the
        # TMDB overrides like any TMDB user.
        _title_art = art_overrides.for_title(type, tmdb_id) if has_tmdb_id else None
        _art_override = None
        if _title_art and not _is_landscape:
            if (_poster_source == "cinemeta" and not using_anime_art
                    and not use_cinemeta):
                _art_override = art_overrides.pick_poster(
                    _title_art,
                    original=True,
                    source="cinemeta",
                    language_order=_poster_language_order,
                    has_language=lambda language: bool(_plangs.get(language)),
                )
            if _art_override is None and not _cinemeta_poster_used:
                _art_override = art_overrides.pick_poster(
                    _title_art,
                    original=rcfg.use_original_art,
                    source=(None if (using_anime_art or use_cinemeta)
                            else "tvdb" if _poster_source == "tvdb"
                            else "fanart" if _fanart_wanted
                            else "tmdb"),
                    language_order=_poster_language_order,
                    has_language=lambda language: bool(_plangs.get(language)),
                )
        if _art_override is not None:
            poster_path       = _art_override.path
            _use_backdrop     = False
            _use_original_art = rcfg.use_original_art
            is_textless       = not _use_original_art
            logger.info(f"Operator art for {tmdb_id}: {poster_path}"
                        f"{' (original art)' if _use_original_art else ''}")

        # Anime providers ship exactly one cover image per title and it
        # essentially always has the title logotype baked into the art, so it is
        # served as-is under the same rules as original-art mode: no logo
        # composited over it, no burned-in-text scan (it would reject nearly
        # every one, at the cost of an OCR pass), and no backdrop rescue —
        # AniList banners are 1900x400 and the portrait crop would destroy them.
        #
        # ANIME_COMPOSITE_LOGO (default on) overrides the logo half of that.
        # In practice anime cover art either carries no logotype at all or a
        # small block of Japanese text in a corner that most viewers can't read,
        # so a composited title logo is an improvement often enough to be worth
        # doing unconditionally. Text detection stays off either way: it would
        # flag that Japanese corner text on most titles and suppress the logo
        # inconsistently, which reads worse than always printing it.
        # Gated on using_anime_art, not is_anime: when the provider missed and we
        # fell back to TMDB art, that art follows the ordinary TMDB rules
        # (textless selection, backdrop rescue, text detection) as it would for
        # any other title.
        if using_anime_art and poster_path:
            _use_original_art = True
            _use_backdrop     = False
            is_textless       = bool(_cfg.ANIME_COMPOSITE_LOGO)

        # Logo resolution across TMDB, the Metahub CDN, and (optionally) TVDB.
        # TVDB's position in the chain is set by TVDB_LOGO_PRIORITY:
        #   1 = TVDB first, 2 = after TMDB but before Metahub, 3 = last resort.
        # Priority 3 (default) and a missing TVDB key both reduce to the original
        # TMDB -> Metahub -> (TVDB) behaviour, so existing output is unchanged.
        _tvdb_logo_pri = _cfg.TVDB_LOGO_PRIORITY if tvdb.tvdb_enabled() else 3

        async def _resolve_logo(logo_priority):
            _logo_override = art_overrides.pick_logo(
                _title_art,
                logo_language_steps(
                    rcfg.logo_language, tmdb_data.get("original_language"),
                    logo_priority, _effective_secondary,
                ),
                lambda step: logo_step_available(logos, step),
            )
            if _logo_override is not None:
                try:
                    _chosen = await fetch_logo_image(client, _logo_override.path)
                    if _chosen is not None:
                        logger.info(f"Operator logo for {tmdb_id}: {_logo_override.path}")
                        return _chosen
                except Exception as exc:
                    logger.warning(f"Operator logo for {tmdb_id} failed ({exc}) — using the usual pick")

            async def _tmdb(use_metahub):
                return await fetch_logo(
                    client, logos, rcfg.logo_language,
                    imdb_id=effective_imdb_id,
                    original_language=tmdb_data.get("original_language"),
                    logo_priority=logo_priority,
                    use_metahub=use_metahub,
                    secondary_language=_effective_secondary,
                    # The landscape logo box is wide and short, so a wordmark
                    # fills it where a stacked logo of the same title is
                    # capped small by its height.  See WIDE_LOGO_MIN_ASPECT.
                    prefer_wide=_is_landscape,
                )

            async def _tvdb():
                return await tvdb.tvdb_logo(
                    client, media_type=type, logo_language=rcfg.logo_language,
                    original_language=tmdb_data.get("original_language"),
                    logo_priority=logo_priority,
                    secondary_language=_effective_secondary,
                    imdb_id=effective_imdb_id, tmdb_id=tmdb_id, tvdb_id_hint=tmdb_data.get("tvdb_id"),
                )

            async def _metahub():
                # Metahub stands in for English, so it goes when English does.
                return (await _fetch_metahub_logo(client, effective_imdb_id)
                        if effective_imdb_id
                        and "english" in logo_priority_sources(logo_priority)
                        else None)

            if _tvdb_logo_pri == 1:
                return (await _tvdb()) or (await _tmdb(use_metahub=True))
            if _tvdb_logo_pri == 2:
                return (await _tmdb(use_metahub=False)) or (await _tvdb()) or (await _metahub())
            # priority 3 — TMDB -> Metahub -> TVDB
            return (await _tmdb(use_metahub=True)) or (await _tvdb())

        # Original art as a logo-priority source ("art"): when no logo turns
        # up in the sources above it, serve the title's original art (title
        # baked in) the way original-art mode does — the poster, or in
        # landscape the text-bearing backdrop — instead of carrying on to the
        # sources below it, text say.  That needs the answer before the art
        # is picked, so those sources are looked up first rather than
        # alongside the image fetch.  A title with no original art carries on
        # down the list as if "art" weren't there.  Only where a logo of ours
        # would go on the art: textless, not original art already, and not
        # art the operator chose.
        _logo_priority = rcfg.logo_priority
        _prefetched_logo = None
        _art_in_priority = (logo_priority_falls_back_to_art(rcfg.logo_priority)
                            and not rcfg.textless)

        async def _no_logo_above_art() -> bool:
            """Look the sources above "art" up (the logo, if one turns up, is
            kept for the render); True when none had a logo."""
            nonlocal _prefetched_logo
            _before_art, _ = split_logo_priority_at_art(rcfg.logo_priority)
            if _before_art:
                _prefetched_logo = await _resolve_logo(_before_art)
            return _prefetched_logo is None

        def _carry_on_below_art() -> None:
            nonlocal _logo_priority
            _, _logo_priority = split_logo_priority_at_art(rcfg.logo_priority)
            # Only text below: no logo left to look for.
            if _logo_priority and set(logo_priority_sources(_logo_priority)) <= {"text"}:
                _logo_priority = None

        if (_art_in_priority and not _is_landscape and not _use_original_art
                and is_textless and (poster_path or _use_backdrop)
                and _art_override is None
                and await _no_logo_above_art()):
            if _orig_art:
                poster_path       = _orig_art
                is_textless       = False
                _use_backdrop     = False
                _use_original_art = True
                logger.info(f"No logo for {tmdb_id} — falling back to original art {poster_path} "
                            f"(priority={rcfg.logo_priority})")
            else:
                _carry_on_below_art()

        if is_anime and not rating_already_cached and not effective_mdblist_key:
            # No IMDb id (or no key), so MDBList can't be asked. Supply what the
            # provider gave us instead of nothing. With an IMDb id this branch is
            # skipped and the normal MDBList fetch runs; the provider score is
            # merged into its result below either way.
            rating_coro = _resolved((
                None,
                (
                    {},
                    _tmdb_genre,
                    tmdb_data.get("tmdb_release_date"),
                    [],
                    tmdb_data.get("anime_age_rating"),
                ),
            ))
        elif rating_already_cached or not effective_mdblist_key:
            rating_coro = _resolved((
                None,
                (cached_ratings_dict, cached_genre, cached_release_date, [], cached_age_rating),
            ))
        else:
            global _mdblist_semaphore
            if _mdblist_semaphore is None:
                _mdblist_semaphore = asyncio.Semaphore(_cfg.MDBLIST_CONCURRENCY)

            async def _fetch_rating_gated(
                _key: str, _client=client, _media_id=rating_media_id,
                _provider=rating_provider, _gids=genre_ids, _type=type,
                _mw=effective_movie_weights, _tw=effective_tv_weights,
            ):
                nonlocal _rating_backoff_active, _mdblist_unavailable_reason
                _skipped = (None, (
                    cached_ratings_dict, cached_genre,
                    cached_release_date, [], cached_age_rating,
                ))

                def _burst_paused() -> bool:
                    # Burst pause / pacing are per process, not per key, so
                    # they come before any key decision. A short pause is
                    # worth sitting out: the poster comes back complete and
                    # cacheable instead of provisional and re-rendered later.
                    nonlocal _rating_backoff_active, _mdblist_unavailable_reason
                    _pause_left = _mdblist_ip_pause_remaining()
                    if _pause_left > _MDBLIST_BURST_WAIT_MAX:
                        logger.debug(
                            f"Rating fetch for {canonical_id} skipped "
                            f"(MDBList burst pause; {_pause_left:.0f}s remaining)"
                        )
                        _rating_backoff_active = True
                        _mdblist_unavailable_reason = "MDBList burst pause active"
                        return True
                    return False

                def _usable_key(_fetch_key: str) -> str | None:
                    nonlocal _rating_backoff_active, _mdblist_unavailable_reason
                    _fetch_now = asyncio.get_running_loop().time()
                    if _fetch_now < _mdblist_key_cooldown.get(_fetch_key, 0.0):
                        _replacement_key = _next_mdblist_server_key(_fetch_key, _fetch_now)
                        if _replacement_key is None:
                            _remaining = _mdblist_key_cooldown.get(_fetch_key, 0.0) - _fetch_now
                            logger.debug(
                                f"Rating fetch for {canonical_id} skipped "
                                f"({_mdblist_server_key_label(_fetch_key)} cooling down; "
                                f"{_remaining:.0f}s remaining)"
                            )
                            _rating_backoff_active = True
                            _mdblist_unavailable_reason = "selected key is cooling down"
                            return None
                        logger.info(
                            f"MDBList key rotated from {_mdblist_server_key_label(_fetch_key)} "
                            f"to {_mdblist_server_key_label(_replacement_key)} for {canonical_id} "
                            "before outbound fetch"
                        )
                        _fetch_key = _replacement_key
                    return _fetch_key

                if _mdblist_batcher.enabled():
                    # Batched: the title waits for its batch without holding
                    # the semaphore; the batch takes it once per request.
                    if _burst_paused():
                        return _skipped
                    _fetch_key = _usable_key(_key)
                    if _fetch_key is None:
                        return _skipped
                    return _fetch_key, await _mdblist_batcher.fetch(
                        _client, _fetch_key, _gids, _type,
                        media_id=_media_id, provider=_provider,
                    )

                async with _mdblist_semaphore:
                    if _burst_paused():
                        return _skipped
                    await _mdblist_wait_for_slot()
                    _fetch_key = _usable_key(_key)
                    if _fetch_key is None:
                        return _skipped
                    return _fetch_key, await fetch_rating(
                        _client, _fetch_key, _gids, _type,
                        media_id=_media_id, provider=_provider,
                        movie_weights=_mw, tv_weights=_tw,
                    )

            rating_coro = _fetch_rating_gated(effective_mdblist_key)

        # Quality is normally fetched in the background (not in this gather).
        # The one exception — wait_for_quality — is handled inline after the
        # gather completes so it never blocks rating coalescing.
        _backdrop_rescued = False
        _detection_deferred = False
        _status_prefetch = _blockbuster_prefetch = None
        _vc = tmdb_data.get("vote_count")
        _vote_detection_ok = _detection_vote_ok(_vc)

        async def _tvdb_is_clean(cand_image, art_id, *, source="backdrop", kind="bd") -> bool:
            """Inline burned-in-text vet for a TVDB candidate (background or poster),
            mirroring the TMDB text-backdrop rescue.  Returns True only when detection
            is available, vote-gated, and reports no text.  Memoised per (tvdb id,
            kind, crop, detector)."""
            if not (_cfg.TEXTLESS_TEXT_DETECTION and _vote_detection_ok):
                return False
            try:
                from text_detect import DETECT_RES_SIG
                _src = f"tvdb_{kind}:{art_id}:{_CROP_VERSION}:ta"
                _key = f"{_src}|conf={_cfg.PPOCR_BOX_THRESHOLD}:{DETECT_RES_SIG}"
                _res = get_cached_text_detection(_key)
                if _res is None:
                    _res = await _await_detection(_start_text_detection(
                        _key, cand_image, title=_text_titles, source=source,
                        tmdb_id=tmdb_id, vote_count=_vc, source_key=_src))
                return _res is False
            except Exception as exc:
                logger.warning(f"TVDB {kind} vet failed for {tmdb_id}: {exc}")
                return False

        is_no_poster = poster_path is None and not _use_backdrop

        async def _metahub_art() -> "tuple[str | None, str | None]":
            """(poster url, background url) on Cinemeta's Metahub CDN for this
            title, for the no-art rescue tiers below. Both None unless the
            feature is on, the title has an IMDb id, and Cinemeta knows it.
            Not on a Cinemeta-spined render (that art is already in play) and
            not for anime portraits (the providers' cover art has its own
            rules); an anime landscape takes the background like any title."""
            if (not _cfg.CINEMETA_ENABLED or use_cinemeta
                    or (is_anime and not _is_landscape) or not effective_imdb_id):
                return None, None
            nonlocal _metahub_probe_id
            _metahub_probe_id = effective_imdb_id
            _has_ps, _has_bg = await cinemeta.probe_art(client, effective_imdb_id)
            return (
                cinemeta.poster_url(effective_imdb_id) if _has_ps else None,
                cinemeta.background_url(effective_imdb_id) if _has_bg else None,
            )

        # ------------------------------------------------------------------
        # Landscape short-circuit.
        #
        # The whole portrait art chain above — textless poster selection,
        # backdrop-to-portrait rescue, TVDB fallbacks — exists to manufacture a
        # 2:3 image.  Landscape wants the backdrop as shot, so none of it
        # applies: pick a backdrop, fit it, done.  Falls back to the portrait
        # decisions only for the genre canvas, which has no aspect of its own.
        #
        #   textless — the language-neutral backdrop; our logo goes on top
        #   original — the highest-voted language-tagged one, title treatment
        #              already in the art, so is_textless stays False and every
        #              existing gate skips our logo for us
        #
        # Both modes fall back, and the fallback flips that: a title with no
        # text-bearing backdrop lands on the neutral one (or the genre canvas),
        # which carries no title, so is_textless goes True and our logo IS
        # wanted.  is_textless — not the requested mode — is what the renderer
        # must key off; deciding it from cfg.landscape_art downstream is how
        # these fallbacks ended up rendering with no title at all.
        # ------------------------------------------------------------------
        if _is_landscape:
            _ls_text_bd = tmdb_data.get("text_backdrop_path")
            if rcfg.landscape_art == "original":
                _ls_path = _ls_text_bd or backdrop_path
                # Only the text-bearing pick carries its own title; if the title
                # had none and we fell back to the neutral backdrop, our logo is
                # wanted after all.
                is_textless = _ls_text_bd is None and _ls_path is not None
            else:
                _ls_path = backdrop_path or _ls_text_bd
                # Falling through to a text-bearing backdrop means the title is
                # already in the art; don't double it with our logo.
                is_textless = bool(backdrop_path)
            _use_backdrop = False
            _ls_random = rcfg.landscape_poster_pick == "random"
            if _ls_random and _ls_path is not None:
                _ls_path = _random_backdrop(tmdb_data, _ls_path, backdrop_path)
                logger.info(f"Random landscape backdrop for {tmdb_id}: {_ls_path}")
            _ls_source = _source_for(rcfg, "landscape_art_source", type, _is_anime_title)
            # TVDB's background instead, when asked for and it has one: the
            # untagged ones are clean art, the tagged ones carry the title.
            if _ls_source == "tvdb" and not use_cinemeta:
                _tv_bg = await tvdb.tvdb_poster_url(
                    client, media_type=type, tmdb_id=tmdb_id if has_tmdb_id else None,
                    imdb_id=effective_imdb_id, kind="backgrounds",
                    languages=_poster_language_order if rcfg.landscape_art == "original" else None,
                    random_top=_ls_random,
                )
                if _tv_bg:
                    _ls_path    = _tv_bg
                    is_textless = rcfg.landscape_art != "original"
                    logger.info(f"TVDB landscape art for {tmdb_id}: {_tv_bg}")
            # fanart.tv's, likewise.
            if _ls_source == "fanart" and has_tmdb_id and not use_cinemeta:
                from fanart import fanart_background_url
                _fa_bg = await fanart_background_url(
                    client, media_type=type, tmdb_id=tmdb_id, imdb_id=effective_imdb_id,
                    languages=_poster_language_order if rcfg.landscape_art == "original" else None,
                    random_top=_ls_random,
                )
                if _fa_bg:
                    _ls_path    = _fa_bg
                    is_textless = rcfg.landscape_art != "original"
                    logger.info(f"fanart.tv landscape art for {tmdb_id}: {_fa_bg}")
            # Metahub's background: textless art only (the parser keeps this
            # source off original), so our logo goes on.
            if _ls_source == "cinemeta":
                _, _mh_bg = await _metahub_art()
                if _mh_bg:
                    _ls_path    = _mh_bg
                    is_textless = True
                    logger.info(f"Cinemeta landscape art for {tmdb_id}: {_mh_bg}")
            # A later season's own art (anime_season.py): every source above
            # gives each season the show's art, as they go by its TMDB id.
            # The operator's pick below still wins.
            _season_bg = None
            if (_cfg.ANIME_SEASON_ART and is_anime and type != "movie"
                    and has_tmdb_id and not use_cinemeta):
                _season_place = anime_ids.season_place(anime_namespace, anime_id)
                if (_season_place is not None
                        or anime_resolve.resolved_as_sequel(anime_namespace, anime_id, type)):
                    _season_bg = await anime_season.season_art(
                        client, namespace=anime_namespace, anime_id=anime_id, tmdb_id=tmdb_id,
                        place=_season_place, tmdb_key=effective_tmdb_key)
                    if _season_bg:
                        _ls_path    = _season_bg
                        # Vetted free of lettering (a cover) or a frame (a
                        # still): our logo goes on, in either art mode.
                        is_textless = True
                        logger.info(f"Season landscape art for {anime_key}: {_season_bg}")
            # The entry's own Kitsu cover in place of the TMDB backdrop
            # (landscape_anime_provider_art), when it cuts to 16:9 clean.  Not
            # again for a later season season art has already given its own.
            if (rcfg.landscape_anime_provider_art == "kitsu" and anime_namespace in anime.NAMESPACES
                    and anime_id is not None and has_tmdb_id and not use_cinemeta
                    and not _season_bg):
                _kitsu_bg = await anime_season.kitsu_cover(
                    client, namespace=anime_namespace, anime_id=anime_id, tmdb_id=tmdb_id)
                if _kitsu_bg:
                    _ls_path    = _kitsu_bg
                    is_textless = True
                    logger.info(f"Kitsu cover landscape art for {anime_key}: {_kitsu_bg}")
            # The operator's chosen landscape art (dashboard → Artwork), by the
            # same language walk as original-art posters.  Rows cached before
            # the text-backdrop languages were kept don't know them, so there
            # the override applies at the first language that has one.
            _bd_langs = (tmdb_data.get("poster_pools") or {}).get("backdrop_langs")
            _ls_override = art_overrides.pick_landscape(
                _title_art,
                original=rcfg.landscape_art == "original",
                language_order=_poster_language_order,
                has_language=lambda language: bool(_bd_langs) and language in _bd_langs,
            )
            if _ls_override is not None:
                _ls_path    = _ls_override.path
                is_textless = rcfg.landscape_art != "original"
                logger.info(f"Operator landscape art for {tmdb_id}: {_ls_path}")
            if _ls_path is None:
                # Metahub's background is a textless backdrop of the same class
                # as TMDB's, so it is a straight substitute before the canvas.
                _, _ls_path = await _metahub_art()
                if _ls_path is not None:
                    logger.info(f"No TMDB backdrop for {tmdb_id} — landscape using Metahub background")
                    is_textless = True
            if (_ls_path is None and using_anime_art and tmdb_data.get("anime_banner")
                    and not (rcfg.landscape_poster_crop and poster_path)):
                # The anime provider's own wide art (AniList's 1900x400 banner,
                # Kitsu's cover image): a centre cut of it, which beats the
                # canvas for a title TMDB doesn't have yet.  A 16:9 cut of a
                # strip that wide is a close-up, so a user who asked for the
                # poster cut gets that instead.
                _ls_path = tmdb_data["anime_banner"]
                is_textless = True
                logger.info(f"No backdrop for {tmdb_id} — landscape using the {anime_namespace} banner")
            # "art" in the logo priority: no logo above it swaps the textless
            # backdrop for the text-bearing one, as landscape_art=original
            # would pick it (TVDB's first, when that is the source).
            if (_art_in_priority and rcfg.landscape_art != "original"
                    and is_textless and _ls_path is not None
                    and _ls_override is None
                    and await _no_logo_above_art()):
                _ls_orig = None
                if _ls_source == "tvdb" and not use_cinemeta:
                    _ls_orig = await tvdb.tvdb_poster_url(
                        client, media_type=type, tmdb_id=tmdb_id if has_tmdb_id else None,
                        imdb_id=effective_imdb_id, kind="backgrounds",
                        languages=_poster_language_order,
                    )
                _ls_orig = _ls_orig or _ls_text_bd
                if _ls_orig:
                    _ls_path    = _ls_orig
                    is_textless = False
                    logger.info(f"No logo for {tmdb_id} — landscape falling back to original art "
                                f"{_ls_path} (priority={rcfg.logo_priority})")
                else:
                    _carry_on_below_art()
            is_no_poster  = _ls_path is None
            if _ls_path is None and rcfg.landscape_poster_crop and poster_path:
                # A 16:9 cut of the poster art, faces kept in, else its upper
                # part (titles mostly sit low on a poster), with our logo on.
                logger.info(f"No backdrop for {tmdb_id} — landscape cropping the poster {poster_path}")
                _image_coro = fetch_landscape_crop(client, tmdb_id, poster_path)
                is_textless = True
                is_no_poster = False
            elif _ls_path is None:
                logger.info(f"No backdrop for {tmdb_id} — landscape falls back to genre canvas")
                _image_coro = _resolved(_make_landscape_canvas(genre_ids))
                is_textless = True
            else:
                _image_coro = fetch_landscape_image(client, tmdb_id, _ls_path)
        elif _art_override is not None and _art_override.crop is not None:
            # The operator's own framing of a backdrop (or any wide image).
            _image_coro = fetch_cropped_art(client, tmdb_id, poster_path, _art_override.crop)
        elif _use_backdrop:
            # Text-aware backdrop cropping also invokes PP-OCR, so apply the
            # same foreground vote gate used by the final burned-in-text scan.
            _backdrop_avoid_text = (
                _cfg.TEXTLESS_TEXT_DETECTION and _vote_detection_ok
            )
            _image_coro = fetch_backdrop_image(
                client, tmdb_id, backdrop_path, avoid_text=_backdrop_avoid_text)
        elif is_no_poster:
            # No poster art at all.  Before settling for the genre canvas, try a
            # TVDB background (curated fanart — usually textless).  Strictly an
            # upgrade over a flat canvas.  Vet for burned-in text where possible;
            # composite our logo only on a clean one, otherwise show it as-is.
            _tvdb_bg = None
            _tvdb_bg_id = None
            if _cfg.TVDB_USE_BACKDROPS and tvdb.tvdb_enabled():
                _bd_avoid = _cfg.TEXTLESS_TEXT_DETECTION and _vote_detection_ok
                _tvdb_bg, _tvdb_bg_id = await tvdb.tvdb_backdrop(
                    client, media_type=type, imdb_id=effective_imdb_id,
                    tmdb_id=tmdb_id, tvdb_id_hint=tmdb_data.get("tvdb_id"), avoid_text=_bd_avoid,
                )
            # Opt-in TVDB poster as a further no-art rescue (TVDB_USE_POSTERS).
            # A real poster — even one carrying its own title — beats a genre
            # canvas; we composite our logo only when it vets clean.
            _tvdb_ps = None
            _tvdb_ps_id = None
            if (_tvdb_bg is None and _cfg.TVDB_USE_POSTERS and tvdb.tvdb_enabled()):
                _tvdb_ps, _tvdb_ps_id = await tvdb.tvdb_poster(
                    client, media_type=type, language=rcfg.logo_language,
                    imdb_id=effective_imdb_id, tmdb_id=tmdb_id, tvdb_id_hint=tmdb_data.get("tvdb_id"),
                )
            if _tvdb_bg is not None:
                if await _tvdb_is_clean(_tvdb_bg, _tvdb_bg_id):
                    is_textless = True           # clean art → composite our logo
                    logger.info(f"TVDB background for {tmdb_id} clean — using with logo")
                else:
                    logger.info(f"TVDB background for {tmdb_id} unvetted/texted — using as-is")
                is_no_poster = False
                _backdrop_rescued = True          # pre-vetted → skip the scan block
                _image_coro = _resolved(_tvdb_bg)
            elif _tvdb_ps is not None:
                if await _tvdb_is_clean(_tvdb_ps, _tvdb_ps_id, source="poster", kind="ps"):
                    is_textless = True
                    logger.info(f"TVDB poster for {tmdb_id} clean — using with logo")
                else:
                    logger.info(f"TVDB poster for {tmdb_id} unvetted/texted — using as-is")
                is_no_poster = False
                _backdrop_rescued = True
                _image_coro = _resolved(_tvdb_ps)
            else:
                # Last art tier before the canvas: Cinemeta's Metahub CDN. Its
                # background is treated exactly like a TMDB backdrop (textless
                # by design; portrait crop, our logo on top, the usual scan
                # gates), and its poster like TMDB's official one-sheet (title
                # baked in, served as-is).
                _mh_ps, _mh_bg = await _metahub_art()
                if _mh_bg is not None:
                    logger.info(f"No TMDB art for {tmdb_id} — using Metahub background as portrait fallback")
                    backdrop_path = _mh_bg
                    _use_backdrop = True
                    is_textless   = True
                    is_no_poster  = False
                    _backdrop_avoid_text = (
                        _cfg.TEXTLESS_TEXT_DETECTION and _vote_detection_ok
                    )
                    _image_coro = fetch_backdrop_image(
                        client, tmdb_id, backdrop_path, avoid_text=_backdrop_avoid_text)
                elif _mh_ps is not None:
                    logger.info(f"No TMDB art for {tmdb_id} — using Metahub poster as-is")
                    poster_path  = _mh_ps
                    is_textless  = False
                    is_no_poster = False
                    _image_coro  = fetch_poster_image(client, tmdb_id, type, poster_path)
                else:
                    # Prefer the atmospheric genre background (minimal or photoreal set,
                    # per the request); fall back to the flat genre-tinted gradient if no
                    # background art exists for this genre in either set.
                    _bg = _load_genre_background(_tmdb_genre, rcfg.fallback_bg_style)
                    _image_coro = _resolved(_bg if _bg is not None else _make_fallback_canvas(genre_ids))
        else:
            # Option A: the title has only text-bearing art (no textless poster
            # or backdrop).  Before settling for the busy official poster, try a
            # text-aware crop of a text-bearing backdrop; if it comes out clean
            # we get a nicer image plus our own logo.  Gated to low-vote titles.
            _rescued = None
            _tbp = tmdb_data.get("text_backdrop_path")
            if (_cfg.TEXTLESS_TEXT_DETECTION and not is_textless and _tbp
                    and not _use_original_art
                    and _detection_vote_ok(tmdb_data.get("vote_count"))):
                try:
                    _cand = await fetch_backdrop_image(client, tmdb_id, _tbp, avoid_text=True)
                    # Memoise per (candidate backdrop and detector settings)
                    # — same rationale as the suppress path: config-independent.
                    from text_detect import DETECT_RES_SIG
                    _resc_src = f"bd:{_tbp}:{_CROP_VERSION}:ta"
                    _resc_key = f"{_resc_src}|conf={_cfg.PPOCR_BOX_THRESHOLD}:{DETECT_RES_SIG}"
                    _still_text = get_cached_text_detection(_resc_key)
                    if _still_text is None:
                        _still_text = await _await_detection(_start_text_detection(
                            _resc_key,
                            _cand,
                            title=_text_titles,
                            source="backdrop",
                            tmdb_id=tmdb_id,
                            vote_count=_vc,
                            source_key=_resc_src,
                        ))
                    if _still_text is False:
                        _rescued = _cand
                        logger.info(f"Text-aware backdrop crop clean for {tmdb_id} — using it with logo")
                    else:
                        logger.info(f"Text-aware backdrop crop still has text for {tmdb_id} — keeping official poster")
                except Exception as exc:
                    logger.warning(f"Backdrop rescue failed for {tmdb_id}: {exc}")
            if _rescued is not None:
                is_textless = True            # we now have textless art → composite logo
                _backdrop_rescued = True
                _image_coro = _resolved(_rescued)
            else:
                # Second rescue tier: a TVDB background, vetted the same way.  Only
                # for text-bearing posters (not a clean TMDB textless one), gated to
                # low-vote titles like the TMDB rescue above.  Falls through to the
                # official poster when TVDB has nothing clean.
                _tvdb_bg = None
                _tvdb_bg_id = None
                if (_cfg.TVDB_USE_BACKDROPS and tvdb.tvdb_enabled()
                        and not is_textless and not _use_original_art
                        and _detection_vote_ok(_vc)):
                    _tvdb_bg, _tvdb_bg_id = await tvdb.tvdb_backdrop(
                        client, media_type=type, imdb_id=effective_imdb_id,
                        tmdb_id=tmdb_id, tvdb_id_hint=tmdb_data.get("tvdb_id"), avoid_text=True,
                    )
                # Third rescue tier (opt-in, TVDB_USE_POSTERS): a TVDB poster.
                # Only a no-language one — TVDB's language-tagged posters nearly
                # all carry the title, often in a style the detector misses —
                # and only when text detection agrees it's clean; otherwise we
                # keep the official poster.  Same low-vote gate.
                _tvdb_ps = None
                _tvdb_ps_id = None
                if (_tvdb_bg is None and _cfg.TVDB_USE_POSTERS and tvdb.tvdb_enabled()
                        and not is_textless and not _use_original_art
                        and _detection_vote_ok(_vc)):
                    _tvdb_ps, _tvdb_ps_id = await tvdb.tvdb_poster(
                        client, media_type=type, language=rcfg.logo_language,
                        imdb_id=effective_imdb_id, tmdb_id=tmdb_id, tvdb_id_hint=tmdb_data.get("tvdb_id"),
                        textless_only=True,
                    )
                if _tvdb_bg is not None and await _tvdb_is_clean(_tvdb_bg, _tvdb_bg_id):
                    is_textless = True
                    _backdrop_rescued = True
                    _image_coro = _resolved(_tvdb_bg)
                    logger.info(f"TVDB background rescue clean for {tmdb_id} — using with logo")
                elif _tvdb_ps is not None and await _tvdb_is_clean(
                        _tvdb_ps, _tvdb_ps_id, source="poster", kind="ps"):
                    is_textless = True
                    _backdrop_rescued = True
                    _image_coro = _resolved(_tvdb_ps)
                    logger.info(f"TVDB poster rescue clean for {tmdb_id} — using with logo")
                else:
                    _image_coro = fetch_poster_image(client, tmdb_id, type, poster_path)

        # Start eligible foreground OCR as soon as the image arrives. Higher-vote
        # assets are recorded as deferred work instead: the request keeps waiting
        # for logo/rating/info, but never waits for their textless scan.
        _detection_task: "asyncio.Task[bool | None] | None" = None
        _detection_result: bool | None = False
        _det_src: str | None = None
        _det_key: str | None = None
        _scan_selected_image = (
            _cfg.TEXTLESS_TEXT_DETECTION
            and is_textless
            and not is_no_poster
            and not _backdrop_rescued
            and _art_override is None
            # Anime art is deliberately composited with a logo regardless of any
            # Japanese corner text, so the scan would only burn an OCR pass to
            # produce an inconsistent result. See the is_textless assignment.
            # TMDB fallback art is scanned normally.
            and not using_anime_art
            # Landscape picks its art by TMDB's own language tag rather than by
            # scanning it, so there is nothing here for OCR to decide.
            and not _is_landscape
        )
        if _scan_selected_image:
            from text_detect import DETECT_RES_SIG

            if _use_backdrop:
                _crop_variant = "ta" if _backdrop_avoid_text else "plain"
                _det_src = f"bd:{backdrop_path}:{_CROP_VERSION}:{_crop_variant}"
                _image_cache_key = backdrop_image_cache_key(
                    tmdb_id, backdrop_path, _backdrop_avoid_text
                )
                _det_source = "backdrop"
            else:
                _det_src = f"ps:{poster_path}"
                _image_cache_key = poster_image_cache_key(tmdb_id, type, poster_path)
                _det_source = "poster"

            _det_key = (
                f"{_det_src}|conf={_cfg.PPOCR_BOX_THRESHOLD}:{DETECT_RES_SIG}"
            )
            _detection_result = get_cached_text_detection(_det_key)
            if _detection_result is None:
                _base_image_coro = _image_coro
                if _vote_detection_ok:
                    _reserve_foreground_detection()

                async def _fetch_image_and_schedule_detection():
                    nonlocal _detection_task, _detection_deferred
                    try:
                        fetched_image = await _base_image_coro
                    except BaseException:
                        if _vote_detection_ok:
                            _release_foreground_detection()
                        raise
                    if _vote_detection_ok:
                        _detection_task = _start_text_detection(
                            _det_key,
                            fetched_image,
                            title=_text_titles,
                            source=_det_source,
                            tmdb_id=tmdb_id,
                            vote_count=_vc,
                            source_key=_det_src,
                            media_type=type,
                            image_path=poster_path,
                            foreground_reserved=True,
                        )
                    else:
                        _detection_deferred = True
                        _queue_background_text_detection(_DeferredTextDetection(
                            cache_key=_det_key,
                            image_cache_key=_image_cache_key,
                            title=_text_titles,
                            source=_det_source,
                            tmdb_id=tmdb_id,
                            media_type=type,
                            image_path=poster_path,
                            vote_count=_vc,
                            source_key=_det_src,
                        ))
                    return fetched_image

                _image_coro = _fetch_image_and_schedule_detection()

        # A movie's release status and its year's top-grossing list need only
        # the metadata in hand, but are read after the rating, which waits out
        # the MDBList batch window.  Started now, they run under that wait and
        # the art fetch; the reads below then come from the cache they fill.
        _status_prefetch, _blockbuster_prefetch = _start_release_prefetch(
            client, rcfg, type, tmdb_id, tmdb_data, has_tmdb_id, effective_tmdb_key)

        # Anime ranks on the anime lists, whichever id the poster was asked
        # for by (see _anime_trending_keys); everything else on TMDB's.
        # By the IMDb id TMDB gave too, when the request brought none: a
        # mapping row can name a TMDB entry since replaced, and the IMDb id
        # still finds it.
        _anime_rank_keys = _anime_trending_keys(anime_namespace, anime_id, type, tmdb_id,
                                                imdb_id or effective_imdb_id or "",
                                                has_tmdb_id) if anime_split() else []
        # The visitor's pick of lists (trending_list=), the operator's by default.
        _trending_lists = trending_lists.parse(rcfg.trending_list)
        _trending_by_tmdb = bool(has_tmdb_id and (effective_tmdb_key or _trending_lists.url(type)))
        (
            image,
            logo,
            rating_fetch_result,
            (trending_rank, trending_expires_at),
        ) = await asyncio.gather(
            _image_coro,
            (_resolved(_prefetched_logo) if _prefetched_logo is not None
             else _resolve_logo(_logo_priority) if (is_textless and not is_no_poster
                                                     and _logo_priority)
             else _resolved(None)),
            rating_coro,
            # Trending rank is a TMDB list lookup, so it needs a real tmdb_id —
            # which AIOMetadata does send alongside the anime id when it has one.
            # An operator-configured source (an MDBList page) needs no key,
            # only the id to look up.
            #
            # With the trending catalogs addon on, anime is ranked on the
            # anime lists instead, which the TMDB ones leave it to, so the
            # rank is its position in the Trending Anime (Movies) row.
            _anime_or_tmdb_rank(client, _anime_rank_keys, tmdb_id if _trending_by_tmdb else None,
                                effective_tmdb_key, type, _trending_lists)
            if _anime_rank_keys
            else fetch_trending_rank_entry(client, tmdb_id, effective_tmdb_key, type, _trending_lists)
            if _trending_by_tmdb
            else _resolved((None, None)),
        )

        rating_key_used, rating_result = rating_fetch_result
        if rating_key_used is not None:
            effective_mdblist_key = rating_key_used
        elif _rating_backoff_active:
            effective_mdblist_key = None

        # A rate-limited fetch gets one same-request rescue attempt. For a
        # quota 429 that is the next healthy configured key, whether the spent
        # key was configured or query-supplied. For a per-IP burst 429/503 a sibling key would
        # be refused too, so the rescue is the *same* key after the pause,
        # which the gated fetch sleeps through — provided the pause is short
        # enough to be worth holding the render for.
        #
        # This rescue is hand-rolled rather than routed through _with_retry on
        # purpose: _with_retry re-calls blindly on FETCH_FAILED, so wrapping the
        # rating fetch would fire a second request at the key that just returned
        # 429 — before the cooldown below can register it — doubling load on a
        # key that explicitly asked us to back off. Record first, then retry.
        _rate_limit_recorded = None  # the _RateLimited already passed to _mark_mdblist_rate_limit
        if isinstance(rating_result, _RateLimited) and effective_mdblist_key:
            _failed_key = effective_mdblist_key
            _backoff_secs, _rescue_key = _mark_mdblist_rate_limit(
                canonical_id, _failed_key, rating_result
            )
            _rate_limit_recorded = rating_result
            if not rating_result.quota_exhausted:
                logger.warning(
                    f"MDBList burst limit hit on {canonical_id}; pausing all "
                    f"MDBList calls for {_backoff_secs:.0f}s"
                )
                if _backoff_secs <= _MDBLIST_BURST_WAIT_MAX:
                    _rescue_key = _failed_key
            else:
                logger.warning(
                    f"MDBList {_mdblist_server_key_label(_failed_key)} rate-limited "
                    f"for {canonical_id}; cooling down for {_backoff_secs:.0f}s"
                )
            if _rescue_key is not None:
                effective_mdblist_key = _rescue_key
                logger.warning(
                    f"Retrying MDBList for {canonical_id} with "
                    f"{_mdblist_server_key_label(_rescue_key)}"
                )
                _rescue_used_key, rating_result = await _fetch_rating_gated(_rescue_key)
                if _rescue_used_key is not None:
                    effective_mdblist_key = _rescue_used_key
                elif _rating_backoff_active:
                    effective_mdblist_key = None

        # Inline quality wait — runs after gather so rating coalescing is never
        # blocked.  Used for poster-warm workflows where latency doesn't matter.
        # The render slot is handed back for the wait: it is spent on a quality
        # source, not on rendering, and holding it let a handful of
        # wait_for_quality requests stall every other render for
        # QUALITY_WAIT_TIMEOUT.  Taken again (behind anything queued) after.
        if quality_needs_fetch and rcfg.wait_for_quality:
            _slot_held = False
            _active_poster_renders = max(0, _active_poster_renders - 1)
            _render_sem.release()
            try:
                fetched = await asyncio.wait_for(
                    _bounded_quality_wait(
                        _with_retry,
                        fetch_quality,
                        client, quality_id, type, season, episode, release_date_for_quality_ttl,
                    ),
                    timeout=_cfg.QUALITY_WAIT_TIMEOUT,
                )
                _record_quality_result(fetched, quality_id)
                if fetched is QUALITY_PENDING:
                    # QualiCache has queued this title but has no value yet.
                    # Waiting longer wouldn't help — it collects out of band.
                    logger.info(
                        f"Inline quality fetch pending for {quality_id} "
                        "— serving without quality, composite not cached"
                    )
                    quality_pending = True
                elif isinstance(fetched, list):
                    quality_tokens = fetched
                    logger.info(f"Inline quality fetch complete for {quality_id}: {quality_tokens}")
                else:
                    # The quality source returned a transient error — don't cache
                    # the composite poster without quality so the next request retries.
                    logger.warning(
                        f"Inline quality fetch failed for {quality_id} "
                        "— serving without quality, composite not cached"
                    )
                    quality_pending = True
            except asyncio.TimeoutError:
                _record_quality_result(FETCH_FAILED)
                logger.warning(
                    f"Quality wait timed out for {quality_id} "
                    f"after {_cfg.QUALITY_WAIT_TIMEOUT:.0f}s — serving without quality, "
                    "composite not cached so next request retries"
                )
                quality_pending = True
            # Not in a finally: a request cancelled or failed during the wait
            # has no slot to take back, and the outer finally knows it.
            await _render_sem.acquire()
            _slot_held = True
            _active_poster_renders += 1
            quality_needs_fetch = False

        # ------------------------------------------------------------------
        # Unpack results
        # ------------------------------------------------------------------
        rate_limited  = isinstance(rating_result, _RateLimited)
        rating_failed = (
            not rating_already_cached
            and effective_mdblist_key
            and (rating_result is FETCH_FAILED or rate_limited)
        )

        if rating_failed:
            if rate_limited:
                # Already recorded above unless this is the rescue attempt's
                # own refusal, which is a fresh signal.
                if rating_result is not _rate_limit_recorded:
                    backoff_secs, _ = _mark_mdblist_rate_limit(
                        canonical_id, effective_mdblist_key, rating_result
                    )
                    if rating_result.quota_exhausted:
                        logger.warning(
                            f"MDBList rate-limited {canonical_id}; key cooling down for "
                            f"{backoff_secs:.0f}s"
                        )
                    else:
                        logger.warning(
                            f"MDBList burst limit hit again on {canonical_id}; pausing all "
                            f"MDBList calls for {backoff_secs:.0f}s"
                        )
            else:
                # Network / timeout failure — escalating back-off so a transient
                # hiccup retries quickly while a sustained outage backs off further.
                # Ladder: 30 s → 2 min → 8 min → 1 h (cap), using 4× multiplier.
                _failed_retry_key = _rating_retry_key(canonical_id, effective_mdblist_key)
                fail_n = _rating_fail_count.get(_failed_retry_key, 0) + 1
                _rating_fail_count[_failed_retry_key] = fail_n
                backoff_secs = min(30 * (4 ** (fail_n - 1)), 3600.0)
                logger.warning(
                    f"Rating fetch failed for {canonical_id} (attempt {fail_n}) "
                    f"— back-off {backoff_secs:.0f}s"
                )
            if not rate_limited:
                _failed_retry_key = _rating_retry_key(canonical_id, effective_mdblist_key)
                _rating_backoff[_failed_retry_key] = asyncio.get_running_loop().time() + backoff_secs
            ratings_dict     = {}
            genre            = _tmdb_genre if _tmdb_genre != "Unknown" else (cached_genre or _tmdb_genre)
            rel              = cached_release_date
            # MDBList failed (or was never reachable), but the IMDb dataset and
            # TMDB's own vote average are independent, MDBList-free sources - try
            # them before giving up on a score entirely. calculate_weighted_score
            # returns "N/A" itself when ratings_dict has nothing usable, so this
            # is safe even when neither source has anything to offer.
            # The provider's own score doesn't depend on MDBList.
            if is_anime and tmdb_data.get("anime_score") is not None:
                ratings_dict = {anime_namespace: tmdb_data["anime_score"]}
            ratings_dict     = _merge_imdb_dataset_rating(ratings_dict, effective_imdb_id, rcfg)
            ratings_dict     = _merge_direct_tmdb_rating(ratings_dict, tmdb_data, rcfg)
            ratings_dict     = await _with_anime_scores(ratings_dict)
            ratings_dict     = await _with_custom_ratings(ratings_dict)
            rating_weights   = _weights_for(ratings_dict)
            score            = calculate_weighted_score(
                ratings_dict,
                rating_weights,
                fallback_to_imdb=rcfg.fallback_to_imdb,
                fallback_source=anime_namespace if is_anime else None,
            )
            keywords         = []
            award_wins       = cached_award_wins
            award_noms       = cached_award_noms
            festival_keyword = cached_festival_keyword
            age_rating       = cached_age_rating
            is_cult          = cached_is_cult
            is_true_story    = cached_is_true_story
            is_metacritic    = cached_is_metacritic
        else:
            ratings_dict, genre, rel, keywords, age_rating = rating_result
            # The shared rating row holds MDBList's answer and nothing else: the
            # anime provider's score and age rating, the IMDb dataset and TMDB's
            # own average below are this request's, merged fresh every time.
            # Written back with them, a title's scores depended on which request
            # happened to fetch it first — a Kitsu-id request left its Kitsu
            # score on the row for every TMDB-id request after it.  MDBList
            # never returns AniList or Kitsu, so a row carrying one was left by
            # that; dropping them on the way in cleans rows written before.
            ratings_dict = _mdblist_row_ratings(ratings_dict)
            _row_ratings, _row_age_rating = ratings_dict, age_rating
            if _tmdb_tv_spine and not rating_already_cached:
                # MDBList answered just now, so its Horror verdict can settle a
                # label worked out from the cached guess above.
                genre_ids = _with_mdblist_tv_horror(genre_ids, tmdb_id)
                _tmdb_genre = _cfg.genre_label(genre_ids, _genre_priority)
            # The label is derived here from this render's genre ids rather
            # than read back from the rating row, which stored whatever the
            # priority order said when it was cached — a reordering, or a
            # re-split Sci-Fi & Fantasy show, would otherwise wait out the
            # row's TTL.  The row's value only stands in when the ids give
            # nothing, and never on the anime path, whose rows carry no
            # MDBList answer to fall back on.
            genre = (
                _tmdb_genre if is_anime or _tmdb_genre != "Unknown"
                else (genre or _tmdb_genre)
            )

            # The provider's score rides along in the art response, so merge it
            # into whatever MDBList returned — or into an empty dict when there
            # was no IMDb id to ask about. Done here rather than at the fetch so
            # it also covers the cached path, where the row may have been first
            # written by a request that carried no anime id.
            if is_anime and isinstance(ratings_dict, dict):
                _provider_score = tmdb_data.get("anime_score")
                if _provider_score is not None:
                    ratings_dict = {**ratings_dict, anime_namespace: _provider_score}
            # Likewise the age rating: MDBList supplies one for titles it knows,
            # but Kitsu's ageRating covers those it doesn't.
            if is_anime and age_rating is None:
                age_rating = tmdb_data.get("anime_age_rating")

            # Fresh successful fetch — clear any escalation state so future
            # failures start back at the shortest interval.
            if (
                not rating_already_cached
                and not _rating_backoff_active
                and effective_mdblist_key
            ):
                _rating_fail_count.pop(
                    _rating_retry_key(canonical_id, effective_mdblist_key), None
                )

            ratings_dict = _ratings_base(ratings_dict)
            if isinstance(ratings_dict, dict):
                ratings_dict = _merge_imdb_dataset_rating(ratings_dict, effective_imdb_id, rcfg)
                ratings_dict = _merge_direct_tmdb_rating(ratings_dict, tmdb_data, rcfg)
                ratings_dict = await _with_anime_scores(ratings_dict)
                ratings_dict = await _with_custom_ratings(ratings_dict)
                rating_weights = _weights_for(ratings_dict)
                score = calculate_weighted_score(
                    ratings_dict,
                    rating_weights,
                    fallback_to_imdb=rcfg.fallback_to_imdb,
                    # The provider's score is the only rating an anime-native
                    # title has, and existing weights strings name none of the
                    # anime sources, so fall back to it rather than showing N/A.
                    # Giving anilist/kitsu a real weight overrides this.
                    fallback_source=anime_namespace if is_anime else None,
                )
            else:
                score = ratings_dict
                rating_weights = None

            if rating_already_cached:
                award_wins       = cached_award_wins
                award_noms       = cached_award_noms
                festival_keyword = cached_festival_keyword
                age_rating       = cached_age_rating
                is_cult          = cached_is_cult
                is_true_story    = cached_is_true_story
                is_metacritic    = cached_is_metacritic
            else:
                award_wins, award_noms = parse_mdblist_awards(
                    keywords,
                    tmdb_id=tmdb_id,
                    media_type=type,
                )
                kw_names = {(kw.get("name") or "").lower().strip() for kw in keywords}
                festival_keyword = match_festival_keyword(kw_names)
                is_cult       = bool({"cult-classic", "cult-film"} & kw_names)
                is_true_story = "based-on-true-story" in kw_names
                is_metacritic = "metacritic-must-see" in kw_names
                logger.info(f"Awards for {canonical_id}: wins={award_wins} noms={award_noms} "
                            f"festival={festival_keyword} age_rating={age_rating} "
                            f"cult={is_cult} true_story={is_true_story} metacritic={is_metacritic}")

        # ------------------------------------------------------------------
        # Write rating + awards to cache (only on a fresh fetch).
        # ------------------------------------------------------------------
        # Anime ratings come from the provider rather than MDBList, so they are
        # cached on the same terms but gated on is_anime instead of a key.
        if not rating_failed and not rating_already_cached and (
            effective_mdblist_key or is_anime
        ):
            await _db_call(
                set_cached_rating,
                canonical_id,
                _row_ratings if isinstance(_row_ratings, dict) else {},
                genre,
                rel,
                award_wins,
                award_noms,
                awards_fetched=True,
                festival_keyword=festival_keyword,
                age_rating=_row_age_rating,
                is_cult=is_cult,
                is_true_story=is_true_story,
                is_metacritic=is_metacritic,
            )
            logger.info(f"Rating cached for {canonical_id}: score={score} genre={genre} "
                        f"wins={award_wins} noms={award_noms} festival={festival_keyword} "
                        f"age_rating={age_rating}")

        # Publish completion only after success is cached or failure backoff is
        # established. Otherwise a waiter can wake, miss the row, and duplicate
        # the same MDBList request.
        if _rating_event_to_set is not None:
            _rating_event_to_set.set()
            _rating_fetch_inflight.pop(canonical_id, None)
            _rating_event_to_set = None

        logger.info(
            f"Quality for {canonical_id}: tokens={quality_tokens} year={release_year} "
            f"(quality_id={quality_id})"
        )

        # ------------------------------------------------------------------
        # Release status / freshness facts. TV status is mapped from already
        # fetched metadata. Movie digital freshness uses the cached TMDB
        # /release_dates helper only when the Just Added sash is enabled.
        # ------------------------------------------------------------------
        _release_status: str | None = None
        _tv_upcoming_date: str | None = None
        _tv_upcoming_window: str | None = None
        _recent_digital_release_date: str | None = None
        _rs_slots = {"release_status", *RELEASE_STATUS_SLOTS}
        # An r/movieleaks post is evidence a film is out digitally, but it is
        # anyone's post: every IMDb id in every post is taken at face value, so
        # a fake or a mislabelled telesync lands in the cache like a real
        # WEB-DL.  The feed exists to catch releases that beat TMDB's published
        # digital date, and a real one beats it by days — a film gone to PVOD
        # early before TMDB's date is updated, or out in the first region.  A
        # post months ahead of a date the studio has announced is not that:
        # The Odyssey picked one up in August, a knock-off posted under
        # Nolan's IMDb id, against a November digital date, and a film still
        # in cinemas read "Streaming".  So a leak counts unless TMDB schedules
        # the digital release more than _LEAK_LEAD_DAYS out.  Read from the
        # cached release row the status comes from — so this is called after
        # that lookup, not before it — and with no row (no key, or the lookup
        # failed) the leak is trusted as before.
        def _leak_confirmed() -> bool:
            if not (effective_imdb_id and is_digital_release(effective_imdb_id)):
                return False
            if type in ("tv", "series") or not has_tmdb_id:
                return True
            _scheduled_digital = _parse_tmdb_date(
                (get_cached_movie_release_info(f"movie_{tmdb_id}") or {}).get("digital_date"))
            return (_scheduled_digital is None
                    or (_scheduled_digital - datetime.now().date()).days <= _LEAK_LEAD_DAYS)
        _status_sash = any(s in rcfg.sash_priority for s in _rs_slots)
        _status_grey = ((rcfg.landscape_greyscale or rcfg.landscape_greyscale_logo
                         or rcfg.landscape_greyscale_rating) if _is_landscape
                        else (rcfg.cinema_greyscale or rcfg.greyscale_logo or rcfg.greyscale_rating)
                        and rcfg.cinema_greyscale_without_sash)
        # The cinema badge: a film still in cinemas (or not out at all),
        # shown without a sash — or beside a different one.
        # A series gets it too while it waits to premiere: its premiere date,
        # or the clapper with none.
        _cinema_badge = (
            (rcfg.landscape_graphic_badges if _is_landscape else rcfg.badge_display_mode == 7)
            and any("cinema" in g.slots for g in graphic_badges.cfg_groups(rcfg))
        )
        # Quality found before a title is out is set aside below
        # (quality_after_digital), which needs the status to say whether it is.
        _quality_gate = rcfg.quality_after_digital and bool(quality_tokens)
        if _status_sash or _status_grey or _cinema_badge or rcfg.hide_unreleased_rating or _quality_gate:
            # Resolved for every title regardless of age.  There used to be an
            # age gate here that skipped the lookup for anything older than a
            # configurable limit, but it silently blanked the status on older
            # titles — which read as a bug rather than a setting.  Results are
            # cached, and stale "Cinema" on an old film is handled by the
            # cinema window (tmdb.cinema_window_days), which downgrades it to
            # "Streaming".
            # For series this is a pure mapping of the status field already in
            # hand — no API call — so anime series get their lifecycle sashes
            # from the provider's status. The movie branch needs TMDB's
            # /release_dates, so it runs only when a real tmdb_id and key came
            # with the request; otherwise the slot simply doesn't fire.
            if (type in ("tv", "series")
                    or (has_tmdb_id and effective_tmdb_key)):
                await _settle_prefetch(_status_prefetch)
                _release_status = await fetch_release_status(
                    client, tmdb_id, effective_tmdb_key, type,
                    tmdb_data.get("tmdb_status"),
                    vote_count=tmdb_data.get("vote_count"),
                )
                # fetch_release_status maps the series status word alone, and
                # "Returning Series" is not "on air" — see tv_release_facts.
                # The episode data in hand says which it is.  Only when a status
                # came with the metadata: without one the cached mapping is all
                # there is to go on.
                if type in ("tv", "series") and tmdb_data.get("tmdb_status"):
                    _release_status, _tv_upcoming_date, _tv_upcoming_window = (
                        tv_release_facts(tmdb_data.get("tmdb_status"), tmdb_data)
                    )
                # TMDB is slow to reopen a show it has closed; TVDB may
                # already list the next season (see tvdb_revival).
                if type in ("tv", "series") and _release_status in ("Ended", "Cancelled"):
                    _revived = tvdb_revival(_release_status, tmdb_data, await tvdb.fetch_series_status(
                        client, tvdb_id_hint=tmdb_data.get("tvdb_id"), imdb_id=effective_imdb_id,
                        tmdb_id=tmdb_id if has_tmdb_id else None))
                    if _revived:
                        logger.info(f"{canonical_id}: TMDB says {_release_status}, TVDB lists a "
                                    f"later season -> {_revived}")
                        _release_status, _tv_upcoming_date, _tv_upcoming_window = _revived
            elif use_cinemeta and tmdb_data.get("cinemeta_theatrical_date"):
                # No key, so no /release_dates: Cinemeta's theatrical and disc
                # dates stand in, through the same rule TMDB's dates go
                # through.  Cinemeta has no digital date; MDBList's record
                # does (`released_digital`, remembered by fetch_rating), and
                # without that the movieleaks override below is the only
                # route to "Streaming".
                _mdb_dates = mdblist_release_dates(effective_imdb_id, type) or {}
                # Dates TMDB gave this title while a key was configured are
                # still facts after the key is gone — a past digital or disc
                # date never un-happens — so a row that is still within its
                # tier is used ahead of Cinemeta's coarser dates.
                _tmdb_dates = (get_cached_movie_release_info(f"movie_{tmdb_id}") or {}) if has_tmdb_id else {}
                _cm_theatrical = _parse_tmdb_date(
                    _tmdb_dates.get("theatrical_date")
                    or tmdb_data.get("cinemeta_theatrical_date") or _mdb_dates.get("released"))
                _cm_digital = _parse_tmdb_date(
                    _tmdb_dates.get("digital_date") or _mdb_dates.get("released_digital"))
                _release_status = _compute_movie_status_from_dates(
                    _cm_theatrical, _cm_digital,
                    _parse_tmdb_date(_tmdb_dates.get("physical_date")
                                     or tmdb_data.get("cinemeta_physical_date")),
                    None,
                    # With no digital date from anywhere, "Cinema" is only a
                    # statement about how long ago the film opened; past the
                    # cinema window it reads Streaming.  Cinemeta carries no
                    # vote count, so this is usually the short window.
                    vote_count=tmdb_data.get("vote_count"),
                )
            # r/movieleaks confirmation overrides TMDB's theatrical/production
            # status — if the film is in the digital-release cache it's already
            # streaming regardless of what the official release dates say.
            if _release_status in ("Cinema", "Production") and _leak_confirmed():
                _release_status = "Streaming"
            # Cinema-only mode: keep the badge purely as an "unavailable" marker —
            # show only Cinema / Production and drop the rest so the slot is
            # skipped (and lower-priority sashes can surface) for released titles.
            if rcfg.release_status_cinema_only and _release_status not in ("Cinema", "Production"):
                _release_status = None

        # Also read before that drop, as the badge never needs a status slot.
        # It shows the film's first home release (digital or disc) — the day
        # the status, and the badge, move on.
        _cinema_run: graphic_badges.CinemaRun | None = None
        if _cinema_badge and type in ("tv", "series"):
            # Only a show that hasn't aired: a renewal or a return date is a
            # different promise ("Mar 4 Season 3"), and the disc can't say which.
            if _release_status == "Production":
                _premiere = (_parse_tmdb_date(_tv_upcoming_date)
                             if _tv_upcoming_window == "Premiere" else None)
                _cinema_run = graphic_badges.CinemaRun(
                    "Production",
                    _premiere if _premiere is not None and _premiere >= datetime.now().date() else None)
        elif _cinema_badge and _release_status in ("Cinema", "Production"):
            _home_rows = ((get_cached_movie_release_info(f"movie_{tmdb_id}") or {}) if has_tmdb_id else {},
                          mdblist_release_dates(effective_imdb_id, type) or {})
            _home = [d for d in (_parse_tmdb_date(r.get(k)) for r in _home_rows
                                 for k in ("digital_date", "physical_date", "released_digital"))
                     if d is not None and d >= datetime.now().date()]
            _cinema_run = graphic_badges.CinemaRun(_release_status, min(_home) if _home else None)

        # Read before the status is dropped below, which it is when only
        # hide_unreleased_rating asked for it: the status also drives the
        # sash and the greyscale art, and neither was asked for.
        _hide_unreleased = (rcfg.hide_unreleased_rating
                            and _unreleased_for_rating(_release_status, type, tmdb_data))
        # Kept for the composite TTL either way: a render with the score
        # hidden has to re-check on the status tier so the score appears once
        # the title is out.
        _status_for_ttl = _release_status
        # "Cinema" and "Production" are the statuses of a film not yet out at
        # home — a leak has already moved it on to "Streaming" above.  A
        # series is out once an episode has aired, which is the rating's own
        # test: TMDB leaves shows at "In Production" between seasons, and
        # those have seasons out already.  Cleared before the render, so
        # every quality-driven thing (badges, the no-quality greyscale,
        # "Consider Available") reads it as unfound.
        if _quality_gate and (_unreleased_for_rating(_release_status, type, tmdb_data)
                              if type in ("tv", "series")
                              else _release_status in ("Cinema", "Production")):
            logger.info(f"Quality for {canonical_id} set aside: {quality_tokens} "
                        f"before release ({_release_status})")
            quality_tokens = []
        if _status_grey and not _status_sash:
            # Kept for the greyscale alone.  No status slot is listed, so it is
            # never a sash, and build_poster's move of that slot to the front
            # has nothing to move.
            _release_status = _release_status if _release_status in ("Cinema", "Production") else None
        elif not _status_sash:
            _release_status = None

        # An unreleased movie with a published date wears the date and the
        # window it opens instead of the bare status ("Oct 16 Cinema").
        # Resolved after the overrides above so a leaked title that just became
        # "Streaming" is not dated.  Reads the same cached release-dates row the
        # status came from, so this is not a second TMDB call.
        _upcoming_release_date: str | None = None
        _upcoming_release_window: str | None = None
        # TMDB still calling an aired episode "next" (it moves on late): the
        # date that should follow it isn't known yet, so the render is kept
        # only until the metadata row is asked again.
        _stale_next_episode = False
        if type in ("tv", "series"):
            _next_day = _parse_tmdb_date((tmdb_data.get("next_episode") or {}).get("air_date"))
            _stale_next_episode = _next_day is not None and _next_day < datetime.now().date()
        if (rcfg.release_status_dates and type in ("tv", "series")
                and _release_status in ("Production", "Renewed", "Airing")):
            # Worked out with the status, from the same episode data — no call.
            _upcoming_release_date = _tv_upcoming_date
            _upcoming_release_window = _tv_upcoming_window
            # A show on air wears its next episode's date ("Airing
            # Oct 15"), the nearest thing a poster has to a calendar.  A
            # passed or same-day date is dropped by release_date_label.
            if (rcfg.airing_dates and _release_status == "Airing"
                    and not _upcoming_release_date):
                _next_air = ((tmdb_data.get("next_episode") or {}).get("air_date")) or None
                if _stale_next_episode and has_tmdb_id and effective_tmdb_key:
                    # TMDB still lists the episode that has just aired; the
                    # season's episode list has the one after it.
                    _next_air = await fetch_following_episode_date(
                        client, tmdb_id, effective_tmdb_key, tmdb_data["next_episode"])
                    _stale_next_episode = _stale_next_episode and not _next_air
                if _next_air:
                    _upcoming_release_date, _upcoming_release_window = _next_air, "Airing"
        if (rcfg.release_status_dates
                and _release_status in ("Cinema", "Production")
                and type not in ("tv", "series")
                and has_tmdb_id and effective_tmdb_key):
            _upcoming = await fetch_upcoming_movie_release(
                client, tmdb_id, effective_tmdb_key,
                tmdb_data.get("tmdb_status"),
                status=_release_status,
                primary_release_date=tmdb_data.get("tmdb_release_date"),
            )
            if _upcoming:
                _upcoming_release_date, _upcoming_release_window = _upcoming

        if (type not in ("tv", "series") and "just_added" in rcfg.sash_priority
                and has_tmdb_id and effective_tmdb_key):
            _recent_digital_release_date = await fetch_recent_movie_digital_release_date(
                client, tmdb_id, effective_tmdb_key,
                tmdb_data.get("tmdb_status"),
            )

        # One cached top-grossing list per release year (box_office.py), so
        # this is a TMDB call only for the first film of a year.
        _is_blockbuster: bool | None = False
        # A hidden sash never shows it, so it isn't worth a call (or a
        # provisional render when the call fails).
        if (type not in ("tv", "series") and "blockbuster" in rcfg.sash_priority
                and rcfg.sash_mode != "hidden" and has_tmdb_id and effective_tmdb_key):
            await _settle_prefetch(_blockbuster_prefetch)
            _is_blockbuster = await box_office.is_blockbuster(
                client, tmdb_id, tmdb_data.get("tmdb_release_date") or rel, effective_tmdb_key,
            )

        # Cult, festival and Best Picture come from the id lists, true story
        # from TMDB's keywords; the keyword flags above remain the fallback.
        _list_imdb_id = effective_imdb_id or imdb_id or None
        # (The festival list is read where the sash label is chosen.)
        award_wins, award_noms, is_cult, is_true_story = award_lists.derive(
            _list_imdb_id,
            award_wins=award_wins,
            award_noms=award_noms,
            keyword_cult=is_cult,
            keyword_true_story=is_true_story,
            tmdb_true_story=tmdb_data.get("true_story"),
        )

        # ------------------------------------------------------------------
        # Build DiscoveryMeta
        # ------------------------------------------------------------------
        discovery_meta = extract_discovery_meta(
            tmdb_data=tmdb_data,
            media_type=type,
            award_wins=award_wins,
            award_noms=award_noms,
            trending_rank=trending_rank,
            tmdb_id=tmdb_id,
            release_date=rel,
            keywords=keywords if not rating_already_cached else [],
            festival_keyword=festival_keyword,
            imdb_id=_list_imdb_id,
            is_cult_override=is_cult,
            is_true_story_override=is_true_story,
            is_metacritic_override=is_metacritic,
            is_digital_release_override=_leak_confirmed(),
            release_status_override=_release_status,
            upcoming_release_date=_upcoming_release_date,
            upcoming_release_window=_upcoming_release_window,
            recent_digital_release_date=_recent_digital_release_date,
            is_watchlisted=watchlist.is_listed(effective_imdb_id or imdb_id, tmdb_id, type),
            is_blockbuster=bool(_is_blockbuster),
        )
        if not rcfg.release_status_dates:
            discovery_meta.premiere_date = None   # plain "Premiere", as Show Date off reads
        if _is_anime_title and not rcfg.anime_foreign_sash:
            # Anime is near enough always Japanese: the visitor asked for no
            # "Japanese" sash on it.  build_poster reads rcfg's order too.
            rcfg.sash_priority = [s for s in rcfg.sash_priority if s != "foreign"]

        _sash_priority = rcfg.sash_priority

        # ------------------------------------------------------------------
        # Debug mode: return diagnostic JSON instead of rendering the poster.
        # Useful for troubleshooting wrong sashes, missing ratings, etc.
        # Activate with ?debug=1 (never cached, never stored).
        # ------------------------------------------------------------------
        if _debug:
            _rank_mark = None
            _debug_priority = _sash_priority
            if rcfg.trending_style != "sash":
                _rank_mark = shown_trending_rank(discovery_meta, _sash_priority)
                _debug_priority = [s for s in _sash_priority if s not in TRENDING_SLOTS]
            _sash_result = pick_sash(discovery_meta, _debug_priority)
            return JSONResponse({
                "imdb_id":           imdb_id or None,
                "effective_imdb_id": effective_imdb_id,
                "canonical_id":      canonical_id,
                "rating_provider":   rating_provider,
                "rating_media_id":   rating_media_id,
                "imdb_rating_source": rcfg.imdb_rating_source,
                "tmdb_rating_source": rcfg.tmdb_rating_source,
                "quality_id":        quality_id,
                "tmdb_id":           tmdb_id,
                "type":              type,
                "score":             score if isinstance(score, str) else int(score),
                "ratings":           ratings_dict if isinstance(ratings_dict, dict) else None,
                "is_anime":          is_anime or (
                    isinstance(ratings_dict, dict) and is_anime_rated(ratings_dict)
                ),
                "rating_weights":    rating_weights,
                "genre":             genre,
                "release_year":      release_year,
                "release_date":      rel,
                "quality_tokens":    quality_tokens,
                "age_rating":        age_rating,
                "award_wins":        award_wins,
                "award_noms":        award_noms,
                "festival_keyword":  festival_keyword,
                "festival_label":    discovery_meta.festival_label,
                "sash":              {"label": _sash_result[0], "type": _sash_result[1]} if _sash_result else None,
                "trending_mark":     {"style": rcfg.trending_style, "rank": _rank_mark} if _rank_mark else None,
                "is_blockbuster":    discovery_meta.is_blockbuster,
                "is_cult":           discovery_meta.is_cult,
                "is_true_story":     discovery_meta.is_true_story,
                "is_metacritic":     discovery_meta.is_metacritic_must_see,
                "is_new_release":    discovery_meta.is_new_release,
                "is_digital_release":discovery_meta.is_digital_release,
                "recent_digital_release_date": _recent_digital_release_date,
                "is_premiere":       discovery_meta.is_premiere,
                "is_just_added":     discovery_meta.is_just_added,
                "is_new_season":     discovery_meta.is_new_season,
                "is_returning":      discovery_meta.is_returning,
                "is_season_finale":  discovery_meta.is_season_finale,
                "trending_rank":     discovery_meta.trending_rank,
                "is_watchlisted":    discovery_meta.is_watchlisted,
                "original_language": discovery_meta.original_language,
                "matched_studios":   discovery_meta.matched_studios,
                "matched_directors": discovery_meta.matched_directors,
                "matched_cast":      discovery_meta.matched_cast,
                "release_status":    discovery_meta.release_status,
                "cinema_badge":      ({"status": _cinema_run.status,
                                       "home_date": _cinema_run.home_date.isoformat() if _cinema_run.home_date else None}
                                      if _cinema_run else None),
                "upcoming_release_date": discovery_meta.upcoming_release_date,
                "upcoming_release_window": discovery_meta.upcoming_release_window,
                "sash_priority":     _sash_priority,
                "badge_display_mode":rcfg.badge_display_mode,
                "rating_display_mode":rcfg.rating_display_mode,
                "rating_hidden_unreleased": _hide_unreleased,
            })

        # ------------------------------------------------------------------
        # Burned-in-text detection. When a poster TMDB
        # tagged "textless" actually has the title burned in, compositing our
        # own logo/title would double it — so detect that and skip our overlay.
        # Cached results are always used. Uncached assets above the vote gate
        # are deferred until foreground poster rendering is idle.
        # ------------------------------------------------------------------
        _suppress_overlay = False
        _detection_timed_out = False
        _detection_unavailable = False
        if _scan_selected_image:
            _suppress_overlay = _detection_result
            if _suppress_overlay is None and _detection_task is not None:
                _suppress_overlay = await _await_detection(_detection_task)
                _detection_timed_out = not _detection_task.done()

            if _detection_deferred:
                logger.info(
                    f"Foreground text detection skipped for {tmdb_id}: "
                    f"vote_count={_vc!r} is outside foreground limit "
                    f"{_cfg.TEXTLESS_DETECTION_MAX_VOTES}; background scan queued"
                )
                _suppress_overlay = False
            elif _suppress_overlay is True:
                if not _use_backdrop and poster_path:
                    from textless_report import report_fake_textless_poster
                    report_fake_textless_poster(
                        media_type=type,
                        tmdb_id=tmdb_id,
                        image_path=poster_path,
                        vote_count=_vc,
                    )
                logger.info(
                    f"Burned-in text detected on textless poster {tmdb_id} "
                    f"(votes={_vc}); skipping logo/title overlay"
                )
            elif _suppress_overlay is False:
                logger.info(
                    f"No burned-in text detected on textless poster {tmdb_id} "
                    f"(votes={_vc})"
                )
            else:
                from text_detect import text_detection_available, text_detection_status
                logger.warning(
                    f"Burned-in text scan unavailable for {tmdb_id}; "
                    f"result was not cached ({text_detection_status()})"
                )
                _suppress_overlay = False
                # The overlay went on unvetted, so don't keep the render past
                # the provisional TTL: a scan failing on a runtime that is
                # installed is a fault to recover from, not the poster's answer.
                # An image built without RapidOCR stays as it always was.
                _detection_unavailable = text_detection_available()

        # Fake-textless alternate poster: large textless pools keep a runner-up
        # (see fetch_poster_metadata), tried once before the backdrop — real
        # poster art beats a backdrop crop, but a second scan on the request
        # path is the most it's worth.  Vetted under the same vote gate as the
        # backdrop: foreground scan, otherwise queued and the backdrop tried
        # this time.
        _alt_path = tmdb_data.get("alt_poster_path")
        if (_suppress_overlay is True and _cfg.TEXTLESS_BACKDROP_FALLBACK
                and not _use_backdrop and poster_path and _alt_path
                and _alt_path != poster_path
                and (logo is not None or rcfg.textless)):
            from text_detect import DETECT_RES_SIG

            _alt_src = f"ps:{_alt_path}"
            _alt_key = f"{_alt_src}|conf={_cfg.PPOCR_BOX_THRESHOLD}:{DETECT_RES_SIG}"
            try:
                _alt_text = get_cached_text_detection(_alt_key)
                if _alt_text is not True:
                    _alt_image = await fetch_poster_image(client, tmdb_id, type, _alt_path)
                    if _alt_text is None and _vote_detection_ok:
                        _alt_text = await _await_detection(_start_text_detection(
                            _alt_key, _alt_image, title=_text_titles, source="poster",
                            tmdb_id=tmdb_id, vote_count=_vc, source_key=_alt_src,
                            media_type=type, image_path=_alt_path))
                    elif _alt_text is None:
                        _detection_deferred = True
                        _queue_background_text_detection(_DeferredTextDetection(
                            cache_key=_alt_key,
                            image_cache_key=poster_image_cache_key(tmdb_id, type, _alt_path),
                            title=_text_titles,
                            source="poster",
                            tmdb_id=tmdb_id,
                            media_type=type,
                            image_path=_alt_path,
                            vote_count=_vc,
                            source_key=_alt_src,
                        ))
                    if _alt_text is False:
                        image = _alt_image
                        _suppress_overlay = False
                        logger.info(f"Fake textless poster {tmdb_id} — using alternate textless poster {_alt_path}")
            except Exception as exc:
                logger.warning(f"Fake-textless alternate poster failed for {tmdb_id}: {exc}")

        # Fake-textless backdrop fallback (TEXTLESS_BACKDROP_FALLBACK): rather
        # than serve the texted poster without our logo, crop the title's
        # neutral backdrop — the art we'd have used had TMDB not tagged the
        # poster textless.  Needs a logo to put on it (a bare backdrop under
        # our drawn-text title reads worse than the poster's own title art),
        # unless the request wants no overlay anyway.  The crop is vetted like
        # the regular backdrop path: foreground scan under the vote gate,
        # otherwise queued for the background and the poster kept this time.
        if (_suppress_overlay is True and _cfg.TEXTLESS_BACKDROP_FALLBACK
                and not _use_backdrop and backdrop_path
                and (logo is not None or rcfg.textless)):
            from text_detect import DETECT_RES_SIG

            _fb_avoid = _vote_detection_ok
            _fb_src = f"bd:{backdrop_path}:{_CROP_VERSION}:{'ta' if _fb_avoid else 'plain'}"
            _fb_key = f"{_fb_src}|conf={_cfg.PPOCR_BOX_THRESHOLD}:{DETECT_RES_SIG}"
            try:
                _fb_image = await fetch_backdrop_image(
                    client, tmdb_id, backdrop_path, avoid_text=_fb_avoid)
                _fb_text = get_cached_text_detection(_fb_key)
                if _fb_text is None and _vote_detection_ok:
                    _fb_text = await _await_detection(_start_text_detection(
                        _fb_key, _fb_image, title=_text_titles, source="backdrop",
                        tmdb_id=tmdb_id, vote_count=_vc, source_key=_fb_src))
                elif _fb_text is None:
                    _detection_deferred = True
                    _queue_background_text_detection(_DeferredTextDetection(
                        cache_key=_fb_key,
                        image_cache_key=backdrop_image_cache_key(
                            tmdb_id, backdrop_path, _fb_avoid),
                        title=_text_titles,
                        source="backdrop",
                        tmdb_id=tmdb_id,
                        media_type=type,
                        image_path=backdrop_path,
                        vote_count=_vc,
                        source_key=_fb_src,
                    ))
                if _fb_text is False:
                    image = _fb_image
                    _suppress_overlay = False
                    logger.info(f"Fake textless poster {tmdb_id} — using backdrop crop with logo")
                elif not _detection_deferred:
                    logger.info(f"Backdrop crop for {tmdb_id} unvetted/texted — keeping fake textless poster")
            except Exception as exc:
                logger.warning(f"Fake-textless backdrop fallback failed for {tmdb_id}: {exc}")

        # Offload CPU-bound PIL compositing + JPEG encoding to the thread pool
        # so the event loop stays free for concurrent requests.
        _bp_args = dict(
            logo=logo if (is_textless and not is_no_poster and not rcfg.textless
                          and not _suppress_overlay) else None,
            fallback_title=(
                title if is_no_poster
                else (title if is_textless and not logo and not rcfg.textless
                      and not _suppress_overlay
                      and logo_priority_draws_text(rcfg.logo_priority) else None)
            ),
            discovery_meta=discovery_meta,
            quality_tokens=quality_tokens,
            release_year=release_year,
            media_kind="anime" if is_anime else ("series" if type in ("tv", "series") else "movie"),
            age_rating=age_rating,
            no_poster=is_no_poster,
            # Only a confirmed True suppresses the tinted vignette. _suppress_overlay
            # is None when the scan was skipped or unavailable, which must not be
            # read as "clean" or as "has text" — it means we do not know, and an
            # unknown poster keeps its existing appearance.
            has_burned_in_text=(_suppress_overlay is True),
        )

        # Hide Rating leaves landscape's Rating Bar its bar, but a withheld
        # score takes it too: the Info Line is the Rating Bar without it.
        _render_cfg = (dataclasses.replace(rcfg, hide_rating=True, landscape_rating_mode=(
                           "line" if rcfg.landscape_rating_mode == "rating_bar"
                           else rcfg.landscape_rating_mode))
                       if _hide_unreleased else rcfg)
        # original_labels: a title first made in one of the listed languages
        # has its labels in that language, and a text title standing in for
        # its logo is its original title, when a label font can draw it.
        _own_lang = _own_label_language(rcfg, tmdb_data.get("original_language"))
        if _own_lang:
            _render_cfg = dataclasses.replace(_render_cfg, label_language=_own_lang)
            _own_title = tmdb_data.get("original_title")
            if _bp_args.get("fallback_title") and _own_title and fonts.drawable(_own_title):
                _bp_args["fallback_title"] = _own_title
        if rcfg.rating_badge_kinds:
            # Anime by the rule the weights use: requested by anime id, or
            # carrying a score from an anime site; film or series as the
            # weights split it too.
            _series = type in ("tv", "series")
            _rb_kind = (("s" if _series else "f")
                        if is_anime or (isinstance(ratings_dict, dict) and is_anime_rated(ratings_dict))
                        else "t" if _series else "m")
            _render_cfg = dataclasses.replace(_render_cfg, rating_badges=rating_badges.for_kind(
                rcfg.rating_badges, rcfg.rating_badge_kinds, _rb_kind))
        if not _is_landscape:
            _render_cfg = _scale_render_cfg(_render_cfg)

        # Graphic badges: the Commons marks (fetched once per instance), and
        # the title's US certificate, network and studio (one TMDB call per
        # title per month; each logo downloaded once).
        if (rcfg.landscape_graphic_badges if _is_landscape else rcfg.badge_display_mode == 7):
            await graphic_badges.ensure_assets(client)
            # An anime request with a mapped TMDB id gets them too; the anime
            # id standing in for a missing one is rejected by the fetcher.
            if has_tmdb_id:
                _facts = await fetch_badge_facts(client, tmdb_id, type, effective_tmdb_key,
                                                 rcfg.badge_cert_country)
                _bp_args["certification"] = _certificate(_facts, rcfg.badge_cert_country)
                _network, _studio, _streamer = graphic_badges.pick_logos(_facts, type)
                if _streamer is not None:
                    _path = await fetch_network_logo_path(client, _streamer, effective_tmdb_key)
                    _network = graphic_badges.make_logo("network", _streamer, _path) if _path else None
                await asyncio.gather(graphic_badges.ensure_logo(client, _network),
                                     graphic_badges.ensure_logo(client, _studio))
                _bp_args["badge_logos"] = (_network, _studio)
            _bp_args["cinema_run"] = _cinema_run

        # Rating badges: the per-provider scores behind them, and the marks of
        # the providers this title has a score from (each fetched once per
        # instance).  A mark that can't be had yet leaves its badge out, so a
        # render missing one isn't kept.
        _rating_badges_missing = False
        if (_render_cfg.rating_badges and _shows_rating_badges(_render_cfg)
                and isinstance(ratings_dict, dict)):
            _rb_shown = [p for p, _ in rating_badges.entries(ratings_dict, _render_cfg.rating_badges, score)]
            if rcfg.rating_badge_max:
                _rb_shown = _rb_shown[:rcfg.rating_badge_max]
            if _rb_shown:
                _rating_badges_missing = not await rating_badges.ensure_assets(client, _rb_shown, rcfg.rating_badge_style)
                _bp_args["ratings"] = ratings_dict

        def _composite_and_encode() -> bytes:
            _render = build_landscape if _is_landscape else build_poster
            result = _render(image, score, genre, _render_cfg, **_bp_args)
            return _encode_poster(result)

        img_bytes = await asyncio.get_running_loop().run_in_executor(
            None, _composite_and_encode
        )

        # Persist the finished poster so future requests skip the pipeline.
        # Skipped when:
        #   quality_pending      — badges would be missing; next request caches properly
        #   _detection_deferred — vote-gated OCR is queued in the background
        #   rating_failed        — MDBlist returned a hard failure; don't lock in N/A score
        #   _rating_backoff_active — a previous failure is still in its cool-down window;
        #                            backoff nullifies effective_mdblist_key so rating_failed
        #                            would evaluate False without this separate flag
        #   _anime_art_missing     — the provider had nothing this time, usually a
        #                            throttle or a blip rather than a real absence.
        #                            Caching the fallback would pin TMDB art for
        #                            the whole composite TTL, so let it re-render.
        #   _cinemeta_missing      — same, for a Cinemeta-spined render that got
        #                            the genre canvas because Cinemeta had nothing.
        #   _rating_badges_missing — a provider's mark couldn't be fetched yet.
        #   _anime_scores_pending  — an AniList / Kitsu score it wanted didn't
        #                            arrive (see _fill_anime_scores).
        #   _custom_ratings_missing — likewise a custom rating source's
        #                            (custom_ratings.merge).
        #   _detection_timed_out  — the text scan outran _DETECTION_WAIT_SECS.
        #   _imdb_link_unverified  — TMDB couldn't be asked whether the IMDb id
        #                            sent beside the TMDB id is its own; kept
        #                            on trust (see _imdb_id_under_tmdb_checked).
        #   genres_unsettled       — a TV show's Horror couldn't be told
        #                            (Cinemeta unreachable; tmdb._tv_is_horror).
        #   _is_blockbuster None   — the year's box-office list couldn't be had
        #                            (box_office.py), so the sash may be missing.
        #
        # The same flag decides what the *client* is told: a render we won't
        # keep must not be handed an ETag either (see _apply_poster_cache_headers).
        _render_provisional = bool(
            quality_pending or _detection_deferred or rating_failed
            or _rating_backoff_active or _anime_art_missing or _cinemeta_missing
            or _rating_badges_missing or _anime_scores_pending or _custom_ratings_missing
            or _imdb_link_unverified or _detection_timed_out
            or _detection_unavailable
            or bool(tmdb_data.get("genres_unsettled"))
            or _is_blockbuster is None
        )
        _composite_expires_at: int | None = None
        if final_cache_key is not None and (not _render_provisional or _cfg.PROVISIONAL_CACHE_TTL > 0):
            # A composite must not outlive the facts baked into it.  Trending
            # rank lasts until its snapshot is replaced, and every poster
            # printing a rank from that snapshot expires at that same moment:
            # a flat day from each render left copies drawn from yesterday's
            # snapshot in clients' caches beside today's, so two titles could
            # both read "#10 Today".  Release status has its own tier (Cinema and
            # Production re-check every day, Physical every 90).  Without this
            # the render kept a "Cinema" sash — and the greyscale treatment that
            # keys off the same field — for the flat 7-day composite TTL, long
            # after the status row it came from had moved on.
            _ttl_override = None
            if discovery_meta is not None:
                _sash_result = pick_sash(discovery_meta, _sash_priority)
                if ((_sash_result and _sash_result[1] in ("trending", "trending_broad"))
                        or (rcfg.trending_style != "sash"
                            and shown_trending_rank(discovery_meta, _sash_priority))):
                    _ttl_override = (
                        max(60, int(trending_expires_at - time.time()))
                        if trending_expires_at else 86400
                    )
            if _status_for_ttl:
                _status_ttl = release_status_ttl_seconds(_status_for_ttl)
                _ttl_override = (
                    _status_ttl if _ttl_override is None
                    else min(_ttl_override, _status_ttl)
                )
            # A dated sash ("Airing Oct 15", "Oct 16 Cinema") is dropped on its
            # day (release_date_label), so the poster printing it lasts no
            # longer than that: an Airing render is otherwise kept three days,
            # past a weekly episode's date.  Local midnight, as the label's
            # date.today() reads it: UTC's, on a server west of it, came hours
            # early and re-rendered the still-dated poster every minute.
            _dated = _parse_tmdb_date(getattr(discovery_meta, "upcoming_release_date", None))
            if _dated is not None and getattr(discovery_meta, "upcoming_release_window", None) == "Airing":
                _dated += timedelta(days=1)   # an episode's date shows through its day
            if _dated is not None:
                _date_ttl = max(60, int(datetime(_dated.year, _dated.month, _dated.day).timestamp()
                                        - time.time()))
                _ttl_override = (
                    _date_ttl if _ttl_override is None else min(_ttl_override, _date_ttl)
                )
            if _stale_next_episode:
                _ttl_override = (
                    STALE_NEXT_EPISODE_RETRY if _ttl_override is None
                    else min(_ttl_override, STALE_NEXT_EPISODE_RETRY)
                )
            # The trending list could not be read (twice), so this render may be
            # missing a rank it should show.  A lookup that did read the list
            # always comes back with its expiry, ranked or not.  Kept only as
            # long as the list's retry cooldown, so the next render after that
            # tries again; not caching it at all would re-render the whole
            # poster on every request for as long as the source is down.
            if (_anime_rank_keys or _trending_by_tmdb) and trending_expires_at is None:
                _ttl_override = (
                    _TRENDING_UNREAD_TTL if _ttl_override is None
                    else min(_ttl_override, _TRENDING_UNREAD_TTL)
                )
            # An anime id nothing could take to TMDB yet (a release newer than
            # the mapping and TMDB's own listing) has no logo, backdrop or
            # IMDb/TMDB ratings.  The resolver looks again after its miss TTL,
            # and a hit changes this key, but clients hold the image for as
            # long as it is said to last, so it is said to last only that long.
            if is_anime and not has_tmdb_id:
                _ttl_override = (
                    anime_resolve.MISS_TTL if _ttl_override is None
                    else min(_ttl_override, anime_resolve.MISS_TTL)
                )
            # A render missing a piece is kept briefly, so a long outage of
            # whatever it is waiting on costs one render per title and config
            # per window rather than one per view (see PROVISIONAL_CACHE_TTL).
            if _render_provisional:
                _ttl_override = (
                    _cfg.PROVISIONAL_CACHE_TTL if _ttl_override is None
                    else min(_ttl_override, _cfg.PROVISIONAL_CACHE_TTL)
                )

            _composite_expires_at = await _db_call(
                set_cached_final_poster,
                final_cache_key,
                img_bytes,
                request_params=_sanitize_request_params(request.url.query),
                ttl_override=_ttl_override,
                render_rev=_RENDER_REVISION,
                render_facts=_render_facts(score, _render_cfg),
                provisional=_render_provisional,
            )
            logger.info(f"Final poster cached for {final_cache_key}"
                        + (f" (provisional, {_ttl_override}s)" if _render_provisional else ""))

        if _render_fut is not None and not _render_fut.done():
            _render_fut.set_result((img_bytes, _render_provisional, _composite_expires_at))

        return _poster_response(
            request, img_bytes, final_cache_key, _render_provisional, _composite_expires_at
        )

    except ValueError as exc:
        if _render_fut is not None and not _render_fut.done():
            _render_fut.set_exception(exc)
        logger.warning(f"No poster available for tmdb_id={tmdb_id}: {exc}")
        raise HTTPException(status_code=404, detail=str(exc))
    except httpx.TimeoutException as exc:
        if _render_fut is not None and not _render_fut.done():
            _render_fut.set_exception(exc)
        logger.warning(f"Upstream timeout for tmdb_id={tmdb_id}: {exc.__class__.__name__}")
        raise HTTPException(status_code=504, detail="Upstream request timed out")
    except httpx.HTTPStatusError as exc:
        if _render_fut is not None and not _render_fut.done():
            _render_fut.set_exception(exc)
        status = exc.response.status_code
        _endpoint = "tv" if type in ("tv", "series") else "movie"
        if has_tmdb_id and _is_tmdb_title_404(exc, _endpoint, tmdb_id):
            # The title itself is gone from TMDB — a deleted duplicate a
            # catalog or our id map still points at (see mark_tmdb_id_gone).
            # Marked, the next request goes by the IMDb id instead.
            mark_tmdb_id_gone(tmdb_id, _endpoint, imdb_id or None)
            if not _tmdb_id_sent and imdb_id and _GONE_RETRY not in request.query_params:
                # Our id map named it, and marking it cleared that row: the
                # same request now resolves the IMDb id afresh (another TMDB
                # entry, Cinemeta or the anime fallback), so the client is
                # sent back once rather than shown a 404 for a title that
                # renders.  The marker keeps it to once.
                return RedirectResponse(
                    str(request.url.include_query_params(**{_GONE_RETRY: "1"})), status_code=307)
            raise HTTPException(status_code=404, detail=f"TMDB {_endpoint}/{tmdb_id} no longer exists")
        if status == 404:
            # Metahub art the probe vouched for has gone: forget the probe so
            # the next request re-checks (and falls through to the canvas)
            # instead of failing the same way for the cache window.
            # A Cinemeta-spined render probed under the request's own id.
            for _mh_id in {_metahub_probe_id,
                           imdb_id if _cfg.CINEMETA_ENABLED else None} - {None, ""}:
                cinemeta.invalidate_art_probe(_mh_id)
            # TMDB returned metadata with a poster/image path that no longer exists.
            # Invalidate the (per-language) metadata cache so the next request
            # re-fetches fresh data.
            # The row the render read: keyed by the secondary language too
            # when a custom logo priority uses one.
            delete_cached_tmdb_metadata(tmdb_metadata_cache_key(
                _endpoint, tmdb_id, rcfg.logo_language, _effective_secondary
            ))
            logger.warning(
                f"TMDB image 404 for tmdb_id={tmdb_id} — metadata cache invalidated, "
                f"will self-heal on next request"
            )
            raise HTTPException(status_code=404, detail="Poster image not found on TMDB")
        _raise_if_client_key_rejected(exc, effective_tmdb_key, f"tmdb_id={tmdb_id}")
        if is_anime and 400 <= status < 500 and anime.is_provider_image(str(exc.request.url)):
            # The anime provider's art url stopped being served (Kitsu's
            # signed urls expire): ask the provider again next time rather
            # than fail the same way for the cache window.  Only its own
            # art: a Fanart or TVDB 404 isn't mended by asking Kitsu again.
            anime.forget_metadata(anime_namespace, anime_id)
        logger.error(f"Upstream HTTP {status} for tmdb_id={tmdb_id}: {exc}")
        raise HTTPException(status_code=502, detail=f"Upstream error {status}")
    except Exception as exc:
        if _render_fut is not None and not _render_fut.done():
            _render_fut.set_exception(exc)
        logger.exception(f"Error building poster for tmdb_id={tmdb_id}")
        raise HTTPException(status_code=500, detail="Failed to build poster")
    finally:
        if _slot_held:
            _active_poster_renders = max(0, _active_poster_renders - 1)
            _render_sem.release()
        # Fire the rating event so any coalesced waiters unblock. Under normal
        # operation this was set after cache persistence; this is the safety
        # net for error paths that exit before reaching that point.
        if _rating_event_to_set is not None:
            _rating_event_to_set.set()
            _rating_fetch_inflight.pop(canonical_id, None)
        # Every except above resolves the future; this catches what they do
        # not — a CancelledError, or anything else BaseException.
        _unpublish_render(final_cache_key, _render_fut)


# /poster reads its query itself rather than through FastAPI's declared
# parameters.  get_poster takes ~48 of them, and FastAPI resolving that many
# per request (annotation checks and a pydantic field each) was about half
# the CPU of a cache hit and ~2.5 ms of every render, all on the event-loop
# thread that every request shares.  The parameters stay declared on
# get_poster, so this reads them from its signature: a str is passed as
# sent, a missing one takes its default, and the two ints go through
# pydantic so a bad value still gets FastAPI's own 422.
def _poster_query_spec() -> list[tuple[str, object, "TypeAdapter | None"]]:
    import inspect
    from pydantic import TypeAdapter
    spec = []
    for name, param in inspect.signature(get_poster).parameters.items():
        if name == "request":
            continue
        ann = param.annotation
        adapter = None if ann in (str, str | None, "str", "str | None") else TypeAdapter(ann)
        spec.append((name, param.default, adapter))
    return spec


from fastapi.exceptions import RequestValidationError as _RequestValidationError
from pydantic import ValidationError as _ValidationError

_POSTER_QUERY_SPEC = _poster_query_spec()


def _poster_query_kwargs(query) -> dict:
    kwargs, errors = {}, []
    for name, default, adapter in _POSTER_QUERY_SPEC:
        value = query.get(name)
        if value is None:
            kwargs[name] = default
        elif adapter is None:
            kwargs[name] = value
        else:
            try:
                kwargs[name] = adapter.validate_python(value)
            except _ValidationError as exc:
                for err in exc.errors(include_url=False):
                    errors.append({**err, "loc": ("query", name)})
    if errors:
        raise _RequestValidationError(errors)
    return kwargs


def _artwork_media_type(path: str, content: bytes) -> str:
    """Detect the MIME type from the image bytes first, falling back to an
    image/* path extension when Pillow cannot identify the container."""
    try:
        with Image.open(io.BytesIO(content)) as image:
            mime = Image.MIME.get(image.format)
            if mime:
                return mime
    except Exception:
        pass
    media_type = mimetypes.guess_type(urlsplit(path).path)[0]
    if media_type and media_type.startswith("image/"):
        return media_type
    return "application/octet-stream"


def _parse_backdrop_resolution(raw: str | None) -> int | None:
    """Parse a /backdrop resolution width (BACKDROP_WIDTHS) or None for original."""
    text = (raw or "").strip().lower()
    if not text or text == "original":
        return None
    if text.isascii() and text.isdigit() and len(text) <= 6:
        val = int(text)
        if val in BACKDROP_WIDTHS:
            return val
    return None


def _effective_backdrop_plan(
    delivery_raw: str | None,
    resolution_raw: str | None,
) -> tuple[str, int | None]:
    """Return ``(delivery, max_width)`` clamped to BACKDROP_MODE and
    MAX_BACKDROP_RESOLUTION.  Callers must check BACKDROP_MODE != 'off' first."""
    requested_w = _parse_backdrop_resolution(resolution_raw)
    if _cfg.BACKDROP_MODE != "proxy":
        return "redirect", requested_w

    cap_raw = (_cfg.MAX_BACKDROP_RESOLUTION or "1920").strip().lower()
    cap = None if cap_raw == "original" else int(cap_raw) if cap_raw.isdigit() else 1920

    raw_d = (delivery_raw or "").strip().lower()
    if raw_d in ("redirect", "original", "resized"):
        delivery = raw_d
    elif requested_w is not None:
        delivery = "resized"
    else:
        # In proxy mode, omitting delivery= serves proxied bytes up to the
        # configured cap rather than redirecting to the upstream provider.
        delivery = "original" if cap is None else "resized"

    if delivery == "redirect":
        return "redirect", requested_w

    if delivery == "original":
        return ("original", None) if cap is None else ("resized", cap)

    # delivery == "resized"
    if requested_w is not None:
        target = requested_w if cap is None else min(requested_w, cap)
    else:
        target = cap or 1920
    return "resized", target


def _backdrop_redirect_url(path: str | None, max_width: int | None = None) -> str | None:
    """Public redirect URL for a selected backdrop, or None for local custom: art."""
    if not path or path.startswith("custom:"):
        return None
    tmdb_url = tmdb_original_art_url(
        path, size="w1280" if (max_width and max_width <= 1280) else "original"
    )
    if tmdb_url:
        return tmdb_url
    parts = urlsplit(path)
    if parts.scheme == "https" and parts.netloc:
        return path
    return None


_backdrop_proxy_sem: "asyncio.Semaphore | None" = None
_backdrop_inflight: dict[tuple[str, int | None], "asyncio.Task[bytes]"] = {}


def _get_backdrop_semaphore() -> asyncio.Semaphore:
    global _backdrop_proxy_sem
    if _backdrop_proxy_sem is None:
        _backdrop_proxy_sem = asyncio.Semaphore(max(2, _cfg.POSTER_RENDER_CONCURRENCY))
    return _backdrop_proxy_sem


async def _fetch_backdrop_coalesced(
    client: httpx.AsyncClient,
    path: str,
    max_width: int | None,
) -> bytes:
    """Coalesce concurrent fetches/resizes of the same backdrop and shed load
    after POSTER_RENDER_QUEUE_TIMEOUT so cold bursts cannot pile up work."""
    key = (path, max_width)
    task = _backdrop_inflight.get(key)
    if task is None:
        async def _run() -> bytes:
            sem = _get_backdrop_semaphore()
            if not await _acquire_render_slot(sem):
                raise _RenderBusy()
            try:
                return await fetch_original_art_bytes(client, path, max_width=max_width)
            finally:
                sem.release()

        task = asyncio.create_task(_run())
        _backdrop_inflight[key] = task

        def _cleanup(t: asyncio.Task) -> None:
            if _backdrop_inflight.get(key) is t:
                _backdrop_inflight.pop(key, None)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


def _backdrop_cache_headers(*, etag: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}
    if etag:
        headers["ETag"] = etag
    if _cfg.DISABLE_COMPOSITE_CACHE:
        headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        headers["Pragma"] = "no-cache"
        return headers
    if _cfg.CDN_CACHE_TTL_AUTO:
        headers["Cache-Control"] = "public, max-age=86400"
    elif _cfg.CDN_CACHE_TTL > 0:
        headers["Cache-Control"] = f"public, max-age={min(_cfg.CDN_CACHE_TTL, 86400)}"
    else:
        headers["Cache-Control"] = "private, max-age=86400"
    return headers


async def get_backdrop(
    request: Request,
    *,
    delivery_override: str | None = None,
    resolution_override: str | None = None,
):
    """Serve a full-screen 16:9 title backdrop without overlays, ratings, OCR
    or quality lookups.  Gated by BACKDROP_MODE (off / redirect / proxy) and
    MAX_BACKDROP_RESOLUTION."""
    q = request.query_params
    access_key = q.get("access_key", "")
    if not _key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized, your access key is not valid for this instance.")
    if _cfg.BACKDROP_MODE == "off":
        raise HTTPException(status_code=404, detail="Backdrop delivery is disabled on this instance.")

    media_type_raw = q.get("type", "movie")
    _check_type(media_type_raw)

    tmdb_id = _normalise_optional_id(q.get("tmdb_id", ""), "tmdb_id")
    imdb_id = _normalise_optional_id(q.get("imdb_id", ""), "imdb_id")
    anilist_id = _normalise_optional_id(q.get("anilist_id", ""), "anilist_id")
    kitsu_id = _normalise_optional_id(q.get("kitsu_id", ""), "kitsu_id")
    mal_id = _normalise_optional_id(q.get("mal_id", ""), "mal_id")
    stremio_id = _unwrap_stremio_id(_normalise_optional_id(q.get("stremio_id", ""), "stremio_id"))
    tmdb_key = (q.get("tmdb_key") or "").strip()

    if not imdb_id and stremio_id and _IMDB_ID_RE.match(stremio_id.strip()):
        imdb_id = stremio_id.strip()
    if not tmdb_id and stremio_id:
        _tm = _TMDB_STREMIO_ID_RE.match(stremio_id.strip())
        if _tm:
            tmdb_id = _tm.group(1)

    anime_namespace, anime_id = _resolve_anime_request(anilist_id, kitsu_id, stremio_id, mal_id)
    if anime_namespace is None and not tmdb_id:
        _km = await _imdb_id_as_anime(imdb_id, media_type_raw, tmdb_key)
        if _km is not None:
            anime_namespace, anime_id, imdb_id = "kitsu", _km, ""
    is_anime = anime_namespace is not None
    anime_key = anime.namespaced_id(anime_namespace, anime_id) if is_anime else ""
    use_cinemeta = False
    type = media_type_raw

    if is_anime:
        if not tmdb_id or not imdb_id:
            _mapped = anime_ids.lookup(anime_namespace, anime_id, type)
            if (_mapped is None or not _mapped.tmdb_id) and not tmdb_id and _HTTP_CLIENT is not None:
                _found = await anime_resolve.resolve(
                    _HTTP_CLIENT, anime_namespace, anime_id, type, _resolve_tmdb_key(tmdb_key)
                )
                if _found is not None:
                    _mapped = anime_ids.MappedIds(
                        _found.tmdb_id, (_mapped.imdb_id if _mapped else None) or _found.imdb_id
                    )
            if _mapped is not None:
                tmdb_id = tmdb_id or _mapped.tmdb_id or ""
                imdb_id = imdb_id or _mapped.imdb_id or ""
        if imdb_id:
            _check_imdb_id(imdb_id)
        if tmdb_id:
            _check_tmdb_id(tmdb_id)
        has_tmdb_id = bool(tmdb_id)
        if not tmdb_id:
            tmdb_id = anime_key
    else:
        if tmdb_id:
            _check_tmdb_id(tmdb_id)
        if imdb_id:
            _check_imdb_id(imdb_id)
        if not tmdb_id and not imdb_id:
            _tvdb_req_id = _parse_tvdb_stremio_id(stremio_id)
            if _tvdb_req_id is None:
                raise HTTPException(
                    status_code=400,
                    detail="Missing required parameter: /backdrop needs tmdb_id or imdb_id (or a stremio_id).",
                )
            tmdb_id, type, use_cinemeta = await _resolve_tvdb_identity(
                _tvdb_req_id, type, _resolve_tmdb_key(tmdb_key)
            )
        else:
            tmdb_id, type, use_cinemeta, imdb_id, _ = await _settle_title_identity(
                tmdb_id, imdb_id, type, _resolve_tmdb_key(tmdb_key)
            )
        has_tmdb_id = _TMDB_ID_RE.match(tmdb_id) is not None

    if _HTTP_CLIENT is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    client = _HTTP_CLIENT
    effective_tmdb_key = _resolve_tmdb_key(tmdb_key)

    lang = _clean_language(q.get("lang") or q.get("logo_language"), _cfg.DEFAULT_LOGO_LANGUAGE) or _cfg.DEFAULT_LOGO_LANGUAGE or "en"
    art_mode = (q.get("art") or q.get("landscape_art") or "textless").strip().lower()
    if art_mode not in ("textless", "original"):
        art_mode = "textless"
    random_pick = (
        (q.get("pick") or q.get("landscape_poster_pick") or "").strip().lower() == "random"
        and _cfg.RANDOM_POSTERS
    )
    delivery, max_width = _effective_backdrop_plan(
        delivery_override if delivery_override is not None else q.get("delivery"),
        resolution_override if resolution_override is not None else (q.get("resolution") or q.get("width")),
    )

    try:
        if is_anime:
            _anime_meta, _logo_meta = await asyncio.gather(
                anime.fetch_anime_metadata(client, anime_namespace, anime_id),
                _coalesced_fetch_poster_metadata(
                    client, tmdb_id, effective_tmdb_key, type, lang, ""
                ) if (has_tmdb_id and effective_tmdb_key) else _resolved(None),
                return_exceptions=True,
            )
            if isinstance(_anime_meta, BaseException):
                _anime_meta = None
            if isinstance(_logo_meta, BaseException):
                _logo_meta = None
            using_anime_art = _anime_meta is not None
            if _anime_meta is None:
                _anime_meta = _logo_meta if _logo_meta is not None else anime.empty_metadata(anime_namespace)
            genre_ids, _, _, _, _, _, backdrop_path, tmdb_data = _anime_meta
            if using_anime_art and _logo_meta is not None:
                backdrop_path = _logo_meta[6]
                tmdb_data = {
                    **tmdb_data,
                    "text_backdrop_path": _logo_meta[7].get("text_backdrop_path"),
                    "poster_pools": _logo_meta[7].get("poster_pools"),
                }
                if not tmdb_data.get("imdb_id") and _logo_meta[7].get("imdb_id"):
                    tmdb_data = {**tmdb_data, "imdb_id": _logo_meta[7]["imdb_id"]}
        elif use_cinemeta:
            _cm_meta = await cinemeta.fetch_cinemeta_metadata(client, imdb_id, type)
            if _cm_meta is None:
                _cm_meta = await tvdb.fetch_tvdb_metadata(
                    client, media_type=type,
                    tvdb_id_hint=_parse_tvdb_stremio_id(tmdb_id),
                    imdb_id=imdb_id or None, language=lang,
                )
            if _cm_meta is None:
                _cm_meta = cinemeta.empty_metadata()
            genre_ids, _, _, _, _, _, backdrop_path, tmdb_data = _cm_meta
            using_anime_art = False
        else:
            genre_ids, _, _, _, _, _, backdrop_path, tmdb_data = await _coalesced_fetch_poster_metadata(
                client, tmdb_id, effective_tmdb_key, type, lang, ""
            )
            using_anime_art = False

        effective_imdb_id = (imdb_id or "").strip() or tmdb_data.get("imdb_id") or None
        _orig_lang = (tmdb_data.get("original_language") or "").strip().lower()
        _is_anime_title = is_anime or (16 in genre_ids and _orig_lang == "ja")
        _poster_lang_order = image_language_order(lang, tmdb_data.get("original_language"), "native_original")

        # Pick source: explicit source= or landscape_art_source_{movie|tv|anime}
        _offered = _offered_art_sources(cinemeta_has_art=art_mode != "original")
        _kind_key = "anime" if _is_anime_title else ("movie" if type == "movie" else "tv")
        _src_raw = (
            q.get("source")
            or q.get(f"landscape_art_source_{_kind_key}")
            or q.get("landscape_art_source")
            or "tmdb"
        ).strip().lower()
        if _src_raw == "fanart_anime":
            _src_raw = "fanart" if _is_anime_title else "tmdb"
        _bd_source = _src_raw if _offered.get(_src_raw) else "tmdb"

        _bd_rng = (
            random.Random(
                f"backdrop:{'tv' if type in ('tv', 'series') else type}:{tmdb_id}:{art_mode}:{int(time.time() // (7 * 86400))}"
            )
            if random_pick else None
        )
        _ls_text_bd = tmdb_data.get("text_backdrop_path")
        _bd_path = (_ls_text_bd or backdrop_path) if art_mode == "original" else (backdrop_path or _ls_text_bd)
        if random_pick and _bd_path is not None:
            _bd_path = _random_backdrop(tmdb_data, _bd_path, backdrop_path, rng=_bd_rng)

        if _bd_source == "tvdb" and not use_cinemeta:
            _tv_bg = await tvdb.tvdb_poster_url(
                client, media_type=type, tmdb_id=tmdb_id if has_tmdb_id else None,
                imdb_id=effective_imdb_id, kind="backgrounds",
                languages=_poster_lang_order if art_mode == "original" else None,
                random_top=random_pick,
                rng=_bd_rng,
            )
            if _tv_bg:
                _bd_path = _tv_bg
        elif _bd_source == "fanart" and has_tmdb_id and not use_cinemeta:
            from fanart import fanart_background_url
            _fa_bg = await fanart_background_url(
                client, media_type=type, tmdb_id=tmdb_id, imdb_id=effective_imdb_id,
                languages=_poster_lang_order if art_mode == "original" else None,
                random_top=random_pick,
                rng=_bd_rng,
            )
            if _fa_bg:
                _bd_path = _fa_bg
        elif _bd_source == "cinemeta" and _cfg.CINEMETA_ENABLED and not use_cinemeta and effective_imdb_id:
            _, _has_bg = await cinemeta.probe_art(client, effective_imdb_id)
            if _has_bg:
                _bd_path = cinemeta.background_url(effective_imdb_id)

        _season_bg = None
        if (_cfg.ANIME_SEASON_ART and is_anime and type != "movie"
                and has_tmdb_id and not use_cinemeta):
            _season_place = anime_ids.season_place(anime_namespace, anime_id)
            if (_season_place is not None
                    or anime_resolve.resolved_as_sequel(anime_namespace, anime_id, type)):
                _season_bg = await anime_season.season_art(
                    client, namespace=anime_namespace, anime_id=anime_id, tmdb_id=tmdb_id,
                    place=_season_place, tmdb_key=effective_tmdb_key
                )
                if _season_bg:
                    _bd_path = _season_bg

        _apa = (q.get("anime_provider_art") or q.get("landscape_anime_provider_art") or "").strip().lower()
        if (_apa == "kitsu" and anime_namespace in anime.NAMESPACES
                and anime_id is not None and has_tmdb_id and not use_cinemeta and not _season_bg):
            _kitsu_bg = await anime_season.kitsu_cover(
                client, namespace=anime_namespace, anime_id=anime_id, tmdb_id=tmdb_id
            )
            if _kitsu_bg:
                _bd_path = _kitsu_bg

        # Operator landscape override (dashboard -> Artwork) still wins.
        _title_art = art_overrides.for_title(type, tmdb_id) if has_tmdb_id else None
        _bd_langs = (tmdb_data.get("poster_pools") or {}).get("backdrop_langs")
        _ls_override = art_overrides.pick_landscape(
            _title_art,
            original=art_mode == "original",
            language_order=_poster_lang_order,
            has_language=lambda l: bool(_bd_langs) and l in _bd_langs,
        )
        if _ls_override is not None:
            _bd_path = _ls_override.path

        if _bd_path is None and _cfg.CINEMETA_ENABLED and not use_cinemeta and effective_imdb_id:
            _, _has_bg = await cinemeta.probe_art(client, effective_imdb_id)
            if _has_bg:
                _bd_path = cinemeta.background_url(effective_imdb_id)
        if _bd_path is None and using_anime_art and tmdb_data.get("anime_banner"):
            _bd_path = tmdb_data["anime_banner"]

        redirect_url = _backdrop_redirect_url(_bd_path, max_width)
        if (q.get("debug") or "").strip() == "1":
            return JSONResponse({
                "tmdb_id": tmdb_id,
                "imdb_id": effective_imdb_id,
                "type": type,
                "backdrop_mode": _cfg.BACKDROP_MODE,
                "max_backdrop_resolution": _cfg.MAX_BACKDROP_RESOLUTION,
                "delivery": delivery,
                "max_width": max_width,
                "source": _bd_source,
                "art": art_mode,
                "override": _ls_override is not None,
                "backdrop_path": _bd_path,
                "redirect_url": redirect_url if delivery == "redirect" else None,
            })

        if not _bd_path:
            raise HTTPException(status_code=404, detail="No backdrop available")

        if delivery == "redirect":
            if redirect_url:
                return RedirectResponse(
                    url=redirect_url,
                    status_code=302,
                    headers=_backdrop_cache_headers(),
                )
            if not _bd_path.startswith("custom:"):
                raise HTTPException(status_code=404, detail="No redirectable backdrop available")
            # Operator-uploaded custom: art lives locally on disk; serve directly.
            content = await fetch_original_art_bytes(client, _bd_path, max_width=None)
        else:
            try:
                content = await _fetch_backdrop_coalesced(client, _bd_path, max_width)
            except _RenderBusy:
                return _render_busy_response()
        media_type = _artwork_media_type(_bd_path, content)
        etag = _poster_etag(content)
        headers = _backdrop_cache_headers(etag=etag)
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(content=content, media_type=media_type, headers=headers)

    except HTTPException:
        raise
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Upstream request timed out")
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        _raise_if_client_key_rejected(exc, effective_tmdb_key, f"tmdb_id={tmdb_id}")
        if status == 404:
            if has_tmdb_id and not use_cinemeta:
                _endpoint = "tv" if type in ("tv", "series") else "movie"
                delete_cached_tmdb_metadata(tmdb_metadata_cache_key(_endpoint, tmdb_id, lang, ""))
            raise HTTPException(status_code=404, detail="Backdrop not found upstream")
        raise HTTPException(status_code=502, detail=f"Upstream error {status}")
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Backdrop file not found")
    except ValueError as exc:
        logger.warning(f"Backdrop image rejected for {tmdb_id}: {exc}")
        raise HTTPException(status_code=502, detail="Upstream backdrop image unusable")
    except Exception as exc:
        if type(exc).__name__ == "BlankArtError":
            raise HTTPException(status_code=404, detail="Backdrop image is blank")
        raise


@app.api_route("/backdrop", methods=["GET", "HEAD"])
async def backdrop_route(request: Request):
    return await get_backdrop(request)


# HEAD too: clients that probe a poster URL before using it (AIOStreams' poster
# redirect API, with a 3 s timeout) treat anything but 2xx as no poster, and a
# GET-only FastAPI route answers HEAD with 405.  Uvicorn drops the body.
@app.api_route("/poster", methods=["GET", "HEAD"])
async def poster_route(request: Request):
    return await get_poster(request, **_poster_query_kwargs(request.query_params))
