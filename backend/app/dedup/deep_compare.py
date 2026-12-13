"""Deep video compare: finds the same video across copies that differ by an
intro, a cut-out sequence or a re-encode.

Works on the stage-1 hashes stored per video (``enrich/deep.py``: a pHash
every ~5 s over the whole video) in two stages; the measurements behind the
parameters come from the probe in ``devtools/deep_probe.py``.

**Length filter.** If the longer video of a pair is longer than
``deep_length_min``, the shorter one must be within ``deep_length_tolerance``
of its duration. Pairs of two short videos are not filtered, so a short clip
contained in another short video is found.

**Stage 1, coarse search** (all in memory, no file access). Every hash is
split into four 16-bit bands; two hashes are compared only if one of their
bands is identical (multi-index hashing, instead of comparing every hash with
every other). A hash pair within ``deep_threshold`` votes for the time offset
between the two videos, binned to the hash spacing. A video pair whose best
offsets (each bin scored together with its neighbours) reach the vote floor
becomes a candidate. Different videos produce no or scattered votes; a real
duplicate piles its votes up on one offset (or a few, if a sequence was cut).
Band buckets shared by very many hashes (blank frames, shared intros) carry
no evidence and are skipped, which also keeps the pair count bounded.

**Stage 2, verification** (candidates only, seeks into the files). At
``deep_verify_positions`` positions spread over the shorter video, its frame
is compared with a +-``deep_verify_window`` s window around the voted offset
in the other one; the pair is a duplicate if at least ``deep_min_coverage``
of the positions find a frame within ``deep_verify_threshold``. Positions
inside a cut-out sequence fail by design, hence a coverage below 100%.
"""
import logging
import math
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

import numpy as np

from ..enrich import deep as stage1
from ..enrich.tools import ToolError
from .bktree import hamming

log = logging.getLogger(__name__)

SPACING = stage1.SPACING       # offset bin width = stage-1 hash spacing
VERIFY_FPS = 5                 # frame rate of the stage-2 search window
MIN_VOTES = 3                  # smoothed votes an offset needs to be verified
MIN_VOTES_SHORT = 2            # floor for videos with only a handful of hashes
MAX_OFFSETS = 3                # distinct offsets verified per pair
BANDS = 4                      # 16-bit bands of the 64-bit hash
MAX_BUCKET = 2000              # larger band buckets are skipped (no evidence)
_PAIR_CHUNK = 4_000_000        # hash pairs evaluated per numpy batch
_BIN_BIAS = 1 << 21            # keeps offset bins non-negative inside the key


@dataclass(frozen=True)
class Params:
    threshold: int          # stage 1: Hamming distance of a voting hash pair
    length_min: float       # seconds; above this the length filter applies
    length_tolerance: float
    verify_positions: int
    verify_threshold: int
    verify_window: float    # +- seconds
    min_coverage: float     # fraction of positions that must match
    workers: int


@dataclass(frozen=True)
class _Video:
    id: int
    path: str
    duration: float
    hashes: int             # number of stage-1 hashes


def _popcount(x: np.ndarray) -> np.ndarray:
    if hasattr(np, "bitwise_count"):  # numpy >= 2.0
        return np.bitwise_count(x)
    table = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)
    return table[x.view(np.uint8).reshape(-1, 8)].sum(axis=1)


def length_ok(a: float, b: float, p: Params) -> bool:
    longer, shorter = max(a, b), min(a, b)
    return longer <= p.length_min or shorter >= longer * (1 - p.length_tolerance)


def _load(con) -> tuple[list[_Video], np.ndarray, np.ndarray, np.ndarray]:
    """Videos with stage-1 hashes and the flat hash arrays (hash, video index,
    time in seconds)."""
    rows = con.execute(
        "SELECT f.id, f.path, f.duration, d.data FROM files f "
        "JOIN deep_hash_data d ON d.file_id = f.id "
        "WHERE f.present = 1 AND f.type = 'video' AND f.duration > 0"
    ).fetchall()
    record = np.dtype([("ms", "<u4"), ("h", "<u8")])
    videos: list[_Video] = []
    hs, vs, ts = [], [], []
    for r in rows:
        data = r["data"]
        if not data or len(data) % record.itemsize:
            continue
        arr = np.frombuffer(data, dtype=record)
        idx = len(videos)
        videos.append(_Video(r["id"], r["path"], float(r["duration"]), len(arr)))
        hs.append(arr["h"])
        vs.append(np.full(len(arr), idx, dtype=np.int64))
        ts.append(arr["ms"].astype(np.float64) / 1000.0)
    if not videos:
        empty = np.empty(0)
        return videos, empty.astype(np.uint64), empty.astype(np.int64), empty
    return videos, np.concatenate(hs), np.concatenate(vs), np.concatenate(ts)


