"""SQLite access and schema for MediaLibManager.

A single database file under MEDIALIB_DATA (volume `/data`). The schema already
covers every planned milestone so that later areas do not require migrations.
"""
import os
import sqlite3
import threading
from pathlib import Path

DATA_DIR = Path(os.environ.get("MEDIALIB_DATA", "/data"))
DB_PATH = DATA_DIR / "medialib.db"

SCHEMA = """
-- Central inventory + enrichment (stage 1 + stage 2)
CREATE TABLE IF NOT EXISTS files (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    path              TEXT UNIQUE NOT NULL,
    type              TEXT,                       -- video / image / audio / other
    size              INTEGER,
    mtime             REAL,
    st_dev            INTEGER,                    -- rename detection
    st_ino            INTEGER,
    present           INTEGER NOT NULL DEFAULT 1, -- 0 = missing at last scan
    enrich_stage      INTEGER NOT NULL DEFAULT 0, -- 0 none / 1 meta / 2 phash / 3 md5
    enrich_status     TEXT NOT NULL DEFAULT 'pending', -- pending / done / error
    md5               TEXT,
    phash             TEXT,
    frame_hashes      TEXT,                       -- JSON array of 5 frame pHashes (video)
    frames_b64        TEXT,                       -- JSON array of 5 frame preview JPEGs (video)
    edge_hashes       TEXT,                       -- unused (old deep compare); kept to avoid a table rewrite
    width             INTEGER,
    height            INTEGER,
    duration          REAL,
    codec             TEXT,
    bitrate           INTEGER,
    has_title_comment INTEGER,
    thumbnail_b64     TEXT,
    error             TEXT,
    enriched_at       REAL,
    first_seen        REAL,
    last_seen         REAL
);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(enrich_status);
CREATE INDEX IF NOT EXISTS idx_files_inode  ON files(st_dev, st_ino);
CREATE INDEX IF NOT EXISTS idx_files_md5    ON files(md5);
CREATE INDEX IF NOT EXISTS idx_files_type   ON files(type);
CREATE INDEX IF NOT EXISTS idx_files_size   ON files(size);
-- `present` gates almost every hot-path query (library listing, stats, dedup,
-- enrichment pickup) but was previously unindexed, forcing a full scan of the
-- files table -- including the large inline base64 blob columns -- on every
-- page load. These composite indexes match the actual WHERE/ORDER BY shapes
-- used across the codebase (present alone, plus the most common second filter).
CREATE INDEX IF NOT EXISTS idx_files_present         ON files(present);
CREATE INDEX IF NOT EXISTS idx_files_present_path    ON files(present, path);
-- Covers stats.py's "WHERE present = 1 GROUP BY type" with SUM(size) as an
-- index-only scan (no row lookups against the blob-bearing table needed).
CREATE INDEX IF NOT EXISTS idx_files_present_type    ON files(present, type, size);
-- Covers enrich/worker.py's status() aggregate (present, enrich_status, enrich_stage,
-- size), which /api/enrichment/status exposes and the frontend polls every 2-5s
-- while enrichment is active (TopNav.tsx, Tasks.tsx) -- a full unindexed scan
-- repeating that often was likely the dominant source of sustained I/O, not just
-- the one-time page load. The (present, enrich_status) prefix also covers
-- worker.py's pending-file pickup and enrichment.py's error list, so a separate
-- 2-column index would be redundant.
CREATE INDEX IF NOT EXISTS idx_files_present_stage   ON files(present, enrich_status, enrich_stage, size);

-- Covers the deep-hash backfill's count and candidate pickup (type, status,
-- present, size) as an index-only scan. Without it every video's `files` row
-- -- large because of the inline base64 previews -- had to be read, which
-- under the backfill's own disk load stalled the status endpoints.
CREATE INDEX IF NOT EXISTS idx_files_type_status ON files(type, enrich_status, present, size);

-- Deep-compare stage-1 hashes (see enrich/deep.py), one row per video, split
-- in two: `deep_hashes` is small (which videos have hashes, and how they were
-- made) so "has hashes?" checks stay cheap; `deep_hash_data` holds the blobs
-- (long videos reach tens of KB). `data` packs (uint32 ms, uint64 pHash)
-- pairs. Method 'failed' (no data row) marks an extraction error so the
-- backfill does not retry it. Both are cleared whenever the file's
-- enrichment is reset (clear_deep_hashes).
CREATE TABLE IF NOT EXISTS deep_hashes (
    file_id     INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    method      TEXT NOT NULL,   -- dense / keyframes / seek / failed
    computed_at REAL,
    error       TEXT             -- ffmpeg's message when method = 'failed'
);
CREATE TABLE IF NOT EXISTS deep_hash_data (
    file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    data    BLOB NOT NULL
);

-- Pairs of files the user has marked as "not duplicates". Stored as normalised
-- (file_id_a < file_id_b) edges; deriving groups from duplicate_links skips
-- these pairs. Survives every rebuild (independent of links and groups).
CREATE TABLE IF NOT EXISTS dedup_ignores (
    file_id_a INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    file_id_b INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    ignored_at REAL,
    PRIMARY KEY (file_id_a, file_id_b),
    CHECK (file_id_a < file_id_b)
);

-- Duplicate links: the source of truth of duplicate detection, one row per
-- file pair and kind of evidence (exact / visual / video / deep). Kept until a
-- file is checked again, deleted or goes missing (see dedup/links.py).
CREATE TABLE IF NOT EXISTS duplicate_links (
    file_a INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    file_b INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    kind   TEXT NOT NULL,
    PRIMARY KEY (file_a, file_b, kind),
    CHECK (file_a < file_b)
);
CREATE INDEX IF NOT EXISTS idx_duplicate_links_b ON duplicate_links(file_b);

-- Files waiting for a step of the auto chain after enrichment
-- (strip -> rename -> dedup, see enrich/worker.py). Persisted so a restart
-- does not lose them.
-- rename_pending: filled only while rename_auto_enabled is on, cleared when it
-- is switched off. dedup_pending: always filled, processed only while
-- dedup_auto_detect_enabled is on, so switching it back on catches up.
CREATE TABLE IF NOT EXISTS rename_pending (
    file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS dedup_pending (
    file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE
);

-- Duplicate groups derived from duplicate_links (a cache, see dedup/links.py)
CREATE TABLE IF NOT EXISTS duplicate_groups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,                     -- exact_image / exact_video / exact_other / visual / video / deep
    created_at REAL,
    ignored    INTEGER NOT NULL DEFAULT 0         -- 1 = user dismissed; persists across rebuilds via dedup_ignores
);
CREATE TABLE IF NOT EXISTS duplicate_members (
    group_id INTEGER NOT NULL REFERENCES duplicate_groups(id) ON DELETE CASCADE,
    file_id  INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    PRIMARY KEY (group_id, file_id)
);

-- Generic task queue + history
CREATE TABLE IF NOT EXISTS tasks (
    id         TEXT PRIMARY KEY,
    type       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'queued',    -- queued/running/done/error/cancelled/interrupted
    params     TEXT,
    progress   REAL NOT NULL DEFAULT 0,
    log        TEXT,
    result     TEXT,
    created_at REAL,
    started_at REAL,
    ended_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

-- User-defined strip filters (applied per filename segment in rename rules)
CREATE TABLE IF NOT EXISTS strip_filters (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    name    TEXT NOT NULL,
    type    TEXT NOT NULL,   -- 'strings' | 'chars'
    entries TEXT NOT NULL    -- JSON array of strings
);

-- Rename rules (building blocks) + per-directory assignment
CREATE TABLE IF NOT EXISTS rename_rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    segments   TEXT NOT NULL,                     -- JSON
    separator  TEXT NOT NULL DEFAULT ' - ',
    created_at REAL
);
CREATE TABLE IF NOT EXISTS rule_assignments (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    directory TEXT NOT NULL,                      -- applies recursively, deepest path wins
    rule_id   INTEGER NOT NULL REFERENCES rename_rules(id) ON DELETE CASCADE
);

-- Metadata removal log
CREATE TABLE IF NOT EXISTS metadata_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    path           TEXT,
    modified_at    TEXT,
    duration_check TEXT,
    phash_check    TEXT,
    backup_path    TEXT,
    status         TEXT,
    errormsg       TEXT
);

-- Configuration (key/value, value stored as JSON)
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Auth
CREATE TABLE IF NOT EXISTS users (
    username      TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    salt          TEXT NOT NULL,
    created_at    REAL
);

-- Directories waiting for the buffered Stash scan request (see stash.py).
-- Persisted so a restart or a failed request does not lose them; a row is
-- removed only once Stash has accepted a scan covering it.
CREATE TABLE IF NOT EXISTS stash_pending (
    directory       TEXT PRIMARY KEY,
    first_queued_at REAL NOT NULL,   -- first change since the last successful send
    last_changed_at REAL NOT NULL    -- latest change; guards against dropping a change made mid-send
);

-- Deletion history
CREATE TABLE IF NOT EXISTS delete_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    path       TEXT,
    filename   TEXT,
    size       INTEGER,
    deleted_at REAL
);

-- Per-file history of what the pipeline did (see events.py). No FK on
-- file_id: the history outlives deleted files, and path/rule_name are
-- snapshots of the moment the event happened. Pruned after
-- file_event_retention_days.
CREATE TABLE IF NOT EXISTS file_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    file_id   INTEGER,
    path      TEXT NOT NULL,
    event     TEXT NOT NULL,   -- new / stripped / strip_failed / renamed / rename_skipped
    origin    TEXT,            -- auto / rules / quick / single (renames, strips)
    rule_id   INTEGER,
    rule_name TEXT,
    old_path  TEXT,            -- path before a rename
    reason    TEXT,            -- rename_skipped: no_rule / unchanged / error; strip_failed: failed / error
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS idx_file_events_event_ts ON file_events(event, ts);
CREATE INDEX IF NOT EXISTS idx_file_events_ts       ON file_events(ts);
CREATE INDEX IF NOT EXISTS idx_file_events_rule     ON file_events(rule_id);
"""


