import uuid
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response
import structlog
from pydantic_settings import BaseSettings, SettingsConfigDict

# 1. Configuration: Safely read environment variables
class Settings(BaseSettings):
    environment: str = "local"  # Fixed typo here
    database_url: str = "postgresql+psycopg://foreman:foreman@db:5432/foreman"
    log_level: str = "DEBUG"

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8"
    )

# FIXED: Un-indented this so it is OUTSIDE the class
settings = Settings()

# 2. Initialize the FastAPI app
app = FastAPI(
    title="Foreman AI API",
    description="API for Foreman AI",
    version="0.1.0",
)

# 3. Lifespan: Runs when the app starts and stops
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
    
    yield  # The app runs while paused here
    
    logger.info("app_shutting_down")

# Attach the lifespan to the app
app.router.lifespan_context = lifespan

# 4. Health Check: FIXED the missing '@' decorator and dictionary syntax
@app.get("/health", tags=["Monitoring"])
async def health_check():
    return {"status": "ok"}

# 5. Readiness Check: FIXED the missing '@' decorator and dictionary syntax
@app.get("/ready", tags=["Monitoring"])
async def readiness_check():
    return {"status": "ready"}