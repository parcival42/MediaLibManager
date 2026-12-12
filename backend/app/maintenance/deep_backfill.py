"""Backfill the deep-compare hashes (``deep_hashes``) for videos enriched
before they existed.

New videos get their hashes in the MD5 stage of enrichment. The existing
library needs a one-off pass that reads every video completely -- hours to a
day on a large HDD array -- so it does not run as a task: a task blocks the
serial queue (scans, renames, strips) and pauses enrichment for its whole
runtime. Instead the enrichment worker picks this up as idle work (see
``enrich/worker.py``): only when no enrichment is pending and no task is
active, a batch at a time, so a starting task or a newly found file takes
over within one batch.

Switched on and off with the ``deep_backfill_enabled`` setting. Resumable by
construction: a video counts as pending as long as it has no ``deep_hashes``
row, and a row is written per file.
"""
import threading
import time

from .. import config, db
from ..enrich import deep

# Fully enriched, present videos without a deep_hashes row. Videos still
# pending get theirs in the MD5 stage; failed ones are skipped.
_PENDING_WHERE = (
    "f.present = 1 AND f.type = 'video' AND f.enrich_status = 'done' "
    "AND NOT EXISTS (SELECT 1 FROM deep_hashes d WHERE d.file_id = f.id)"
)


def enabled() -> bool:
    return bool(config.get("deep_backfill_enabled"))


def pending_count() -> int:
    con = db.connect()
    try:
        return con.execute(f"SELECT COUNT(*) AS c FROM files f WHERE {_PENDING_WHERE}").fetchone()["c"]
    finally:
        con.close()


# progress() is polled every few seconds by the UI while the backfill runs; the
# count walks every video row, so it is cached for this long.
_PROGRESS_TTL = 30.0
_progress_cache: tuple[float, dict] | None = None
_progress_lock = threading.Lock()


def progress() -> dict:
    """``{total, done, pending, pending_bytes}`` over fully enriched, present
    videos. Cached for ``_PROGRESS_TTL`` seconds."""
    global _progress_cache
    with _progress_lock:
        now = time.monotonic()
        if _progress_cache and now - _progress_cache[0] < _PROGRESS_TTL:
            return _progress_cache[1]
        con = db.connect()
        try:
            row = con.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN d.file_id IS NULL THEN 1 ELSE 0 END) AS pending, "
                "SUM(CASE WHEN d.file_id IS NULL THEN f.size ELSE 0 END) AS pending_bytes "
                "FROM files f LEFT JOIN deep_hashes d ON d.file_id = f.id "
                "WHERE f.present = 1 AND f.type = 'video' AND f.enrich_status = 'done'"
            ).fetchone()
        finally:
            con.close()
        total = row["total"] or 0
        pending = row["pending"] or 0
        result = {
            "total": total,
            "done": total - pending,
            "pending": pending,
            "pending_bytes": row["pending_bytes"] or 0,
        }
        _progress_cache = (now, result)
        return result


def claim_batch(limit: int) -> list:
    con = db.connect()
    try:
        return con.execute(
            f"SELECT f.id, f.path, f.size, f.mtime, f.duration FROM files f "
            f"WHERE {_PENDING_WHERE} ORDER BY f.path ASC LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        con.close()


def process(row) -> bool:
    """Compute and store the hashes of one video. Returns False if the file
    changed meanwhile (the scan reset it; enrichment recomputes them)."""
    method, data = deep.compute(row["path"], row["duration"], row["size"])
    con = db.connect()
    try:
        # Only store if the row still describes the file that was read, and
        # never overwrite a row the MD5 stage wrote in the meantime.
        cur = con.execute(
            "INSERT OR IGNORE INTO deep_hashes(file_id, method, data, computed_at) "
            "SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM files WHERE id = ? AND path = ? "
            "AND size IS ? AND mtime IS ? AND enrich_status = 'done')",
            (row["id"], method, data, time.time(),
             row["id"], row["path"], row["size"], row["mtime"]),
        )
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()
