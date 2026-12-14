"""Deep-compare stage-1 hashes: a pHash every few seconds over the whole video.

The coarse candidate search of the deep pass (``dedup/visual.py``) matches
these hash lists between videos and votes on the time offset between them;
the exact verification then seeks into the candidates only. See the probe in
``devtools/deep_probe.py`` for the measurements behind the constants.

Sampling, by video length:

* under ``SHORT_VIDEO`` seconds: one frame per second (too few keyframes),
* otherwise every keyframe (``-skip_frame nokey``, cheap to decode), thinned
  to at least ``SPACING`` seconds apart -- a fixed spacing, never relative to
  the length, so hash density is comparable between a clip and a full video,
* if keyframes are sparser than one per ``SPARSE_KF_SECONDS``: one seek per
  ``SPACING`` seconds instead.

Frames are scaled to 64x64 greyscale by ffmpeg before hashing (pHash reduces
to 32x32 luminance anyway) and piped as raw bytes, so every frame has a fixed
size. Stage 2 must hash its frames through ``frame_phash`` / the same filter
chain so both stages stay comparable.

Storage: one row per video in ``deep_hashes`` (method) and, unless the
extraction failed, ``deep_hash_data`` (blob), packed as little-endian
``(uint32 milliseconds, uint64 hash)`` pairs (``pack``/``unpack``).
"""
import logging
import re
import struct
import subprocess
import time

import imagehash
from PIL import Image

from .. import diag
from .tools import ToolError

log = logging.getLogger(__name__)

SPACING = 5.0            # minimum seconds between two kept hashes
SHORT_VIDEO = 60.0       # below this, sample densely (1 frame per second)
SPARSE_KF_SECONDS = 15.0  # fewer keyframes than one per this -> seek fallback

FRAME_SIDE = 64
FRAME_BYTES = FRAME_SIDE * FRAME_SIDE  # one greyscale byte per pixel
HASH_FILTER = f"scale={FRAME_SIDE}:{FRAME_SIDE},format=gray"

# The keyframe pass demuxes the whole file, so its runtime scales with the file
# size; the floor is a conservative read rate for a busy HDD array.
_MIN_THROUGHPUT = 15 * 1024 * 1024  # bytes/sec
_TIMEOUT_BASE = 300
_SEEK_TIMEOUT = 60

METHOD_DENSE = "dense"
METHOD_KEYFRAMES = "keyframes"
METHOD_SEEK = "seek"
METHOD_FAILED = "failed"  # stored so the backfill does not retry it forever

_PTS_RE = re.compile(r"pts_time:\s*(-?[0-9.]+)")
_RECORD = struct.Struct("<IQ")

Frames = list[tuple[float, int]]  # (seconds from start, 64-bit pHash)


def pack(frames: Frames) -> bytes:
    return b"".join(
        _RECORD.pack(max(0, int(round(t * 1000))), h) for t, h in frames
    )


def unpack(data: bytes) -> Frames:
    return [(ms / 1000.0, h) for ms, h in _RECORD.iter_unpack(data)]


def _timeout(size: int | None) -> int:
    return _TIMEOUT_BASE + int((size or 0) / _MIN_THROUGHPUT)


def _input_of(cmd: list[str]) -> str | None:
    """The file after ``-i`` (for the debug log)."""
    try:
        return cmd[cmd.index("-i") + 1]
    except (ValueError, IndexError):
        return None


