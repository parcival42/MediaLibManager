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
