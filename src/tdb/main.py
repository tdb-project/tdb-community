"""
TDB – The Data-Bridge  |  Main Application Entry Point

Start the server:
    uvicorn tdb.main:app --reload --port 8000

Environment variables:
    TDB_API_KEYS    Comma-separated list of valid API keys. Required: TDB will not
                    start without one, or with an example value
    TDB_LOG_FILE    Path for the JSON audit log  (default: tdb_audit.jsonl)
    TDB_LOG_LEVEL   Logging level  (default: INFO)
    TDB_AUDIT_SQL   `full` (default) or `redacted`: keep statement values out of logs
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from tdb import __version__
from tdb.audit.logger import get_logger
from tdb.bodylimit import BodyLimitMiddleware
from tdb.config import (
    InsecureApiKeyError,
    check_api_keys,
    check_audit_sql_mode,
    get_audit_sql_mode,
    get_log_file,
    get_log_level,
)
from tdb.connectors.csv import close_engine as close_csv_engine
from tdb.registry.migrations import run_migrations
from tdb.routers.mcp import router as mcp_router
from tdb.routers.query import router as query_router
from tdb.routers.sources import router as sources_router

# ---------------------------------------------------------------------------
# Lifespan  (startup / shutdown)
# ---------------------------------------------------------------------------

_log = get_logger("tdb.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Run setup tasks on startup; yield to serve requests; clean up on shutdown."""
    logging.root.setLevel(getattr(logging, get_log_level()))
    # Under uvicorn the root logger has no handler, so only warnings would reach the
    # console and TDB_LOG_LEVEL would do nothing below that.
    if not logging.root.handlers:
        _console = logging.StreamHandler()
        _console.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
        logging.root.addHandler(_console)
    try:
        check_api_keys()
    except InsecureApiKeyError as exc:
        _log.error("api_key_refused")
        print(f"\n⛔  {exc}\n")
        raise
    check_audit_sql_mode()
    os.makedirs("data", exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(get_log_file())), exist_ok=True)
    run_migrations()
    _log.info("tdb_startup version=%s audit_sql=%s", __version__, get_audit_sql_mode())
    yield
    # Shutdown: release the shared DuckDB engine the CSV connector runs on.
    close_csv_engine()


# ---------------------------------------------------------------------------
# App instance
# ---------------------------------------------------------------------------

app = FastAPI(
    title="The Data-Bridge (TDB)",
    description=(
        "A secure, auditable API layer over your existing data sources. "
        "Register a data source once, query it anywhere."
    ),
    version=__version__,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)
app.add_middleware(BodyLimitMiddleware)

# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------

app.include_router(sources_router, prefix="/v1")
app.include_router(query_router, prefix="/v1")
app.include_router(mcp_router, prefix="/v1")

# ---------------------------------------------------------------------------
# Health / root endpoints  (no auth needed)
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def root():
    return {
        "product": "The Data-Bridge",
        "version": __version__,
        "status": "running",
        "docs": "/docs",
    }


@app.get("/health", tags=["Meta"])
def health():
    """Liveness probe — used by Docker / k8s health checks."""
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Global exception handler  (catch-all for unhandled errors)
# ---------------------------------------------------------------------------


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    _log.error(
        "unhandled_exception — %s %s — %s",
        request.method,
        str(request.url),
        str(exc),
        exc_info=True,
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"error": "Internal server error"},
    )
