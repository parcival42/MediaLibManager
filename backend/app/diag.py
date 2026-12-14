"""Persistent debug log with step timing and stall detection.

Everything goes to ``<MEDIALIB_DATA>/logs/debug.log`` (rotating), so the record
of what the app did survives a container restart (``docker compose down``
discards ``docker logs``). Not in SQLite on purpose: the database can itself
be what everything waits on.

Building blocks:

* ``timed(event, ...)`` -- context manager around one step. Logs its end with
  duration and outcome (``status=ok`` or the exception), optionally its start.
  While it runs the step is registered as an *open span*, so a step that never
  ends is visible: it appears in every stack dump with its age.
* ``open_span`` / ``close_span`` -- the same, split in two for code that
  decides the log level only at the end (the request middleware).
* A checker thread that only looks at in-memory state (open spans and the
  event loop heartbeat, no system polling). When a span runs past its
  ``stall_after`` or the event loop stops beating, it writes the stack of
  every thread once -- with no CPU load, a hang is a thread *waiting*
  somewhere, and only its stack says where.
* ``iowait_pct()`` -- share of CPU time spent waiting for I/O over the last
  checker interval (``/proc/stat``, host-wide), attached to slow steps and
  stack dumps.

Switched by ``MEDIALIB_DEBUG_LOG``:

* ``off`` (default, also when unset): no log file, no request middleware, no
  checker thread. ``timed`` still tracks spans in memory (cheap) but writes
  nothing.
* ``info``: requests that are slow, fail or change something; tasks;
  long-running subprocesses; slow steps; stall dumps.
* ``debug``: additionally every request, subprocess and enrichment step.
"""
import asyncio
import faulthandler
import itertools
import logging
import os
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_DIR = Path(os.environ.get("MEDIALIB_DATA", "/data")) / "logs"
LOG_FILE = LOG_DIR / "debug.log"
FAULT_FILE = LOG_DIR / "fault.log"
_MAX_BYTES = 20 * 1024 * 1024
_BACKUPS = 5

CHECK_INTERVAL = 2.0     # seconds between checker passes
LOOP_STALL_AFTER = 10.0  # event loop heartbeat older than this counts as blocked
DUMP_MIN_GAP = 60.0      # at most one stack dump per this many seconds

log = logging.getLogger("diag")
# Silent until setup() enables it: with the log switched off nothing passes,
# and the logger never reaches the root (stdout) handlers.
log.propagate = False
log.setLevel(logging.CRITICAL + 1)

_MODE = os.environ.get("MEDIALIB_DEBUG_LOG", "off").strip().lower()
if _MODE in ("1", "true", "yes", "on"):
    _MODE = "info"
if _MODE not in ("info", "debug"):
    _MODE = "off"

_setup_done = False
_fault_file = None


def enabled() -> bool:
    return _MODE != "off"


