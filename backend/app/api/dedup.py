"""Duplicate endpoints — list derived groups, trigger a rebuild, delete files.

Listing reads the cached ``duplicate_groups`` / ``duplicate_members`` tables
(derived from ``duplicate_links``, see ``dedup.links``) -- or, with a
directory filter, derives the groups of that directory from the links on the
fly -- and enriches each group for display: it picks the best copy to keep,
and computes the per-member comparison info (pHash distance for images, the
per-frame match strip for videos) against that kept reference on the fly — so
none of that transient comparison data has to be persisted. Rebuild and delete
are file/heavy actions and go through the serial task queue.
"""
import json
import os

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from .. import auth, config, db, paths
from ..dedup import delete as dedup_delete
from ..dedup import links as dedup_links
from ..dedup import rebuild as dedup_rebuild
from ..dedup.bktree import DSU, hamming, parse_hash
from ..tasks import runner

router = APIRouter(prefix="/api")

# The thumbnail JPEG itself is not selected here — it is served by URL
# (/api/media/{id}/thumb) and only a presence flag travels in the list payload.
MEMBER_COLUMNS = ("id, path, type, size, width, height, duration, codec, mtime, "
                  "enrich_status, (thumbnail_b64 IS NOT NULL) AS has_thumb, "
                  "phash, mean_saturation, frame_hashes, "
                  "CASE WHEN json_valid(frames_b64) THEN json_array_length(frames_b64) "
                  "ELSE 0 END AS frame_count")

# Strongest-evidence-first — matches the detection pass order in dedup/rebuild.py.
KIND_ORDER = ["exact_image", "exact_video", "exact_other", "visual", "video", "deep"]


def _keep_rank(m: dict) -> tuple:
    """Sort key: best copy first — highest resolution, then largest, then oldest."""
    pixels = (m.get("width") or 0) * (m.get("height") or 0)
    return (-pixels, -(m.get("size") or 0), m.get("mtime") or 0)


def _parse_frames(value) -> list[int | None]:
    try:
        return [parse_hash(x) for x in json.loads(value)] if value else []
    except (TypeError, ValueError):
        return []


def _enrich_group(g: dict, members: list[dict], frame_threshold: int) -> dict:
    ordered = sorted(members, key=_keep_rank)
    reference = ordered[0] if ordered else None
    kind = g["kind"]

    ref_phash = parse_hash(reference["phash"]) if reference else None
    ref_frames = _parse_frames(reference["frame_hashes"]) if reference else []

    out_members = []
    for m in ordered:
        item = {
            "id": m["id"],
            "path": m["path"],
            "filename": os.path.basename(m["path"]),
            "type": m["type"],
            "size": m["size"],
            "width": m["width"],
            "height": m["height"],
            "duration": m["duration"],
            "codec": m["codec"],
            "has_thumb": bool(m["has_thumb"]),
            "mean_saturation": m["mean_saturation"],
            "is_keep": reference is not None and m["id"] == reference["id"],
        }

        if m["type"] == "video":
            # Frames themselves are served by /api/media/{id}/frame/{n}.
            item["frame_count"] = m["frame_count"] or 0

        if kind == "visual" and ref_phash is not None and not item["is_keep"]:
            mh = parse_hash(m["phash"])
            item["phash_distance"] = hamming(mh, ref_phash) if mh is not None else None

        if kind == "video" and ref_frames and not item["is_keep"]:
            mf = _parse_frames(m["frame_hashes"])
            distances: list[int | None] = []
            for a, b in zip(ref_frames, mf):
                distances.append(hamming(a, b) if (a is not None and b is not None) else None)
            item["frame_distances"] = distances
            item["frame_matches"] = [d is not None and d <= frame_threshold for d in distances]
            item["match_count"] = sum(1 for ok in item["frame_matches"] if ok)

        out_members.append(item)

    sizes = [m["size"] or 0 for m in ordered]
    keep_size = (reference["size"] or 0) if reference else 0
    reclaimable = sum(sizes) - keep_size
    return {"id": g["id"], "kind": kind, "ignored": bool(g["ignored"]), "members": out_members, "reclaimable": reclaimable}


def _cached_groups(con, kind: str | None) -> tuple[list[dict], dict[int, list[dict]]]:
    """Groups of the whole library, read from the derived-group cache."""
    where = ""
    params: list = []
    if kind:
        where = " WHERE kind = ?"
        params.append(kind)
    groups = [dict(g) for g in con.execute(
        f"SELECT id, kind, ignored FROM duplicate_groups{where}", params
    ).fetchall()]

    # All members in one query instead of one per group.
    members_by_group: dict[int, list[dict]] = {}
    member_sql = (
        f"SELECT m.group_id AS group_id, {MEMBER_COLUMNS} FROM files f "
        "JOIN duplicate_members m ON m.file_id = f.id "
    )
    member_params: list = []
    if kind:
        # Subquery, not a JOIN: duplicate_groups also has an "id" column,
        # which would make MEMBER_COLUMNS' bare "id" ambiguous.
        member_sql += "WHERE m.group_id IN (SELECT id FROM duplicate_groups WHERE kind = ?) "
        member_params.append(kind)
    member_sql += "ORDER BY f.path"
    for r in con.execute(member_sql, member_params).fetchall():
        members_by_group.setdefault(r["group_id"], []).append(dict(r))
    return groups, members_by_group


