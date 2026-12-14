"""Background enrichment worker.

A single daemon thread keeps the media DB "warm": it repeatedly picks the
cheapest outstanding work across the whole library and advances those files by
one enrichment stage. Stages, in cost order:

    0 -> 1  metadata   (ffprobe / image header, exiftool Title-Comment flag)
    1 -> 2  pHash       (image pHash + thumbnail, video frame pHashes)
    2 -> 3  MD5         (full-file read, done last; videos also get their
                         deep-compare hashes here, see ``deep``)

Ordering by ``enrich_stage ASC`` makes stage 0 finish for the whole library
before stage 1 begins, so features that only need metadata (rename) become
usable long before the expensive MD5 pass completes.

The work state lives entirely in the ``files`` rows, so the worker resumes
naturally after a restart. It pauses whenever a task is running (see
``tasks.runner``) to avoid touching files an action is modifying.

``_claim_batch`` also holds back anything whose recorded ``mtime`` is younger
than ``enrich_settle_seconds`` -- see that function's docstring for why a
file caught mid-write by a scan needs a grace period before enrichment
touches it.

This worker also owns triggering ``metadata_auto_strip_enabled`` (see
``_maybe_trigger_auto_strip``): rather than a separate timer polling for
strip candidates on its own schedule -- which could fire mid-backlog and
pause this worker for a strip batch only to resume the same backlog seconds
later -- it is checked right here, only when ``_claim_batch`` comes back
empty and this worker was about to idle anyway. A strip task can then run
without costing this worker any pass it wouldn't have paused for regardless.
The same idle hook drives the rest of the auto chain after it -- auto-rename
(``rename_auto_enabled``) and the incremental duplicate check
(``dedup_auto_detect_enabled``) -- see ``_maybe_trigger_followups``. A file
enters the chain when its enrichment completes (``rename_pending`` /
``dedup_pending``).
"""
import logging
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from .. import config, db, diag, events, paths
from ..dedup import links as dedup_links
from ..maintenance import deep_backfill
from ..metadata import strip
from ..rename import engine as rename_engine
from ..scan import inventory
from ..tasks import runner
from . import deep, images, tools, videos

log = logging.getLogger(__name__)

# How many files to pull and process per cycle. A few multiples of the worker
# count keeps every thread busy without holding a huge selection in memory.
def _batch_size(worker_count: int) -> int:
    return max(8, worker_count * 4)


IDLE_SLEEP = 3.0   # seconds to wait when there is nothing pending
PAUSE_SLEEP = 1.0  # seconds to wait while a task is running
ERROR_MAX = 500    # truncate stored error messages

_thread: threading.Thread | None = None
_stop = threading.Event()
_current_file: str | None = None

# Auto chain state (process-local, reset in start()): the id of the last task
# each step enqueued. See ``_maybe_trigger_followups``.
_auto_strip_task_id: str | None = None
_auto_rename_task_id: str | None = None
_dedup_task_id: str | None = None

# Per-stage completion samples for the phase ETA, each entry (finished_at, size).
# Stages 0/1 estimate remaining time by file count, stage 2 (MD5) by bytes —
# MD5 cost scales with file size, not file count. Kept per stage so a phase
# transition does not poison the rate with the previous phase's (very different)
# pace. Guarded by a lock because several worker threads append concurrently and
# status() iterates to sum bytes.
SAMPLES_MAX = 100
MIN_SAMPLES = 8
_stage_samples: list[deque] = [deque(maxlen=SAMPLES_MAX) for _ in range(3)]
_samples_lock = threading.Lock()

# Deep-hash backfill (idle work, see _run_deep_backfill): batch flag, end of
# the last batch, files being read right now and (finished_at, size) samples
# for its ETA. Several worker threads touch the set and the samples.
_backfilling = False
_backfill_last_end = 0.0
_backfill_files: set[str] = set()
_backfill_samples: deque = deque(maxlen=SAMPLES_MAX)
_backfill_lock = threading.Lock()


