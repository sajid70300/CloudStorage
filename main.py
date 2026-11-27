"""
main.py
────────
FastAPI application entry point.
Run with: uvicorn main:app --host 0.0.0.0 --port 8000

Project structure expected:
  your_project/
    static/
      admin.html    ← admin dashboard UI
    main.py
    ...
"""
from __future__ import annotations

import time
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

from app.config import settings
from app.database import create_all_tables
from app.exceptions import AppException

# ── Logging ───────────────────────────────────────────────────────────────────
import logging
import sys

log_level = logging.DEBUG if settings.DEBUG else logging.INFO
logging.basicConfig(stream=sys.stdout, level=log_level,
                    format="%(asctime)s %(levelname)s %(name)s — %(message)s")
logger = logging.getLogger(__name__)

# ── Sentry (optional) ────────────────────────────────────────────────────────
if settings.SENTRY_DSN:
    import sentry_sdk
    sentry_sdk.init(dsn=settings.SENTRY_DSN, environment=settings.APP_ENV,
                    traces_sample_rate=0.2 if settings.is_production else 1.0)
    logger.info("Sentry initialized.")

# ── Rate limiter ──────────────────────────────────────────────────────────────
# storage_uri=None (the default) keeps slowapi's in-memory counters, which is
# fine for a single process — but this app runs with multiple uvicorn workers
# (`--workers 4` in docker-compose.yml), each an independent process with its
# own memory. With in-memory storage every worker enforces the limit
# separately, so the REAL effective limit is (configured limit × worker count)
# and is inconsistent across requests depending on which worker handles them,
# and resets on every restart/deploy. In production only, back the limiter
# with Redis (already provisioned for Celery) so the count is shared across
# every worker and host.
#
# Only in_production — not unconditionally — because this makes rate-limit
# checks depend on Redis being reachable: if Redis is briefly unavailable,
# requests would fail closed. In development/tests there's no Redis running
# and only ever one process, so in-memory storage is both sufficient and
# safer there. In production, docker-compose.yml already waits for Redis's
# healthcheck before starting the API, so Redis is guaranteed reachable at
# startup.
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[f"{settings.RATE_LIMIT_PER_MINUTE}/minute"],
    storage_uri=settings.REDIS_URL if settings.is_production else None,
)


# ── Lifespan ──────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Starting {settings.APP_NAME} v{settings.APP_VERSION} [{settings.APP_ENV}]")

    # Create all DB tables from models automatically on every startup.
    # Safe to call repeatedly — only creates tables that don't exist yet.
    await create_all_tables()
    logger.info("Database tables ready.")

    yield

    logger.info(f"Shutting down {settings.APP_NAME}")


# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="Cloud Storage Backend — Backblaze B2 + FastAPI",
    docs_url="/docs"        if not settings.is_production else None,
    redoc_url="/redoc"      if not settings.is_production else None,
    openapi_url="/openapi.json" if not settings.is_production else None,
    lifespan=lifespan,
)

# ── Middleware ────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    import uuid
    request_id = str(uuid.uuid4())
    start      = time.perf_counter()
    response   = await call_next(request)
    duration   = round((time.perf_counter() - start) * 1000, 2)
    response.headers["X-Request-ID"]    = request_id
    response.headers["X-Response-Time"] = f"{duration}ms"
    logger.debug(f"{request.method} {request.url.path} → {response.status_code} ({duration}ms)")
    return response


# ── Exception handlers ────────────────────────────────────────────────────────
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.exception_handler(AppException)
async def app_exception_handler(request: Request, exc: AppException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error_code": getattr(exc, "error_code", "APP_ERROR"), "detail": exc.detail},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"error_code": "INTERNAL_ERROR", "detail": "An unexpected error occurred."},
    )


# ── API Routes ────────────────────────────────────────────────────────────────
from app.api import auth, upload, files, users, admin, payments, contacts

app.include_router(auth.router,     prefix="/api/v1")
app.include_router(upload.router,   prefix="/api/v1")
app.include_router(files.router,    prefix="/api/v1")
app.include_router(users.router,    prefix="/api/v1")
app.include_router(admin.router,    prefix="/api/v1")
app.include_router(payments.router, prefix="/api/v1")
app.include_router(contacts.router, prefix="/api/v1")


# ── Static files (admin dashboard assets) ────────────────────────────────────
# Serves everything inside the /static folder at /static/<filename>.
# The admin.html file lives at static/admin.html.
app.mount("/static", StaticFiles(directory="static"), name="static")


# ── Admin dashboard UI ────────────────────────────────────────────────────────
# Accessible at /admin in the browser.
# Not included in OpenAPI schema — not an API endpoint.
# The HTML file itself handles auth by calling /api/v1/admin/login.
@app.get("/admin", include_in_schema=False)
async def admin_dashboard():
    return FileResponse("static/admin.html")


# ── Health check ──────────────────────────────────────────────────────────────
@app.get("/health", tags=["Health"])
async def health():
    return {
        "status": "ok",
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "env": settings.APP_ENV,
    }


# ── Background-job health (for an external uptime monitor) ───────────────────
# Returns 200 when every scheduled job is on time and every invariant is within
# its allowance, 503 otherwise — so a free uptime monitor (UptimeRobot, Better
# Stack, ...) pointed at this URL emails/texts you when something stops working.
# Deliberately returns only short problem codes, never counts or user data.
# If HEALTH_CHECK_TOKEN is set, the URL must carry ?token=<that value>.
@app.get("/health/jobs", include_in_schema=False)
async def health_jobs(token: str | None = None):
    import asyncio
    import hmac
    from app import job_health

    # compare as bytes: compare_digest raises TypeError on non-ASCII *str* input
    if settings.HEALTH_CHECK_TOKEN and not hmac.compare_digest(
            (token or "").encode("utf-8"), settings.HEALTH_CHECK_TOKEN.encode("utf-8")):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    if not settings.JOB_HEALTH_ENABLED:
        return JSONResponse(status_code=200, content={"status": "disabled", "problems": []})
    try:
        snap = await asyncio.to_thread(job_health.snapshot)
    except Exception as exc:
        logger.error(f"[health] cannot read job health: {exc}")
        return JSONResponse(status_code=503, content={"status": "degraded", "problems": ["health_store_unavailable"]})
    return JSONResponse(
        status_code=200 if snap["status"] == "ok" else 503,
        content={"status": snap["status"], "problems": [p["code"] for p in snap["problems"]]},
    )


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=5107, reload=True)