def _ffmpeg(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    cmd = ["ffmpeg", "-hide_banner", "-nostats", *args]
    try:
        with diag.timed("subprocess", slow_after=10.0, tool="ffmpeg", purpose="deep",
                        target=_input_of(cmd), timeout=timeout) as info:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
            info["rc"] = proc.returncode
    except FileNotFoundError:
        raise ToolError("ffmpeg not found")
    except subprocess.TimeoutExpired:
        raise ToolError("ffmpeg timed out")
    if proc.returncode != 0:
        # The keyframe pass logs one showinfo line per frame; the cause is in
        # the last other lines (often followed by a bare "Conversion failed!").
        err = [
            line.strip() for line in proc.stderr.decode("utf-8", "replace").splitlines()
            if line.strip() and "showinfo" not in line
        ]
        detail = " | ".join(err[-3:]) if err else f"exit code {proc.returncode}"
        raise ToolError(f"ffmpeg failed: {detail}")
    return proc


def _hash_raw(frame: bytes) -> int:
    img = Image.frombytes("L", (FRAME_SIDE, FRAME_SIDE), frame)
    return int(str(imagehash.phash(img)), 16)


def _split_raw(data: bytes) -> list[bytes]:
    return [data[i:i + FRAME_BYTES] for i in range(0, len(data) - FRAME_BYTES + 1, FRAME_BYTES)]


def window_phashes(path: str, start: float, length: float, fps: float,
                   timeout: int = _SEEK_TIMEOUT) -> Frames:
    """pHash ``fps`` frames per second over ``length`` seconds from ``start``."""
    proc = _ffmpeg(
        ["-v", "error", "-ss", f"{max(0.0, start):.3f}", "-i", path,
         "-t", f"{length:.3f}", "-map", "0:v:0",
         "-vf", f"fps={fps},{HASH_FILTER}", "-f", "rawvideo", "-"],
        timeout,
    )
    return [(start + i / fps, _hash_raw(f)) for i, f in enumerate(_split_raw(proc.stdout))]


def frame_phash(path: str, t: float) -> int | None:
    """pHash of the frame at ``t`` seconds (seek before input, fast)."""
    proc = _ffmpeg(
        ["-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", path, "-map", "0:v:0",
         "-frames:v", "1", "-vf", HASH_FILTER, "-f", "rawvideo", "-"],
        _SEEK_TIMEOUT,
    )
    frames = _split_raw(proc.stdout)
    return _hash_raw(frames[0]) if frames else None


def _keyframes(path: str, timeout: int) -> list[tuple[float, bytes]]:
    """Every keyframe as raw 64x64 greyscale, with its time relative to the first."""
    proc = _ffmpeg(
        ["-loglevel", "info", "-skip_frame", "nokey", "-i", path, "-map", "0:v:0",
         "-vf", f"{HASH_FILTER},showinfo", "-fps_mode", "passthrough",
         "-f", "rawvideo", "-"],
        timeout,
    )
    times = []
    for line in proc.stderr.decode("utf-8", "replace").splitlines():
        if "showinfo" in line:
            m = _PTS_RE.search(line)
            if m:
                times.append(float(m.group(1)))
    frames = _split_raw(proc.stdout)
    n = min(len(times), len(frames))
    if not n:
        return []
    t0 = times[0]
    return [(times[i] - t0, frames[i]) for i in range(n)]


def _thin(frames: list[tuple[float, bytes]], spacing: float) -> list[tuple[float, bytes]]:
    kept: list[tuple[float, bytes]] = []
    for t, f in frames:
        if not kept or t - kept[-1][0] >= spacing:
            kept.append((t, f))
    return kept


def extract(path: str, duration: float | None, size: int | None) -> tuple[str, Frames]:
    """Compute the stage-1 hash list of a video. Returns ``(method, frames)``.

    Raises ``ToolError`` if ffmpeg fails; the caller decides how to record it.
    """
    if duration is not None and 0 < duration < SHORT_VIDEO:
        return METHOD_DENSE, window_phashes(path, 0.0, duration, 1, _timeout(size))

    kept = _thin(_keyframes(path, _timeout(size)), SPACING)
    if duration is None or len(kept) >= duration / SPARSE_KF_SECONDS:
        return METHOD_KEYFRAMES, [(t, _hash_raw(f)) for t, f in kept]

    frames: Frames = []
    t = 0.0
    while t < duration:
        h = frame_phash(path, t)
        if h is not None:
            frames.append((t, h))
        t += SPACING
    return METHOD_SEEK, frames


def compute(path: str, duration: float | None, size: int | None) -> tuple[str, bytes, str | None]:
    """``(method, packed data, error)`` for a deep_hashes row. A failure is
    returned as ``failed`` with ffmpeg's message rather than raised: it must
    not cost the file its MD5, and the stored row keeps the backfill from
    retrying it endlessly (the maintenance panel can reset it)."""
    try:
        method, frames = extract(path, duration, size)
        return method, pack(frames), None
    except ToolError as exc:
        log.warning("deep hash extraction failed for %s: %s", path, exc)
        return METHOD_FAILED, b"", str(exc)


def store(con, file_id: int, method: str, data: bytes, error: str | None = None) -> None:
    con.execute(
        "INSERT OR REPLACE INTO deep_hashes(file_id, method, computed_at, error) "
        "VALUES(?, ?, ?, ?)",
        (file_id, method, time.time(), error),
    )
    store_data(con, file_id, data)


def store_data(con, file_id: int, data: bytes) -> None:
    """The blob half of ``store``; a failed extraction has no data row."""
    if data:
        con.execute(
            "INSERT OR REPLACE INTO deep_hash_data(file_id, data) VALUES(?, ?)", (file_id, data)
        )
    else:
        con.execute("DELETE FROM deep_hash_data WHERE file_id = ?", (file_id,))