def _phase_rate(stage: int) -> float | None:
    """Recent throughput for one stage: files/sec for stages 0-1, bytes/sec for
    stage 2 (MD5). ``None`` until enough samples accrue or no time has elapsed."""
    with _samples_lock:
        samples = list(_stage_samples[stage])
    if len(samples) < MIN_SAMPLES:
        return None
    window = samples[-1][0] - samples[0][0]
    if window <= 0:
        return None
    if stage == 2:
        # Bytes finished within the window (all but the sample marking its start).
        done_bytes = sum(sz for _, sz in samples[1:])
        return done_bytes / window if done_bytes > 0 else None
    return (len(samples) - 1) / window


def _do_stage(row) -> tuple[int, dict]:
    """Compute the columns produced by advancing ``row`` exactly one stage."""
    stage = row["enrich_stage"]
    ftype = row["type"]
    path = row["path"]

    if stage == 0:  # metadata
        if ftype == "image":
            return 1, images.image_meta(path)
        if ftype in ("video", "audio"):
            return 1, videos.video_meta(path, ftype)
        return 1, {}
    if stage == 1:  # pHash + thumbnail
        if ftype == "image":
            return 2, images.image_phash_thumb(path)
        if ftype == "video":
            return 2, videos.video_frames_thumb(path, row["duration"])
        return 2, {}
    # stage 2 -> 3: MD5 for every type. Videos also get their deep-compare
    # hashes here: both read the whole file, so they belong in the last,
    # expensive stage, and reading back-to-back may hit the page cache.
    cols: dict = {}
    if ftype == "video":
        cols[_DEEP_KEY] = deep.compute(path, row["duration"], row["size"])
    cols["md5"] = tools.md5sum(path)
    return 3, cols


# Key in the stage result carrying the deep_hashes row; not a files column.
_DEEP_KEY = "_deep_hashes"


def _process_one(row) -> None:
    """Advance a single file by one stage and persist the outcome.

    Holds an enrichment lease (``runner.try_begin_enrich``) for the whole
    step, so no task can start touching files mid-step; if a task is about to
    run, the file is simply left for a later cycle.
    """
    if not runner.try_begin_enrich():
        return
    try:
        _process_one_leased(row)
    except Exception:  # noqa: BLE001 - e.g. "database is locked" on the write
        log.exception("enrichment step failed for file id %s", row["id"])
    finally:
        runner.end_enrich()


def _process_one_leased(row) -> None:
    global _current_file
    _current_file = os.path.relpath(row["path"], str(paths.media_root()))
    src_stage = row["enrich_stage"]
    succeeded = False
    deep_row = None
    try:
        with diag.timed("enrich stage", slow_after=30.0, file_id=row["id"],
                        stage=src_stage, type=row["type"], size=row["size"],
                        path=row["path"]):
            new_stage, cols = _do_stage(row)
        deep_row = cols.pop(_DEEP_KEY, None)
        cols["enrich_stage"] = new_stage
        cols["error"] = None
        if new_stage >= 3:
            cols["enrich_status"] = "done"
            cols["enriched_at"] = time.time()
        succeeded = True
    except Exception as exc:  # noqa: BLE001 - recorded on the row, worker continues
        cols = {"enrich_status": "error", "error": str(exc)[:ERROR_MAX],
                "enriched_at": time.time()}

    # Only write if the row is still in the state this step started from: a
    # manual "reprocess"/retry (API, not gated by the lease) may have reset it
    # meanwhile, and overwriting that would store results for stale content.
    assignments = ", ".join(f"{k} = ?" for k in cols)
    con = db.connect()
    try:
        cur = con.execute(
            f"UPDATE files SET {assignments} WHERE id = ? AND path = ? "
            "AND enrich_stage = ? AND enrich_status = 'pending'",
            (*cols.values(), row["id"], row["path"], src_stage),
        )
        written = cur.rowcount > 0
        if written and deep_row is not None:
            deep.store(con, row["id"], *deep_row)
        # A fully enriched file enters the auto chain (strip -> rename ->
        # dedup), in the same transaction as its final enrichment write.
        # Failed files never get here.
        if written and cols.get("enrich_status") == "done":
            con.execute("INSERT OR IGNORE INTO dedup_pending(file_id) VALUES(?)", (row["id"],))
            if config.get("rename_auto_enabled"):
                con.execute(
                    "INSERT OR IGNORE INTO rename_pending(file_id) VALUES(?)", (row["id"],)
                )
        con.commit()
    finally:
        con.close()
    if not written:
        return
    # Stage 0 fills in width/height/duration, which rename rules depend on.
    if succeeded and src_stage == 0:
        db.bump_files_generation()
    # Record the finished step against the stage it completed, for the phase ETA.
    # Errors are terminal and don't reflect steady-state throughput, so skip them.
    if succeeded and src_stage < 3:
        with _samples_lock:
            _stage_samples[src_stage].append((time.time(), row["size"] or 0))