def setup() -> None:
    """Attach the file handler (idempotent; no-op when switched off). The
    ``diag`` logger writes only to the file (its per-request lines would flood
    ``docker logs``); every other logger's records also land in the file, so
    exceptions logged by background threads appear next to the timeline."""
    global _setup_done, _fault_file
    if _setup_done or not enabled():
        return
    _setup_done = True
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            LOG_FILE, maxBytes=_MAX_BYTES, backupCount=_BACKUPS, encoding="utf-8"
        )
    except OSError:
        logging.getLogger(__name__).exception("debug log unavailable")
        return
    handler.setFormatter(logging.Formatter(
        "%(asctime)s.%(msecs)03d %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    handler.setLevel(logging.DEBUG)
    log.setLevel(logging.DEBUG if _MODE == "debug" else logging.INFO)
    log.addHandler(handler)
    logging.getLogger().addHandler(handler)
    # Fatal crashes (segfault in a C extension, ...) bypass logging entirely.
    try:
        _fault_file = open(FAULT_FILE, "a", encoding="utf-8")
        faulthandler.enable(_fault_file, all_threads=True)
    except OSError:
        pass
    log.info("debug log started pid=%s level=%s", os.getpid(), logging.getLevelName(log.level))


# --- formatting --------------------------------------------------------------

def _fmt(ctx: dict) -> str:
    parts = []
    for k, v in ctx.items():
        if v is None:
            continue
        if isinstance(v, float):
            v = f"{v:.3f}"
        s = str(v)
        if not s or any(c in s for c in ' "='):
            s = '"' + s.replace('"', "'") + '"'
        parts.append(f"{k}={s}")
    return " ".join(parts)


def event(name: str, level: int = logging.INFO, **ctx) -> None:
    """Log a single point-in-time event."""
    if log.isEnabledFor(level):
        log.log(level, "%s %s", name, _fmt(ctx))


# --- spans -------------------------------------------------------------------

_spans: dict[int, dict] = {}
_spans_lock = threading.Lock()
_span_ids = itertools.count(1)


def open_span(name: str, *, stall_after: float | None = None,
              start_level: int | None = None, **ctx) -> int:
    sid = next(_span_ids)
    th = threading.current_thread()
    with _spans_lock:
        _spans[sid] = {
            "name": name, "ctx": ctx, "start": time.monotonic(),
            "thread": th.name, "stall_after": stall_after, "stalled": False,
        }
    level = logging.DEBUG if start_level is None else start_level
    if log.isEnabledFor(level):
        log.log(level, "%s start %s", name, _fmt(ctx))
    return sid


def close_span(sid: int, *, level: int = logging.DEBUG, slow_after: float | None = None,
               status: str = "ok", **extra) -> float:
    """End a span and log it. Returns its duration in seconds. A step slower
    than ``slow_after`` is logged at least at INFO, with the current I/O wait."""
    with _spans_lock:
        span = _spans.pop(sid, None)
    if span is None:
        return 0.0
    dur = time.monotonic() - span["start"]
    ctx = {**span["ctx"], **extra}
    if span["stalled"]:
        level = max(level, logging.WARNING)
    if slow_after is not None and dur >= slow_after:
        level = max(level, logging.INFO)
        ctx["iowait"] = iowait_pct()
    if log.isEnabledFor(level):
        log.log(level, "%s end dur=%.3fs status=%s %s", span["name"], dur, status, _fmt(ctx))
    return dur


@contextmanager
def timed(name: str, *, level: int = logging.DEBUG, start_level: int | None = None,
          slow_after: float | None = None, stall_after: float | None = None, **ctx):
    """Time one step. Yields a dict; keys added to it are logged with the end
    line (e.g. a subprocess's pid and exit code)."""
    extra: dict = {}
    sid = open_span(name, stall_after=stall_after, start_level=start_level, **ctx)
    status = "ok"
    try:
        yield extra
    except BaseException as exc:
        status = f"{type(exc).__name__}: {exc}"[:300]
        raise
    finally:
        close_span(sid, level=level, slow_after=slow_after, status=status, **extra)


def _open_spans_text(now: float) -> list[str]:
    with _spans_lock:
        spans = sorted(_spans.values(), key=lambda s: s["start"])
    return [
        f"  {now - s['start']:8.1f}s  [{s['thread']}] {s['name']} {_fmt(s['ctx'])}"
        for s in spans
    ]


# --- I/O wait ----------------------------------------------------------------

_iowait_prev: tuple[int, int] | None = None
_iowait_last: float | None = None


def _sample_iowait() -> None:
    global _iowait_prev, _iowait_last
    try:
        with open("/proc/stat", encoding="ascii") as f:
            fields = [int(x) for x in f.readline().split()[1:]]
    except (OSError, ValueError):
        return
    total, iowait = sum(fields[:8]), fields[4] if len(fields) > 4 else 0
    if _iowait_prev is not None:
        d_total = total - _iowait_prev[0]
        if d_total > 0:
            _iowait_last = round(100.0 * (iowait - _iowait_prev[1]) / d_total, 1)
    _iowait_prev = (total, iowait)


def iowait_pct() -> float | None:
    return _iowait_last


# --- event loop heartbeat ----------------------------------------------------

_loop_beat: float | None = None
_pool_usage: str | None = None


async def loop_heartbeat() -> None:
    """Runs on the event loop for the app's lifetime. Its timestamp going
    stale means the loop itself is blocked -- then no request is served at
    all, not even a static file. Also records the request thread pool's
    usage, which only the loop can read."""
    global _loop_beat, _pool_usage
    try:
        import anyio.to_thread
        limiter = anyio.to_thread.current_default_thread_limiter()
    except Exception:  # noqa: BLE001 - diagnostics must never break the app
        limiter = None
    while True:
        _loop_beat = time.monotonic()
        if limiter is not None:
            _pool_usage = f"{limiter.borrowed_tokens}/{int(limiter.total_tokens)}"
        await asyncio.sleep(1.0)


def pool_usage() -> str | None:
    """Request thread pool usage ("busy/total") as of the last heartbeat."""
    return _pool_usage


# --- stack dumps -------------------------------------------------------------

_last_dump = 0.0
_dump_lock = threading.Lock()


def dump_stacks(reason: str, force: bool = False) -> bool:
    """Write the stack of every thread plus the open spans. Rate-limited to
    one per ``DUMP_MIN_GAP`` unless ``force``. Returns whether it wrote."""
    global _last_dump
    now = time.monotonic()
    with _dump_lock:
        if not force and now - _last_dump < DUMP_MIN_GAP:
            return False
        _last_dump = now
    names = {t.ident: t.name for t in threading.enumerate()}
    lines = [
        f"STACK DUMP reason=\"{reason}\" iowait={iowait_pct()} pool={pool_usage()} "
        f"threads={len(names)}",
        "open spans (age, thread, step):",
        *_open_spans_text(now),
    ]
    for ident, frame in sys._current_frames().items():
        lines.append(f"--- thread {names.get(ident, ident)}")
        lines.extend(line.rstrip("\n") for line in traceback.format_stack(frame))
    log.warning("\n".join(lines))
    return True


# --- checker thread ----------------------------------------------------------

_checker: threading.Thread | None = None
_loop_blocked_reported = False


def _check_once() -> None:
    global _loop_blocked_reported
    _sample_iowait()
    now = time.monotonic()

    beat = _loop_beat
    if beat is not None:
        lag = now - beat
        if lag > LOOP_STALL_AFTER:
            if not _loop_blocked_reported:
                _loop_blocked_reported = True
                log.warning("event loop blocked for %.1fs", lag)
                dump_stacks(f"event loop blocked {lag:.0f}s", force=True)
        elif _loop_blocked_reported:
            _loop_blocked_reported = False
            log.warning("event loop responsive again")

    stalled = []
    with _spans_lock:
        for s in _spans.values():
            limit = s["stall_after"]
            if limit is not None and not s["stalled"] and now - s["start"] > limit:
                s["stalled"] = True
                stalled.append(s)
    for s in stalled:
        log.warning("STALL %s open for %.1fs (limit %.0fs) %s",
                    s["name"], now - s["start"], s["stall_after"], _fmt(s["ctx"]))
    if stalled:
        dump_stacks(f"stalled: {stalled[0]['name']}")


def _check_loop() -> None:
    while True:
        try:
            _check_once()
        except Exception:  # noqa: BLE001 - keep checking
            log.exception("diagnostics check failed")
        time.sleep(CHECK_INTERVAL)


def start_checker() -> None:
    global _checker
    if not enabled() or (_checker and _checker.is_alive()):
        return
    _checker = threading.Thread(target=_check_loop, name="diag-checker", daemon=True)
    _checker.start()


# --- request middleware ------------------------------------------------------

# Requests that legitimately stay open for a long time (media streams): no
# stall dump for them; their duration is still logged.
_STREAM_SUFFIXES = ("/transcode",)


def _is_stream(path: str) -> bool:
    if not path.startswith("/api/media/"):
        return False
    rest = path[len("/api/media/"):]
    return rest.isdigit() or rest.endswith(_STREAM_SUFFIXES)


REQUEST_STALL_AFTER = 60.0
REQUEST_SLOW_AFTER = 1.0


class RequestLogMiddleware:
    """Pure ASGI middleware (no BaseHTTPMiddleware: that one buffers streaming
    responses). One span per HTTP request: method, path, status, bytes sent,
    request thread pool usage when it arrived, and whether the client went
    away before the response was complete."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = scope.get("method", "")
        info = {"status": None, "bytes": 0, "complete": False}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                info["status"] = message["status"]
            elif message["type"] == "http.response.body":
                info["bytes"] += len(message.get("body", b""))
                if not message.get("more_body", False):
                    info["complete"] = True
            await send(message)

        stream = _is_stream(path)
        sid = open_span(
            "http", stall_after=None if stream else REQUEST_STALL_AFTER,
            method=method, path=path, pool=pool_usage(),
        )
        outcome = "ok"
        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException as exc:
            outcome = f"{type(exc).__name__}: {exc}"[:300]
            raise
        finally:
            status = info["status"]
            if outcome == "ok" and not info["complete"]:
                outcome = "incomplete"
            changes = method not in ("GET", "HEAD", "OPTIONS")
            failed = outcome != "ok" or status is None or status >= 400
            with _spans_lock:
                span = _spans.get(sid)
                dur = time.monotonic() - span["start"] if span else 0.0
            level = logging.INFO if (changes or failed or dur >= REQUEST_SLOW_AFTER) else logging.DEBUG
            close_span(sid, level=level, slow_after=REQUEST_SLOW_AFTER, status=outcome,
                       code=status, bytes=info["bytes"])
