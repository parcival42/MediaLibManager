"""Database maintenance endpoints -- stats and a stale-row cleanup task.

Cleanup goes through the serial task queue since it walks the whole library
(see ``maintenance/cleanup.py`` for why this is a separate, explicit pass
rather than reusing the inventory scan's ``present`` flag).
"""
from fastapi import APIRouter, Depends

from .. import auth
from ..maintenance import backfill, cleanup, deep_backfill
from ..tasks import runner

router = APIRouter(prefix="/api/maintenance")


@router.get("/stats")
def maintenance_stats(_: str = Depends(auth.current_user)):
    return {
        **cleanup.stats(),
        "color_backfill_pending": backfill.pending_count(),
        **_deep_backfill_stats(),
    }


def _deep_backfill_stats() -> dict:
    prog = deep_backfill.progress(wait=True)
    return {
        "deep_backfill_pending": prog["pending"] if prog else None,
        "deep_backfill_failed": prog["failed"] if prog else None,
    }


@router.post("/cleanup")
def run_cleanup_endpoint(_: str = Depends(auth.current_user)):
    task_id = runner.create_task("maintenance_cleanup", {})
    runner.enqueue(task_id, cleanup.run_cleanup)
    return {"task_id": task_id}


@router.post("/color-backfill")
def run_color_backfill_endpoint(_: str = Depends(auth.current_user)):
    task_id = runner.create_task("maintenance_color_backfill", {})
    runner.enqueue(task_id, backfill.run_backfill)
    return {"task_id": task_id}