# Process-local counter bumped whenever the files inventory changes in a way
# that can change a rename preview: a scan, enrichment filling in
# width/height/duration, files deleted or marked missing, a manual reset.
# Consumers (the rename preview cache) compare it instead of subscribing to
# each of those events. Several enrichment threads bump it concurrently.
_files_generation = 0
_files_generation_lock = threading.Lock()


def files_generation() -> int:
    return _files_generation


def bump_files_generation() -> None:
    global _files_generation
    with _files_generation_lock:
        _files_generation += 1


def under_dir(directory: str, column: str = "path") -> tuple[str, list]:
    """SQL condition (and its params) matching ``directory`` itself or anything
    beneath it.

    An exact, case-sensitive prefix comparison instead of ``LIKE``: ``LIKE``
    treats "_"/"%" in directory names as wildcards and ignores ASCII case, so a
    scope of "/media/Cat_A" would also match "/media/CatXA/..." or
    "/media/cat_a/...". ``substr`` counts characters, same as Python's ``len``.
    """
    base = directory.rstrip("/")
    prefix = base + "/"
    return f"({column} = ? OR substr({column}, 1, ?) = ?)", [base, len(prefix), prefix]


def clear_deep_hashes(con: sqlite3.Connection, file_ids: list[int]) -> None:
    """Drop the deep-compare hashes of files whose enrichment is reset; they
    are recomputed in the MD5 stage. Part of the caller's transaction."""
    for i in range(0, len(file_ids), 500):
        chunk = file_ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        con.execute(f"DELETE FROM deep_hashes WHERE file_id IN ({marks})", chunk)
        con.execute(f"DELETE FROM deep_hash_data WHERE file_id IN ({marks})", chunk)


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    # The enrichment worker writes from several threads at once; WAL plus a
    # busy timeout lets those writes serialize instead of failing immediately.
    con.execute("PRAGMA busy_timeout=5000")
    # NORMAL is safe under WAL (durable across app crashes; only risks losing
    # the last commit on an OS crash/power loss) and avoids an fsync on every
    # write, which matters here since the enrichment worker commits per file.
    con.execute("PRAGMA synchronous=NORMAL")
    return con