def _claim_batch(limit: int) -> list:
    """Skip files recorded as changed too recently: a file caught by a scan
    while still mid-write (e.g. a large SMB copy) keeps advancing its real
    mtime on disk well past whatever was stat-ed at scan time, and ffprobe
    etc. would just fail against the still-incomplete content. Waiting until
    the *recorded* mtime is old enough is a heuristic, not a guarantee (a
    transfer slower than the settle window still gets one failed attempt),
    but it is what stops the common case; the next full scan resets a
    still-inconsistent file for another attempt regardless.
    """
    settle_seconds = max(0, int(config.get("enrich_settle_seconds")))
    now = time.time()
    cutoff = now - settle_seconds
    con = db.connect()
    # An mtime in the future (wrong clock, copied timestamps) would never get
    # older than the cutoff; such files are taken right away instead of
    # staying pending forever.
    rows = con.execute(
        "SELECT id, path, type, enrich_stage, duration, size FROM files "
        "WHERE present = 1 AND enrich_status = 'pending' AND (mtime < ? OR mtime > ?) "
        "ORDER BY enrich_stage ASC, path ASC LIMIT ?",
        (cutoff, now + 60, limit),
    ).fetchall()
    con.close()
    return rows


def _in_flight(task_id: str | None) -> bool:
    if task_id is None:
        return False
    con = db.connect()
    row = con.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    con.close()
    return bool(row and row["status"] in ("queued", "running"))


def _maybe_trigger_followups() -> None:
    """Run the auto chain after enrichment: strip -> rename -> dedup.

    A step only starts once the previous one has nothing left to do and no
    task of it is in flight, so a file is renamed after it was stripped and
    checked for duplicates after it was renamed (strip changes the MD5).
    """
    if _maybe_trigger_auto_strip():
        return
    if _maybe_trigger_auto_rename():
        return
    _maybe_trigger_dedup()


def _maybe_trigger_auto_rename() -> bool:
    """Enqueue a ``rename`` task for the files in ``rename_pending`` that are
    fully enriched (and no longer waiting for an auto-strip). Returns True
    while such a task is in flight, so the dedup step waits for it."""
    global _auto_rename_task_id

    if not config.get("rename_auto_enabled"):
        return False
    if _in_flight(_auto_rename_task_id):
        return True
    _auto_rename_task_id = None

    con = db.connect()
    try:
        ids = [r["file_id"] for r in con.execute(
            "SELECT p.file_id FROM rename_pending p JOIN files f ON f.id = p.file_id "
            "WHERE f.present = 1 AND f.enrich_status = 'done'"
        ).fetchall()]
    finally:
        con.close()
    if ids and config.get("metadata_auto_strip_enabled"):
        waiting = set(strip.auto_candidate_ids())
        ids = [i for i in ids if i not in waiting]
    if not ids:
        return False

    def run(ctx):
        try:
            return rename_engine.apply_renames(ids, ctx, events.ORIGIN_AUTO)
        finally:
            # Also on failure/cancel: a file that fails here would otherwise
            # re-trigger the task on every idle cycle.
            c = db.connect()
            try:
                for i in range(0, len(ids), 500):
                    chunk = ids[i:i + 500]
                    c.execute(
                        f"DELETE FROM rename_pending WHERE file_id IN ({','.join('?' * len(chunk))})",
                        chunk,
                    )
                c.commit()
            finally:
                c.close()

    task_id = runner.create_task("rename", {"count": len(ids), "auto": True})
    runner.enqueue(task_id, run)
    _auto_rename_task_id = task_id
    return True


