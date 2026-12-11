"""Per-file pipeline history (``file_events``).

Every step that changes or classifies a file writes one row per file: the
scan (``new``), metadata stripping (``stripped`` / ``strip_failed``) and
renaming (``renamed`` / ``rename_skipped``). The overview counts these per
period, the history page lists them.

``record`` only executes the INSERT; the caller commits, so an event lands
in the same transaction as the change it describes.
"""
import time

from . import config, db

# Event kinds.
NEW = "new"
STRIPPED = "stripped"
STRIP_FAILED = "strip_failed"
RENAMED = "renamed"
RENAME_SKIPPED = "rename_skipped"

EVENTS = (NEW, STRIPPED, STRIP_FAILED, RENAMED, RENAME_SKIPPED)

# Origins: who triggered the step.
ORIGIN_AUTO = "auto"      # auto chain (enrichment idle hook)
ORIGIN_MANUAL = "manual"  # manual strip from the Metadata page
ORIGIN_RULES = "rules"    # manual rule apply from the Rename page
ORIGIN_QUICK = "quick"    # quick rename
ORIGIN_SINGLE = "single"  # single-file rename from the file detail

# rename_skipped reasons.
REASON_NO_RULE = "no_rule"
REASON_UNCHANGED = "unchanged"
REASON_ERROR = "error"


def record(con, event: str, file_id: int | None, path: str, *, origin: str | None = None,
           rule_id: int | None = None, rule_name: str | None = None,
           old_path: str | None = None, reason: str | None = None,
           detail: str | None = None) -> None:
    con.execute(
        "INSERT INTO file_events(ts, file_id, path, event, origin, rule_id, rule_name, "
        "old_path, reason, detail) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (time.time(), file_id, path, event, origin, rule_id, rule_name,
         old_path, reason, detail),
    )


def prune() -> None:
    """Delete events older than ``file_event_retention_days``."""
    days = max(1, int(config.get("file_event_retention_days")))
    con = db.connect()
    try:
        con.execute("DELETE FROM file_events WHERE ts < ?", (time.time() - days * 86400,))
        con.commit()
    finally:
        con.close()
