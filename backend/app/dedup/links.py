"""Persistent duplicate links and the groups derived from them.

``duplicate_links`` is the source of truth of duplicate detection: one row per
pair of files and kind of evidence (``exact`` / ``visual`` / ``video`` /
``deep``). Links are kept until one of their files is checked again, deleted,
or goes missing, so duplicates are known without a search run.

Detection runs in two independent modes, each owning its own link kinds:

* **Standard** (``find_links``): exact, visual and video (5-frame) links.
* **Deep** (``find_deep``): the deep video compare, ``deep`` links only. It is
  expensive and runs only when started by hand.

* **Incremental check** (``ingest``): the given files lose their standard
  links and are compared against the whole library in the standard passes;
  the links found are stored. Their deep links stay: files reach this check
  also after a metadata strip or after coming back, where the picture is
  unchanged, and files with changed content already lost all their links via
  ``remove_files``. Runs as a task at the end of the auto chain
  (scan -> enrichment -> strip -> rename -> dedup, see ``enrich.worker``).
* **Library scans** (``rebuild.rebuild`` / ``rebuild.rebuild_deep``): recompute
  the links of one mode for the whole library and leave the other mode's
  links as they are.
* **Removal** (``remove_files``): drops the links of files that went missing or
  changed. Deleting a ``files`` row removes its links via ON DELETE CASCADE.

Links are stored regardless of ``dedup_ignores``; ignored pairs are skipped
only when groups are derived, so un-ignoring takes effect without a rebuild.
Two files with the same MD5 never get a similarity link: they already share an
exact link, and a similarity link would show every exact group a second time.

``duplicate_groups`` / ``duplicate_members`` are a cache of the derived groups,
read by the list endpoint and the delete guard (``derive_groups``). Groups are
the connected components per kind; similarity groups keep one representative
(lowest id) per MD5, the identical copies being shown in the exact group.
Groups the user ignored are kept in the cache as they are (greyed out in the
UI, can be un-ignored) until fewer than two of their files are present.
"""
import time

from .. import config, db
from .bktree import DSU
from . import deep_compare, exact, visual

SIMILAR_KINDS = ("visual", "video", "deep")

_CHUNK = 500


def _chunks(ids: list[int]):
    for i in range(0, len(ids), _CHUNK):
        yield ids[i:i + _CHUNK]


def _same_content_check(con):
    """Predicate: do two files share the same MD5 (then an exact link already
    covers them and no similarity link is stored)."""
    md5_of = {
        r["id"]: r["md5"]
        for r in con.execute(
            "SELECT id, md5 FROM files WHERE present = 1 AND md5 IS NOT NULL AND md5 != ''"
        ).fetchall()
    }

    def same_content(a: int, b: int) -> bool:
        ma = md5_of.get(a)
        return ma is not None and ma == md5_of.get(b)

    return same_content


def find_links(con, targets: set[int] | None, ctx=None) -> set[tuple[int, int, str]]:
    """Run the standard passes (exact, visual, video); ``targets=None``
    compares the whole library."""
    threshold = int(config.get("phash_threshold"))
    grey_cutoff = float(config.get("color_threshold"))
    frame_threshold = int(config.get("video_frame_threshold"))
    min_matches = int(config.get("video_min_matches"))
    duration_tolerance = float(config.get("duration_tolerance"))

    def log(msg: str) -> None:
        if ctx:
            ctx.log(msg)

    def step(pct: float) -> None:
        if ctx:
            ctx.progress(pct)
            ctx.raise_if_cancelled()

    same_content = _same_content_check(con)
    found: set[tuple[int, int, str]] = set()

    log("Finding exact (MD5) duplicates…")
    found.update((a, b, "exact") for a, b in exact.find_exact_links(con, targets))
    step(30)

    log("Finding visually similar images…")
    for a, b in visual.find_image_links(con, threshold, grey_cutoff, targets):
        if not same_content(a, b):
            found.add((a, b, "visual"))
    step(60)

    log("Finding similar videos (5-frame)…")
    for a, b in visual.find_video_links(
        con, frame_threshold, min_matches, duration_tolerance, targets
    ):
        if not same_content(a, b):
            found.add((a, b, "video"))
    step(90)
    return found


def deep_params() -> deep_compare.Params:
    return deep_compare.Params(
        threshold=int(config.get("deep_threshold")),
        length_min=float(config.get("deep_length_min")),
        length_tolerance=float(config.get("deep_length_tolerance")),
        verify_positions=int(config.get("deep_verify_positions")),
        verify_threshold=int(config.get("deep_verify_threshold")),
        verify_window=float(config.get("deep_verify_window")),
        min_coverage=float(config.get("deep_min_coverage")),
        workers=int(config.get("worker_count")),
    )


def find_deep(con, ctx=None) -> set[tuple[int, int, str]]:
    """Run the deep video compare over the whole library. Pairs the standard
    passes already linked as identical or as 5-frame video duplicates are not
    verified again, so no pair shows up in a deep group as well."""
    if ctx:
        ctx.log("Finding similar videos (deep compare)…")
    same_content = _same_content_check(con)
    skip = {
        (r["file_a"], r["file_b"])
        for r in con.execute(
            "SELECT file_a, file_b FROM duplicate_links WHERE kind IN ('exact', 'video')"
        ).fetchall()
    }
    found = {
        (a, b, "deep")
        for a, b in deep_compare.find_deep_links(con, deep_params(), skip, ctx)
        if not same_content(a, b)
    }
    if ctx:
        ctx.progress(90)
    return found


