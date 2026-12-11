"""Overview and per-file history endpoints.

``/api/overview`` returns everything the overview page shows as numbers:
library totals and lifetime totals (from ``metadata_history`` /
``delete_history``, which are never pruned), what is pending in the pipeline,
and per-event counts from ``file_events`` for the selected period.

``/api/events`` lists ``file_events`` rows, filtered, searchable and paginated,
for the history page.
"""
import os
import time

from fastapi import APIRouter, Depends, HTTPException

from .. import auth, db, events
from ..metadata import strip

router = APIRouter(prefix="/api")

# Fixed type ordering so the UI always lists the same buckets in the same place.
_TYPES = ("image", "video", "audio", "other")

PERIODS = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}

MAX_LIMIT = 200


def _since(period: str) -> float:
    try:
        return time.time() - PERIODS[period]
    except KeyError:
        raise HTTPException(status_code=400, detail="invalid period")


@router.get("/overview")
def overview(period: str = "24h", _: str = Depends(auth.current_user)):
    since = _since(period)
    con = db.connect()
    try:
        by_type = {t: {"count": 0, "bytes": 0} for t in _TYPES}
        for r in con.execute(
            "SELECT type, COUNT(*) AS c, COALESCE(SUM(size), 0) AS b "
            "FROM files WHERE present = 1 GROUP BY type"
        ).fetchall():
            bucket = r["type"] if r["type"] in by_type else "other"
            by_type[bucket]["count"] += r["c"]
            by_type[bucket]["bytes"] += r["b"]

        deleted = con.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(size), 0) AS b FROM delete_history"
        ).fetchone()
        stripped_total = con.execute(
            "SELECT COUNT(*) FROM metadata_history WHERE status = 'ok'"
        ).fetchone()[0]

        enrich = con.execute(
            "SELECT SUM(CASE WHEN enrich_status = 'pending' THEN 1 ELSE 0 END) AS pending, "
            "SUM(CASE WHEN enrich_status = 'error' THEN 1 ELSE 0 END) AS error "
            "FROM files WHERE present = 1"
        ).fetchone()
        rename_pending = con.execute("SELECT COUNT(*) FROM rename_pending").fetchone()[0]
        dedup_pending = con.execute("SELECT COUNT(*) FROM dedup_pending").fetchone()[0]

        counts = {e: 0 for e in events.EVENTS}
        skipped_by_reason: dict[str, int] = {}
        for r in con.execute(
            "SELECT event, reason, COUNT(*) AS c FROM file_events WHERE ts >= ? "
            "GROUP BY event, reason", (since,)
        ).fetchall():
            counts[r["event"]] = counts.get(r["event"], 0) + r["c"]
            if r["event"] == events.RENAME_SKIPPED:
                skipped_by_reason[r["reason"] or ""] = r["c"]
    finally:
        con.close()

    return {
        "library": {
            "total": sum(b["count"] for b in by_type.values()),
            "total_bytes": sum(b["bytes"] for b in by_type.values()),
            "by_type": by_type,
        },
        "lifetime": {
            "stripped": stripped_total,
            "deleted_files": deleted["c"],
            "freed_bytes": deleted["b"],
        },
        "pending": {
            "enrichment": enrich["pending"] or 0,
            "enrichment_errors": enrich["error"] or 0,
            "rename": rename_pending,
            "strip": strip.candidate_count(),
            "dedup": dedup_pending,
        },
        "events": counts,
        "rename_skipped_by_reason": skipped_by_reason,
    }


@router.get("/events")
def list_events(
    _: str = Depends(auth.current_user),
    event: str | None = None,
    reason: str | None = None,
    origin: str | None = None,
    rule_id: int | None = None,
    q: str | None = None,
    period: str = "24h",
    offset: int = 0,
    limit: int = 50,
):
    where = ["ts >= ?"]
    params: list = [_since(period)]
    if event:
        where.append("event = ?")
        params.append(event)
    if reason:
        where.append("reason = ?")
        params.append(reason)
    if origin:
        where.append("origin = ?")
        params.append(origin)
    if rule_id is not None:
        where.append("rule_id = ?")
        params.append(rule_id)
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = "%" + escaped + "%"
        where.append("(path LIKE ? ESCAPE '\\' OR old_path LIKE ? ESCAPE '\\')")
        params += [like, like]
    where_sql = " AND ".join(where)
    limit = max(1, min(limit, MAX_LIMIT))
    offset = max(0, offset)

    con = db.connect()
    try:
        total = con.execute(f"SELECT COUNT(*) FROM file_events WHERE {where_sql}", params).fetchone()[0]
        rows = con.execute(
            "SELECT id, ts, file_id, path, event, origin, rule_id, rule_name, old_path, reason, detail "
            f"FROM file_events WHERE {where_sql} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        # Rules that occur in the period: offered as filter choices.
        rules = con.execute(
            "SELECT rule_id, rule_name, COUNT(*) AS c FROM file_events "
            "WHERE ts >= ? AND rule_id IS NOT NULL GROUP BY rule_id ORDER BY rule_name",
            (params[0],),
        ).fetchall()
    finally:
        con.close()

    items = []
    for r in rows:
        d = dict(r)
        d["filename"] = os.path.basename(d["path"])
        d["old_filename"] = os.path.basename(d["old_path"]) if d["old_path"] else None
        d["directory"] = os.path.dirname(d["path"])
        items.append(d)
    return {
        "items": items,
        "total": total,
        "rules": [{"id": r["rule_id"], "name": r["rule_name"], "count": r["c"]} for r in rules],
    }
