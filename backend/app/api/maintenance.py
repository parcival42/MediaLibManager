"""Database maintenance endpoints -- stats and a stale-row cleanup task.

Cleanup goes through the serial task queue since it walks the whole library
(see ``maintenance/cleanup.py`` for why this is a separate, explicit pass
rather than reusing the inventory scan's ``present`` flag).
"""
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from .. import auth
from ..maintenance import backfill, cleanup, deep_backfill
from ..tasks import runner

router = APIRouter(prefix="/api/maintenance")


@router.get("/stats")
def maintenance_stats(_: str = Depends(auth.current_user)):
    return {**cleanup.stats(), "color_backfill_pending": backfill.pending_count()}


@router.get("/deep-backfill")
def deep_backfill_stats(_: str = Depends(auth.current_user)):
    """Counts of the deep-hash backfill. Separate from ``/stats`` so a slow
    count there can never hide this one. Index-only, cached (see
    ``deep_backfill.progress``)."""
    prog = deep_backfill.progress(wait=True)
    return {
        "enabled": deep_backfill.enabled(),
        "total": prog["total"],
        "done": prog["done"],
        "pending": prog["pending"],
        "failed": prog["failed"],
    }


@router.get("/deep-backfill/failed")
def deep_backfill_failed(_: str = Depends(auth.current_user)):
    """Videos whose deep-hash extraction failed, with ffmpeg's message."""
    return {"files": deep_backfill.failed_list()}


class RetryRequest(BaseModel):
    file_ids: list[int] | None = None  # None = every failed video


@router.post("/deep-backfill/retry")
def deep_backfill_retry(req: RetryRequest, _: str = Depends(auth.current_user)):
    """Reset failed extractions; the backfill computes them again while idle
    (only if it is switched on)."""
    return {"reset": deep_backfill.retry_failed(req.file_ids)}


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
