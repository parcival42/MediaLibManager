"""Time the parts of GET /api/duplicates (whole library, all kinds).

Run inside the container (cwd /app):  python - < profile-duplicates.py
Read-only: the database is opened in read-only mode, nothing is changed.
"""
import json
import sqlite3
import time

from fastapi.encoders import jsonable_encoder

from app import config, db
from app.api import dedup as api


def timed(label, fn):
    t = time.perf_counter()
    result = fn()
    print(f"{label:<46} {time.perf_counter() - t:8.3f} s")
    return result


con = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True)
con.row_factory = sqlite3.Row

# Sizes of the large columns the member query touches.
r = con.execute(
    "SELECT COUNT(*) AS n, AVG(LENGTH(frames_b64)) AS frames, AVG(LENGTH(thumbnail_b64)) AS thumb "
    "FROM files WHERE id IN (SELECT file_id FROM duplicate_members)"
).fetchone()
print(f"members: {r['n']}, avg frames_b64: {(r['frames'] or 0) / 1e3:.1f} KB, "
      f"avg thumbnail_b64: {(r['thumb'] or 0) / 1e3:.1f} KB\n")

# 1. The member query as the endpoint runs it, and variants without the
#    expressions on the large columns (second run of each = warm cache).
base = "SELECT m.group_id AS group_id, {cols} FROM files f JOIN duplicate_members m ON m.file_id = f.id ORDER BY f.path"
small_cols = ("id, path, type, size, width, height, duration, codec, mtime, "
              "enrich_status, phash, mean_saturation, frame_hashes")
variants = {
    "member query (as endpoint)": api.MEMBER_COLUMNS,
    "member query without frame_count/has_thumb": small_cols,
    "member query + has_thumb only": small_cols + ", (thumbnail_b64 IS NOT NULL) AS has_thumb",
    "member query + frame_count only": small_cols + ", CASE WHEN json_valid(frames_b64) "
                                        "THEN json_array_length(frames_b64) ELSE 0 END AS frame_count",
}
for run in ("cold", "warm"):
    for label, cols in variants.items():
        timed(f"[{run}] {label}", lambda: con.execute(base.format(cols=cols)).fetchall())
    print()

# 2. The endpoint's steps in order.
frame_threshold = int(config.get("video_frame_threshold"))
groups, members_by_group = timed("_cached_groups (groups + members SQL)",
                                 lambda: api._cached_groups(con, None))
rank = {k: i for i, k in enumerate(api.KIND_ORDER)}
timed("sort groups", lambda: groups.sort(
    key=lambda g: (rank.get(g["kind"], len(api.KIND_ORDER)), g["id"])))
result = timed("_enrich_group for all groups", lambda: [
    api._enrich_group(g, members_by_group.get(g["id"], []), frame_threshold) for g in groups])
payload = {"groups": result}
encoded = timed("jsonable_encoder (FastAPI)", lambda: jsonable_encoder(payload))
body = timed("json.dumps", lambda: json.dumps(encoded, ensure_ascii=False, allow_nan=False,
                                              separators=(",", ":")).encode())
print(f"\ngroups: {len(groups)}, response size: {len(body) / 1e6:.2f} MB")
con.close()
