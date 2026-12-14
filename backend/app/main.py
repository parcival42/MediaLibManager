"""FastAPI application entry point.

Wires up routers, initializes the database, marks orphaned tasks as interrupted
on startup, and serves the built frontend (SPA fallback) when present.
"""
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import db, diag, scheduler, stash
from .api import auth as auth_api
from .api import browse as browse_api
from .api import dedup as dedup_api
from .api import enrichment as enrichment_api
from .api import library as library_api
from .api import maintenance as maintenance_api
from .api import metadata as metadata_api
from .api import rename as rename_api
from .api import scan as scan_api
from .api import settings as settings_api
from .api import stash as stash_api
from .api import overview as overview_api
from .api import tasks as tasks_api
from .enrich import worker as enrich_worker
from .tasks import runner as task_runner

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# Root logging setup for the whole backend (no other module configures this).
# Without a handler, exceptions logged by background threads (scheduler, task
# runner, enrichment worker) would be silently dropped instead of reaching the
# container's stdout/Docker logs.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Persistent debug log under the data dir (see diag.py).
diag.setup()


@asynccontextmanager
async def lifespan(app: FastAPI):
    diag.start_checker()
    heartbeat = asyncio.create_task(diag.loop_heartbeat()) if diag.enabled() else None
    db.init_db()
    # A running/queued task can only be stale after a restart (no resume model).
    con = db.connect()
    con.execute(
        "UPDATE tasks SET status = 'interrupted', ended_at = ? "
        "WHERE status IN ('running', 'queued')",
        (time.time(),),
    )
    con.commit()
    con.close()
    # Start the serial task worker, then keep the media DB warm: the enrichment
    # worker runs for the app's lifetime (and yields whenever a task is active).
    task_runner.start_worker()
    enrich_worker.start()
    scheduler.start()
    stash.start()
    yield
    stash.stop()
    scheduler.stop()
    enrich_worker.stop()
    if heartbeat:
        heartbeat.cancel()
    diag.event("app shutdown")


app = FastAPI(title="MediaLibManager", lifespan=lifespan)
if diag.enabled():
    app.add_middleware(diag.RequestLogMiddleware)

app.include_router(auth_api.router)
app.include_router(browse_api.router)
app.include_router(settings_api.router)
app.include_router(scan_api.router)
app.include_router(tasks_api.router)
app.include_router(library_api.router)
app.include_router(enrichment_api.router)
app.include_router(dedup_api.router)
app.include_router(rename_api.router)
app.include_router(metadata_api.router)
app.include_router(maintenance_api.router)
app.include_router(overview_api.router)
app.include_router(stash_api.router)


@app.get("/api/health")
def health():
    return {"status": "ok"}


# Serve the built frontend in production. In development the Vite dev server
# runs separately and proxies /api to this backend, so STATIC_DIR is absent.
if (STATIC_DIR / "index.html").exists():
    assets = STATIC_DIR / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{full_path:path}")
    def spa_fallback(full_path: str):
        if full_path.startswith("api"):
            raise HTTPException(status_code=404, detail="not found")
        # Resolve and require the result to stay inside STATIC_DIR: the ASGI
        # path is not normalized, so "/../../data/medialib.db" (or an encoded
        # "%2e%2e") would otherwise serve any file in the container, without
        # authentication.
        static_root = STATIC_DIR.resolve()
        candidate = (static_root / full_path).resolve()
        if candidate.is_relative_to(static_root) and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(static_root / "index.html")
