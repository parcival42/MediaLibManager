"""Perceptual duplicate detection for images and videos.

Every pass returns the "is a near-duplicate of" pairs it finds; turning them
into groups is left to ``links.compute_groups``. Each pass takes ``targets``:
``None`` compares the whole library against itself (full rebuild), a set of
file ids compares only those files against the whole library (incremental
check of new or changed files). Every file is checked in every pass — there is
no "claimed by a stronger pass" exclusion any more, so a file can have links of
several kinds.

Candidate search per pass:

* **Images** compare a single pHash via a BK-tree (avoids the full O(n^2) cross
  product on large libraries; see ``bktree``).
* **Video 5-frame** compares the five fixed-position frame pHashes, gated by a
  duration tolerance; a duration-sorted list keeps the window lookup cheap.
* **Deep compare** compares the start/end edge blocks (one pHash per second),
  no duration filter — this is what catches re-encoded or trimmed copies whose
  fixed sample positions no longer line up. Candidate pairs come from BK-trees
  over the individual frame hashes; frames shared by many videos (intros,
  blank frames) are dropped first.
"""
import bisect
import json
import sqlite3
from collections import Counter

from .bktree import BKTree, hamming, parse_hash


def _skip(fid: int, other: int, sources: set[int]) -> bool:
    """True if the pair (fid, other) need not be evaluated from fid's side.

    Every source file is evaluated against all candidates; a pair of two
    sources would otherwise be evaluated twice, so only the side with the
    smaller id handles it.
    """
    return other == fid or (other in sources and other < fid)


def find_image_links(
    con: sqlite3.Connection,
    threshold: int,
    grey_cutoff: float,
    targets: set[int] | None,
) -> set[tuple[int, int]]:
    rows = con.execute(
        "SELECT id, phash, mean_saturation FROM files "
        "WHERE present = 1 AND type = 'image' AND phash IS NOT NULL AND phash != ''"
    ).fetchall()

    tree = BKTree()
    items: list[tuple[int, int, float | None]] = []
    sat_map: dict[int, float | None] = {}
    for r in rows:
        h = parse_hash(r["phash"])
        if h is None:
            continue
        items.append((r["id"], h, r["mean_saturation"]))
        sat_map[r["id"]] = r["mean_saturation"]
        tree.add(h, r["id"])

    sources = {fid for fid, _, _ in items} if targets is None else targets
    pairs: set[tuple[int, int]] = set()
    for fid, h, sat in items:
        if fid not in sources:
            continue
        for other in tree.query(h, threshold):
            if _skip(fid, other, sources):
                continue
            # Colour gate: pHash drops colour (it hashes only luminance), so a
            # colour image and its black-and-white version reach distance 0.
            # Mean saturation reliably separates only "colourful" vs "greyscale"
            # — its *magnitude* is low even for colour photos (skin, neutral
            # backgrounds), so we classify each image as greyscale (saturation
            # at/below grey_cutoff) or colour and refuse to link across that
            # boundary, rather than thresholding the difference.
            other_sat = sat_map.get(other)
            if sat is not None and other_sat is not None:
                if (sat <= grey_cutoff) != (other_sat <= grey_cutoff):
                    continue
            pairs.add((min(fid, other), max(fid, other)))
    return pairs


def _frame_matches(a: list[int], b: list[int], threshold: int) -> int:
    """Count position-aligned frame pairs within ``threshold`` Hamming distance."""
    return sum(1 for x, y in zip(a, b) if hamming(x, y) <= threshold)


def find_video_links(
    con: sqlite3.Connection,
    frame_threshold: int,
    min_matches: int,
    duration_tolerance: float,
    targets: set[int] | None,
) -> set[tuple[int, int]]:
    rows = con.execute(
        "SELECT id, duration, frame_hashes FROM files "
        "WHERE present = 1 AND type = 'video' AND frame_hashes IS NOT NULL"
    ).fetchall()

    vids: dict[int, tuple[float | None, list[int]]] = {}
    for r in rows:
        try:
            raw = json.loads(r["frame_hashes"])
        except (TypeError, ValueError):
            continue
        frames = [h for h in (parse_hash(x) for x in raw) if h is not None]
        if frames:
            vids[r["id"]] = (r["duration"], frames)

    # Known durations sorted for the window lookup; videos without a duration
    # have no window prefilter and are compared against everything.
    known = sorted((dur, fid) for fid, (dur, _) in vids.items() if dur is not None)
    known_durs = [d for d, _ in known]
    unknown = [fid for fid, (dur, _) in vids.items() if dur is None]

    sources = set(vids) if targets is None else targets
    pairs: set[tuple[int, int]] = set()
    for fid, (dur, frames) in vids.items():
        if fid not in sources:
            continue
        if dur is None:
            candidates = list(vids)
        else:
            lo = bisect.bisect_left(known_durs, dur - duration_tolerance)
            hi = bisect.bisect_right(known_durs, dur + duration_tolerance)
            candidates = [other for _, other in known[lo:hi]] + unknown
        for other in candidates:
            if _skip(fid, other, sources):
                continue
            if _frame_matches(frames, vids[other][1], frame_threshold) >= min_matches:
                pairs.add((min(fid, other), max(fid, other)))
    return pairs


