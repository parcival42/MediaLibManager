"""Library-wide duplicate scans (see ``links``), one per detection mode.

* ``rebuild``: the standard passes (exact, visual, video). Replaces every
  standard link and clears ``dedup_pending``, since every file was just
  checked.
* ``rebuild_deep``: the deep video compare. Replaces every ``deep`` link.

Each scan leaves the other mode's links as they are. Both run as serial
tasks: enrichment is paused while they execute, so the hashes they read are
stable. The group cache is refreshed from the links afterwards; ignored
groups stay listed (their pairs stay in ``dedup_ignores``). Both always cover
the whole library; the directory filter of the duplicate view works on the
stored links instead.
"""
from .. import db
from . import links


def _group_counts(con) -> dict[str, int]:
    return {
        r["kind"]: r["c"]
        for r in con.execute(
            "SELECT kind, COUNT(*) AS c FROM duplicate_groups WHERE ignored = 0 GROUP BY kind"
        ).fetchall()
    }


def rebuild(ctx) -> dict:
    ctx.log("Scope: entire library")
    con = db.connect()
    try:
        found = links.find_links(con, None, ctx)
        con.execute("DELETE FROM duplicate_links WHERE kind != 'deep'")
        links.store_links(con, found)
        links.derive_groups(con)
        con.execute("DELETE FROM dedup_pending")
        con.commit()
        counts = _group_counts(con)
    finally:
        con.close()

    result = {
        "exact_groups": sum(v for k, v in counts.items() if k.startswith("exact")),
        "image_groups": counts.get("visual", 0),
        "video_groups": counts.get("video", 0),
        "links": len(found),
    }
    ctx.log(
        f"Done: {result['exact_groups']} exact, {result['image_groups']} image, "
        f"{result['video_groups']} video groups."
    )
    return result


def rebuild_deep(ctx) -> dict:
    ctx.log("Scope: all videos of the library")
    con = db.connect()
    try:
        found = links.find_deep(con, ctx)
        con.execute("DELETE FROM duplicate_links WHERE kind = 'deep'")
        links.store_links(con, found)
        links.derive_groups(con)
        con.commit()
        counts = _group_counts(con)
    finally:
        con.close()

    result = {"deep_groups": counts.get("deep", 0), "links": len(found)}
    ctx.log(f"Done: {result['deep_groups']} deep groups.")
    return result
