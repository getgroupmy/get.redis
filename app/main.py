from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse

from .config import get_settings
from .db import init_db, session_scope
from . import cache_api, live_api
from .routers import admin, session

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("get-redis")
STATIC = Path(__file__).parent / "static"
_startup: dict = {"problems": []}

# Reachable from the internet: never inside another site's frame, no referrer, no sniffing.
SECURE_HEADERS = {
    "Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex",
    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}


@asynccontextmanager
async def lifespan(_: FastAPI):
    get_settings()  # fail fast on bad configuration
    init_db()
    try:
        from . import system
        system.note_startup()
    except Exception:  # noqa: BLE001 - never block start-up on the change log
        log.exception("could not record the running version")
    from . import instances
    with session_scope() as db:
        problems = instances.reconcile(db)
    for p in problems:
        log.error("instance not started: %s", p)
    _startup["problems"] = problems
    yield


app = FastAPI(title="get.redis", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None,
              description="Self-hosted Redis instances for every app, with a console.")
app.include_router(admin.router)
app.include_router(session.router)
app.include_router(cache_api.router)
app.include_router(live_api.router)


@app.get("/health", tags=["system"])
def health():
    """Liveness for the tunnel / monitoring. Says nothing about instances to anonymous callers."""
    # "service" lets installers and the tunnel check tell this console from other apps on the Mac.
    return {"service": "get.redis", "status": "ok" if not _startup["problems"] else "degraded"}


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/admin")


@app.get("/admin", include_in_schema=False)
def admin_ui():
    return FileResponse(STATIC / "admin.html", headers=SECURE_HEADERS)


@app.get("/guide", include_in_schema=False)
def guide_page():
    return FileResponse(STATIC / "guide.html", headers={**SECURE_HEADERS, "Cache-Control": "no-cache"})