def _maybe_trigger_dedup() -> None:
    """Enqueue a ``dedup_ingest`` task for the files in ``dedup_pending`` that
    are no longer waiting for enrichment, auto-strip or auto-rename."""
    global _dedup_task_id

    if not config.get("dedup_auto_detect_enabled"):
        return
    if _in_flight(_dedup_task_id):
        return
    _dedup_task_id = None

    con = db.connect()
    try:
        # Missing files are included (the check only drops their links);
        # entries in rename_pending of files that can no longer be renamed
        # (missing, enrichment failed) must not block them.
        ids = [r["file_id"] for r in con.execute(
            "SELECT d.file_id FROM dedup_pending d JOIN files f ON f.id = d.file_id "
            "WHERE NOT (f.present = 1 AND f.enrich_status = 'pending') "
            "AND d.file_id NOT IN ("
            "  SELECT r.file_id FROM rename_pending r JOIN files f2 ON f2.id = r.file_id "
            "  WHERE f2.present = 1 AND f2.enrich_status != 'error')"
        ).fetchall()]
    finally:
        con.close()
    if ids and config.get("metadata_auto_strip_enabled"):
        waiting = set(strip.auto_candidate_ids())
        ids = [i for i in ids if i not in waiting]
    if not ids:
        return

    task_id = runner.create_task("dedup_ingest", {"count": len(ids)})
    runner.enqueue(task_id, lambda ctx: dedup_links.ingest(ids, ctx))
    _dedup_task_id = task_id


def _maybe_trigger_auto_strip() -> bool:
    """Enqueue a ``metadata_strip`` task for whatever is currently eligible,
    if unattended stripping is enabled and no such task is already in flight.
    Returns True while such a task is in flight, so later steps wait for it.

    Called only when this worker has just found no more pending enrichment
    work -- see the module docstring for why that timing (rather than a
    fixed-interval timer) is deliberate. Keeping at most one auto-strip batch
    in flight mirrors the manual "Remove metadata" UI's own eligibility via
    ``strip.auto_candidate_ids()``, which already excludes files that failed
    the integrity check once (retrying them would just repeat the failure).
    """
    global _auto_strip_task_id

    if not config.get("metadata_auto_strip_enabled"):
        return False
    if _in_flight(_auto_strip_task_id):
        return True
    _auto_strip_task_id = None

    ids = strip.auto_candidate_ids()
    if not ids:
        return False
    task_id = runner.create_task("metadata_strip", {"count": len(ids), "auto": True})
    runner.enqueue(task_id, lambda ctx: strip.apply_strip(ids, ctx, events.ORIGIN_AUTO))
    _auto_strip_task_id = task_id
    return True


def _backfill_one(row) -> None:
    """Deep-hash backfill of one video under the enrichment lease, like an
    enrichment step (see ``_process_one``)."""
    if not runner.try_begin_enrich():
        return
    rel = os.path.relpath(row["path"], str(paths.media_root()))
    with _backfill_lock:
        _backfill_files.add(rel)
    try:
        with diag.timed("deep backfill", slow_after=30.0, file_id=row["id"],
                        size=row["size"], path=row["path"]) as info:
            stored = deep_backfill.process(row)
            info["stored"] = stored
        if stored:
            with _backfill_lock:
                _backfill_samples.append((time.time(), row["size"] or 0))
    except Exception:  # noqa: BLE001 - e.g. "database is locked"; retried next round
        log.exception("deep hash backfill failed for file id %s", row["id"])
    finally:
        with _backfill_lock:
            _backfill_files.discard(rel)
        runner.end_enrich()


def _backfill_rate() -> float | None:
    """Recent backfill throughput in bytes/sec (see ``_phase_rate``)."""
    with _backfill_lock:
        samples = list(_backfill_samples)
    if len(samples) < MIN_SAMPLES:
        return None
    window = samples[-1][0] - samples[0][0]
    done_bytes = sum(sz for _, sz in samples[1:])
    return done_bytes / window if window > 0 and done_bytes > 0 else None


def _backfill_status(paused: bool) -> dict:
    """Status block of the deep-hash backfill for ``status()``. The counts
    are only computed while it is switched on (they walk every video row)."""
    if not deep_backfill.enabled():
        return {"enabled": False, "active": False}
    # Batches follow each other with a short claim query in between; a grace
    # period keeps the indicator from flickering off in that gap.
    active = not paused and (_backfilling or time.time() - _backfill_last_end < 5)
    # Never waits: if another request is computing the counts, the previous
    # value (or none yet) is reported instead of queueing behind it.
    prog = deep_backfill.progress()
    rate = _backfill_rate() if active else None
    with _backfill_lock:
        files = sorted(_backfill_files)
    return {
        "enabled": True,
        "active": active,
        "total": prog["total"] if prog else None,
        "done": prog["done"] if prog else None,
        "pending": prog["pending"] if prog else None,
        "current_files": files if active else [],
        "eta_seconds": round(prog["pending_bytes"] / rate) if prog and rate else None,
    }


