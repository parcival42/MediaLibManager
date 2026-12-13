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

Every query here runs while the backfill saturates the disks, so they must
not touch the large ``files`` rows: counting and candidate pickup go through
``idx_files_type_status`` and the small ``deep_hashes`` table only, and the
full rows are read just for the few files of a batch.
"""
import threading
import time

from .. import config, db
from ..enrich import deep

# Fully enriched, present videos without a deep_hashes row. Videos still
# pending get theirs in the MD5 stage; failed ones are skipped. The index is
# forced: the planner could otherwise pick idx_files_present_stage and read
# every row to check the type.
_PENDING_FROM = (
    "FROM files f INDEXED BY idx_files_type_status "
    "WHERE f.type = 'video' AND f.enrich_status = 'done' AND f.present = 1"
)
_NO_HASHES = "NOT EXISTS (SELECT 1 FROM deep_hashes d WHERE d.file_id = f.id)"


def enabled() -> bool:
    return bool(config.get("deep_backfill_enabled"))


# progress() is polled every few seconds by the UI while the backfill runs.
# Cached, and refreshed by one caller at a time: a request arriving during a
# refresh gets the previous value instead of queueing behind it.
_PROGRESS_TTL = 30.0
_progress_cache: tuple[float, dict] | None = None
_refresh_lock = threading.Lock()


def _count() -> dict:
    con = db.connect()
    try:
        row = con.execute(
            "SELECT COUNT(*) AS total, "
            f"SUM(CASE WHEN {_NO_HASHES} THEN 1 ELSE 0 END) AS pending, "
            f"SUM(CASE WHEN {_NO_HASHES} THEN f.size ELSE 0 END) AS pending_bytes "
            f"{_PENDING_FROM}"
        ).fetchone()
        failed = con.execute(
            "SELECT COUNT(*) AS c FROM deep_hashes WHERE method = ?", (deep.METHOD_FAILED,)
        ).fetchone()["c"]
    finally:
        con.close()
    total = row["total"] or 0
    pending = row["pending"] or 0
    return {
        "total": total,
        "done": total - pending,
        "pending": pending,
        "pending_bytes": row["pending_bytes"] or 0,
        "failed": failed,
    }


def progress(wait: bool = False) -> dict | None:
    """``{total, done, pending, pending_bytes, failed}`` over fully enriched,
    present videos, cached for ``_PROGRESS_TTL`` seconds. ``None`` if no value
    exists yet and another caller is computing it (unless ``wait``)."""
    global _progress_cache
    cached = _progress_cache
    if cached and time.monotonic() - cached[0] < _PROGRESS_TTL:
        return cached[1]
    if not _refresh_lock.acquire(blocking=wait):
        return cached[1] if cached else None
    try:
        result = _count()
        _progress_cache = (time.monotonic(), result)
        return result
    finally:
        _refresh_lock.release()


def invalidate_progress() -> None:
    global _progress_cache
    _progress_cache = None


def failed_list() -> list[dict]:
    """Videos whose extraction failed, with ffmpeg's message (``None`` for
    failures recorded before the message was stored)."""
    con = db.connect()
    try:
        return [dict(r) for r in con.execute(
            "SELECT f.id, f.path, f.duration, f.size, h.error, h.computed_at "
            "FROM deep_hashes h JOIN files f ON f.id = h.file_id "
            "WHERE h.method = ? ORDER BY f.path",
            (deep.METHOD_FAILED,),
        ).fetchall()]
    finally:
        con.close()


def retry_failed(file_ids: list[int] | None = None) -> int:
    """Drop the ``failed`` rows (all, or of the given files), so the backfill
    picks those videos up again. Returns the number reset."""
    con = db.connect()
    try:
        if file_ids is None:
            n = con.execute(
                "DELETE FROM deep_hashes WHERE method = ?", (deep.METHOD_FAILED,)
            ).rowcount
        else:
            n = 0
            for i in range(0, len(file_ids), 500):
                chunk = file_ids[i:i + 500]
                n += con.execute(
                    f"DELETE FROM deep_hashes WHERE method = ? "
                    f"AND file_id IN ({','.join('?' * len(chunk))})",
                    (deep.METHOD_FAILED, *chunk),
                ).rowcount
        con.commit()
    finally:
        con.close()
    invalidate_progress()
    return n


def claim_batch(limit: int) -> list:
    con = db.connect()
    try:
        ids = [r["id"] for r in con.execute(
            f"SELECT f.id {_PENDING_FROM} AND {_NO_HASHES} ORDER BY f.id LIMIT ?", (limit,)
        ).fetchall()]
        if not ids:
            return []
        return con.execute(
            "SELECT id, path, size, mtime, duration FROM files "
            f"WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id",
            ids,
        ).fetchall()
    finally:
        con.close()


def process(row) -> bool:
    """Compute and store the hashes of one video. Returns False if the file
    changed meanwhile (the scan reset it; enrichment recomputes them)."""
    method, data, error = deep.compute(row["path"], row["duration"], row["size"])
    con = db.connect()
    try:
        # Only store if the row still describes the file that was read, and
        # never overwrite a row the MD5 stage wrote in the meantime.
        cur = con.execute(
            "INSERT OR IGNORE INTO deep_hashes(file_id, method, computed_at, error) "
            "SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM files WHERE id = ? AND path = ? "
            "AND size IS ? AND mtime IS ? AND enrich_status = 'done')",
            (row["id"], method, time.time(), error,
             row["id"], row["path"], row["size"], row["mtime"]),
        )
        stored = cur.rowcount > 0
        if stored:
            deep.store_data(con, row["id"], data)
        con.commit()
        return stored
    finally:
        con.close()