def _scoped_groups(con, kind: str | None, directory: str) -> tuple[list[dict], dict[int, list[dict]]]:
    """Groups made only of files under ``directory``.

    Derived on the fly from the stored links whose two files both lie under
    the directory (see ``links.compute_groups``) -- the cached groups cannot
    just be filtered by member, two files connected only through a third one
    outside the directory would stay grouped. Ignored groups come from the
    cache, if all their files lie under the directory. Derived groups get
    negative ids (they are not cache rows; ignoring works by file ids).
    """
    member_ids: dict[int, list[int]] = {}
    groups: list[dict] = []
    for n, (gkind, ids) in enumerate(dedup_links.compute_groups(con, directory), start=1):
        if kind and gkind != kind:
            continue
        groups.append({"id": -n, "kind": gkind, "ignored": 0})
        member_ids[-n] = ids

    scope_sql, scope_params = db.under_dir(directory, "f.path")
    where = "g.ignored = 1"
    params: list = []
    if kind:
        where += " AND g.kind = ?"
        params.append(kind)
    for g in con.execute(
        f"SELECT g.id, g.kind FROM duplicate_groups g WHERE {where} AND NOT EXISTS ("
        "  SELECT 1 FROM duplicate_members m JOIN files f ON f.id = m.file_id "
        f"  WHERE m.group_id = g.id AND NOT {scope_sql})",
        params + scope_params,
    ).fetchall():
        groups.append({"id": g["id"], "kind": g["kind"], "ignored": 1})
        member_ids[g["id"]] = [r["file_id"] for r in con.execute(
            "SELECT file_id FROM duplicate_members WHERE group_id = ?", (g["id"],)
        ).fetchall()]

    all_ids = sorted({i for ids in member_ids.values() for i in ids})
    rows: dict[int, dict] = {}
    for i in range(0, len(all_ids), 500):
        chunk = all_ids[i:i + 500]
        for r in con.execute(
            f"SELECT {MEMBER_COLUMNS} FROM files WHERE id IN ({','.join('?' * len(chunk))})",
            chunk,
        ).fetchall():
            rows[r["id"]] = dict(r)
    members_by_group = {
        gid: sorted((rows[i] for i in ids if i in rows), key=lambda m: m["path"])
        for gid, ids in member_ids.items()
    }
    return groups, members_by_group


