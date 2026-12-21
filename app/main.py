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
from app.tools.audit import initialize_audit
from fastapi import FastAPI, HTTPException
from app.api.routes import agents as agents_router
from app.api.routes import threads as threads_router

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
app.middleware("http")(csrf_middleware)
app.middleware("http")(request_id_middleware)
@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc):
    """Blueprint §8.3: return error codes at the top level, not wrapped in 'detail'."""
    from fastapi.responses import JSONResponse
    if isinstance(exc.detail, dict):
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.detail,
            headers=exc.headers,
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    errors = [
        {
            "type": error["type"],
            "loc": error["loc"],
            "msg": error["msg"],
        }
        for error in exc.errors()
    ]

    return JSONResponse(
        status_code=422,
        content={"detail": errors},
    )
@app.exception_handler(Exception)
async def unexpected_exception_handler(request, exc):
    request_id = getattr(request.state, "request_id", None)

    headers = (
        {"X-Request-ID": request_id}
        if request_id is not None
        else {}
    )

    return JSONResponse(
        status_code=500,
        content={"code": "internal_server_error"},
        headers=headers,
    )


# 4. Health Check
@app.get("/health", tags=["Monitoring"])
async def health_check():
    return {"status": "ok"}


# 5. Readiness Check
@app.get("/ready", tags=["Monitoring"])
async def readiness_check():
    return {"status": "ready"}