def _block_matches(a: list[int], b: list[int], threshold: int, min_fraction: float) -> bool:
    """True if at least ``min_fraction`` of block ``a``'s frames find a partner
    within ``threshold`` Hamming distance somewhere in block ``b``."""
    if not a or not b:
        return False
    hits = sum(1 for ha in a if any(hamming(ha, hb) <= threshold for hb in b))
    return hits / len(a) >= min_fraction


# A frame hash shared exactly by more than this many videos (absolute floor /
# fraction of the pass) is a common studio intro/outro or a blank frame; it
# says nothing about two videos being the same and, left in, transitively
# chains unrelated videos into one huge group.
_COMMON_HASH_MIN = 5
_COMMON_HASH_FRACTION = 0.01
# Fewer informative frames than this in a block: too little evidence.
_MIN_BLOCK_FRAMES = 3


def find_deep_links(
    con: sqlite3.Connection,
    threshold: int,
    min_fraction: float,
    targets: set[int] | None,
    check_cancelled=None,
) -> set[tuple[int, int]]:
    rows = con.execute(
        "SELECT id, edge_hashes FROM files "
        "WHERE present = 1 AND type = 'video' AND edge_hashes IS NOT NULL"
    ).fetchall()

    vids: list[tuple[int, list[int], list[int]]] = []
    for r in rows:
        try:
            eh = json.loads(r["edge_hashes"])
        except (TypeError, ValueError):
            continue
        start = [h for h in (parse_hash(x) for x in eh.get("start", [])) if h is not None]
        end = [h for h in (parse_hash(x) for x in eh.get("end", [])) if h is not None]
        if start or end:
            vids.append((r["id"], start, end))

    # Drop uninformative frames (see _COMMON_HASH_*): count in how many
    # videos each exact hash occurs.
    freq: Counter[int] = Counter()
    for _, start, end in vids:
        freq.update(set(start) | set(end))
    common_limit = max(_COMMON_HASH_MIN, int(len(vids) * _COMMON_HASH_FRACTION))

    def informative(block: list[int]) -> list[int]:
        kept = [h for h in block if freq[h] <= common_limit]
        return kept if len(kept) >= _MIN_BLOCK_FRAMES else []

    vids = [(vid, informative(s), informative(e)) for vid, s, e in vids]
    vids = [v for v in vids if v[1] or v[2]]

    # Candidate pairs via BK-trees over the individual frame hashes instead of
    # comparing every pair of videos (O(n^2) block compares took hours on
    # large libraries): only videos sharing at least one near frame in the
    # same block can match at all.
    start_tree, end_tree = BKTree(), BKTree()
    for idx, (_, start, end) in enumerate(vids):
        for h in set(start):
            start_tree.add(h, idx)
        for h in set(end):
            end_tree.add(h, idx)

    sources = {v[0] for v in vids} if targets is None else targets
    pairs: set[tuple[int, int]] = set()
    for i, (id_i, start_i, end_i) in enumerate(vids):
        if check_cancelled and i % 100 == 0:
            check_cancelled()
        if id_i not in sources:
            continue
        candidates: set[int] = set()
        for h in set(start_i):
            candidates.update(start_tree.query(h, threshold))
        for h in set(end_i):
            candidates.update(end_tree.query(h, threshold))
        for j in candidates:
            id_j, start_j, end_j = vids[j]
            if _skip(id_i, id_j, sources):
                continue
            # _block_matches is directional (fraction of the first block's
            # frames); always measure from the lower id so a pair gets the
            # same verdict whichever side it is evaluated from.
            (sa, ea), (sb, eb) = (start_i, end_i), (start_j, end_j)
            if id_j < id_i:
                (sa, ea), (sb, eb) = (sb, eb), (sa, ea)
            if _block_matches(sa, sb, threshold, min_fraction) or \
               _block_matches(ea, eb, threshold, min_fraction):
                pairs.add((min(id_i, id_j), max(id_i, id_j)))
    return pairs
