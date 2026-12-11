"""Full rebuild of the duplicate links (see ``links``).

Runs as a serial task: enrichment is paused while it executes, so the hashes it
reads are stable. Every link is recomputed by comparing the whole library
against itself, the group cache is rebuilt from scratch (previously ignored
groups included — their pairs stay in ``dedup_ignores``, so they simply do not
form again), and ``dedup_pending`` is cleared since every file was just
checked.

With incremental checking enabled this is only needed after changing the
detection settings, or as a reset. It always covers the whole library; the
directory filter of the duplicate view works on the stored links instead.
"""
from .. import db
from . import links


def rebuild(ctx) -> dict:
    ctx.log("Scope: entire library")
    con = db.connect()
    try:
        found = links.find_links(con, None, ctx)
        con.execute("DELETE FROM duplicate_links")
        links.store_links(con, found)
        con.execute("DELETE FROM duplicate_groups")
        links.derive_groups(con)
        con.execute("DELETE FROM dedup_pending")
        con.commit()
        counts: dict[str, int] = {}
        for r in con.execute(
            "SELECT kind, COUNT(*) AS c FROM duplicate_groups GROUP BY kind"
        ).fetchall():
            counts[r["kind"]] = r["c"]
    finally:
        con.close()

    exact_groups = sum(v for k, v in counts.items() if k.startswith("exact"))
    result = {
        "exact_groups": exact_groups,
        "image_groups": counts.get("visual", 0),
        "video_groups": counts.get("video", 0),
        "deep_groups": counts.get("deep", 0),
        "links": len(found),
    }
    ctx.log(
        f"Done: {result['exact_groups']} exact, {result['image_groups']} image, "
        f"{result['video_groups']} video, {result['deep_groups']} deep groups."
    )
    return result
