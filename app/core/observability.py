from contextlib import contextmanager
from contextvars import ContextVar

import structlog
from langfuse import Langfuse
from opentelemetry.sdk.trace import TracerProvider

from app.core.config import settings


logger = structlog.get_logger()
request_id_var = ContextVar("request_id", default=None)
_client: Langfuse | None = None


def initialize_observability():
    global _client

    if not settings.langfuse_enabled or _client is not None:
        return

    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        logger.warning("langfuse_credentials_missing")
        return

    try:
        _client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            base_url=settings.langfuse_host,
            environment=settings.environment,
            tracer_provider=TracerProvider(),
        )
    except Exception:
        logger.warning("langfuse_initialization_failed")


def shutdown_observability():
    if _client is not None:
        try:
            _client.flush()
        except Exception:
            logger.warning("langfuse_flush_failed")


def update_observation(observation, **fields):
    if observation is not None:
        try:
            observation.update(**fields)
        except Exception:
            logger.warning("langfuse_update_failed")


@contextmanager
def observe(name: str, *, as_type="span", metadata=None, model=None):
    if not settings.langfuse_enabled or _client is None:
        yield None
        return

    try:
        manager = _client.start_as_current_observation(
            name=name,
            as_type=as_type,
            metadata=metadata,
            model=model,
        )
        observation = manager.__enter__()
    except Exception:
        logger.warning("langfuse_observation_start_failed")
        yield None
        return

    try:
        yield observation
    except BaseException:
        update_observation(
            observation,
            level="ERROR",
            status_message="execution_failed",
        )
        raise
    finally:
        try:
            manager.__exit__(None, None, None)
        except Exception:
            logger.warning("langfuse_observation_close_failed")


def execution_metadata(user_id, thread_id, run_id):
    return {
        "request_id": request_id_var.get(),
        "user_id": str(user_id),
        "thread_id": str(thread_id),
        "run_id": str(run_id),
    }
