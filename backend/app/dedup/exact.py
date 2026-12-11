"""Exact (byte-identical) duplicate detection — trivial via the stored MD5.

Produces ``exact`` links between every two present files sharing an MD5. The
group kind shown in the UI (``exact_image``/``exact_video``/``exact_other``)
is derived from the members' file types when the links are turned into groups
(see ``links.compute_groups``).
"""
import sqlite3


def find_exact_links(
    con: sqlite3.Connection, targets: set[int] | None
) -> set[tuple[int, int]]:
    """Pairs ``(a, b)`` with ``a < b`` of present files sharing an MD5.

    With ``targets`` only pairs involving at least one target file are
    returned; ``None`` means the whole library.
    """
    rows = con.execute(
        "SELECT id, md5 FROM files WHERE present = 1 AND md5 IS NOT NULL AND md5 != ''"
    ).fetchall()

    by_md5: dict[str, list[int]] = {}
    for r in rows:
        by_md5.setdefault(r["md5"], []).append(r["id"])

    pairs: set[tuple[int, int]] = set()
    for ids in by_md5.values():
        if len(ids) < 2:
            continue
        if targets is not None and not any(i in targets for i in ids):
            continue
        ids.sort()
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                if targets is None or a in targets or b in targets:
                    pairs.add((a, b))
    return pairs