def _vote_keys(H, V, T, D, p: Params, check_cancelled) -> np.ndarray:
    """One key per voting hash pair: (video pair, offset bin) packed into an
    int64 -- pair = lower video index * n + higher, bin of t_high - t_low."""
    n_vid = int(V.max()) + 1
    collected: list[np.ndarray] = []

    def evaluate(a: np.ndarray, b: np.ndarray, band: int) -> None:
        keep = V[a] != V[b]
        a, b = a[keep], b[keep]
        x = H[a] ^ H[b]
        keep = _popcount(x) <= p.threshold
        # Count a hash pair only in the lowest band it shares, not once per
        # identical band.
        for lower in range(band):
            keep &= ((x >> np.uint64(16 * lower)) & np.uint64(0xFFFF)) != 0
        a, b = a[keep], b[keep]
        swap = V[a] > V[b]
        a, b = np.where(swap, b, a), np.where(swap, a, b)
        va, vb = V[a], V[b]
        longer = np.maximum(D[va], D[vb])
        shorter = np.minimum(D[va], D[vb])
        keep = (longer <= p.length_min) | (shorter >= longer * (1 - p.length_tolerance))
        a, b, va, vb = a[keep], b[keep], va[keep], vb[keep]
        bins = np.rint((T[b] - T[a]) / SPACING).astype(np.int64) + _BIN_BIAS
        collected.append(((va * n_vid + vb) << 22) | bins)

    for band in range(BANDS):
        check_cancelled()
        key = ((H >> np.uint64(16 * band)) & np.uint64(0xFFFF)).astype(np.int64)
        order = np.argsort(key, kind="stable")
        sk = key[order]
        starts = np.flatnonzero(np.r_[True, sk[1:] != sk[:-1]])
        sizes = np.diff(np.r_[starts, len(sk)])
        for size in np.unique(sizes[(sizes >= 2) & (sizes <= MAX_BUCKET)]):
            size = int(size)
            group_starts = starts[sizes == size]
            iu, ju = np.triu_indices(size, 1)
            per_chunk = max(1, _PAIR_CHUNK // len(iu))
            for c in range(0, len(group_starts), per_chunk):
                check_cancelled()
                gs = group_starts[c:c + per_chunk]
                members = order[gs[:, None] + np.arange(size)]
                evaluate(members[:, iu].ravel(), members[:, ju].ravel(), band)

    return np.concatenate(collected) if collected else np.empty(0, dtype=np.int64)


def pick_offsets(bins: Counter, window: float, min_votes: int) -> list[float]:
    """Distinct offsets worth verifying (as in the probe): each bin is scored
    with its two neighbours, since the votes of one true offset spread over
    adjacent bins; a picked offset suppresses everything the stage-2 window
    already covers, so a further pick is a genuinely different offset (the
    second segment of a cut) rather than a neighbour of the first."""
    smoothed = {o: sum(bins.get(o + k, 0) for k in (-1, 0, 1)) for o in bins}
    radius = (window + SPACING) / SPACING
    picked: list[int] = []
    for o, c in sorted(smoothed.items(), key=lambda x: -x[1]):
        if c < min_votes or len(picked) >= MAX_OFFSETS:
            break
        if all(abs(o - q) > radius for q in picked):
            picked.append(o)
    return [o * SPACING for o in picked]


def _candidates(keys: np.ndarray, videos: list[_Video], p: Params,
                skip: set[tuple[int, int]]) -> list[tuple[int, int, list[float]]]:
    """(video index low, video index high, offsets t_high - t_low) per pair
    worth verifying."""
    if not len(keys):
        return []
    n_vid = len(videos)
    uniq, counts = np.unique(keys, return_counts=True)
    pair_keys = uniq >> 22
    bins = (uniq & ((1 << 22) - 1)) - _BIN_BIAS
    bounds = np.flatnonzero(np.r_[True, pair_keys[1:] != pair_keys[:-1], True])
    out = []
    for s, e in zip(bounds[:-1], bounds[1:]):
        if counts[s:e].sum() < MIN_VOTES_SHORT:
            continue
        pk = int(pair_keys[s])
        ia, ib = divmod(pk, n_vid)
        a, b = videos[ia], videos[ib]
        if (min(a.id, b.id), max(a.id, b.id)) in skip:
            continue
        # Short videos have only a few hashes; a fixed floor would reject them.
        min_votes = min(MIN_VOTES, max(MIN_VOTES_SHORT, min(a.hashes, b.hashes) // 2))
        offsets = pick_offsets(
            Counter(dict(zip(bins[s:e].tolist(), counts[s:e].tolist()))),
            p.verify_window, min_votes,
        )
        if offsets:
            out.append((ia, ib, offsets))
    return out


def _safe_frame(path: str, t: float) -> int | None:
    try:
        return stage1.frame_phash(path, t)
    except ToolError:
        return None


def _safe_window(path: str, start: float, length: float) -> list[tuple[float, int]]:
    try:
        return stage1.window_phashes(path, start, length, VERIFY_FPS)
    except ToolError:
        return []


def verify(a: _Video, b: _Video, offsets: list[float], p: Params,
           cancelled=lambda: False) -> int:
    """Number of matched positions (see the module docstring). ``a`` is the
    shorter video, ``offsets`` are ``t_b - t_a``. Stops as soon as the
    verdict is certain either way."""
    needed = math.ceil(p.min_coverage * p.verify_positions)
    matched = 0
    for i in range(p.verify_positions):
        if matched >= needed or matched + (p.verify_positions - i) < needed or cancelled():
            break
        t = a.duration * (i + 0.5) / p.verify_positions
        ha = _safe_frame(a.path, t)
        if ha is None:
            continue
        for off in offsets:
            tb = t + off
            if tb < -p.verify_window or tb > b.duration + p.verify_window:
                continue
            window = _safe_window(b.path, max(0.0, tb - p.verify_window), 2 * p.verify_window)
            if any(hamming(ha, hb) <= p.verify_threshold for _, hb in window):
                matched += 1
                break
    return matched


def find_deep_links(con, p: Params, skip: set[tuple[int, int]], ctx=None) -> set[tuple[int, int]]:
    """Run both stages over every video with stage-1 hashes. ``skip`` holds
    (low id, high id) pairs that need no verification (already linked
    otherwise)."""
    def log_line(msg: str) -> None:
        log.info(msg)
        if ctx:
            ctx.log(msg)

    def check_cancelled() -> None:
        if ctx:
            ctx.raise_if_cancelled()

    videos, H, V, T = _load(con)
    pending, failed = con.execute(
        "SELECT SUM(h.file_id IS NULL), SUM(h.method = ?) FROM files f "
        "LEFT JOIN deep_hashes h ON h.file_id = f.id "
        "WHERE f.present = 1 AND f.type = 'video'",
        (stage1.METHOD_FAILED,),
    ).fetchone()
    log_line(f"{len(videos)} videos with deep hashes ({len(H)} hashes). Not compared: "
             f"{pending or 0} not computed yet (deep-hash backfill), {failed or 0} failed.")
    log_line("Stage 1: searching candidates…")
    if len(videos) < 2:
        return set()

    D = np.array([v.duration for v in videos], dtype=np.float64)
    keys = _vote_keys(H, V, T, D, p, check_cancelled)
    candidates = _candidates(keys, videos, p, skip)
    del keys
    log_line(f"Stage 1: {len(candidates)} candidate pair(s) to verify.")
    if ctx:
        ctx.progress(10)

    def job(c: tuple[int, int, list[float]]) -> tuple[int, int] | None:
        ia, ib, offsets = c
        a, b = videos[ia], videos[ib]
        # Positions are spread over the shorter video (coverage is measured
        # on it); offsets are t_b - t_a, so they flip with the sides.
        if (b.duration, b.id) < (a.duration, a.id):
            a, b, offsets = b, a, [-o for o in offsets]
        matched = verify(a, b, offsets, p, lambda: bool(ctx and ctx.cancelled))
        if matched >= math.ceil(p.min_coverage * p.verify_positions):
            return (min(a.id, b.id), max(a.id, b.id))
        return None

    pairs: set[tuple[int, int]] = set()
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, p.workers)) as pool:
        futures = [pool.submit(job, c) for c in candidates]
        try:
            for f in as_completed(futures):
                check_cancelled()
                result = f.result()
                if result:
                    pairs.add(result)
                done += 1
                if ctx:
                    ctx.progress(10 + 80 * done / len(candidates))
        except BaseException:
            for f in futures:
                f.cancel()
            raise
    log_line(f"Stage 2: {len(pairs)} of {len(candidates)} candidate pair(s) confirmed.")
    return pairs