# Columns added after the initial schema shipped. Applied on startup so existing
# databases pick them up without a manual migration.
_ADDED_FILE_COLUMNS = {
    "frames_b64":      "TEXT",
    "edge_hashes":     "TEXT",
    "mean_saturation": "REAL",
}

_ADDED_DUP_GROUP_COLUMNS = {
    "ignored": "INTEGER NOT NULL DEFAULT 0",
}


def _migrate(con: sqlite3.Connection) -> None:
    existing = {row["name"] for row in con.execute("PRAGMA table_info(files)")}
    for name, decl in _ADDED_FILE_COLUMNS.items():
        if name not in existing:
            con.execute(f"ALTER TABLE files ADD COLUMN {name} {decl}")
    # Created here, not in SCHEMA: mean_saturation only exists after the loop
    # above on older databases. Lets the colour backfill count find images
    # without a colour value from the index alone; only those (few) rows are
    # read to check their thumbnail.
    con.execute("CREATE INDEX IF NOT EXISTS idx_files_type_saturation ON files(type, mean_saturation)")

    existing_grp = {row["name"] for row in con.execute("PRAGMA table_info(duplicate_groups)")}
    for name, decl in _ADDED_DUP_GROUP_COLUMNS.items():
        if name not in existing_grp:
            con.execute(f"ALTER TABLE duplicate_groups ADD COLUMN {name} {decl}")

    _split_deep_hashes(con)
    deep_cols = {row["name"] for row in con.execute("PRAGMA table_info(deep_hashes)")}
    if "error" not in deep_cols:
        con.execute("ALTER TABLE deep_hashes ADD COLUMN error TEXT")

    # Settings that no longer exist: the deep compare is now its own scan
    # instead of an on/off switch of the standard one, and its old block
    # match fraction has no counterpart in the new two-stage compare.
    con.execute("DELETE FROM settings WHERE key IN ('deep_enabled', 'deep_min_fraction')")