def _delete_links_of(con, file_ids: list[int], keep_deep: bool = False) -> None:
    kind_sql = " AND kind != 'deep'" if keep_deep else ""
    for chunk in _chunks(file_ids):
        ph = ",".join("?" * len(chunk))
        con.execute(
            f"DELETE FROM duplicate_links WHERE (file_a IN ({ph}) OR file_b IN ({ph})){kind_sql}",
            chunk + chunk,
        )


def store_links(con, found: set[tuple[int, int, str]]) -> None:
    con.executemany(
        "INSERT OR IGNORE INTO duplicate_links(file_a, file_b, kind) VALUES(?, ?, ?)",
        sorted(found),
    )


def _exact_kind(types: set[str]) -> str:
    if types == {"image"}:
        return "exact_image"
    if types == {"video"}:
        return "exact_video"
    return "exact_other"


def compute_groups(con, directory: str | None = None) -> list[tuple[str, list[int]]]:
    """Derive the (non-ignored) duplicate groups from the stored links.

    With ``directory`` only links whose two files both lie under it are
    used, so the result contains nothing from outside that directory —
    filtering already-derived groups by member instead would keep two files
    that are only connected through a third one outside of it.
    """
    where = "present = 1"
    params: list = []
    if directory:
        scope_sql, scope_params = db.under_dir(directory)
        where += " AND " + scope_sql
        params += scope_params
    info = {
        r["id"]: (r["md5"] or None, r["type"])
        for r in con.execute(f"SELECT id, md5, type FROM files WHERE {where}", params).fetchall()
    }
    ignored = {
        (r["file_id_a"], r["file_id_b"])
        for r in con.execute("SELECT file_id_a, file_id_b FROM dedup_ignores").fetchall()
    }

    dsus: dict[str, DSU] = {}
    for r in con.execute("SELECT file_a, file_b, kind FROM duplicate_links").fetchall():
        a, b = r["file_a"], r["file_b"]
        if a not in info or b not in info or (a, b) in ignored:
            continue
        dsus.setdefault(r["kind"], DSU()).union(a, b)

    groups: list[tuple[str, list[int]]] = []
    if "exact" in dsus:
        for members in dsus["exact"].groups(min_size=2):
            groups.append((_exact_kind({info[m][1] for m in members}), members))
    for kind in SIMILAR_KINDS:
        if kind not in dsus:
            continue
        for members in dsus[kind].groups(min_size=2):
            # One representative per MD5 (members are sorted, so the first
            # seen is the lowest id); the identical copies are in the exact
            # group already.
            seen: set[str] = set()
            reduced: list[int] = []
            for m in members:
                md5 = info[m][0]
                if md5 is not None:
                    if md5 in seen:
                        continue
                    seen.add(md5)
                reduced.append(m)
            if len(reduced) >= 2:
                groups.append((kind, reduced))
    return groups


def derive_groups(con) -> None:
    """Refresh the cached groups from the links. Ignored groups stay as they
    are (only pruned once fewer than two of their files are present).
    The caller commits."""
    groups = compute_groups(con)
    con.execute("DELETE FROM duplicate_groups WHERE ignored = 0")
    con.execute(
        "DELETE FROM duplicate_groups WHERE id IN ("
        "  SELECT g.id FROM duplicate_groups g "
        "  LEFT JOIN duplicate_members m ON m.group_id = g.id "
        "  LEFT JOIN files f ON f.id = m.file_id AND f.present = 1 "
        "  GROUP BY g.id HAVING COUNT(f.id) < 2)"
    )
    now = time.time()
    for kind, members in groups:
        cur = con.execute(
            "INSERT INTO duplicate_groups(kind, created_at) VALUES(?, ?)", (kind, now)
        )
        con.executemany(
            "INSERT INTO duplicate_members(group_id, file_id) VALUES(?, ?)",
            [(cur.lastrowid, fid) for fid in members],
        )


def remove_files(con, file_ids: list[int]) -> None:
    """Drop the links of files that went missing or changed, and refresh the
    groups. The caller commits."""
    if not file_ids:
        return
    _delete_links_of(con, file_ids)
    derive_groups(con)


def ingest(file_ids: list[int], ctx) -> dict:
    """Check the given files against the whole library (standard passes) and
    store the result; their deep links are kept (see the module docstring).

    Files no longer present or not (yet) fully enriched only lose their
    links, deep ones included. The files are removed from ``dedup_pending``
    even if the check fails, so a persistent error does not re-trigger the
    task forever; a library scan covers them then.
    """
    con = db.connect()
    try:
        try:
            targets: set[int] = set()
            for chunk in _chunks(file_ids):
                ph = ",".join("?" * len(chunk))
                targets.update(
                    r["id"] for r in con.execute(
                        f"SELECT id FROM files WHERE id IN ({ph}) "
                        "AND present = 1 AND enrich_status = 'done'",
                        chunk,
                    ).fetchall()
                )
            ctx.log(f"Checking {len(targets)} file(s) against the library…")
            found = find_links(con, targets, ctx) if targets else set()
            _delete_links_of(con, sorted(targets), keep_deep=True)
            _delete_links_of(con, [i for i in file_ids if i not in targets])
            store_links(con, found)
            derive_groups(con)
        finally:
            for chunk in _chunks(file_ids):
                ph = ",".join("?" * len(chunk))
                con.execute(f"DELETE FROM dedup_pending WHERE file_id IN ({ph})", chunk)
            con.commit()
    finally:
        con.close()
    ctx.log(f"Done: {len(found)} link(s) found.")
    return {"checked": len(targets), "links": len(found)}
