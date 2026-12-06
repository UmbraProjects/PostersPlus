#cache.py
import hashlib
import logging
import os
import shutil
import sqlite3
import threading
import tempfile
import time
import json
from urllib.parse import parse_qsl
from collections import OrderedDict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from festivals import LEGACY_LABEL_KEYWORDS
import config as _cfg

logger = logging.getLogger(__name__)

from config import (
    DB_PATH,
    DAYS_CONSIDERED_NEW,
    NEW_CACHE_DURATION,
    OLD_CACHE_DURATION,
    TRENDING_CACHE_DURATION,
    TMDB_POSTER_CACHE_DIR,
    TMDB_POSTER_CACHE_DURATION,
    TMDB_LOGO_CACHE_DIR,
    TMDB_LOGO_CACHE_DURATION,
    TMDB_IMAGE_CACHE_JITTER_DAYS,
    TMDB_METADATA_CACHE_DURATION,
    COMPOSITE_CACHE_TTL,
    COMPOSITE_CACHE_TTL_JITTER,
    COMPOSITE_MAX_ENTRIES,
    COMPOSITE_MAX_GB,
    COMPOSITE_MAX_DISK_PCT,
    CACHE_MIN_FREE_GB,
    COMPOSITE_MEM_ENTRIES,
    QUALITY_OLD_CACHE_DURATION,
    DIGITAL_RELEASE_MAX_AGE_DAYS,
    RATING_MIN_VOTES,
)


def _ttl_jitter(cache_key: str, window: float) -> float:
    """Deterministic +/- window/2 offset derived from cache_key, so the same
    key always gets the same jitter (stable across reads and cache-warm
    cycles) while spreading expiry times across a batch of keys."""
    if window <= 0:
        return 0.0
    digest = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:8]
    return (int(digest, 16) / 0xFFFFFFFF) * window - window / 2

# One SQLite connection PER THREAD (thread-local).  A single shared connection
# serialises every statement — reads included — on its internal mutex, so under
# load reads queue behind one another and behind writes.  Per-thread connections
# let WAL's concurrent readers actually run in parallel; writes are still
# serialised within this process by _db_lock, and across worker processes by
# SQLite plus the busy timeout below.
_local = threading.local()
_db_lock = threading.Lock()     # serialises writes within this process
_initialised = False


def _apply_conn_pragmas(conn: sqlite3.Connection) -> None:
    """Connection-level PRAGMAs, applied to every connection.  (journal_mode=WAL
    and auto_vacuum are DB-level and persist in the file, so they're set once in
    init_db.)"""
    conn.execute("PRAGMA synchronous=NORMAL")       # safe with WAL; avoids unnecessary fsyncs
    # 4 MB in-process page cache.  This is PER CONNECTION and connections are
    # per-thread (see above), so the real cost is this figure times every thread
    # that touches the DB — the asyncio default executor alone is
    # min(32, cpu_count+4) threads, plus the loop thread and the OCR workers.
    # At the old 32 MB that ceiling was ~350 MB on a 4-core host, nearly all of
    # it redundant: the same pages are already in the host's OS page cache, so
    # copies two-through-eleven only save a memcpy, never a disk read.
    conn.execute("PRAGMA cache_size=-4000")
    conn.execute("PRAGMA temp_store=MEMORY")        # temp tables/indices stay in RAM
    conn.execute("PRAGMA busy_timeout=15000")       # wait up to 15s if another worker holds the write lock
    conn.execute("PRAGMA wal_autocheckpoint=1000")  # fold WAL back into main DB at 1000 pages (~4 MB)
    # A WAL is reused, never shrunk, once a checkpoint has folded it back: one
    # big transaction left a public instance with a 4 GB WAL on a nearly full
    # disk.  With a limit it's truncated to this after each checkpoint.
    conn.execute("PRAGMA journal_size_limit=67108864")  # 64 MB


def _enable_wal_with_retry(conn: sqlite3.Connection) -> None:
    """Enable WAL despite simultaneous worker startup on the same database."""
    for attempt in range(20):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 19:
                raise
            time.sleep(0.1)


def get_db() -> sqlite3.Connection:
    if not _initialised:
        raise RuntimeError("Database not initialized")
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _apply_conn_pragmas(conn)
        _local.conn = conn
    return conn

def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column: str, definition: str
) -> bool:
    """Apply an additive migration safely when multiple workers start together.

    Returns True only for the caller that actually added the column, so a
    one-shot backfill can be hung off the same call and run exactly once.
    """
    columns = {
        row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column in columns:
        return False
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    except sqlite3.OperationalError as exc:
        # Another worker may have added the column after our PRAGMA snapshot.
        if "duplicate column name" not in str(exc).lower():
            raise
        return False
    return True


# Poster reports from the configurator (reports.py).  reporter is an HMAC of
# the reporting address, never the address itself; report_attempts holds
# every report an address sent in the last 7 days, refused ones too (what
# REPORTS_PURGE_THRESHOLD counts).  report_id is set when the attempt was
# filed, and credited while that report is resolved: a resolved report stops
# counting against either limit.
REPORT_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS poster_reports (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at  REAL NOT NULL,
        reporter    TEXT NOT NULL,
        media_type  TEXT NOT NULL,
        tmdb_id     TEXT NOT NULL DEFAULT '',
        imdb_id     TEXT NOT NULL DEFAULT '',
        title       TEXT NOT NULL DEFAULT '',
        category    TEXT NOT NULL,
        note        TEXT NOT NULL DEFAULT '',
        params      TEXT NOT NULL DEFAULT '',
        status      TEXT NOT NULL DEFAULT 'open',
        resolved_at REAL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_poster_reports_reporter ON poster_reports (reporter, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_poster_reports_status ON poster_reports (status, created_at)",
    """CREATE TABLE IF NOT EXISTS report_attempts (
        reporter  TEXT NOT NULL,
        ts        REAL NOT NULL,
        report_id INTEGER,
        credited  INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_report_attempts ON report_attempts (reporter, ts)",
    """CREATE TABLE IF NOT EXISTS report_blocks (
        reporter   TEXT PRIMARY KEY,
        blocked_at REAL NOT NULL,
        reason     TEXT NOT NULL DEFAULT '',
        removed    INTEGER NOT NULL DEFAULT 0
    )""",
)


def init_db() -> None:
    global _initialised
    os.makedirs(TMDB_POSTER_CACHE_DIR, exist_ok=True)
    os.makedirs(TMDB_LOGO_CACHE_DIR, exist_ok=True)
    _initialised = True
    conn = get_db()   # this thread's connection, with the per-connection PRAGMAs

    # Enable incremental auto-vacuum so prune_caches' PRAGMA incremental_vacuum
    # can actually return freed pages to the OS.  auto_vacuum can only be set
    # before the first table is created; an existing DB is converted lazily by a
    # one-time VACUUM in prune_caches (off the event loop).  So we only enable it
    # here on a brand-new database.  Must run before any table is created.
    _is_new_db = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
    ).fetchone()[0] == 0
    if _is_new_db:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")

    _enable_wal_with_retry(conn)
    # Serialize all schema creation and additive migrations across workers.
    conn.execute("BEGIN IMMEDIATE")

    conn.execute("""
    CREATE TABLE IF NOT EXISTS rating_cache (
        imdb_id        TEXT PRIMARY KEY,
        ratings_json   TEXT,
        genre          TEXT,
        cached_at      INTEGER,
        release_date   TEXT,
        award_wins     TEXT,
        award_noms     TEXT,
        awards_fetched INTEGER NOT NULL DEFAULT 0,
        festival_label TEXT,
        age_rating     INTEGER,
        is_cult        INTEGER NOT NULL DEFAULT 0,
        is_true_story  INTEGER NOT NULL DEFAULT 0,
        is_metacritic  INTEGER NOT NULL DEFAULT 0,
        rating_min_votes INTEGER,
        festival_keyword TEXT
    )
    """)

    for col, definition in (
        ("award_wins",     "TEXT NOT NULL DEFAULT ''"),
        ("award_noms",     "TEXT NOT NULL DEFAULT ''"),
        ("awards_fetched", "INTEGER NOT NULL DEFAULT 0"),
        ("festival_label", "TEXT"),
        ("age_rating",     "INTEGER"),
        ("is_cult",        "INTEGER NOT NULL DEFAULT 0"),
        ("is_true_story",  "INTEGER NOT NULL DEFAULT 0"),
        ("is_metacritic",  "INTEGER NOT NULL DEFAULT 0"),
        ("rating_min_votes", "INTEGER"),
    ):
        _add_column_if_missing(conn, "rating_cache", col, definition)

    # festival_keyword replaces festival_label: the cache now remembers *which
    # festival* a title won something at and lets festivals.py decide the wording
    # at render time.  Storing the wording was the bug — rows written while
    # "festival-cannes-winner" was read as "Palme d'Or" kept saying Palme d'Or
    # long after the code stopped believing it.
    #
    # The old labels map back to their keyword exactly, so existing rows convert
    # in place instead of costing one MDblist request each.  The five festivals
    # dropped for want of a trustworthy top-prize list have no entry in the map
    # and land on NULL, losing a sash that was never earned.  festival_label is
    # left in the table, unread, so a rollback still finds its data.
    if _add_column_if_missing(conn, "rating_cache", "festival_keyword", "TEXT"):
        conn.executemany(
            "UPDATE rating_cache SET festival_keyword = ? WHERE festival_label = ?",
            [(keyword, label) for label, keyword in LEGACY_LABEL_KEYWORDS.items()],
        )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS quality_cache (
            imdb_id      TEXT PRIMARY KEY,
            tokens       TEXT,
            cached_at    INTEGER,
            release_date TEXT,
            cache_context TEXT NOT NULL DEFAULT ''
        )
    """)
    _add_column_if_missing(
        conn, "quality_cache", "cache_context", "TEXT NOT NULL DEFAULT ''"
    )
    # An upper bound the source itself gave (QualiCache's next_refresh_at), so
    # a new title's answer is asked for again when the source expects it to move.
    _add_column_if_missing(conn, "quality_cache", "expires_at", "INTEGER")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS trending_cache (
            media_type    TEXT PRIMARY KEY,
            rankings_json TEXT,
            cached_at     INTEGER
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS tmdb_metadata_cache (
            cache_key           TEXT PRIMARY KEY,
            title               TEXT,
            release_year        TEXT,
            genre_ids           TEXT,
            is_textless         INTEGER,
            poster_path         TEXT,
            logos_json          TEXT,
            cached_at           INTEGER,
            credits_json        TEXT,
            production_cos_json TEXT,
            runtime             INTEGER,
            number_of_seasons   INTEGER,
            number_of_episodes  INTEGER,
            original_language   TEXT,
            backdrop_path       TEXT
        )
    """)

    # Final composite poster cache.
    # Stores the fully composited JPEG so warm requests skip the entire pipeline.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS final_poster_cache (
            cache_key  TEXT PRIMARY KEY,
            jpeg_bytes BLOB    NOT NULL,
            cached_at  INTEGER NOT NULL,
            request_params TEXT
        )
    """)
    try:
        conn.execute("ALTER TABLE final_poster_cache ADD COLUMN request_params TEXT")
    except Exception:
        pass
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_final_poster_cached_at "
        "ON final_poster_cache(cached_at)"
    )

    # Digital release cache.
    # Populated by the r/movieleaks poller; one row per IMDB ID.
    # posted_at is the Reddit post's created_utc (used for expiry).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS digital_release_cache (
            imdb_id   TEXT PRIMARY KEY,
            posted_at INTEGER NOT NULL
        )
    """)

    # Release status cache — populated on demand when the "release_status"
    # sash slot is enabled.  Stored separately from the main metadata cache
    # so users who don't enable the feature never pay the extra API call.
    # cache_key = "{media_type}_{tmdb_id}", status = "BluRay"|"Streaming"|"Cinema"|"Production"
    conn.execute("""
        CREATE TABLE IF NOT EXISTS release_status_cache (
            cache_key TEXT PRIMARY KEY,
            status    TEXT NOT NULL,
            cached_at INTEGER NOT NULL
        )
    """)

    # Movie release-info cache - richer sibling of release_status_cache for
    # TMDB /release_dates data. Stores JSON with status plus theatrical,
    # digital/TV, and physical dates so multiple sash slots can share one TMDB
    # lookup. cache_key = "{media_type}_{tmdb_id}".
    conn.execute("""
        CREATE TABLE IF NOT EXISTS movie_release_info_cache (
            cache_key TEXT PRIMARY KEY,
            info_json TEXT NOT NULL,
            cached_at INTEGER NOT NULL
        )
    """)

    # Burned-in-text detection results, keyed by source asset + detection params.
    # The PP-OCR scan depends only on the image bytes and confidence, never
    # on the user's URL config — so memoising it here stops the most expensive
    # feature from re-running on every config change (composite-cache miss).
    # TMDB image paths are content-addressed (immutable), so results never go
    # stale; cached_at exists only for housekeeping/pruning.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS text_detection_cache (
            cache_key TEXT PRIMARY KEY,
            has_text  INTEGER NOT NULL,
            cached_at INTEGER NOT NULL
        )
    """)

    # Face boxes the tinted vignette keeps out of its colour vote, keyed by a
    # hash of the art they were found in.  YuNet costs a fifth of a vignette
    # render, and the same art is rendered again for every settings variant,
    # rank change and cache bust.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS face_box_cache (
            cache_key  TEXT PRIMARY KEY,
            boxes_json TEXT    NOT NULL,
            cached_at  INTEGER NOT NULL
        )
    """)

    # Small generic key/value store for app-level bookkeeping (e.g. the last
    # cache-warm cycle's timestamp) that doesn't warrant its own table.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_state (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    # Generic JSON cache for TVDB bookkeeping: resolved TVDB ids (incl. negative
    # "no match" results), per-title artwork indexes, the artwork-type catalogue,
    # and the auth token.  Each row carries its own TTL so different record kinds
    # (long-lived artwork vs. short negative cache) coexist in one table.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tvdb_cache (
            cache_key   TEXT PRIMARY KEY,
            value_json  TEXT NOT NULL,
            cached_at   INTEGER NOT NULL,
            ttl_seconds INTEGER NOT NULL
        )
    """)

    # What the graphic badges need about a title beyond the core metadata: the
    # US certificate and the raw network / production-company lists (the
    # curated selection is applied at render time, so changing it needs no
    # refetch).  Kept apart from tmdb_metadata_cache so adding them didn't
    # mean re-fetching every title's metadata.  cache_key = "{movie|tv}_{id}";
    # "network_{id}" rows hold a network's logo path for streamer films.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS badge_facts_cache (
            cache_key  TEXT PRIMARY KEY,
            facts_json TEXT NOT NULL,
            cached_at  INTEGER NOT NULL
        )
    """)

    # Operator-chosen art per title (the dashboard's Artwork view).  Not a
    # cache: nothing prunes it, and it outlives every metadata refresh.
    #   slot     "textless" | "original" | "logo"
    #   language "" for textless; a request language ("en", "pt-br") for
    #            original and logo, or "null" for a language-neutral logo
    #   path     a TMDB image path or an absolute fanart.tv / TVDB url
    #   sources  the poster sources (tmdb,fanart,tvdb) a poster applies to
    conn.execute("""
        CREATE TABLE IF NOT EXISTS art_overrides (
            media_type TEXT NOT NULL,
            tmdb_id    TEXT NOT NULL,
            slot       TEXT NOT NULL,
            language   TEXT NOT NULL DEFAULT '',
            path       TEXT NOT NULL,
            provider   TEXT NOT NULL,
            sources    TEXT NOT NULL DEFAULT '',
            title      TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL,
            crop       TEXT,
            PRIMARY KEY (media_type, tmdb_id, slot, language)
        )
    """)
    # A textless pick's manual crop, "x,y,zoom" (see art_overrides.parse_crop).
    _add_column_if_missing(conn, "art_overrides", "crop", "TEXT")
    # Another instance's overrides, followed (ART_OVERRIDES_REMOTE_URL): the
    # same rows, replaced wholesale at each sync.  Local rows win.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS art_overrides_remote (
            media_type TEXT NOT NULL,
            tmdb_id    TEXT NOT NULL,
            slot       TEXT NOT NULL,
            language   TEXT NOT NULL DEFAULT '',
            path       TEXT NOT NULL,
            provider   TEXT NOT NULL,
            sources    TEXT NOT NULL DEFAULT '',
            title      TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL,
            crop       TEXT,
            PRIMARY KEY (media_type, tmdb_id, slot, language)
        )
    """)

    for statement in REPORT_SCHEMA:
        conn.execute(statement)
    _add_column_if_missing(conn, "report_attempts", "report_id", "INTEGER")
    _add_column_if_missing(conn, "report_attempts", "credited", "INTEGER NOT NULL DEFAULT 0")

    # Migrate existing tmdb_metadata_cache rows.
    for col, definition in (
        ("credits_json",        "TEXT"),
        ("production_cos_json", "TEXT"),
        ("runtime",             "INTEGER"),
        ("number_of_seasons",   "INTEGER"),
        ("number_of_episodes",  "INTEGER"),
        ("original_language",   "TEXT"),
        ("original_title",      "TEXT"),
        ("backdrop_path",       "TEXT"),
        ("tmdb_status",         "TEXT"),
        ("vote_count",          "INTEGER"),
        ("vote_average",        "REAL"),
        ("text_backdrop_path",  "TEXT"),
        ("original_poster_path","TEXT"),
        ("poster_langs_json",   "TEXT"),
        ("imdb_id",             "TEXT"),
        ("tmdb_release_date",   "TEXT"),
        ("last_air_date",       "TEXT"),
        ("next_episode_json",   "TEXT"),
        ("last_episode_json",   "TEXT"),
        ("seasons_json",        "TEXT"),
        ("metadata_version",    "INTEGER"),
        ("alt_poster_path",     "TEXT"),
        ("poster_pools_json",   "TEXT"),
        ("true_story",          "INTEGER"),
        ("tmdb_type",           "TEXT"),
    ):
        _add_column_if_missing(conn, "tmdb_metadata_cache", col, definition)

    # Per-row expiry for the release caches.  Their TTL is no longer a single
    # constant — it depends on the status and on when TMDB says the title next
    # moves — so the deadline is computed at write time and stored.  Rows written
    # before this column existed have expires_at NULL and fall back to the
    # status-tiered TTL measured from cached_at (see _release_row_expiry).
    for table in ("release_status_cache", "movie_release_info_cache"):
        _add_column_if_missing(conn, table, "expires_at", "INTEGER")

    # Same treatment for composites.  A rendered poster is derived from facts
    # that expire on their own schedules — a trending rank, a release status —
    # and the flat COMPOSITE_CACHE_TTL let it outlive them.  The deadline is now
    # computed at write time from whichever input expires soonest.  NULL rows
    # predate the column and fall back to cached_at + TTL + jitter.
    _add_column_if_missing(conn, "final_poster_cache", "expires_at", "INTEGER")
    # For prune_caches: without it the expiry predicate scans the table, and
    # since expires_at is stored after the image blob, reading it follows every
    # blob's overflow chain — the whole file, on every prune.  The build is a
    # one-time pass on an existing cache.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_final_poster_expires_at "
        "ON final_poster_cache(expires_at)"
    )

    # Render revision and facts, for invalidating only the composites a drawing
    # change affects (see _RENDER_REVISIONS in main.py).  NULL rows predate the
    # columns: revision 0, no facts recorded.
    _add_column_if_missing(conn, "final_poster_cache", "render_rev", "INTEGER")
    _add_column_if_missing(conn, "final_poster_cache", "render_facts", "TEXT")
    # A provisional render kept for PROVISIONAL_CACHE_TTL: a hit on it must
    # be answered as one (no validator).
    _add_column_if_missing(conn, "final_poster_cache", "provisional", "INTEGER")
    _init_composite_totals(conn)

    # Which source a trending snapshot came from.  Without this, changing
    # TRENDING_SOURCE_* had no visible effect until the snapshot aged out on its
    # own — up to a day of an operator setting the variable, restarting, seeing
    # the old rankings and concluding the feature was broken.
    _add_column_if_missing(conn, "trending_cache", "source_sig", "TEXT")
    # Name, year and art for each ranked title, for the trending catalogs
    # addon, which serves the snapshot as a Stremio catalog.
    _add_column_if_missing(conn, "trending_cache", "details_json", "TEXT")
    # When a visitor's list was last asked for, so the trending loop keeps
    # the ones in use warm (requested_trending_lists).
    _add_column_if_missing(conn, "trending_cache", "requested_at", "INTEGER")

    _clear_mdblist_wrong_type_misses(conn)
    _clear_bulk_letterboxd_rows(conn)

    conn.commit()