def _split_deep_hashes(con: sqlite3.Connection) -> None:
    """The first version of ``deep_hashes`` kept the blob in the same table;
    move it to ``deep_hash_data`` and rebuild ``deep_hashes`` without it."""
    cols = {row["name"] for row in con.execute("PRAGMA table_info(deep_hashes)")}
    if "data" not in cols:
        return
    con.execute(
        "INSERT OR REPLACE INTO deep_hash_data(file_id, data) "
        "SELECT file_id, data FROM deep_hashes WHERE length(data) > 0"
    )
    con.execute(
        "CREATE TABLE deep_hashes_new ("
        " file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,"
        " method TEXT NOT NULL, computed_at REAL)"
    )
    con.execute(
        "INSERT INTO deep_hashes_new(file_id, method, computed_at) "
        "SELECT file_id, method, computed_at FROM deep_hashes"
    )
    con.execute("DROP TABLE deep_hashes")
    con.execute("ALTER TABLE deep_hashes_new RENAME TO deep_hashes")


def _seed_duplicate_links(con: sqlite3.Connection) -> None:
    """One-time seed of ``duplicate_links`` from the groups of the last
    rebuild, for databases created before links existed: without it the
    first incremental check would re-derive the groups from an empty link
    table and drop them. Every member pair of a group becomes a link of the
    group's kind -- an approximation of the real pairs until the next full
    rebuild."""
    groups = con.execute("SELECT id, kind FROM duplicate_groups").fetchall()
    for g in groups:
        kind = "exact" if g["kind"].startswith("exact") else g["kind"]
        ids = sorted(r["file_id"] for r in con.execute(
            "SELECT file_id FROM duplicate_members WHERE group_id = ?", (g["id"],)
        ).fetchall())
        con.executemany(
            "INSERT OR IGNORE INTO duplicate_links(file_a, file_b, kind) VALUES(?, ?, ?)",
            [(a, b, kind) for i, a in enumerate(ids) for b in ids[i + 1:]],
        )


def init_db() -> None:
    con = connect()
    had_links = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'duplicate_links'"
    ).fetchone() is not None
    con.executescript(SCHEMA)
    _migrate(con)
    if not had_links:
        _seed_duplicate_links(con)
    con.commit()
    con.close()
