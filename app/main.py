"""
This module is the main entry point for the AI Viva SaaS backend application.
It initializes the FastAPI application, sets up the application lifespan
(including database initialization), and includes the main API router.

Design Decisions (First Principles):
1. Rate Limiting: Protect against abuse and Gemini API quota exhaustion
2. Proper Lifecycle: Database init/close for resource management
3. Centralized CORS: All origins configurable via environment
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from app.api.api import api_router
from app.core.config import settings
from app.db.database import close_db, init_db, verify_connection
from app.db.session_repository import RepositoryUnavailable
from app.evaluation import preload_model_library

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Static initialization, once per Lambda execution environment: load the
# report model's library now, so no student's report request pays for it.
preload_model_library(settings.EVALUATION_MODEL)

# ---------------------------------------------------------------------------
# Rate Limiting Configuration
# ---------------------------------------------------------------------------
# Uses client IP for rate limiting. In production behind a proxy,
# configure X-Forwarded-For header parsing appropriately.
limiter = Limiter(key_func=get_remote_address)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Asynchronous context manager for the application's lifespan.
    This function is executed when the application starts up and shuts down.
    It's used to initialize resources like the database connection.

    Args:
        app (FastAPI): The FastAPI application instance.
    """
    logger.info("Application starting up...")
    try:
        yield
    except Exception:
        logger.exception("Unhandled application lifespan error")
        raise
    finally:
        logger.info("Application shutting down...")
        try:
            await close_db()  # Gracefully close database connection
        except Exception:
            logger.exception("Failed to close database during shutdown")
            raise


# Create the main FastAPI application instance
app = FastAPI(
    title="AI Viva SaaS Backend",
    description="Manages AI-powered oral exams (vivas). Integrates with Google Gemini Live API.",
    version="1.0.0",
    lifespan=lifespan,
)

# Attach rate limiter to app state (required by SlowAPI)
app.state.limiter = limiter
# slowapi types its handler for RateLimitExceeded specifically, which Starlette's
# signature (a handler of any Exception) does not accept. This is the documented
# slowapi registration.
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]


@app.exception_handler(RepositoryUnavailable)
async def storage_unavailable(request: Request, error: RepositoryUnavailable):
    # Also handles failures while resolving the repository dependency.
    logger.error("event=session_storage_unavailable")
    return JSONResponse(
        status_code=503,
        content={"detail": "Session storage is temporarily unavailable. Please retry."},
    )


# Allowed browser origins come only from configuration (FRONTEND_URL and
# CORS_ORIGINS), set per environment by Terraform. Nothing is hard-coded and
# there is no wildcard, because credentials are allowed.
origins: list[str] = []

if settings.FRONTEND_URL:
    origins.append(settings.FRONTEND_URL)

if settings.CORS_ORIGINS:
    for extra_origin in settings.CORS_ORIGINS.split(","):
        extra_origin = extra_origin.strip()
        if extra_origin and extra_origin not in origins:
            origins.append(extra_origin)

# Add CORS middleware to allow frontend communication
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include the main API router
app.include_router(api_router, prefix="/api")


@app.get("/")
async def root():
    """
    Root endpoint for health check.
    """
    return {
        "message": "AI Viva SaaS Backend is running",
        "version": "1.0.0",
        "status": "healthy",
    }


@app.get("/health")
async def health_check():
    """
    Production-ready health check endpoint.

    Verifies database connectivity to provide accurate health status.
    Returns 503 Service Unavailable if database is unreachable.
    """
    try:
        await init_db()
        db_healthy = await verify_connection()
    except RepositoryUnavailable:
        db_healthy = False

    if db_healthy:
        return {"status": "healthy", "database": "connected"}

    # Return 503 for unhealthy state so load balancers can respond appropriately
    return JSONResponse(
        status_code=503,
        content={
            "status": "unhealthy",
            "database": "disconnected",
            "message": "Database connection failed",
        },
    )