def _run_deep_backfill(worker_count: int) -> bool:
    """Idle work: backfill one batch of deep-compare hashes (see
    ``maintenance/deep_backfill``). Only runs once the auto chain has nothing
    to enqueue; returns True if it processed anything. A batch is one file per
    thread, so a task or newly found files take over after one file each."""
    global _backfilling, _backfill_last_end
    if not deep_backfill.enabled() or runner.any_task_active():
        return False
    # A follow-up task just enqueued is not "active" until the runner picks it
    # up; starting a batch now would make it wait for the whole batch.
    if any(_in_flight(t) for t in (_auto_strip_task_id, _auto_rename_task_id, _dedup_task_id)):
        return False
    batch = deep_backfill.claim_batch(worker_count)
    if not batch:
        return False
    _backfilling = True
    try:
        if worker_count == 1:
            _backfill_one(batch[0])
        else:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                list(pool.map(_backfill_one, batch))
    finally:
        _backfilling = False
        _backfill_last_end = time.time()
    return True


def _loop() -> None:
    global _current_file
    while not _stop.is_set():
        try:
            # Yield to any running task (scan / action) to avoid file conflicts.
            if runner.any_task_active():
                _current_file = None
                _stop.wait(PAUSE_SLEEP)
                continue

            worker_count = max(1, int(config.get("worker_count")))
            batch = _claim_batch(_batch_size(worker_count))
            if not batch:
                _current_file = None
                _maybe_trigger_followups()
                if _run_deep_backfill(worker_count):
                    continue
                _stop.wait(IDLE_SLEEP)
                continue

            if worker_count == 1:
                for row in batch:
                    if _stop.is_set():
                        return
                    _process_one(row)
            else:
                with ThreadPoolExecutor(max_workers=worker_count) as pool:
                    # Consume the results so an exception escaping a step is
                    # logged by the handler below instead of vanishing.
                    list(pool.map(_process_one, batch))
        except Exception:
            # Per-file failures are already caught in _process_one; this guards
            # the loop itself (e.g. a _claim_batch DB error) so a transient
            # failure pauses enrichment for one cycle instead of permanently
            # killing this daemon thread with nothing to restart it.
            _current_file = None
            log.exception("enrichment loop iteration failed; retrying in %ss", IDLE_SLEEP)
            _stop.wait(IDLE_SLEEP)


def start() -> None:
    """Start the worker thread (idempotent)."""
    global _thread, _auto_strip_task_id, _auto_rename_task_id, _dedup_task_id
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _auto_strip_task_id = None
    _auto_rename_task_id = None
    _dedup_task_id = None
    _thread = threading.Thread(target=_loop, name="enrich-worker", daemon=True)
    _thread.start()


def stop() -> None:
    """Signal the worker to stop and wait briefly for it to finish."""
    _stop.set()
    if _thread:
        _thread.join(timeout=5)


def retry_file(file_id: int) -> str:
    """Re-stat and re-queue a single file for full enrichment from stage 0.

    Used by the "reprocess" action on an enrichment error. A plain reset of
    the *existing* enrich_status would just repeat the same failure for a
    file that was caught mid-write (see ``_claim_batch``'s settle window) --
    this re-reads the file's current stat first, so if it has since finished
    changing, the fresh size/mtime are what get recorded and enriched next,
    same as the reconciliation scan does for any other changed file. A file
    that no longer exists on disk is marked ``present = 0`` instead of being
    re-queued. Returns ``"queued"``, ``"missing"``, or ``"not_found"``.
    """
    con = db.connect()
    try:
        row = con.execute("SELECT path FROM files WHERE id = ?", (file_id,)).fetchone()
        if row is None:
            return "not_found"
        path = row["path"]

        try:
            st = os.stat(path)
        except OSError:
            con.execute("UPDATE files SET present = 0 WHERE id = ?", (file_id,))
            dedup_links.remove_files(con, [file_id])
            con.commit()
            db.bump_files_generation()
            return "missing"

        con.execute(
            "UPDATE files SET type = ?, size = ?, mtime = ?, st_dev = ?, st_ino = ?, "
            "present = 1, enrich_stage = 0, enrich_status = 'pending', "
            "md5 = NULL, phash = NULL, frame_hashes = NULL, frames_b64 = NULL, "
            "edge_hashes = NULL, error = NULL, enriched_at = NULL, last_seen = ? "
            "WHERE id = ?",
            (inventory.classify(os.path.basename(path)), st.st_size, st.st_mtime,
             st.st_dev, st.st_ino, time.time(), file_id),
        )
        db.clear_deep_hashes(con, [file_id])
        con.commit()
        db.bump_files_generation()
        return "queued"
    finally:
        con.close()