@router.get("/duplicates")
def list_duplicates(
    _: str = Depends(auth.current_user),
    kind: str | None = None,
    directory: str | None = None,  # absolute path under media_root; None = whole library
):
    frame_threshold = int(config.get("video_frame_threshold"))

    scope: str | None = None
    if directory:
        try:
            resolved = paths.resolve_within_root(directory)
        except ValueError:
            raise HTTPException(status_code=400, detail="directory outside media root")
        if resolved != paths.media_root():
            scope = str(resolved)

    con = db.connect()
    try:
        if scope:
            groups, members_by_group = _scoped_groups(con, kind, scope)
        else:
            groups, members_by_group = _cached_groups(con, kind)
    finally:
        con.close()

    rank = {k: i for i, k in enumerate(KIND_ORDER)}
    groups.sort(key=lambda g: (rank.get(g["kind"], len(KIND_ORDER)), g["id"]))
    result = [
        _enrich_group(g, members_by_group.get(g["id"], []), frame_threshold)
        for g in groups
    ]
    # Serialized directly: the payload is plain JSON types already, and
    # FastAPI's jsonable_encoder walk costs more than the whole query on a
    # library with thousands of groups.
    body = json.dumps(
        {"groups": result}, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    return Response(content=body, media_type="application/json")


@router.post("/duplicates/rebuild")
def rebuild_duplicates(_: str = Depends(auth.current_user)):
    """Recompute the standard duplicate links (exact, visual, video) of the
    whole library; deep links are left as they are."""
    task_id = runner.create_task("dedup_rebuild", {})
    runner.enqueue(task_id, dedup_rebuild.rebuild)
    return {"task_id": task_id}


@router.post("/duplicates/rebuild-deep")
def rebuild_deep_duplicates(_: str = Depends(auth.current_user)):
    """Run the deep video compare over the whole library; replaces only the
    deep links."""
    task_id = runner.create_task("dedup_deep", {})
    runner.enqueue(task_id, dedup_rebuild.rebuild_deep)
    return {"task_id": task_id}


class IgnoreRequest(BaseModel):
    file_ids: list[int]  # all members of the group to mark as "not duplicates"
    kind: str | None = None  # the group's kind, to keep it listed as ignored


def _covered_groups_sql(n: int) -> str:
    """Cached groups whose members all are among ``n`` given file ids -- the
    group the request is about, not every group sharing a file with it."""
    ph = ",".join("?" * n)
    return (
        "SELECT group_id FROM duplicate_members GROUP BY group_id "
        f"HAVING SUM(file_id IN ({ph})) = COUNT(*)"
    )


@router.post("/duplicates/ignore")
def ignore_group(req: IgnoreRequest, _: str = Depends(auth.current_user)):
    if len(req.file_ids) < 2:
        raise HTTPException(status_code=400, detail="need at least 2 files")
    import time as _time
    ids = sorted(set(req.file_ids))
    pairs = [
        (ids[i], ids[j], _time.time())
        for i in range(len(ids))
        for j in range(i + 1, len(ids))
    ]
    con = db.connect()
    try:
        con.executemany(
            "INSERT OR IGNORE INTO dedup_ignores(file_id_a, file_id_b, ignored_at) VALUES(?, ?, ?)",
            pairs,
        )
        con.execute(
            f"UPDATE duplicate_groups SET ignored=1 WHERE id IN ({_covered_groups_sql(len(ids))})",
            ids,
        )
        # A group of the directory view is not a cache row: store it as an
        # ignored group so it stays listed (greyed out, can be un-ignored).
        same = con.execute(
            "SELECT g.id FROM duplicate_groups g "
            f"WHERE g.ignored = 1 AND g.id IN ({_covered_groups_sql(len(ids))}) "
            "AND (SELECT COUNT(*) FROM duplicate_members m WHERE m.group_id = g.id) = ?",
            ids + [len(ids)],
        ).fetchone()
        if same is None and req.kind in KIND_ORDER:
            cur = con.execute(
                "INSERT INTO duplicate_groups(kind, created_at, ignored) VALUES(?, ?, 1)",
                (req.kind, _time.time()),
            )
            con.executemany(
                "INSERT INTO duplicate_members(group_id, file_id) VALUES(?, ?)",
                [(cur.lastrowid, fid) for fid in ids],
            )
        # The ignored pairs no longer connect the remaining groups.
        dedup_links.derive_groups(con)
        con.commit()
    finally:
        con.close()
    return {"pairs_added": len(pairs)}


@router.post("/duplicates/unignore")
def unignore_group(req: IgnoreRequest, _: str = Depends(auth.current_user)):
    """Reverse an ``ignore_group`` call — remove the C(N,2) pairs of this group
    from the ignore list; the group is derived from its links again right away."""
    if len(req.file_ids) < 2:
        raise HTTPException(status_code=400, detail="need at least 2 files")
    ids = sorted(set(req.file_ids))
    pairs = [
        (ids[i], ids[j])
        for i in range(len(ids))
        for j in range(i + 1, len(ids))
    ]
    con = db.connect()
    try:
        con.executemany(
            "DELETE FROM dedup_ignores WHERE file_id_a = ? AND file_id_b = ?", pairs
        )
        con.execute(
            f"UPDATE duplicate_groups SET ignored=0 WHERE id IN ({_covered_groups_sql(len(ids))})",
            ids,
        )
        dedup_links.derive_groups(con)
        con.commit()
    finally:
        con.close()
    return {"pairs_removed": len(pairs)}


@router.get("/duplicates/ignores")
def ignore_stats(_: str = Depends(auth.current_user)):
    """Summary of the persisted ignore list. ``groups`` is the number of
    connected components of the ignored-pair graph — i.e. how many distinct
    ignored clusters there are (a single ignore action stores all C(N,2) pairs
    of one group, which form one component)."""
    con = db.connect()
    rows = con.execute("SELECT file_id_a, file_id_b FROM dedup_ignores").fetchall()
    con.close()
    dsu = DSU()
    for r in rows:
        dsu.union(r["file_id_a"], r["file_id_b"])
    return {"pairs": len(rows), "groups": len(dsu.groups(min_size=2))}


@router.post("/duplicates/ignores/reset")
def reset_ignores(_: str = Depends(auth.current_user)):
    """Clear the whole ignore list. Previously ignored groups become active again
    immediately (derived from their links)."""
    con = db.connect()
    cur = con.execute("DELETE FROM dedup_ignores")
    con.execute("UPDATE duplicate_groups SET ignored=0")
    dedup_links.derive_groups(con)
    con.commit()
    con.close()
    return {"cleared": cur.rowcount}


class DeleteRequest(BaseModel):
    file_ids: list[int]


@router.post("/delete")
def delete_files(req: DeleteRequest, _: str = Depends(auth.current_user)):
    if not req.file_ids:
        raise HTTPException(status_code=400, detail="no files selected")
    ids = list(req.file_ids)
    task_id = runner.create_task("delete", {"count": len(ids)})
    runner.enqueue(task_id, lambda ctx: dedup_delete.run_delete(ids, ctx))
    return {"task_id": task_id}