def _init_composite_totals(conn: sqlite3.Connection) -> None:
    """The composites' total size, kept current by triggers, for
    COMPOSITE_MAX_GB and /stats.  A SUM over the table reads a page per row
    (seconds on a cold cache of hundreds of thousands), and composites are
    deleted from a dozen places, so the triggers keep the total instead of
    every one of them.

    size is the image's length, stored at write time.  Rows from before the
    column have none, so the triggers fall back to LENGTH(jpeg_bytes), which
    SQLite answers from the row header without reading the blob.  The insert
    trigger runs BEFORE so it can take off the row an INSERT OR REPLACE is
    about to replace: that delete fires no delete trigger (recursive_triggers
    is off, SQLite's default).  Called inside init_db's BEGIN IMMEDIATE, so
    the first total is taken with no other worker writing."""
    _add_column_if_missing(conn, "final_poster_cache", "size", "INTEGER")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS final_poster_totals ("
        " id INTEGER PRIMARY KEY CHECK (id = 1), bytes INTEGER NOT NULL)"
    )
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS final_poster_bytes_insert
        BEFORE INSERT ON final_poster_cache BEGIN
            UPDATE final_poster_totals SET bytes = bytes
                + COALESCE(NEW.size, LENGTH(NEW.jpeg_bytes))
                - COALESCE((SELECT COALESCE(size, LENGTH(jpeg_bytes))
                            FROM final_poster_cache WHERE cache_key = NEW.cache_key), 0)
            WHERE id = 1;
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS final_poster_bytes_delete
        AFTER DELETE ON final_poster_cache BEGIN
            UPDATE final_poster_totals
            SET bytes = bytes - COALESCE(OLD.size, LENGTH(OLD.jpeg_bytes)) WHERE id = 1;
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS final_poster_bytes_update
        AFTER UPDATE OF jpeg_bytes, size ON final_poster_cache BEGIN
            UPDATE final_poster_totals SET bytes = bytes
                - COALESCE(OLD.size, LENGTH(OLD.jpeg_bytes))
                + COALESCE(NEW.size, LENGTH(NEW.jpeg_bytes))
            WHERE id = 1;
        END
    """)
    # Checked first: the SELECT would otherwise sum the table on every start.
    if conn.execute("SELECT 1 FROM final_poster_totals WHERE id = 1").fetchone() is None:
        conn.execute(
            "INSERT INTO final_poster_totals (id, bytes) "
            "SELECT 1, COALESCE(SUM(COALESCE(size, LENGTH(jpeg_bytes))), 0) FROM final_poster_cache"
        )


_WRONG_TYPE_MISSES_DONE = "cleanup:mdblist-wrong-type-misses:v1"


def _clear_mdblist_wrong_type_misses(conn: sqlite3.Connection) -> None:
    """Once: forget the "MDBList doesn't know it" rating rows for IMDb ids,
    and the posters drawn from them.

    Until ratings.fetch_rating asked again as the other type, an IMDb id
    MDBList was asked about under the wrong type (a series resolved to a
    duplicate TMDB movie: Game of Thrones, Fleabag) cached no ratings for a
    fortnight, and every poster of the title showed none. Such a row has no
    ratings and no release date (MDBList's own date is all that fills it);
    the few genuinely unknown titles among them are just asked about again.
    """
    if conn.execute("SELECT 1 FROM app_state WHERE key = ?",
                    (_WRONG_TYPE_MISSES_DONE,)).fetchone():
        return
    ids = [r[0] for r in conn.execute(
        "SELECT imdb_id FROM rating_cache WHERE ratings_json = '{}' "
        "AND release_date IS NULL AND imdb_id LIKE 'tt%'"
    )]
    for imdb_id in ids:
        conn.execute("DELETE FROM rating_cache WHERE imdb_id = ?", (imdb_id,))
        # A composite key starts "<imdb id>:"; a range keeps it on the index.
        conn.execute(
            "DELETE FROM final_poster_cache WHERE cache_key >= ? AND cache_key < ?",
            (f"{imdb_id}:", f"{imdb_id};"),
        )
    conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)",
                 (_WRONG_TYPE_MISSES_DONE, str(len(ids))))
    if ids:
        logger.info(f"Cleared {len(ids)} empty MDBList rating rows (and their posters) "
                    "to re-ask with the type fallback")


_BULK_LETTERBOXD_DONE = "cleanup:mdblist-bulk-letterboxd:v1"
# 2026-10-18 00:00 UTC, the day MDBList bulk ratings shipped.
_BULK_SHIPPED_AT = 1792281600


def _clear_bulk_letterboxd_rows(conn: sqlite3.Connection) -> None:
    """Once: forget the rating rows that may hold a Letterboxd rating out of
    10, and the posters drawn from them.

    MDBList's bulk answer gives Letterboxd out of 10 where the single call
    gives it out of 5, and until ratings._parse_mdblist_title read the score
    instead, the bulk value was stored as it came and scored double (Marty
    Supreme's 4.0 as 8.0, over 100 on its own).  A bulk row can't be told from
    a single-call one, so every row with a Letterboxd rating written since bulk
    shipped is asked again, mostly in bulk again (200 titles to a request).
    """
    if conn.execute("SELECT 1 FROM app_state WHERE key = ?",
                    (_BULK_LETTERBOXD_DONE,)).fetchone():
        return
    ids = [r[0] for r in conn.execute(
        "SELECT imdb_id FROM rating_cache WHERE cached_at >= ? "
        "AND ratings_json LIKE '%\"letterboxd\"%'",
        (_BULK_SHIPPED_AT,),
    )]
    conn.executemany("DELETE FROM rating_cache WHERE imdb_id = ?", [(i,) for i in ids])
    # A poster key starts with the IMDb id, or with an anime or TMDB id and
    # holds the IMDb id later ("anilist:101922:tt9335498:…"); a TMDB-routed
    # row ("tmdb:123") is the key's first two segments.  Ranges on the key's
    # index: the IMDb-first keys by their prefix, and only the rest read.
    conn.executemany(
        "DELETE FROM final_poster_cache WHERE cache_key >= ? AND cache_key < ?",
        [(f"{i}:", f"{i};") for i in ids if i.startswith("tt")],
    )
    wanted = set(ids)
    stale = [
        (key,) for (key,) in conn.execute(
            "SELECT cache_key FROM final_poster_cache WHERE cache_key < 'tt' OR cache_key >= 'tu'")
        if wanted.intersection(key.split(":")) or ":".join(key.split(":", 2)[:2]) in wanted
    ]
    conn.executemany("DELETE FROM final_poster_cache WHERE cache_key = ?", stale)
    conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)",
                 (_BULK_LETTERBOXD_DONE, str(len(ids))))
    if ids:
        logger.info(f"Cleared {len(ids)} rating rows (and their posters) that may hold "
                    "a bulk Letterboxd rating out of 10")


# ---------------------------------------------------------------------------
# TTL helper
# ---------------------------------------------------------------------------

def _rating_ttl(release_date: str | None) -> int:
    if not release_date:
        return OLD_CACHE_DURATION
    try:
        days_since = (datetime.now() - datetime.strptime(release_date, "%Y-%m-%d")).days
        return NEW_CACHE_DURATION if days_since <= DAYS_CONSIDERED_NEW else OLD_CACHE_DURATION
    except ValueError:
        return OLD_CACHE_DURATION


def _quality_ttl(release_date: str | None, at: float | None = None) -> int:
    """Quality data is far more stable than ratings for older titles.

    *at* is when the answer was taken (a row's cached_at).  The title's age is
    measured then, not now: a 1080p answer taken in a title's first fortnight
    is the one most likely to be overtaken by a 4K release, and measuring at
    read time handed it the 90-day old-title window the moment the title
    turned 15 days old.
    """
    if not release_date:
        return QUALITY_OLD_CACHE_DURATION
    try:
        then = datetime.fromtimestamp(at) if at is not None else datetime.now()
        days_since = (then - datetime.strptime(release_date, "%Y-%m-%d")).days
        return NEW_CACHE_DURATION if days_since <= DAYS_CONSIDERED_NEW else QUALITY_OLD_CACHE_DURATION
    except (ValueError, OverflowError, OSError):
        return QUALITY_OLD_CACHE_DURATION


# ---------------------------------------------------------------------------
# Final poster cache  (L1 in-memory LRU + L2 SQLite)
# ---------------------------------------------------------------------------

# L1: bounded in-memory LRU — most-recently-used composites served without
# any SQLite read, keeping the hot set off the OS page cache.  Each value is
# (expires_at, jpeg_bytes, render_rev, render_facts, provisional): L1 carries the same
# deadline as its L2 row, because an entry that never ages out in RAM would
# happily serve a Cinema sash for as long as the LRU kept it resident.
_composite_l1: OrderedDict[str, tuple[int, bytes, int, "dict | None", bool]] = OrderedDict()
_composite_l1_lock = threading.Lock()


def composite_l1_stats() -> dict:
    with _composite_l1_lock:
        count = len(_composite_l1)
        total_bytes = sum(len(entry[1]) for entry in _composite_l1.values())
    return {"entries": count, "bytes": total_bytes}


def _composite_expiry(cache_key: str, cached_at: float) -> float:
    """Deadline for a composite row written before the expires_at column."""
    return cached_at + COMPOSITE_CACHE_TTL + _ttl_jitter(cache_key, COMPOSITE_CACHE_TTL_JITTER)


def get_cached_final_poster(cache_key: str) -> bytes | None:
    """Return cached JPEG bytes for a fully composited poster, or None on miss/expiry."""
    entry = get_cached_final_poster_entry(cache_key)
    return None if entry is None else entry[0]


def get_cached_final_poster_l1(cache_key: str) -> "tuple[bytes, int, bool] | None":
    """(jpeg_bytes, expires_at, provisional) from the in-memory LRU alone — no
    disk I/O, so cheap enough to call on the event loop before handing an L2
    read to a thread."""
    if COMPOSITE_MEM_ENTRIES <= 0:
        return None
    now = time.time()
    with _composite_l1_lock:
        entry = _composite_l1.get(cache_key)
        if entry is None:
            return None
        expires_at, data = entry[0], entry[1]
        if now <= expires_at:
            _composite_l1.move_to_end(cache_key)
            return data, int(expires_at), bool(entry[4])
        # Nothing sweeps L1 on a timer, so an aged-out entry is dropped on the
        # read that finds it and the L2 check takes over.
        del _composite_l1[cache_key]
    return None


def get_cached_final_poster_entry(cache_key: str) -> "tuple[bytes, int, bool] | None":
    """Return (jpeg_bytes, expires_at, provisional) for a composited poster, or
    None on miss.

    Checks the in-memory LRU (L1) first; falls through to SQLite (L2) on miss
    and promotes the result to L1 so the next hit is served entirely from RAM.
    """
    now = time.time()

    hit = get_cached_final_poster_l1(cache_key)
    if hit is not None:
        return hit

    # L2: SQLite with TTL check
    try:
        row = get_db().execute(
            "SELECT jpeg_bytes, cached_at, expires_at, render_rev, render_facts, provisional "
            "FROM final_poster_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        jpeg_bytes, cached_at, expires_at, render_rev, render_facts, provisional = row
        if expires_at is None:
            expires_at = _composite_expiry(cache_key, cached_at)
        if now > expires_at:
            logger.info(
                f"Final poster cache expired for {cache_key} "
                f"({(now - cached_at)/86400:.1f}d old)"
            )
            with _db_lock:
                get_db().execute(
                    "DELETE FROM final_poster_cache WHERE cache_key = ?", (cache_key,)
                )
                get_db().commit()
            return None
        data = bytes(jpeg_bytes)
        # Promote to L1
        if COMPOSITE_MEM_ENTRIES > 0:
            with _composite_l1_lock:
                _composite_l1[cache_key] = (
                    int(expires_at), data, render_rev or 0, _load_render_facts(render_facts),
                    bool(provisional),
                )
                _composite_l1.move_to_end(cache_key)
                while len(_composite_l1) > COMPOSITE_MEM_ENTRIES:
                    _composite_l1.popitem(last=False)
        return data, int(expires_at), bool(provisional)
    except Exception as exc:
        logger.error(f"Final poster cache read error: {exc}")
        return None


def _load_render_facts(raw: "str | None") -> "dict | None":
    if not raw:
        return None
    try:
        facts = json.loads(raw)
    except ValueError:
        return None
    return facts if isinstance(facts, dict) else None


def get_cached_final_poster_render_meta_l1(cache_key: str) -> "tuple[int, dict | None] | None":
    """get_cached_final_poster_render_meta from the in-memory LRU alone."""
    with _composite_l1_lock:
        entry = _composite_l1.get(cache_key)
    return None if entry is None else (entry[2], entry[3])


def get_cached_final_poster_render_meta(cache_key: str) -> "tuple[int, dict | None] | None":
    """(render_rev, render_facts) of a cached composite, or None when there is
    no row.  Rows written before the columns existed read as (0, None).

    Separate from the entry lookup so the extra read is only paid by requests
    a pending render revision could apply to."""
    hit = get_cached_final_poster_render_meta_l1(cache_key)
    if hit is not None:
        return hit
    try:
        row = get_db().execute(
            "SELECT render_rev, render_facts FROM final_poster_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    except Exception as exc:
        logger.error(f"Final poster cache meta read error: {exc}")
        return None
    if not row:
        return None
    return row[0] or 0, _load_render_facts(row[1])


def set_cached_final_poster(
    cache_key: str,
    jpeg_bytes: bytes,
    request_params: str = None,
    ttl_override: int = None,
    render_rev: int = 0,
    render_facts: "dict | None" = None,
    provisional: bool = False,
) -> int:
    """Store a fully composited JPEG poster into L1 (RAM) and L2 (SQLite).

    *ttl_override* caps the lifetime, in seconds, for a render that depends on
    something shorter-lived than COMPOSITE_CACHE_TTL — a trending rank, a
    release status.  It is a cap on the jittered TTL rather than a value added
    to it, so a one-day override really means one day and not one day plus up
    to COMPOSITE_CACHE_TTL_JITTER.

    *render_rev* and *render_facts* record which drawing-code revision made
    the poster and what was on it, so a later revision can invalidate just the
    posters it changes.  *provisional* marks a render missing a piece, kept
    only briefly (the caller caps its TTL) and served without a validator.

    Returns the unix time this composite expires.
    """
    now = int(time.time())
    ttl = COMPOSITE_CACHE_TTL + _ttl_jitter(cache_key, COMPOSITE_CACHE_TTL_JITTER)
    if ttl_override is not None:
        ttl = min(ttl, ttl_override)
    expires_at = now + int(ttl)

    # L1: always store the freshly-rendered composite so the next hit skips SQLite
    if COMPOSITE_MEM_ENTRIES > 0:
        with _composite_l1_lock:
            _composite_l1[cache_key] = (expires_at, jpeg_bytes, render_rev, render_facts, provisional)
            _composite_l1.move_to_end(cache_key)
            while len(_composite_l1) > COMPOSITE_MEM_ENTRIES:
                _composite_l1.popitem(last=False)

    # L2: persist to SQLite for warm restarts.  On a nearly full volume only
    # into space the database already has (see _make_room_for), and when there
    # is none the poster is still served, just not kept.
    low = disk_low()
    if low and _disk_free is not None and _disk_free < _DISK_HARD_FLOOR:
        return expires_at
    try:
        with _db_lock:
            if low and not _make_room_for(len(jpeg_bytes)):
                get_db().commit()
                return expires_at
            get_db().execute(
                """
                INSERT OR REPLACE INTO final_poster_cache
                    (cache_key, jpeg_bytes, cached_at, request_params, expires_at,
                     render_rev, render_facts, provisional, size)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (cache_key, jpeg_bytes, now, request_params, expires_at, render_rev,
                 json.dumps(render_facts) if render_facts is not None else None,
                 1 if provisional else None, len(jpeg_bytes)),
            )
            if COMPOSITE_MAX_ENTRIES > 0:
                _enforce_composite_cap()
            if _composite_max_bytes() > 0:
                _enforce_composite_bytes_cap(_BYTES_EVICT_PER_WRITE)
            get_db().commit()
    except Exception as exc:
        logger.error(f"Final poster cache write error: {exc}")

    return expires_at


# COMPOSITE_MAX_ENTRIES bookkeeping.  A COUNT(*) on every write is a full scan
# of the table's index each time, so the count is estimated between real ones:
# every write adds one (a replace doesn't really, and deletes elsewhere only
# lower the true count, so the estimate never runs below it from this worker's
# writes).  Other workers' writes are invisible to it, hence the real count at
# least every _COMPOSITE_RECOUNT_EVERY writes, which bounds how far past the cap
# the table can drift.
_COMPOSITE_RECOUNT_EVERY = 64
_composite_count_estimate: int | None = None
_composite_writes_since_count = 0


def _enforce_composite_cap() -> None:
    """Evict the oldest composites past COMPOSITE_MAX_ENTRIES.  Called with
    _db_lock held, inside set_cached_final_poster's transaction."""
    global _composite_count_estimate, _composite_writes_since_count
    _composite_writes_since_count += 1
    if _composite_count_estimate is not None:
        _composite_count_estimate += 1
        if (_composite_count_estimate <= COMPOSITE_MAX_ENTRIES
                and _composite_writes_since_count < _COMPOSITE_RECOUNT_EVERY):
            return
    (count,) = get_db().execute("SELECT COUNT(*) FROM final_poster_cache").fetchone()
    _composite_writes_since_count = 0
    overflow = count - COMPOSITE_MAX_ENTRIES
    if overflow > 0:
        get_db().execute(
            "DELETE FROM final_poster_cache WHERE cache_key IN "
            "(SELECT cache_key FROM final_poster_cache "
            " ORDER BY cached_at ASC LIMIT ?)",
            (overflow,),
        )
        logger.info(f"Composite cache cap: evicted {overflow} oldest entries")
        count -= overflow
    _composite_count_estimate = count


# COMPOSITE_MAX_GB: past the cap the oldest composites go until the total is
# back under _BYTES_LOW_WATER of it, so a cache at its cap evicts in batches
# rather than on every write.  A write evicts at most _BYTES_EVICT_PER_WRITE
# rows, so lowering the cap a long way doesn't hold _db_lock for one request's
# write while gigabytes are freed; prune_caches finishes the job in batches.
_BYTES_LOW_WATER = 0.95
_BYTES_EVICT_PER_WRITE = 500
_EVICT_CHUNK = 500


# The cache volume's total size, for COMPOSITE_MAX_DISK_PCT: looked at once an
# hour, since it only changes when an operator grows the volume.
_VOLUME_TOTAL_EVERY = 3600.0
_volume_total: tuple[float, int] | None = None


def _cache_volume() -> str:
    return os.path.dirname(os.path.abspath(DB_PATH))


def _volume_total_bytes() -> int | None:
    global _volume_total
    now = time.monotonic()
    if _volume_total is not None and now - _volume_total[0] < _VOLUME_TOTAL_EVERY:
        return _volume_total[1]
    try:
        total = shutil.disk_usage(_cache_volume()).total
    except OSError:
        return _volume_total[1] if _volume_total else None
    _volume_total = (now, total)
    return total


def _composite_max_bytes() -> int:
    """The composite size cap in bytes: the lower of COMPOSITE_MAX_GB and
    COMPOSITE_MAX_DISK_PCT of the cache volume, 0 when neither is set."""
    caps = []
    if COMPOSITE_MAX_GB > 0:
        caps.append(int(COMPOSITE_MAX_GB * 1024 ** 3))
    if COMPOSITE_MAX_DISK_PCT > 0:
        total = _volume_total_bytes()
        if total:
            caps.append(int(total * COMPOSITE_MAX_DISK_PCT / 100))
    return min(caps) if caps else 0


def _evict_oldest_composites(nbytes: int, limit: int) -> tuple[int, int]:
    """Delete the oldest composites until *nbytes* of them have gone or
    *limit* rows have.  Called with _db_lock held, inside the caller's
    transaction.  Returns (rows, bytes) evicted."""
    if nbytes <= 0 or limit <= 0:
        return 0, 0
    db = get_db()
    keys, freed = [], 0
    for key, size in db.execute(
        "SELECT cache_key, COALESCE(size, LENGTH(jpeg_bytes)) FROM final_poster_cache "
        "ORDER BY cached_at ASC LIMIT ?", (limit,),
    ).fetchall():
        keys.append(key)
        freed += size or 0
        if freed >= nbytes:
            break
    for i in range(0, len(keys), _EVICT_CHUNK):
        chunk = keys[i:i + _EVICT_CHUNK]
        db.execute(f"DELETE FROM final_poster_cache WHERE cache_key IN ({','.join('?' * len(chunk))})", chunk)
    return len(keys), freed


def _db_spare_bytes(db: sqlite3.Connection) -> tuple[int, int]:
    """(page size, bytes on the database's freelist): space a write can
    take without growing the file."""
    page = db.execute("PRAGMA page_size").fetchone()[0]
    return page, page * db.execute("PRAGMA freelist_count").fetchone()[0]


def _make_room_for(nbytes: int) -> bool:
    """On a nearly full volume a composite is only stored in space the
    database already has: its free pages, topped up by evicting the oldest
    composites, so the cache keeps working without the file growing.  Called
    with _db_lock held.  False when there's nothing left to take it from."""
    db = get_db()
    page, spare = _db_spare_bytes(db)
    # Twice the image: a blob's overflow pages are whole pages, and the row's
    # index entries and the freelist's own trunk pages take some too.
    want = 2 * nbytes + 4 * page
    if spare >= want:
        return True
    _, freed = _evict_oldest_composites(want - spare, _BYTES_EVICT_PER_WRITE)
    return spare + freed >= want


def composite_total_bytes(db: sqlite3.Connection | None = None) -> int | None:
    """The composites' total size from the trigger-kept total (see
    _init_composite_totals); None when the row is missing."""
    try:
        row = (db or get_db()).execute(
            "SELECT bytes FROM final_poster_totals WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    return int(row[0]) if row else None


def _enforce_composite_bytes_cap(limit: int) -> int:
    """Evict the oldest composites, at most *limit* of them, while the total
    is over COMPOSITE_MAX_GB.  Called with _db_lock held, inside the caller's
    transaction.  Returns how many went."""
    cap = _composite_max_bytes()
    total = composite_total_bytes(get_db())
    if not cap or total is None or total <= cap:
        return 0
    n, freed = _evict_oldest_composites(total - int(cap * _BYTES_LOW_WATER), limit)
    if n:
        logger.info(f"Composite size cap: evicted {n} oldest entries ({freed / 1e6:.0f} MB)")
    return n


# CACHE_MIN_FREE_GB: the free space on the cache volume, looked at no more
# than every _DISK_CHECK_EVERY seconds (a statvfs is cheap, but this sits on
# every composite and image write).
_DISK_CHECK_EVERY = 10.0
_DISK_WARN_EVERY = 600.0
_disk_checked_at: float | None = None
_disk_is_low = False
_disk_free: int | None = None
# Below this much free space even a composite that fits in the database's own
# free pages isn't stored: its WAL frames need room on the volume too.
_DISK_HARD_FLOOR = 64 * 1024 ** 2
_disk_warned_at = 0.0


def disk_low() -> bool:
    """Whether the cache volume is below CACHE_MIN_FREE_GB of free space, when
    rendered posters and downloaded images are served without being stored."""
    global _disk_checked_at, _disk_is_low, _disk_warned_at, _disk_free
    if CACHE_MIN_FREE_GB <= 0:
        return False
    now = time.monotonic()
    if _disk_checked_at is not None and now - _disk_checked_at < _DISK_CHECK_EVERY:
        return _disk_is_low
    _disk_checked_at = now
    try:
        free = shutil.disk_usage(_cache_volume()).free
    except OSError:
        return _disk_is_low
    _disk_free = free
    low = free < CACHE_MIN_FREE_GB * 1024 ** 3
    if low and (not _disk_is_low or now - _disk_warned_at >= _DISK_WARN_EVERY):
        _disk_warned_at = now
        logger.warning(
            f"Cache volume has {free / 1024 ** 3:.2f} GB free, under CACHE_MIN_FREE_GB="
            f"{CACHE_MIN_FREE_GB:g}: source images aren't stored and the oldest rendered "
            f"posters are being evicted until {CACHE_MIN_FREE_GB * _DISK_RELIEF_TARGET:g} GB is free"
        )
    if low:
        _start_disk_relief(now)
    elif _disk_is_low and not low:
        logger.info(f"Cache volume has {free / 1024 ** 3:.2f} GB free again; caching resumed")
    _disk_is_low = low
    return low


# Disk relief: below CACHE_MIN_FREE_GB, the oldest composites are evicted and
# their pages handed back to the volume until _DISK_RELIEF_TARGET floors are
# free, in a background thread started from disk_low at most once every
# _DISK_RELIEF_EVERY seconds per process, and by one process at a time (a
# non-blocking flock beside the database), so workers don't each evict the
# same shortfall.
_DISK_RELIEF_TARGET = 2.0
_DISK_RELIEF_EVERY = 600.0
_relief_running = threading.Lock()
_relief_started_at: float | None = None
_legacy_vacuum_warned = False


def _start_disk_relief(now: float) -> None:
    global _relief_started_at
    if not _initialised:
        return
    if _relief_started_at is not None and now - _relief_started_at < _DISK_RELIEF_EVERY:
        return
    if not _relief_running.acquire(blocking=False):
        return
    _relief_started_at = now

    def run() -> None:
        try:
            relieve_disk()
        except Exception as exc:
            logger.error(f"Disk relief error: {exc}")
        finally:
            _relief_running.release()

    threading.Thread(target=run, name="disk-relief", daemon=True).start()


def relieve_disk() -> int:
    """Evict the oldest composites and give their space back to the volume
    until it has _DISK_RELIEF_TARGET x CACHE_MIN_FREE_GB free.  Returns the
    bytes of composites evicted.

    The shortfall is measured once, at the start: the file only shrinks when a
    checkpoint lands, which a long read can hold off, so measuring again after
    each batch could evict the whole cache waiting for it."""
    global _legacy_vacuum_warned
    if CACHE_MIN_FREE_GB <= 0:
        return 0
    import fcntl
    try:
        lock_fh = open(DB_PATH + ".relief.lock", "a")
    except OSError:
        return 0
    with lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0    # another worker is already at it
        try:
            free = shutil.disk_usage(_cache_volume()).free
        except OSError:
            return 0
        need = int(CACHE_MIN_FREE_GB * _DISK_RELIEF_TARGET * 1024 ** 3) - free
        if need <= 0:
            return 0
        with _db_lock:
            incremental = get_db().execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        if not incremental:
            # Pages can't go back without a full VACUUM; the write path still
            # keeps the file from growing by reusing evicted composites' pages.
            if not _legacy_vacuum_warned:
                _legacy_vacuum_warned = True
                logger.warning(
                    f"Cache volume is low on space but {DB_PATH} predates incremental "
                    f"auto-vacuum, so evicted posters' space can't be handed back while "
                    f"running. Stop the service and run: "
                    f"sqlite3 {DB_PATH} 'PRAGMA auto_vacuum=INCREMENTAL; VACUUM;'"
                )
            return 0
        evicted = returned = 0
        while returned < need:
            with _db_lock:
                db = get_db()
                page, spare = _db_spare_bytes(db)
                # Never more than the shortfall in all, however the reclaim
                # goes: a stalled one mustn't make every pass evict again.
                n, freed = _evict_oldest_composites(
                    min(need - returned - spare, need - evicted), _PRUNE_BATCH)
                db.commit()
            evicted += freed
            pages = reclaim_free_pages()
            returned += pages * page
            if not n and not pages:
                break
        if evicted or returned:
            logger.info(
                f"Disk relief: evicted {evicted / 1e6:.0f} MB of the oldest rendered posters, "
                f"returned {returned / 1e6:.0f} MB to the volume"
            )
        return evicted


# Free pages handed back a chunk at a time, _db_lock released between, so a
# big eviction's gigabytes don't hold every write in the process for minutes:
# ~0.6 s a chunk measured on the ARM host (~16 MB/s), which a cold render
# waiting on the lock can absorb.
_VACUUM_CHUNK_PAGES = 2500      # ~10 MB at 4 KB pages
# Each chunk sits in the WAL until a checkpoint copies it back, and a steady
# stream of overlapping reads can hold the WAL from resetting, so reclaiming
# gigabytes could grow it by gigabytes on a nearly full disk.  Past this much
# WAL the pass waits for checkpoints to catch up, and stops if they don't.
_RECLAIM_WAL_MAX = 256 * 1024 ** 2
_RECLAIM_WAL_WAITS = 30         # half-second waits before giving up the pass


def _wal_bytes(db: sqlite3.Connection, page: int) -> int:
    """Frames in the WAL after a passive checkpoint, in bytes."""
    row = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    return max(row[1], 0) * page if row else 0


def reclaim_free_pages() -> int:
    """Shrink the database file by its free pages, on an incremental
    auto-vacuum database.  Returns how many pages went."""
    done = 0
    while True:
        with _db_lock:
            db = get_db()
            if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                return done
            free = db.execute("PRAGMA freelist_count").fetchone()[0]
            if not free:
                return done
            page = db.execute("PRAGMA page_size").fetchone()[0]
            before = db.execute("PRAGMA page_count").fetchone()[0]
            # fetchall() steps the pragma to the end: execute() alone runs one
            # step, which frees one page — all the prune ever reclaimed a pass.
            db.execute(f"PRAGMA incremental_vacuum({min(free, _VACUUM_CHUNK_PAGES)})").fetchall()
            db.commit()
            # page_count, not freelist_count: another worker's deletes can
            # grow the freelist while this chunk shrinks the file.
            after = db.execute("PRAGMA page_count").fetchone()[0]
        if after >= before:
            return done
        done += before - after
        waits = 0
        while _wal_bytes(db, page) > _RECLAIM_WAL_MAX:
            waits += 1
            if waits > _RECLAIM_WAL_WAITS:
                logger.warning(
                    "Cache DB: WAL isn't checkpointing past "
                    f"{_RECLAIM_WAL_MAX // 1024 ** 2} MB; stopping this reclaim pass "
                    f"after {done} pages")
                return done
            time.sleep(0.5)
        time.sleep(0.01)


def delete_cached_final_poster(cache_key: str) -> None:
    """Remove a composited poster from both L1 (RAM) and L2 (SQLite) caches."""
    if COMPOSITE_MEM_ENTRIES > 0:
        with _composite_l1_lock:
            _composite_l1.pop(cache_key, None)
    try:
        with _db_lock:
            get_db().execute("DELETE FROM final_poster_cache WHERE cache_key = ?", (cache_key,))
            get_db().commit()
    except Exception as exc:
        logger.error(f"Final poster cache delete error: {exc}")

def invalidate_anime_posters(anime_key: str) -> None:
    """Invalidate every composite rendered for an anime id ("anilist:123"),
    whose cache key leads with it."""
    prefix = f"{anime_key}:"
    if COMPOSITE_MEM_ENTRIES > 0:
        with _composite_l1_lock:
            for k in [k for k in _composite_l1 if k.startswith(prefix)]:
                _composite_l1.pop(k, None)
    try:
        with _db_lock:
            get_db().execute(
                "DELETE FROM final_poster_cache WHERE cache_key LIKE ?",
                (f"{prefix}%",),
            )
            get_db().commit()
        logger.info(f"Invalidated final poster cache for {anime_key}")
    except Exception as exc:
        logger.error(f"Anime poster invalidation error: {exc}")


def invalidate_final_posters(
    tmdb_id: str, media_type: str | None = None, *, l1_only: bool = False,
) -> None:
    """Invalidate all composited posters for a specific TMDB ID.
    Used when underlying dynamic data (like trending rank or release status)
    changes so the next request renders a fresh poster with updated badges.

    ``l1_only`` clears just this worker's in-memory copies: for a worker
    catching up on a change another worker already deleted from SQLite.
    """
    # TV posters are cached under either "tv" or "series" (Stremio requests use
    # "series"), so treat the two as equivalent when filtering by media type —
    # otherwise a trending/status change leaves half the cache stale.
    if media_type in ("tv", "series"):
        type_variants: tuple[str, ...] | None = ("tv", "series")
    elif media_type:
        type_variants = (media_type,)
    else:
        type_variants = None

    if COMPOSITE_MEM_ENTRIES > 0:
        with _composite_l1_lock:
            keys_to_delete = []
            for k in _composite_l1:
                # Read from the tail: an anime key has more segments in front
                # ("kitsu:<id>:<imdb>:<tmdb>:<type>:<hash>"), so parts[1] is
                # the anime id there and the entry was never cleared.
                parts = k.split(":")
                if len(parts) >= 4 and parts[-3] == tmdb_id:
                    if type_variants is None or parts[-2] in type_variants:
                        keys_to_delete.append(k)
            for k in keys_to_delete:
                _composite_l1.pop(k, None)
    if l1_only:
        return

    try:
        with _db_lock:
            if type_variants is None:
                get_db().execute(
                    "DELETE FROM final_poster_cache WHERE cache_key LIKE ?",
                    (f"%:{tmdb_id}:%",),
                )
            else:
                for _tv in type_variants:
                    get_db().execute(
                        "DELETE FROM final_poster_cache WHERE cache_key LIKE ?",
                        (f"%:{tmdb_id}:{_tv}:%",),
                    )
            get_db().commit()
        logger.info(f"Invalidated final poster cache for tmdb_id={tmdb_id}")
    except Exception as exc:
        logger.error(f"Final poster cache invalidate error: {exc}")


# {cache_key: request_params} of composites a trending turnover deleted, for
# the trending loop to re-render (see pop_trending_turnover_replay).  Capped,
# so a turnover no loop drains (trending off) can't grow it without bound.
_turnover_replay: dict[str, str] = {}
_turnover_replay_lock = threading.Lock()
_TURNOVER_REPLAY_MAX = 2000


def pop_trending_turnover_replay() -> dict[str, str]:
    with _turnover_replay_lock:
        out = dict(_turnover_replay)
        _turnover_replay.clear()
    return out


def invalidate_trending_turnover(media_type: str, changed_ids: "set[str]") -> int:
    """Invalidate the composites of every title whose trending rank changed,
    in one pass over the composite keys.

    invalidate_final_posters() is a LIKE '%:id:%' scan of the whole table, and
    running one per changed title (two for TV) made a turnover of a hundred
    titles over a large cache take seconds.  This reads the keys once — the
    primary-key index covers it, the image blobs are never touched — matches
    them in Python the way the per-title calls did, and deletes the matches in
    one transaction.  Returns the number of rows deleted.

    *media_type* is the snapshot's storage key: the endpoint, or
    "<endpoint>@<parts>" for a list visitors chose (trending_lists).  Only the
    composites that rank on that list are dropped, read off the trending_list
    each was requested with, once any chosen list is stored; until then every
    composite ranks on the operator's lists.  A TMDB id is matched against the key's
    tail, with "tv" and "series" treated as one.  The anime lists' ids are
    "anilist:<id>" (or TMDB ids, from a custom source), and any anime poster
    carries their rank, whatever id it was asked for by: each AniList id is
    matched as the anime namespace a composite key leads with, and through
    the id mapping as its Kitsu entry and its TMDB title too.
    """
    if not changed_ids:
        return 0
    list_key = media_type
    media_type = list_key.partition("@")[0]
    prefixes: tuple[str, ...] = ()
    tail_ids = set(changed_ids)
    tv_like = media_type in ("tv", "series", "anime")
    if media_type in ("anime", "anime_movie"):
        import anime_ids
        anilist = {int(k.split(":", 1)[1]) for k in changed_ids
                   if k.startswith("anilist:") and k.split(":", 1)[1].isdigit()}
        tail_ids -= {k for k in changed_ids if k.startswith("anilist:")}
        kitsu, tmdb_tv, tmdb_movie = anime_ids.ids_for_anilist(anilist)
        prefixes = tuple([f"anilist:{a}:" for a in anilist] + [f"kitsu:{k}:" for k in kitsu])
        tail_ids |= {str(t) for t in (tmdb_tv if tv_like else tmdb_movie)}
    types = ("tv", "series") if tv_like else ("movie",)

    def _match(key: str) -> bool:
        if prefixes and key.startswith(prefixes):
            return True
        parts = key.split(":")
        return len(parts) >= 4 and parts[-3] in tail_ids and parts[-2] in types

    if COMPOSITE_MEM_ENTRIES > 0:
        with _composite_l1_lock:
            for k in [k for k in _composite_l1 if _match(k)]:
                del _composite_l1[k]
    try:
        keys = [
            (k,) for (k,) in get_db().execute("SELECT cache_key FROM final_poster_cache")
            if _match(k)
        ]
        params_of: dict[str, str] = {}
        if "@" in list_key or any("@" in k for k in trending_list_keys()):
            import trending_lists

            def _ranks_here(params: str) -> bool:
                raw = dict(parse_qsl(params or "", keep_blank_values=True)).get(trending_lists.PARAM)
                return trending_lists.parse(raw).key(media_type) == list_key

            kept = []
            for (k,) in keys:
                row = get_db().execute(
                    "SELECT request_params FROM final_poster_cache WHERE cache_key = ?", (k,)
                ).fetchone()
                params = row[0] if row and row[0] else ""
                if _ranks_here(params):
                    kept.append((k,))
                    params_of[k] = params
            keys = kept
        # Kept for the trending loop to render again warm: once deleted, these
        # are no longer there for its scan to find.
        with _turnover_replay_lock:
            for (k,) in keys:
                if len(_turnover_replay) >= _TURNOVER_REPLAY_MAX:
                    break
                if k in params_of:
                    params = params_of[k]
                else:
                    row = get_db().execute(
                        "SELECT request_params FROM final_poster_cache WHERE cache_key = ?", (k,)
                    ).fetchone()
                    params = row[0] if row and row[0] else ""
                if params:
                    _turnover_replay[k] = params
        if keys:
            with _db_lock:
                get_db().executemany("DELETE FROM final_poster_cache WHERE cache_key = ?", keys)
                get_db().commit()
        logger.info(
            f"Invalidated {len(keys)} cached posters for {len(changed_ids)} "
            f"{list_key} trending changes"
        )
        return len(keys)
    except Exception as exc:
        logger.error(f"Trending turnover invalidation error: {exc}")
        return 0


def get_cache_stats() -> dict:
    """
    Return row counts for every cache table plus the composite cache's total
    byte size and the DB file size on disk.  Used by the /stats endpoint so
    operators can see cache health at a glance.  Never raises.
    """
    stats: dict = {}
    try:
        db = get_db()
        for table in (
            "rating_cache", "quality_cache", "trending_cache",
            "tmdb_metadata_cache", "final_poster_cache",
            "digital_release_cache", "release_status_cache",
            "movie_release_info_cache", "text_detection_cache", "face_box_cache",
        ):
            try:
                (n,) = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                stats[table] = n
            except Exception:
                stats[table] = None

        # The trigger-kept total (see _init_composite_totals), not a SUM: that
        # read a page per row, seconds on a big cold cache.
        stats["composite_bytes"] = composite_total_bytes(db)
        stats["composite_max_bytes"] = _composite_max_bytes() or None
        stats["disk_low"] = disk_low()

        try:
            stats["db_file_bytes"] = os.path.getsize(DB_PATH)
        except OSError:
            stats["db_file_bytes"] = None

        l1 = composite_l1_stats()
        stats["composite_l1_entries"] = l1["entries"]
        stats["composite_l1_bytes"]   = l1["bytes"]
    except Exception as exc:
        logger.error(f"Cache stats error: {exc}")
    return stats


_PRUNE_BATCH = 1000


def prune_caches() -> None:
    """
    Delete expired rows from every SQLite cache table.

    Called periodically by a background task in main.py.  All tables use a
    simple age cutoff; the composite table is the only one large enough to
    matter for storage, but pruning everything keeps the DB tidy.

    For rating/quality we use the maximum possible TTL as the cutoff so we
    never delete an entry that might still be considered fresh for a new
    release.  Any surviving-but-expired rows will be evicted lazily on the
    next read as before.
    """
    now = int(time.time())
    try:
        # Composites — per-row deadline (a render can be pinned to a trending
        # rank or a release status that expires well before
        # COMPOSITE_CACHE_TTL).  Rows predating the expires_at column fall back
        # to the flat TTL plus the largest jitter any key can draw, so this
        # never deletes one the read path would still call fresh.  Deleted in
        # batches, each its own transaction, so a big eviction (freeing every
        # blob's pages) doesn't hold _db_lock, and with it every write in this
        # process, for the whole pass.
        pruned = 0
        while True:
            with _db_lock:
                db = get_db()
                r = db.execute(
                    "DELETE FROM final_poster_cache WHERE cache_key IN ("
                    "SELECT cache_key FROM final_poster_cache WHERE "
                    "(expires_at IS NOT NULL AND expires_at < ?) OR "
                    "(expires_at IS NULL AND cached_at < ?) LIMIT ?)",
                    (now, now - COMPOSITE_CACHE_TTL - COMPOSITE_CACHE_TTL_JITTER // 2, _PRUNE_BATCH),
                )
                db.commit()
            pruned += max(r.rowcount, 0)
            if r.rowcount < _PRUNE_BATCH:
                break
        if pruned:
            logger.info(f"Pruned {pruned} expired composite cache entries")

        # COMPOSITE_MAX_GB, for what a write's bounded eviction left over
        # (the cap lowered a long way), in batches like the expiry above.
        while _composite_max_bytes() > 0:
            with _db_lock:
                evicted = _enforce_composite_bytes_cap(_PRUNE_BATCH)
                get_db().commit()
            if evicted < _PRUNE_BATCH:
                break

        with _db_lock:
            db = get_db()

            # Ratings / quality / metadata — use the most generous TTL so we
            # never evict something that could still be considered fresh.
            rating_cutoff   = now - OLD_CACHE_DURATION           * 86400
            quality_cutoff  = now - QUALITY_OLD_CACHE_DURATION   * 86400
            metadata_cutoff = now - TMDB_METADATA_CACHE_DURATION * 86400

            r = db.execute(
                "DELETE FROM rating_cache WHERE cached_at < ?", (rating_cutoff,)
            )
            if r.rowcount:
                logger.info(f"Pruned {r.rowcount} expired rating cache entries")

            r = db.execute(
                "DELETE FROM quality_cache WHERE cached_at < ?", (quality_cutoff,)
            )
            if r.rowcount:
                logger.info(f"Pruned {r.rowcount} expired quality cache entries")

            r = db.execute(
                "DELETE FROM tmdb_metadata_cache WHERE cached_at < ?", (metadata_cutoff,)
            )
            if r.rowcount:
                logger.info(f"Pruned {r.rowcount} expired TMDB metadata cache entries")

            digital_cutoff = now - DIGITAL_RELEASE_MAX_AGE_DAYS * 86400
            r = db.execute(
                "DELETE FROM digital_release_cache WHERE posted_at < ?", (digital_cutoff,)
            )
            if r.rowcount:
                logger.info(f"Pruned {r.rowcount} expired digital release cache entries")

            # Expiry is per-row now (see release_status_expiry), so prune on the
            # stored deadline.  Rows predating the expires_at column are only
            # dropped once they are past the LONGEST tier, since their real
            # deadline depends on a status this SQL cannot evaluate — the read
            # path tiers them correctly in the meantime and rewrites them with a
            # deadline as soon as they are refreshed.
            legacy_cutoff = now - max(_RELEASE_STATUS_TTL_DAYS.values()) * 86400
            for table, label in (
                ("release_status_cache",     "release status"),
                ("movie_release_info_cache", "movie release info"),
            ):
                r = db.execute(
                    f"DELETE FROM {table} WHERE "
                    "(expires_at IS NOT NULL AND expires_at < ?) OR "
                    "(expires_at IS NULL AND cached_at < ?)",
                    (now, legacy_cutoff),
                )
                if r.rowcount:
                    logger.info(f"Pruned {r.rowcount} expired {label} cache entries")

            detection_cutoff = now - 180 * 86400
            r = db.execute(
                "DELETE FROM text_detection_cache WHERE cached_at < ?", (detection_cutoff,)
            )
            if r.rowcount:
                logger.info(f"Pruned {r.rowcount} old text-detection cache entries")
            r = db.execute(
                "DELETE FROM face_box_cache WHERE cached_at < ?", (detection_cutoff,)
            )
            if r.rowcount:
                logger.info(f"Pruned {r.rowcount} old face-box cache entries")

            # Each tvdb_cache row stores its own TTL, so expiry is per-row rather
            # than a single cutoff.
            r = db.execute(
                "DELETE FROM tvdb_cache WHERE (? - cached_at) > ttl_seconds", (now,)
            )
            if r.rowcount:
                logger.info(f"Pruned {r.rowcount} expired TVDB cache entries")

            db.commit()

        # Use the high end of the per-key jitter range so prune never deletes
        # a file before get_cached_tmdb_poster/_logo would (which apply the
        # same jitter per cache_key).
        _prune_file_cache(TMDB_POSTER_CACHE_DIR, TMDB_POSTER_CACHE_DURATION + TMDB_IMAGE_CACHE_JITTER_DAYS / 2)
        _prune_file_cache(TMDB_LOGO_CACHE_DIR, TMDB_LOGO_CACHE_DURATION + TMDB_IMAGE_CACHE_JITTER_DAYS / 2)

        if disk_low():
            relieve_disk()

        # Reclaim free pages left by the deletes.
        with _db_lock:
            auto_vac = get_db().execute("PRAGMA auto_vacuum").fetchone()[0]
        if auto_vac == 2:   # INCREMENTAL — moves pages, in chunks
            pages = reclaim_free_pages()
            if pages:
                logger.info(f"Cache DB: returned {pages} free pages to the volume")
        else:
            with _db_lock:
                db = get_db()
                # Legacy DB created before incremental auto-vacuum (auto_vacuum=0):
                # the incremental pragma is a no-op there, so freed pages (e.g. from
                # evicted composite JPEGs) never return and the file bloats.  Do a
                # one-time conversion: enable INCREMENTAL then full VACUUM to rewrite
                # the DB compactly.  Gated on meaningful dead space so it only fires
                # when worthwhile, and it runs here in the background prune task
                # (off the event loop), so it never blocks request handling.
                page  = db.execute("PRAGMA page_size").fetchone()[0]
                free  = db.execute("PRAGMA freelist_count").fetchone()[0]
                total = db.execute("PRAGMA page_count").fetchone()[0]
                live_mb = page * (total - free) / 1e6
                if page * free > 20 * 1024 * 1024:   # >20 MB reclaimable
                    # VACUUM rewrites ALL live data while holding an exclusive lock.
                    # On a large live set that could exceed busy_timeout and lock out
                    # the other worker process, so cap it: skip (and tell the operator
                    # to VACUUM offline) when the live data is big.  Small DBs convert
                    # in well under a second.  (After the first worker converts,
                    # auto_vacuum becomes INCREMENTAL and every later prune takes the
                    # cheap incremental path above, so this runs at most once.)
                    if live_mb > 256:
                        logger.warning(
                            f"Cache DB has ~{page * free / 1e6:.0f} MB reclaimable but "
                            f"{live_mb:.0f} MB live — skipping automatic VACUUM to avoid "
                            f"a long exclusive lock. Reclaim offline with: "
                            f"sqlite3 {DB_PATH} 'PRAGMA auto_vacuum=INCREMENTAL; VACUUM;'"
                        )
                    else:
                        logger.info(
                            f"Cache DB: one-time conversion to incremental auto-vacuum, "
                            f"reclaiming ~{page * free / 1e6:.0f} MB of dead space "
                            f"({live_mb:.0f} MB live)…"
                        )
                        db.commit()                   # close any open transaction
                        db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                        db.execute("VACUUM")
                        logger.info("Cache DB vacuum complete")

    except Exception as exc:
        logger.error(f"Cache prune error: {exc}")


# ---------------------------------------------------------------------------
# Rating cache
# ---------------------------------------------------------------------------

def get_cached_rating(
    imdb_id: str,
) -> tuple[
    dict[str, float], str, str | None,
    list[str], list[str], bool,
    str | None, int | None,
    bool, bool, bool,
] | None:
    """
    Returns an 11-tuple:
        (ratings_dict, genre, release_date, award_wins, award_noms,
         awards_fetched, festival_keyword, age_rating,
         is_cult, is_true_story, is_metacritic)
    Returns None if the row is absent or expired.

    *festival_keyword* is the raw MDblist keyword ("festival-cannes-winner"),
    not a sash label — festivals.py turns it into wording at render time.
    """
    try:
        row = get_db().execute(
            """
            SELECT ratings_json, genre, cached_at, release_date,
                   award_wins, award_noms, awards_fetched, festival_keyword,
                   age_rating, is_cult, is_true_story, is_metacritic,
                   rating_min_votes
            FROM rating_cache
            WHERE imdb_id = ?
            """,
            (imdb_id,),
        ).fetchone()

        if not row:
            return None

        (ratings_json, genre, cached_at, release_date,
         wins_raw, noms_raw, awards_fetched_int, festival_keyword,
         age_rating, is_cult_int, is_true_story_int, is_metacritic_int,
         rating_min_votes) = row

        if rating_min_votes is not None and rating_min_votes != RATING_MIN_VOTES:
            logger.info(
                f"Rating cache policy changed for {imdb_id}: "
                f"stored={rating_min_votes!r}, current={RATING_MIN_VOTES}; refreshing"
            )
            with _db_lock:
                get_db().execute(
                    "DELETE FROM rating_cache WHERE imdb_id = ?",
                    (imdb_id,),
                )
                get_db().commit()
            return None

        age_days = (time.time() - cached_at) / 86400

        if age_days > _rating_ttl(release_date):
            logger.info(f"Rating cache expired for {imdb_id} ({age_days:.1f}d old)")
            with _db_lock:
                get_db().execute(
                    "DELETE FROM rating_cache WHERE imdb_id = ?",
                    (imdb_id,),
                )
                get_db().commit()
            return None

        if rating_min_votes is None:
            # Rows created before policy tracking are still valid until their
            # normal TTL expires. Backfill in place instead of consuming one
            # MDBList request per legacy cache entry after an upgrade.
            with _db_lock:
                get_db().execute(
                    "UPDATE rating_cache SET rating_min_votes = ? "
                    "WHERE imdb_id = ? AND rating_min_votes IS NULL",
                    (RATING_MIN_VOTES, imdb_id),
                )
                get_db().commit()
            logger.debug(f"Backfilled rating cache policy for {imdb_id}")

        ratings_dict = json.loads(ratings_json or "{}")
        wins = [w for w in (wins_raw or "").split("|") if w]
        noms = [n for n in (noms_raw or "").split("|") if n]
        awards_fetched = bool(awards_fetched_int)

        return (ratings_dict, genre, release_date, wins, noms,
                awards_fetched, festival_keyword, age_rating,
                bool(is_cult_int), bool(is_true_story_int), bool(is_metacritic_int))

    except Exception as exc:
        logger.error(f"Cache read error: {exc}")
        return None


def set_cached_rating(
    imdb_id: str,
    ratings_dict: dict,
    genre: str,
    rel: str | None,
    award_wins: list[str],
    award_noms: list[str],
    awards_fetched: bool = False,
    festival_keyword: str | None = None,
    age_rating: int | None = None,
    is_cult: bool = False,
    is_true_story: bool = False,
    is_metacritic: bool = False,
) -> None:
    try:
        with _db_lock:
            get_db().execute(
                """
                INSERT OR REPLACE INTO rating_cache
                    (
                        imdb_id,
                        ratings_json,
                        genre,
                        cached_at,
                        release_date,
                        award_wins,
                        award_noms,
                        awards_fetched,
                        festival_keyword,
                        age_rating,
                        is_cult,
                        is_true_story,
                        is_metacritic,
                        rating_min_votes
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    imdb_id,
                    json.dumps(ratings_dict),
                    genre,
                    int(time.time()),
                    rel,
                    "|".join(award_wins or []),
                    "|".join(award_noms or []),
                    int(awards_fetched),
                    festival_keyword,
                    age_rating,
                    int(is_cult),
                    int(is_true_story),
                    int(is_metacritic),
                    RATING_MIN_VOTES,
                ),
            )
            get_db().commit()

    except Exception as exc:
        logger.error(f"Cache write error: {exc}")


# ---------------------------------------------------------------------------
# Quality cache
# ---------------------------------------------------------------------------

def _quality_cache_context() -> str:
    """Policy identity for cached tokens, without storing credentials."""
    source = _cfg.QUALITY_SOURCE
    if source == "qualicache":
        # The token fold in quality.fetch_quality_from_qualicache is part of the
        # policy: bump the suffix whenever it changes so stored answers refresh.
        return f"qualicache:{_cfg.QUALICACHE_MIN_TRUST}:fold1"
    return source if source in ("aiostreams", "scraper") else "aiostreams"

def get_cached_quality(imdb_id: str, release_date: str | None = None) -> list[str] | None:
    try:
        row = get_db().execute(
            """SELECT tokens, cached_at, release_date, cache_context, expires_at
               FROM quality_cache WHERE imdb_id = ?""",
            (imdb_id,),
        ).fetchone()
        if row is None:
            return None

        tokens_raw, cached_at, stored_release, stored_context, expires_at = row
        if stored_context != _quality_cache_context():
            logger.info(f"Quality cache policy changed for {imdb_id}; refreshing")
            with _db_lock:
                get_db().execute("DELETE FROM quality_cache WHERE imdb_id = ?", (imdb_id,))
                get_db().commit()
            return None
        ttl_release = release_date or stored_release
        now         = time.time()
        age_days    = (now - cached_at) / 86400
        if age_days > _quality_ttl(ttl_release, at=cached_at) or (
            expires_at is not None and now >= expires_at
        ):
            logger.info(f"Quality cache expired for {imdb_id} ({age_days:.1f}d old)")
            with _db_lock:
                get_db().execute("DELETE FROM quality_cache WHERE imdb_id = ?", (imdb_id,))
                get_db().commit()
            return None

        return [t for t in (tokens_raw or "").split("|") if t]

    except Exception as exc:
        logger.error(f"Quality cache read error: {exc}")
        return None


def set_cached_quality(
    imdb_id: str,
    tokens: list[str],
    release_date: str | None = None,
    expires_at: float | None = None,
) -> None:
    """*expires_at* (epoch seconds) caps the row's life below the TTL rules,
    for a source that says when its answer may change."""
    try:
        with _db_lock:
            get_db().execute(
                """
                INSERT OR REPLACE INTO quality_cache
                    (imdb_id, tokens, cached_at, release_date, cache_context, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    imdb_id,
                    "|".join(tokens),
                    int(time.time()),
                    release_date,
                    _quality_cache_context(),
                    int(expires_at) if expires_at is not None else None,
                ),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"Quality cache write error: {exc}")


# ---------------------------------------------------------------------------
# Trending cache  (snapshot-based — one row per media type)
#
# NOTE: The old per-item get_cached_trending / set_cached_trending helpers
# referenced columns ("rank", "tmdb_id") that never existed in the actual
# schema and always raised OperationalError at runtime.  They are removed.
# All callers use get_cached_trending_snapshot / set_cached_trending_snapshot.
# ---------------------------------------------------------------------------

def next_trending_fetch_at(after: float) -> float | None:
    """The first TRENDING_FETCH_TIME strictly after *after*, or None when no
    fetch time is set (the snapshot then simply lasts TRENDING_CACHE_DURATION).
    """
    fetch_time = _cfg.TRENDING_FETCH_TIME
    if not fetch_time:
        return None
    try:
        tz = ZoneInfo(_cfg.TRENDING_FETCH_TIMEZONE)
    except Exception:
        tz = ZoneInfo("UTC")
    try:
        h, m = map(int, fetch_time.split(":"))
    except ValueError:
        h, m = 0, 0
    start = datetime.fromtimestamp(after, tz)
    target = start.replace(hour=h, minute=m, second=0, microsecond=0)
    if target <= start:
        target += timedelta(days=1)
    return target.timestamp()


def trending_snapshot_expires_at(cached_at: float) -> float:
    """When a snapshot written at *cached_at* stops being served.

    Every poster that prints a rank from the snapshot is cached until exactly
    this moment, and clients are told the same. The ranks then all turn over
    together. Each poster used to get its own day from when it was rendered,
    so a copy drawn an hour before the refresh sat in clients' caches for most
    of the next day beside posters drawn from the new snapshot, and two titles
    showed the same rank.
    """
    ttl_end = cached_at + TRENDING_CACHE_DURATION * 86400
    scheduled = next_trending_fetch_at(cached_at)
    return ttl_end if scheduled is None else min(ttl_end, scheduled)


def get_cached_trending_snapshot_entry(
    media_type: str, source_sig: str | None = None, *, include_stale: bool = False,
) -> "tuple[dict[str, int], float] | None":
    """(rankings, expires_at) for *media_type*, or None if absent, stale, or
    from a different source.

    *source_sig* identifies where the snapshot came from (see
    tmdb.trending_source_signature).  A mismatch is treated as expired so that
    changing TRENDING_SOURCE_* takes effect on the next request rather than
    whenever the day-long TTL happens to lapse.

    *include_stale* returns the stored snapshot whatever its age or source, for
    diffing against and for scheduling the next refresh.
    """
    try:
        row = get_db().execute(
            """
            SELECT rankings_json, cached_at, source_sig
            FROM trending_cache
            WHERE media_type = ?
            """,
            (media_type,),
        ).fetchone()

        if not row:
            return None

        rankings_json, cached_at, stored_sig = row
        expires_at = trending_snapshot_expires_at(cached_at)

        if not include_stale:
            if time.time() >= expires_at:
                return None

            if source_sig is not None and (stored_sig or "") != source_sig:
                logger.info(
                    f"Trending snapshot for {media_type} discarded: source changed "
                    f"({stored_sig or 'unset'!r} -> {source_sig!r})"
                )
                return None

        return json.loads(rankings_json), expires_at
    except Exception as exc:
        logger.error(f"Trending snapshot cache read error: {exc}")
        return None


def get_cached_trending_snapshot(
    media_type: str, source_sig: str | None = None
) -> dict[str, int] | None:
    """Cached rankings for *media_type*, or None if absent, stale, or from a
    different source.  See get_cached_trending_snapshot_entry."""
    entry = get_cached_trending_snapshot_entry(media_type, source_sig)
    return None if entry is None else entry[0]


def get_cached_trending_details(media_type: str) -> dict[str, dict]:
    """Per-title name, year and art stored with the snapshot, by ranked id."""
    try:
        row = get_db().execute(
            "SELECT details_json FROM trending_cache WHERE media_type = ?",
            (media_type,),
        ).fetchone()
        return json.loads(row[0]) if row and row[0] else {}
    except Exception as exc:
        logger.error(f"Trending details read error: {exc}")
        return {}


def expire_trending_snapshot(media_type: str) -> None:
    """Mark *media_type*'s snapshot expired, so the next request rebuilds it.
    Kept, not deleted: the rebuild diffs against it to invalidate what moved.
    Aged by a full TTL rather than zeroed, so it is past its expiry while
    prune_trending_choices still sees when it was built."""
    try:
        with _db_lock:
            get_db().execute(
                "UPDATE trending_cache SET cached_at = MIN(cached_at, ?) - ? WHERE media_type = ?",
                (int(time.time()), TRENDING_CACHE_DURATION * 86400 + 1, media_type),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"Trending snapshot expire error: {exc}")


def trending_list_keys() -> list[str]:
    """Every stored trending list's key (see trending_lists)."""
    try:
        return [k for (k,) in get_db().execute("SELECT media_type FROM trending_cache")]
    except Exception as exc:
        logger.error(f"Trending list keys read error: {exc}")
        return []


def note_trending_list_requested(media_type: str) -> None:
    """Record that a visitor's list was just asked for (see
    requested_trending_lists)."""
    try:
        with _db_lock:
            get_db().execute(
                "UPDATE trending_cache SET requested_at = ? WHERE media_type = ?",
                (int(time.time()), media_type),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"Trending list request note error: {exc}")


def requested_trending_lists(since: float) -> list[str]:
    """The visitor-chosen lists ("<endpoint>@...") asked for since *since*."""
    try:
        return [k for (k,) in get_db().execute(
            "SELECT media_type FROM trending_cache WHERE media_type LIKE '%@%' AND requested_at >= ?",
            (int(since),),
        )]
    except Exception as exc:
        logger.error(f"Requested trending lists read error: {exc}")
        return []


def prune_trending_choices(max_age_secs: int) -> int:
    """Delete the visitor-chosen lists ("<endpoint>@...") not rebuilt for
    *max_age_secs*: nobody has asked for them since.  One asked for again is
    simply built again.  The operator's lists are never pruned."""
    try:
        with _db_lock:
            cur = get_db().execute(
                "DELETE FROM trending_cache WHERE media_type LIKE '%@%' AND cached_at < ?",
                (int(time.time()) - max_age_secs,),
            )
            get_db().commit()
        if cur.rowcount:
            logger.info(f"Pruned {cur.rowcount} chosen trending list(s) nobody asked for lately")
        return cur.rowcount
    except Exception as exc:
        logger.error(f"Trending list prune error: {exc}")
        return 0


def cap_trending_choices(max_lists: int, keep: str) -> int:
    """Delete the visitor-chosen lists ("<endpoint>@...") beyond the
    *max_lists* asked for most recently (by the request note, else when the
    list was built), never *keep*, the one just stored.  The operator's lists
    are never counted or deleted.  Returns the number deleted."""
    if max_lists <= 0:
        return 0
    try:
        with _db_lock:
            cur = get_db().execute(
                """
                DELETE FROM trending_cache WHERE media_type IN (
                    SELECT media_type FROM trending_cache
                    WHERE media_type LIKE '%@%' AND media_type != ?
                    ORDER BY COALESCE(requested_at, cached_at) DESC, media_type
                    LIMIT -1 OFFSET ?
                )
                """,
                (keep, max(0, max_lists - 1)),
            )
            get_db().commit()
        if cur.rowcount:
            logger.info(f"Dropped {cur.rowcount} chosen trending list(s) asked for least "
                        f"recently, keeping {max_lists} (TRENDING_CHOICE_MAX_LISTS)")
        return cur.rowcount
    except Exception as exc:
        logger.error(f"Trending list cap error: {exc}")
        return 0


def set_cached_trending_snapshot(
    media_type: str,
    rankings: dict[str, int],
    source_sig: str | None = None,
    details: dict[str, dict] | None = None,
) -> None:
    # Deliberately read without the signature or the expiry: the point of this
    # is to diff against whatever was there before so changed titles get
    # invalidated, and a source switch changes the most ranks of all. A snapshot
    # is normally replaced once it has expired, and diffing that against
    # nothing left the titles that dropped out of the list uninvalidated.
    _old_entry = get_cached_trending_snapshot_entry(media_type, include_stale=True)
    old_rankings = _old_entry[0] if _old_entry else {}
    try:
        with _db_lock:
            get_db().execute(
                """
                INSERT OR REPLACE INTO trending_cache
                (media_type, rankings_json, cached_at, source_sig, details_json, requested_at)
                VALUES (?, ?, ?, ?, ?,
                        (SELECT requested_at FROM trending_cache WHERE media_type = ?))
                """,
                (
                    media_type,
                    json.dumps(rankings),
                    int(time.time()),
                    source_sig or "",
                    # Only the ranked titles: a custom source can be capped
                    # from thousands of rows.
                    json.dumps({k: v for k, v in details.items() if k in rankings})
                    if details else None,
                    media_type,
                ),
            )
            get_db().commit()

        if _old_entry is None and "@" in media_type:
            # A visitor's choice stored for the first time: the one that may
            # take the count past the cap.
            cap_trending_choices(_cfg.TRENDING_CHOICE_MAX_LISTS, media_type)

        # A snapshot that went from populated to empty is an unreadable source
        # far more often than a list that genuinely emptied overnight, and the
        # diff below would flush every trending composite on the strength of it.
        # Store it — a broken source should stay visible in the sash — but leave
        # the composites for the next successful refresh to invalidate.
        if not rankings and old_rankings:
            logger.warning(
                f"Trending snapshot for {media_type} is now empty (was "
                f"{len(old_rankings)} entries) — not invalidating composites"
            )
            return

        # Invalidate final posters for items that changed trending rank or dropped out.
        changed_ids = set()
        for t_id, r in rankings.items():
            if old_rankings.get(t_id) != r:
                changed_ids.add(t_id)
        for t_id in old_rankings:
            if t_id not in rankings:
                changed_ids.add(t_id)
                
        invalidate_trending_turnover(media_type, changed_ids)

    except Exception as exc:
        logger.error(f"Trending snapshot cache write error: {exc}")


# ---------------------------------------------------------------------------
# Filesystem cache helpers
# ---------------------------------------------------------------------------

def _atomic_write(path: str, data: bytes) -> None:
    """Atomically replace *path* so readers never observe partial image bytes."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=os.path.dirname(path), prefix=".tmp-", delete=False
        ) as tmp:
            temp_path = tmp.name
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _prune_file_cache(base_dir: str, ttl_days: float) -> None:
    cutoff = time.time() - ttl_days * 86400
    removed = 0
    try:
        for entry in os.scandir(base_dir):
            if not entry.is_file(follow_symlinks=False):
                continue
            try:
                if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    os.remove(entry.path)
                    removed += 1
            except FileNotFoundError:
                pass
        if removed:
            logger.info(f"Pruned {removed} expired files from {base_dir}")
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning(f"File-cache prune failed for {base_dir}: {exc}")


# ---------------------------------------------------------------------------
# TMDB poster cache
# ---------------------------------------------------------------------------

def get_cached_tmdb_poster(cache_key: str) -> bytes | None:
    # Extension is now .jpg — posters are stored as JPEG for faster decode.
    path = _safe_cache_path(TMDB_POSTER_CACHE_DIR, cache_key)

    if not os.path.exists(path):
        return None

    age_days = (time.time() - os.path.getmtime(path)) / 86400
    effective_days = TMDB_POSTER_CACHE_DURATION + _ttl_jitter(cache_key, TMDB_IMAGE_CACHE_JITTER_DAYS)

    if age_days > effective_days:
        logger.info(f"TMDB poster cache expired for {cache_key}")
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return None

    try:
        with open(path, "rb") as f:
            return f.read()
    except Exception as exc:
        logger.error(f"TMDB poster cache read error: {exc}")
        return None


def set_cached_tmdb_poster(cache_key: str, data: bytes) -> None:
    # Store as .jpg — written by tmdb.py as JPEG q=92 RGB, then converted
    # back to RGBA on load.  ~4x faster decode vs PNG, ~5x smaller on disk.
    if disk_low():
        return
    try:
        path = _safe_cache_path(TMDB_POSTER_CACHE_DIR, cache_key)
        _atomic_write(path, data)
    except Exception as exc:
        logger.error(f"TMDB poster cache write error: {exc}")


# ---------------------------------------------------------------------------
# TMDB logo cache
# ---------------------------------------------------------------------------

def _remove_if_dir(path: str) -> bool:
    """Remove *path* if it is a directory (stale artefact from a previous bug).
    Returns True if a directory was found and removed."""
    if os.path.isdir(path):
        try:
            os.rmdir(path)
            logger.info(f"Removed stale cache directory at {path}")
        except OSError:
            pass
        return True
    return False


def get_cached_tmdb_logo(cache_key: str) -> bytes | None:
    path = _safe_cache_path(TMDB_LOGO_CACHE_DIR, cache_key)

    if _remove_if_dir(path):
        return None

    if not os.path.exists(path):
        return None

    age_days = (time.time() - os.path.getmtime(path)) / 86400
    effective_days = TMDB_LOGO_CACHE_DURATION + _ttl_jitter(cache_key, TMDB_IMAGE_CACHE_JITTER_DAYS)

    if age_days > effective_days:
        logger.info(f"TMDB logo cache expired for {cache_key}")
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return None

    try:
        with open(path, "rb") as f:
            return f.read()
    except Exception as exc:
        logger.error(f"TMDB logo cache read error: {exc}")
        return None


def set_cached_tmdb_logo(cache_key: str, data: bytes) -> None:
    if disk_low():
        return
    try:
        path = _safe_cache_path(TMDB_LOGO_CACHE_DIR, cache_key)
        _remove_if_dir(path)
        _atomic_write(path, data)
    except Exception as exc:
        logger.error(f"TMDB logo cache write error: {exc}")

def _safe_cache_path(base_dir: str, filename: str) -> str:
    if os.path.isabs(filename):
        raise ValueError(f"Absolute cache path rejected: {filename!r}")
    base = os.path.realpath(base_dir)
    path = os.path.realpath(os.path.join(base, filename))
    if os.path.commonpath((base, path)) != base:
        raise ValueError(f"Path traversal attempt: {filename!r}")
    return path

# ---------------------------------------------------------------------------
# TMDB metadata cache
# ---------------------------------------------------------------------------

# How long a series row TMDB sent with an already-aired "next" episode is kept
# before asking again (see get_cached_tmdb_metadata).
STALE_NEXT_EPISODE_RETRY = 6 * 3600


def get_cached_tmdb_metadata(cache_key: str) -> dict | None:
    try:
        row = get_db().execute(
            """
            SELECT title, release_year, genre_ids, is_textless, poster_path,
                   logos_json, cached_at,
                   credits_json, production_cos_json,
                   runtime, number_of_seasons, number_of_episodes,
                   original_language, original_title, backdrop_path, tmdb_status, vote_count,
                   vote_average,
                   text_backdrop_path, original_poster_path,
                   poster_langs_json, imdb_id,
                   tmdb_release_date, last_air_date, next_episode_json,
                   last_episode_json, seasons_json, metadata_version,
                   alt_poster_path, poster_pools_json, true_story, tmdb_type
            FROM tmdb_metadata_cache
            WHERE cache_key = ?
            """,
            (cache_key,),
        ).fetchone()
        if not row:
            return None

        (
            title, release_year, genre_ids_raw, is_textless, poster_path,
            logos_json, cached_at,
            credits_json, production_cos_json,
            runtime, number_of_seasons, number_of_episodes,
            original_language, original_title, backdrop_path, tmdb_status, vote_count,
            vote_average,
            text_backdrop_path, original_poster_path,
            poster_langs_json, imdb_id,
            tmdb_release_date, last_air_date, next_episode_json,
            last_episode_json, seasons_json, metadata_version,
            alt_poster_path, poster_pools_json, true_story, tmdb_type,
        ) = row

        age_days = (time.time() - cached_at) / 86400

        if tmdb_release_date:
            try:
                from datetime import timezone
                rel_dt = datetime.strptime(tmdb_release_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                rel_ts = rel_dt.timestamp()
                now_ts = time.time()
                
                # If cached before the release date, and it is now strictly on or after the release date
                if cached_at < rel_ts and now_ts >= rel_ts:
                    age_days = 9999  # Force expiration
                # If it's unreleased or released within the last 14 days, use a 1-day TTL
                elif (now_ts < rel_ts or (now_ts - rel_ts) < 14 * 86400) and age_days > 1.0:
                    age_days = 9999
            except Exception:
                pass

        # A series' scheduled episode is the same kind of moment: once it has
        # aired, the row's next/last episodes are a week behind the show.
        # Kept, a season that premiered the day after caching read as an
        # undated "Renewed" until the weekly refresh instead of "Airing", and
        # the episode after it (the next date to show) was never seen.
        next_air = (json.loads(next_episode_json or "null") or {}).get("air_date")
        if next_air and age_days != 9999:
            try:
                from datetime import timezone
                # Whole days: a row cached on the air day itself (TMDB still
                # calls that episode "next" until it has gone out) expires once
                # the day is over, without refetching on every request that day.
                # TMDB is also slow to move "next" on: Slow Horses was fetched
                # the morning after an episode with that episode still next.
                # Such a row is retried every few hours rather than kept a week.
                day_end = datetime.strptime(next_air, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() + 86400
                if day_end <= time.time() and (
                        cached_at < day_end or age_days * 86400 >= STALE_NEXT_EPISODE_RETRY):
                    age_days = 9999
            except Exception:
                pass

        if age_days > TMDB_METADATA_CACHE_DURATION:
            logger.info(f"TMDB metadata cache expired for {cache_key} ({age_days:.1f}d old)")
            with _db_lock:
                get_db().execute(
                    "DELETE FROM tmdb_metadata_cache WHERE cache_key = ?", (cache_key,)
                )
                get_db().commit()
                
            if age_days == 9999:
                parts = cache_key.split("_")
                if len(parts) >= 2:
                    m_type, t_id = parts[0], parts[1]
                    invalidate_final_posters(t_id, m_type)
                    
            return None

        # Rows created before newer metadata fields were added were migrated
        # with NULL. Refresh once so discovery sashes have complete title,
        # vote, and TV lifecycle fields.
        #
        # v5 splits TV's merged Sci-Fi & Fantasy genre (10765), and v6 gives
        # TV shows Horror, which TMDB's TV genres lack.  Film rows are
        # otherwise identical, so only TV rows from before are refetched.  A v4
        # TV row still carrying 10765 takes its composites with it (they drew
        # the old label); the Horror change re-renders through the genre-order
        # signature, which Rom-Com's arrival in the order changed as well.
        _tv_row = cache_key.startswith("tv_")
        _v4_split = (
            metadata_version == 4
            and _tv_row
            and 10765 in json.loads(genre_ids_raw or "[]")
        )
        # true_story arrived with the bulk MDBList ratings, whose answer has
        # no keywords to say it: a row from before refreshes once to learn it.
        if (vote_count is None or original_title is None or true_story is None
                or metadata_version not in (4, 5, 6)
                or (_tv_row and metadata_version != 6)):
            logger.info(
                f"TMDB metadata cache missing current schema fields for {cache_key}; refreshing"
            )
            with _db_lock:
                get_db().execute(
                    "DELETE FROM tmdb_metadata_cache WHERE cache_key = ?", (cache_key,)
                )
                get_db().commit()
            if _v4_split:
                invalidate_final_posters(cache_key.split("_")[1], "tv")
            return None

        return {
            "title":                title,
            "release_year":         release_year,
            "genre_ids":            json.loads(genre_ids_raw or "[]"),
            "is_textless":          bool(is_textless),
            "poster_path":          poster_path,
            "logos":                json.loads(logos_json or "[]"),
            "credits":              json.loads(credits_json or "{}"),
            "production_companies": json.loads(production_cos_json or "[]"),
            "runtime":              runtime,
            "number_of_seasons":    number_of_seasons,
            "number_of_episodes":   number_of_episodes,
            "original_language":    original_language,
            "original_title":       original_title,
            "backdrop_path":        backdrop_path,
            "tmdb_status":          tmdb_status,
            "vote_count":           vote_count,
            "vote_average":         vote_average,
            "text_backdrop_path":   text_backdrop_path,
            "alt_poster_path":      alt_poster_path,
            "original_poster_path": original_poster_path,
            "poster_langs":         json.loads(poster_langs_json or "{}"),
            "poster_pools":         json.loads(poster_pools_json or "{}"),
            "imdb_id":              imdb_id,
            "tmdb_release_date":    tmdb_release_date,
            "last_air_date":        last_air_date,
            "next_episode":         json.loads(next_episode_json or "null"),
            "last_episode":         json.loads(last_episode_json or "null"),
            "seasons":              json.loads(seasons_json or "[]"),
            "metadata_version":     metadata_version,
            "true_story":           bool(true_story),
            "tmdb_type":            tmdb_type,
        }
    except Exception as exc:
        logger.error(f"TMDB metadata cache read error: {exc}")
        return None


def set_cached_tmdb_metadata(
    cache_key: str,
    title: str,
    release_year: str | None,
    genre_ids: list[int],
    is_textless: bool,
    poster_path: str,
    logos: list[dict],
    *,
    credits: dict | None = None,
    production_companies: list[dict] | None = None,
    original_language: str | None = None,
    original_title: str | None = None,
    runtime: int | None = None,
    number_of_seasons: int | None = None,
    number_of_episodes: int | None = None,
    backdrop_path: str | None = None,
    tmdb_status: str | None = None,
    vote_count: int | None = None,
    vote_average: float | None = None,
    text_backdrop_path: str | None = None,
    alt_poster_path: str | None = None,
    original_poster_path: str | None = None,
    poster_langs: dict | None = None,
    poster_pools: dict | None = None,
    imdb_id: str | None = None,
    tmdb_release_date: str | None = None,
    last_air_date: str | None = None,
    next_episode: dict | None = None,
    last_episode: dict | None = None,
    seasons: list[dict] | None = None,
    true_story: bool = False,
    metadata_version: int = 6,
    tmdb_type: str | None = None,
) -> None:
    try:
        with _db_lock:
            get_db().execute(
                """
                INSERT OR REPLACE INTO tmdb_metadata_cache
                    (cache_key, title, release_year, genre_ids, is_textless,
                     poster_path, logos_json, cached_at,
                     credits_json, production_cos_json,
                     runtime, number_of_seasons, number_of_episodes,
                     original_language, original_title, backdrop_path, tmdb_status, vote_count,
                     vote_average,
                     text_backdrop_path, original_poster_path,
                     poster_langs_json, imdb_id,
                     tmdb_release_date, last_air_date, next_episode_json,
                     last_episode_json, seasons_json, metadata_version,
                     alt_poster_path, poster_pools_json, true_story, tmdb_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cache_key,
                    title,
                    release_year,
                    json.dumps(genre_ids),
                    int(is_textless),
                    poster_path,
                    json.dumps(logos),
                    int(time.time()),
                    json.dumps(credits or {}),
                    json.dumps(production_companies or []),
                    runtime,
                    number_of_seasons,
                    number_of_episodes,
                    original_language,
                    original_title,
                    backdrop_path,
                    tmdb_status,
                    vote_count,
                    vote_average,
                    text_backdrop_path,
                    original_poster_path,
                    json.dumps(poster_langs or {}),
                    imdb_id,
                    tmdb_release_date,
                    last_air_date,
                    json.dumps(next_episode) if next_episode else None,
                    json.dumps(last_episode) if last_episode else None,
                    json.dumps(seasons or []),
                    metadata_version,
                    alt_poster_path,
                    json.dumps(poster_pools or {}),
                    int(bool(true_story)),
                    tmdb_type,
                ),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"TMDB metadata cache write error: {exc}")


def delete_cached_tmdb_metadata(cache_key: str) -> None:
    """Remove a single TMDB metadata entry so the next request re-fetches from TMDB."""
    try:
        with _db_lock:
            get_db().execute(
                "DELETE FROM tmdb_metadata_cache WHERE cache_key = ?", (cache_key,)
            )
            get_db().commit()
        logger.info(f"TMDB metadata cache invalidated for {cache_key}")
    except Exception as exc:
        logger.error(f"TMDB metadata cache delete error: {exc}")


# ---------------------------------------------------------------------------
# TVDB generic JSON cache (resolved ids, artwork indexes, type catalogue, token)
# ---------------------------------------------------------------------------

def get_cached_tvdb_json(cache_key: str) -> dict | None:
    """Return the cached JSON object for *cache_key*, or None on miss/expiry.
    Expired rows are deleted on read so stale data never lingers."""
    try:
        row = get_db().execute(
            "SELECT value_json, cached_at, ttl_seconds FROM tvdb_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        value_json, cached_at, ttl_seconds = row
        if (time.time() - cached_at) > ttl_seconds:
            with _db_lock:
                get_db().execute("DELETE FROM tvdb_cache WHERE cache_key = ?", (cache_key,))
                get_db().commit()
            return None
        return json.loads(value_json)
    except Exception as exc:
        logger.error(f"TVDB cache read error: {exc}")
        return None


def set_cached_tvdb_json(cache_key: str, value: dict, ttl_seconds: int) -> None:
    try:
        with _db_lock:
            get_db().execute(
                """
                INSERT OR REPLACE INTO tvdb_cache
                    (cache_key, value_json, cached_at, ttl_seconds)
                VALUES (?, ?, ?, ?)
                """,
                (cache_key, json.dumps(value), int(time.time()), int(ttl_seconds)),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"TVDB cache write error: {exc}")


def delete_cached_tvdb_json(cache_key: str) -> None:
    try:
        with _db_lock:
            get_db().execute("DELETE FROM tvdb_cache WHERE cache_key = ?", (cache_key,))
            get_db().commit()
    except Exception as exc:
        logger.error(f"TVDB cache delete error: {exc}")


# ---------------------------------------------------------------------------
# Digital release cache
# ---------------------------------------------------------------------------

def is_digital_release(imdb_id: str) -> bool:
    """Return True if the IMDB ID has a matching entry in the digital release cache."""
    try:
        row = get_db().execute(
            "SELECT 1 FROM digital_release_cache WHERE imdb_id = ?", (imdb_id,)
        ).fetchone()
        return row is not None
    except Exception as exc:
        logger.error(f"Digital release cache lookup error: {exc}")
        return False


def add_digital_releases(entries: list[tuple[str, int]]) -> int:
    """
    Insert (imdb_id, posted_at) pairs. Uses INSERT OR IGNORE so the
    original posted_at is never overwritten. Returns the number of new rows inserted.
    """
    if not entries:
        return 0
    inserted = 0
    try:
        with _db_lock:
            for imdb_id, posted_at in entries:
                r = get_db().execute(
                    "INSERT OR IGNORE INTO digital_release_cache (imdb_id, posted_at) VALUES (?, ?)",
                    (imdb_id, posted_at),
                )
                inserted += r.rowcount
            get_db().commit()
    except Exception as exc:
        logger.error(f"Digital release cache write error: {exc}")
    return inserted


# ---------------------------------------------------------------------------
# Release status cache
# ---------------------------------------------------------------------------
# Cached separately from main metadata so the extra TMDB /release_dates call
# only happens for users who have enabled the "release_status" sash slot.
#
# TTL is tiered by status rather than flat, because the progression
# Cinema -> Streaming -> Physical is one-way and slows down as it goes.  A film
# that reached Physical two years ago cannot change again, so re-asking TMDB
# every week was pure waste; a film still in cinemas can flip to Streaming any
# day TMDB publishes a digital date, and a weekly TTL meant showing "Cinema" for
# up to a week after it was wrong.
_RELEASE_STATUS_TTL_DAYS = {
    # Terminal or near-terminal — nothing further to observe.
    "Physical":   90,
    "Cancelled":  90,
    "Ended":      60,
    # Can still gain a physical date, but not urgently.
    "Streaming":  30,
    # Actively awaiting a transition TMDB may publish at any time.
    "Cinema":      1,
    "Production":  1,
    # TV that is still running: episode-level facts move faster than film status.
    "Airing":      3,
    "Returning":   3,
    # Between seasons with the next one announced; its date can land any day.
    "Renewed":     3,
}
_RELEASE_STATUS_TTL_FALLBACK_DAYS = 7
# Longest a row may sleep on the strength of a published future date.  TMDB
# revises dates, and a film dated six months out should not go unverified that
# whole time, so a known boundary buys at most this much quiet.
_RELEASE_BOUNDARY_MAX_WAIT_DAYS = 14


def release_status_ttl_seconds(status: str | None) -> int:
    """How long a *status* is allowed to stand before it is re-checked.

    Exported because a rendered composite is derived from this: a poster whose
    sash or greyscale treatment came from a "Cinema" status must not outlive the
    status row that produced it.
    """
    return _RELEASE_STATUS_TTL_DAYS.get(
        status or "", _RELEASE_STATUS_TTL_FALLBACK_DAYS
    ) * 86400


def _release_row_expiry(status: str | None, cached_at: int) -> int:
    """Deadline for a release row that predates the expires_at column."""
    return int(cached_at) + release_status_ttl_seconds(status)


def release_status_expiry(
    status: str | None,
    *,
    upcoming_dates: "list[int] | None" = None,
    now: int | None = None,
) -> int:
    """When a cached release status should next be re-checked, as a unix time.

    Starts from the status tier, then clamps to the soonest *future* release date
    TMDB has already told us about.  That is what makes "releasing soon" cheap to
    handle: we do not have to predict anything, because a film with a digital
    date next Friday is a film whose status is known to change next Friday, so
    the row is simply set to expire then.  A leak that beats the published date
    is still invisible to us — that is what the r/movieleaks feed in
    digital_release.py is for — but the *scheduled* transitions land on time.

    ``upcoming_dates`` are unix timestamps of known future boundaries
    (theatrical / digital / physical).  Past dates should not be passed; they
    have already been folded into the status.

    A known boundary REPLACES the tier rather than being min'd with it, which is
    the whole point: the short "Cinema" tier exists because TMDB might publish a
    digital date any day, so once it has published one there is nothing left to
    poll for and the row can simply sleep until that date.  Min'ing the two
    would keep re-asking daily for an answer we already have.  The wait is still
    capped, because published dates do get revised.
    """
    now = int(time.time() if now is None else now)
    future = sorted(ts for ts in (upcoming_dates or ()) if int(ts) > now)
    if future:
        # The boundary IS midnight at the start of the release day, and the
        # status is computed against a local calendar date, so that instant is
        # exactly when the row becomes wrong.  Expiring a day later — which this
        # used to do — held a film at "Cinema" for the whole of its own digital
        # release day.  The one-hour floor below stops a boundary that is
        # minutes away from turning into a re-fetch loop.
        deadline = int(future[0])
        deadline = min(deadline, now + _RELEASE_BOUNDARY_MAX_WAIT_DAYS * 86400)
    else:
        deadline = _release_row_expiry(status, now)
    # Never thrash: a boundary that is hours away still gets a minimum dwell.
    return max(deadline, now + 3600)


def get_cached_movie_release_info(cache_key: str) -> dict | None:
    """Return cached movie release info JSON, or None if absent / expired."""
    try:
        row = get_db().execute(
            "SELECT info_json, cached_at, expires_at FROM movie_release_info_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        info_json, cached_at, expires_at = row
        info = json.loads(info_json or "{}")
        # The stored status is only a snapshot; callers recompute it from the
        # dates.  Tier this row's TTL off that same stored status so a finished
        # title is not re-fetched weekly for dates that can no longer move.
        deadline = expires_at or _release_row_expiry(info.get("status"), cached_at)
        if time.time() > deadline:
            logger.info(
                f"Movie release info cache expired for {cache_key} "
                f"({(time.time() - cached_at) / 86400:.1f}d old)"
            )
            return None
        return info
    except Exception as exc:
        logger.error(f"Movie release info cache read error: {exc}")
        return None


def set_cached_movie_release_info(
    cache_key: str, info: dict, expires_at: int | None = None
) -> None:
    """Upsert richer TMDB movie release-date information."""
    try:
        now = int(time.time())
        if expires_at is None:
            expires_at = _release_row_expiry(info.get("status"), now)
        with _db_lock:
            get_db().execute(
                """
                INSERT INTO movie_release_info_cache (cache_key, info_json, cached_at, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    info_json=excluded.info_json,
                    cached_at=excluded.cached_at,
                    expires_at=excluded.expires_at
                """,
                (cache_key, json.dumps(info), now, int(expires_at)),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"Movie release info cache write error: {exc}")


# A title's certificate and companies rarely change once it has them; one
# still missing its certificate (unreleased, or TMDB lacks it) is looked at
# again sooner.
_BADGE_FACTS_TTL         = 30 * 86400
_BADGE_FACTS_PARTIAL_TTL = 7 * 86400


def get_cached_badge_facts(cache_key: str) -> dict | None:
    try:
        row = get_db().execute(
            "SELECT facts_json, cached_at FROM badge_facts_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        facts = json.loads(row[0])
        ttl = (_BADGE_FACTS_TTL if facts.get("cert") or facts.get("certs") or facts.get("logo_path")
               else _BADGE_FACTS_PARTIAL_TTL)
        if time.time() - row[1] > ttl:
            return None
        return facts
    except Exception as exc:
        logger.error(f"Badge facts cache read error: {exc}")
        return None


def set_cached_badge_facts(cache_key: str, facts: dict) -> None:
    try:
        with _db_lock:
            get_db().execute(
                "INSERT OR REPLACE INTO badge_facts_cache (cache_key, facts_json, cached_at) VALUES (?, ?, ?)",
                (cache_key, json.dumps(facts), int(time.time())),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"Badge facts cache write error: {exc}")


def get_cached_release_status(cache_key: str) -> str | None:
    """Return the cached release status string, or None if absent / expired."""
    try:
        row = get_db().execute(
            "SELECT status, cached_at, expires_at FROM release_status_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        status, cached_at, expires_at = row
        deadline = expires_at or _release_row_expiry(status, cached_at)
        if time.time() > deadline:
            logger.info(
                f"Release status cache expired for {cache_key} "
                f"({(time.time() - cached_at) / 86400:.1f}d old, status={status})"
            )
            return None
        return status
    except Exception as exc:
        logger.error(f"Release status cache read error: {exc}")
        return None


def set_cached_release_status(
    cache_key: str, status: str, expires_at: int | None = None
) -> None:
    """Upsert a release status entry.

    *expires_at* comes from release_status_expiry() at the call site, which knows
    the title's upcoming release dates; omitting it falls back to the status tier.
    """
    try:
        now = int(time.time())
        if expires_at is None:
            expires_at = _release_row_expiry(status, now)
        with _db_lock:
            get_db().execute(
                """
                INSERT INTO release_status_cache (cache_key, status, cached_at, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    status=excluded.status,
                    cached_at=excluded.cached_at,
                    expires_at=excluded.expires_at
                """,
                (cache_key, status, now, int(expires_at)),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"Release status cache write error: {exc}")


def get_cached_text_detection(cache_key: str) -> bool | None:
    """Return the cached burned-in-text result (True/False), or None if absent.

    Results never expire — they're keyed by an immutable TMDB image path plus the
    detection params, so the answer can't change for a given key.
    """
    try:
        row = get_db().execute(
            "SELECT has_text FROM text_detection_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        return None if row is None else bool(row[0])
    except Exception as exc:
        logger.error(f"Text-detection cache read error: {exc}")
        return None


def set_cached_text_detection(cache_key: str, has_text: bool) -> None:
    """Upsert a burned-in-text detection result."""
    try:
        with _db_lock:
            get_db().execute(
                """
                INSERT INTO text_detection_cache (cache_key, has_text, cached_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET has_text=excluded.has_text, cached_at=excluded.cached_at
                """,
                (cache_key, int(has_text), int(time.time())),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"Text-detection cache write error: {exc}")


def get_cached_face_boxes(cache_key: str) -> "list[tuple[float, ...]] | None":
    """Cached face boxes [(x, y, w, h, score), …] for an image hash, or None if
    absent.  Like text detection, never stale: the key covers the pixels and
    the detector."""
    try:
        row = get_db().execute(
            "SELECT boxes_json FROM face_box_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        return None if row is None else [tuple(box) for box in json.loads(row[0])]
    except Exception as exc:
        logger.error(f"Face-box cache read error: {exc}")
        return None


def set_cached_face_boxes(cache_key: str, boxes: "list[tuple[float, ...]]") -> None:
    try:
        with _db_lock:
            get_db().execute(
                "INSERT OR REPLACE INTO face_box_cache (cache_key, boxes_json, cached_at) "
                "VALUES (?, ?, ?)",
                (cache_key, json.dumps([list(box) for box in boxes]), int(time.time())),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"Face-box cache write error: {exc}")


# ---------------------------------------------------------------------------
# App state — small key/value store for cross-restart bookkeeping
# ---------------------------------------------------------------------------

def get_app_state(key: str) -> str | None:
    """Return the stored string value for *key*, or None if unset/on error."""
    try:
        row = get_db().execute(
            "SELECT value FROM app_state WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else row[0]
    except Exception as exc:
        logger.error(f"App state read error ({key}): {exc}")
        return None


def claim_app_state_slot(key: str, now: float, min_interval: float) -> bool:
    """Atomically claim a periodic job slot; True if this caller won it.

    Every uvicorn worker runs its own copy of each background loop, and they
    all share this database. For a cheap job that duplication is harmless, but
    a job that downloads tens of megabytes and rewrites a table wants exactly
    one runner per interval.

    The check and the write are one statement so two workers waking together
    cannot both see a stale timestamp and both proceed — the conditional
    UPDATE is evaluated against the committed row, and only one connection's
    write survives. `changes()` then tells the caller whether it was theirs.
    """
    try:
        with _db_lock:
            db = get_db()
            cur = db.execute(
                """
                INSERT INTO app_state (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                WHERE CAST(app_state.value AS REAL) <= ?
                """,
                (key, str(now), now - min_interval),
            )
            db.commit()
            return cur.rowcount > 0
    except Exception as exc:
        # Never let bookkeeping stop the job — a failure here degrades to the
        # old behaviour (every worker runs it), not to nothing running.
        logger.error(f"App state claim error ({key}): {exc}")
        return True


def set_app_state(key: str, value: str) -> None:
    """Upsert a string value in the app-state key/value store."""
    try:
        with _db_lock:
            get_db().execute(
                """
                INSERT INTO app_state (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (key, value),
            )
            get_db().commit()
    except Exception as exc:
        logger.error(f"App state write error ({key}): {exc}")