def status() -> dict:
    """Aggregate enrichment progress across all present files."""
    con = db.connect()
    row = con.execute(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN enrich_status = 'done' THEN 1 ELSE 0 END) AS done, "
        "SUM(CASE WHEN enrich_status = 'error' THEN 1 ELSE 0 END) AS error, "
        "SUM(CASE WHEN enrich_status = 'pending' THEN 1 ELSE 0 END) AS pending, "
        "SUM(CASE WHEN enrich_status = 'error' THEN 3 ELSE enrich_stage END) AS stage_sum, "
        "SUM(CASE WHEN enrich_status = 'pending' AND enrich_stage = 0 THEN 1 ELSE 0 END) AS ps0, "
        "SUM(CASE WHEN enrich_status = 'pending' AND enrich_stage = 1 THEN 1 ELSE 0 END) AS ps1, "
        "SUM(CASE WHEN enrich_status = 'pending' AND enrich_stage = 2 THEN 1 ELSE 0 END) AS ps2, "
        "SUM(CASE WHEN enrich_status = 'pending' AND enrich_stage = 2 THEN size ELSE 0 END) AS pbytes2 "
        "FROM files WHERE present = 1"
    ).fetchone()
    con.close()

    total = row["total"] or 0
    stage_sum = row["stage_sum"] or 0
    # Each file needs three stages; weight by stage for a smooth progress bar.
    # Errored files are terminal (the worker won't retry them on its own), so
    # they count as fully weighted — otherwise the bar would stall below 100%
    # forever whenever any file fails.
    percent = round(100 * stage_sum / (total * 3), 1) if total else 100.0
    pending = row["pending"] or 0
    paused = runner.any_task_active()

    # Current phase (lowest stage still pending) and remaining files in it.
    frontier_stage: int | None = None
    pending_in_phase = 0
    phase_done = 0
    phase_total = 0
    for s in range(3):
        count = row[f"ps{s}"] or 0
        if count > 0:
            frontier_stage = s
            pending_in_phase = count
            beyond = sum(row[f"ps{ss}"] or 0 for ss in range(s + 1, 3))
            phase_done = beyond + (row["done"] or 0)
            phase_total = phase_done + pending_in_phase
            break

    # Per-phase ETA from that phase's own recent throughput. Stage 2 (MD5) is
    # estimated over remaining bytes; stages 0/1 over remaining file count.
    eta_seconds: float | None = None
    if not paused and frontier_stage is not None:
        rate = _phase_rate(frontier_stage)
        if rate:
            if frontier_stage == 2:
                eta_seconds = round((row["pbytes2"] or 0) / rate)
            else:
                eta_seconds = round(pending_in_phase / rate)

    return {
        "total": total,
        "done": row["done"] or 0,
        "error": row["error"] or 0,
        "pending": pending,
        # Work is three stages per file; the bar (and these counters) are
        # weighted by stage so they advance from the first phase, unlike the
        # file-level `pending` which only drops in the final (MD5) phase.
        "steps_total": total * 3,
        "steps_done": stage_sum,
        "steps_pending": total * 3 - stage_sum,
        "percent": percent,
        "paused": paused,
        "active": pending > 0,
        "current_file": None if paused else _current_file,
        "deep_backfill": _backfill_status(paused),
        "frontier_stage": frontier_stage,
        "phase_done": phase_done if frontier_stage is not None else None,
        "phase_total": phase_total if frontier_stage is not None else None,
        "eta_seconds": eta_seconds,
    }
