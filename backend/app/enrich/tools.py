"""Thin wrappers around the external media tools and hashing.

Each helper raises ``ToolError`` with a readable message when a tool is missing
or fails, so the worker can record it on the file row and move on. The tools
(``ffprobe``/``ffmpeg``/``exiftool``) ship in the Docker runtime image.
"""
import hashlib
import json
import os
import subprocess
from io import BytesIO

from PIL import Image

from .. import diag

# Per-call timeout for the external tools (seconds). Frame extraction on a large
# file with a slow seek is the worst case, so this is generous.
PROBE_TIMEOUT = 60
FRAME_TIMEOUT = 120

# exiftool strips Title/Comment "in place" by writing a whole new file and
# swapping it in (see strip_title_comment) -- unlike the read-only calls
# above, its cost scales with the file's *size*, not just seek/decode time.
# A flat PROBE_TIMEOUT-sized budget is fine for a small clip but times out on
# a large 4K file well before exiftool actually gets stuck. Floor is a
# conservative throughput for the media share; STRIP_TIMEOUT_BASE covers
# process startup plus the ffprobe integrity re-check that follows in the
# same task.
STRIP_MIN_THROUGHPUT = 60 * 1024 * 1024  # bytes/sec
STRIP_TIMEOUT_BASE = 60


def strip_timeout(size: int | None) -> int:
    if not size:
        return STRIP_TIMEOUT_BASE + 600
    return STRIP_TIMEOUT_BASE + int(size / STRIP_MIN_THROUGHPUT)

# Frame sample positions (fraction of duration) for video pHashes, matching the
# scheme reused by the dedup and metadata-integrity logic. Fixed on purpose:
# changing the count or positions would invalidate the whole library's stored
# frame hashes and force a full re-enrichment.
FRAME_POSITIONS = (0.1, 0.3, 0.5, 0.7, 0.9)


class ToolError(RuntimeError):
    """An external tool was unavailable or returned an error."""


def _run(cmd: list[str], timeout: int, binary: bool = False,
         ok_codes: tuple[int, ...] = (0,)) -> bytes | str:
    try:
        with diag.timed("subprocess", slow_after=10.0, tool=cmd[0], target=cmd[-1],
                        nargs=len(cmd), timeout=timeout) as info:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            info["rc"] = proc.returncode
    except FileNotFoundError:
        raise ToolError(f"{cmd[0]} not found")
    except subprocess.TimeoutExpired:
        raise ToolError(f"{cmd[0]} timed out")
    except OSError as exc:  # e.g. E2BIG for an overly long argument list
        raise ToolError(f"{cmd[0]} could not be started: {exc}")
    if proc.returncode not in ok_codes:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ToolError(f"{cmd[0]} failed: {err[-1] if err else proc.returncode}")
    return proc.stdout if binary else proc.stdout.decode("utf-8", "replace")


def ffprobe(path: str) -> dict:
    """Return the parsed ``-show_format -show_streams`` JSON for a media file."""
    out = _run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_format", "-show_streams", path],
        PROBE_TIMEOUT,
    )
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise ToolError("ffprobe returned no parseable output")


def extract_frame(path: str, timestamp: float) -> Image.Image:
    """Decode a single frame at ``timestamp`` seconds into a PIL image.

    Seeking before ``-i`` keeps this fast even on long files.
    """
    raw = _run(
        ["ffmpeg", "-v", "quiet", "-ss", f"{timestamp:.3f}", "-i", path,
         "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
        FRAME_TIMEOUT,
        binary=True,
    )
    if not raw:
        raise ToolError("ffmpeg produced no frame")
    return Image.open(BytesIO(raw)).convert("RGB")


def has_title_or_comment(path: str) -> bool:
    """True if the file carries a non-empty Title or Comment tag (exiftool)."""
    out = _run(["exiftool", "-s3", "-Title", "-Comment", path], PROBE_TIMEOUT)
    return bool(out.strip())


# The two tags the strip feature removes -- the only ones we ever read for
# display, so what's shown is exactly what will be removed. Order is fixed.
_DISPLAY_TAGS = ("Title", "Comment")


_READ_CHUNK = 200  # paths per exiftool call in read_title_comment


def read_title_comment(paths: list[str]) -> dict[str, list[dict]]:
    """Read the Title/Comment values for many files in one exiftool process.

    Returns ``{path: [{"name", "value"}, ...]}`` keyed by the exact path passed
    in (matched via exiftool's echoed ``SourceFile``, so a file exiftool skips
    can't misalign the rest), listing only the tags actually present and
    non-empty. A single ``-j`` (JSON) call over the whole batch keeps this cheap
    even for long candidate lists; ``-j`` also disambiguates which value belongs
    to which tag, which the plain ``-s3`` form cannot.
    """
    if not paths:
        return {}
    # Chunked: one call for thousands of paths would exceed the argument
    # length limit (E2BIG) and share a single timeout. Exit code 1 only means
    # some file in the chunk failed; the JSON for the others is still valid.
    records: list[dict] = []
    for i in range(0, len(paths), _READ_CHUNK):
        chunk = paths[i:i + _READ_CHUNK]
        out = _run(["exiftool", "-j", "-Title", "-Comment", *chunk], PROBE_TIMEOUT, ok_codes=(0, 1))
        if not out.strip():
            continue
        try:
            records.extend(json.loads(out))
        except json.JSONDecodeError:
            raise ToolError("exiftool returned no parseable output")

    result: dict[str, list[dict]] = {}
    for rec in records:
        source = rec.get("SourceFile")
        if not source:
            continue
        fields = []
        for tag in _DISPLAY_TAGS:
            value = rec.get(tag)
            if value is not None and str(value).strip():
                fields.append({"name": tag, "value": str(value)})
        if fields:
            result[source] = fields
    return result


def strip_title_comment(path: str, size: int | None = None) -> str:
    """Remove the Title/Comment tags via exiftool, in place.

    Deliberately omits ``-overwrite_original``: exiftool then leaves its own
    backup copy at ``<path>_original`` (same directory, same filesystem)
    before modifying ``path``, so the caller can verify integrity and decide
    whether to discard or restore from it. Returns the backup path.

    ``size`` (the file's byte size, when known) sizes the timeout -- see
    ``strip_timeout``, since this rewrites the whole file rather than just
    reading it.
    """
    backup = f"{path}_original"
    if os.path.exists(backup):
        # Left over from an earlier run that crashed mid-verification: it may
        # be the only intact copy, so never delete it automatically.
        raise ToolError(f"backup {os.path.basename(backup)} already exists; "
                        "check it and remove or restore it manually")
    _run(
        ["exiftool", "-P", "-m", "-api", "LargeFileSupport=1", "-Title=", "-Comment=", path],
        strip_timeout(size),
    )
    return backup


def md5sum(path: str, chunk: int = 1024 * 1024) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()
