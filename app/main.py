import asyncio
import uuid
from contextlib import asynccontextmanager
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import structlog
from fastapi import FastAPI

from app.api.middleware import csrf_middleware, request_id_middleware
from app.core.observability import (
    initialize_observability,
    shutdown_observability,
)
from app.api.routes import auth
from app.core.config import settings
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from app.db.session import engine
from app.core.redis_client import RedisUnavailable, redis_command
from app.core.errors import problem_response
from app.core.cors import configure_cors
from starlette.exceptions import HTTPException as StarletteHTTPException
from app.tools.audit import initialize_audit
from fastapi import FastAPI, HTTPException
from app.api.routes import agents as agents_router
from app.api.routes import threads as threads_router
from app.api.routes import demo_requests, documents

# 1. Lifespan: Runs when the app starts and stops
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Configure structlog for JSON output
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    logger = structlog.get_logger()
    logger.info("app_starting", environment=settings.environment)
    
    initialize_audit()

    initialize_observability()

    try:
        yield
    finally:
        shutdown_observability()
    
    logger.info("app_shutting_down")


# 2. Initialize the FastAPI app
app = FastAPI(
    title="Foreman AI API",
    description="API for Foreman AI",
    version="0.1.0",
    lifespan=lifespan,  # Modern FastAPI way to attach lifespan
)

# 3. Register routes and middleware (MUST happen AFTER app is created)
app.include_router(auth.router)
app.include_router(agents_router.router)
app.include_router(threads_router.router)
app.include_router(demo_requests.router)
app.include_router(documents.router)
app.middleware("http")(csrf_middleware)
app.middleware("http")(request_id_middleware)
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    code = f"http_{exc.status_code}"

    if isinstance(exc.detail, dict):
        candidate = exc.detail.get("code")

        if isinstance(candidate, str):
            code = candidate

    return problem_response(
        request,
        status_code=exc.status_code,
        code=code,
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    errors = [
        {
            "type": error["type"],
            "loc": (
                error["loc"][:1]
                if error["type"] == "extra_forbidden"
                else error["loc"]
            ),
            "msg": "Invalid input",
        }
        for error in exc.errors()
    ]

    return problem_response(
        request,
        status_code=422,
        code="validation_error",
        errors=errors,
    )


@app.exception_handler(Exception)
async def unexpected_exception_handler(request, exc):
    return problem_response(
        request,
        status_code=500,
        code="internal_server_error",
    )


# 4. Health Check
@app.get("/health", tags=["Monitoring"])
async def health_check():
    return {"status": "ok"}


# 5. Readiness Check
async def check_database():
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


@app.get("/ready", tags=["Monitoring"])
async def readiness_check():
    try:
        async with asyncio.timeout(5):
            await check_database()

            if await redis_command("PING") != "PONG":
                raise RedisUnavailable("Invalid Redis response")

    except (SQLAlchemyError, RedisUnavailable, TimeoutError, OSError):
        raise HTTPException(
            status_code=503,
            detail={"code": "dependencies_unavailable"},
        ) from None

    return {"status": "ready"}

# Outer CORS wrapper includes unhandled error responses.
application = configure_cors(
    app,
    settings.cors_allowed_origins,
)
