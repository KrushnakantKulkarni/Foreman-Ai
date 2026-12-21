import asyncio
from contextlib import contextmanager
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import httpx
import pytest

from app.core import observability as obs
from app.core.config import settings
from app.main import app


@pytest.fixture
def telemetry(monkeypatch):
    client = MagicMock()
    observation = MagicMock()

    @contextmanager
    def start(**kwargs):
        yield observation

    client.start_as_current_observation.side_effect = start

    monkeypatch.setattr(settings, "langfuse_enabled", True)
    monkeypatch.setattr(obs, "_client", client)

    return client, observation


async def test_request_id():
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        first = await client.get(
            "/health",
            headers={"X-Request-ID": "untrusted"},
        )
        second = await client.get("/health")

    first_id = first.headers["X-Request-ID"]
    second_id = second.headers["X-Request-ID"]

    assert first.status_code == 200
    assert second.status_code == 200
    assert UUID(first_id).version == 4
    assert UUID(second_id).version == 4
    assert first_id != second_id
    assert obs.request_id_var.get() is None


def test_disabled_telemetry(monkeypatch, telemetry):
    client, _ = telemetry
    monkeypatch.setattr(settings, "langfuse_enabled", False)

    with obs.observe("disabled") as observation:
        assert observation is None

    client.start_as_current_observation.assert_not_called()


def test_correlation_metadata(telemetry):
    client, _ = telemetry

    request_id = str(uuid4())
    user_id, thread_id, run_id = uuid4(), uuid4(), uuid4()

    token = obs.request_id_var.set(request_id)

    try:
        metadata = obs.execution_metadata(
            user_id, thread_id, run_id
        )

        with obs.observe(
            "foreman.invoke",
            as_type="agent",
            metadata=metadata,
        ):
            pass
    finally:
        obs.request_id_var.reset(token)

    assert metadata == {
        "request_id": request_id,
        "user_id": str(user_id),
        "thread_id": str(thread_id),
        "run_id": str(run_id),
    }

    client.start_as_current_observation.assert_called_once_with(
        name="foreman.invoke",
        as_type="agent",
        metadata=metadata,
        model=None,
    )


def test_initialization_failure(monkeypatch):
    monkeypatch.setattr(settings, "langfuse_enabled", True)
    monkeypatch.setattr(settings, "langfuse_public_key", "dummy")
    monkeypatch.setattr(settings, "langfuse_secret_key", "dummy")
    monkeypatch.setattr(obs, "_client", None)

    constructor = MagicMock(side_effect=RuntimeError("failure"))
    monkeypatch.setattr(obs, "Langfuse", constructor)

    obs.initialize_observability()

    constructor.assert_called_once()
    assert obs._client is None


def test_observation_start_failure(telemetry):
    client, _ = telemetry

    client.start_as_current_observation.side_effect = RuntimeError(
        "telemetry unavailable"
    )

    executions = []

    with obs.observe("operation") as observation:
        assert observation is None
        executions.append("executed")

    assert executions == ["executed"]


def test_observation_update_failure(telemetry):
    _, observation = telemetry
    observation.update.side_effect = RuntimeError("failure")

    obs.update_observation(observation, level="ERROR")

    observation.update.assert_called_once_with(level="ERROR")


def test_observation_close_failure(telemetry):
    client, observation = telemetry

    @contextmanager
    def failing_manager(**kwargs):
        yield observation
        raise RuntimeError("close failed")

    client.start_as_current_observation.side_effect = failing_manager

    executions = []

    with obs.observe("operation"):
        executions.append("executed")

    assert executions == ["executed"]


def test_application_exception_preserved(telemetry):
    _, observation = telemetry
    original = RuntimeError("PRIVATE_ERROR_MARKER")

    with pytest.raises(RuntimeError) as captured:
        with obs.observe("operation"):
            raise original

    assert captured.value is original

    observation.update.assert_called_once_with(
        level="ERROR",
        status_message="execution_failed",
    )

    assert "PRIVATE_ERROR_MARKER" not in str(
        observation.mock_calls
    )


async def test_concurrent_request_context():
    async def execute():
        request_id = str(uuid4())
        token = obs.request_id_var.set(request_id)

        try:
            await asyncio.sleep(0.01)

            metadata = obs.execution_metadata(
                uuid4(), uuid4(), uuid4()
            )

            assert metadata["request_id"] == request_id
            return metadata
        finally:
            obs.request_id_var.reset(token)

    first, second = await asyncio.gather(execute(), execute())

    assert first["request_id"] != second["request_id"]
    assert first["user_id"] != second["user_id"]
    assert obs.request_id_var.get() is None


def test_observability_lifecycle_reuse(monkeypatch):
    client = MagicMock()
    constructor = MagicMock(return_value=client)

    monkeypatch.setattr(settings, "langfuse_enabled", True)
    monkeypatch.setattr(settings, "langfuse_public_key", "dummy")
    monkeypatch.setattr(settings, "langfuse_secret_key", "dummy")
    monkeypatch.setattr(obs, "_client", None)
    monkeypatch.setattr(obs, "Langfuse", constructor)

    obs.initialize_observability()
    obs.shutdown_observability()

    obs.initialize_observability()
    obs.shutdown_observability()

    constructor.assert_called_once()
    assert client.flush.call_count == 2
    client.shutdown.assert_not_called()
    assert obs._client is client


def test_flush_failure_isolated(telemetry):
    client, _ = telemetry
    client.flush.side_effect = RuntimeError("flush failed")

    obs.shutdown_observability()

    client.flush.assert_called_once()
    assert obs._client is client


async def test_unexpected_error_request_id(monkeypatch):
    from fastapi.routing import APIRoute

    async def fail(scope, receive, send):
        raise RuntimeError("PRIVATE_ERROR_MARKER")

    route = next(
        route for route in app.routes
        if isinstance(route, APIRoute)
        and route.path == "/health"
    )

    monkeypatch.setattr(route, "app", fail)

    transport = httpx.ASGITransport(
        app=app,
        raise_app_exceptions=False,
    )

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/health",
            headers={"X-Request-ID": "untrusted"},
        )

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "internal_server_error"
    assert body["status"] == 500
    assert body["type"] == "about:blank"
    assert body["request_id"] == response.headers["X-Request-ID"]
    assert response.headers["content-type"].startswith(
        "application/problem+json"
    )
    assert UUID(response.headers["X-Request-ID"]).version == 4
    assert "PRIVATE_ERROR_MARKER" not in response.text
    assert obs.request_id_var.get() is None


async def test_untrusted_resume_run_id(monkeypatch, telemetry):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from app.api.routes import threads

    client, _ = telemetry

    user_id = uuid4()
    thread_id = uuid4()
    trusted_run_id = uuid4()

    repository = AsyncMock()
    repository.get_by_id.return_value = SimpleNamespace(
        run_id=trusted_run_id,
    )

    monkeypatch.setattr(
        threads,
        "ThreadRepository",
        lambda: repository,
    )

    checkpointer = MagicMock()
    monkeypatch.setattr(
        threads,
        "get_checkpointer",
        checkpointer,
    )

    session = AsyncMock()

    monkeypatch.setattr(
        threads,
        "require_demo_access",
        AsyncMock(return_value=None),
    )

    request = threads.ResumeRequest(
        run_id=uuid4(),
        approval_ids=[uuid4()],
        decision=True,
    )

    with pytest.raises(HTTPException) as captured:
        await threads.resume_agent_thread(
            thread_id=thread_id,
            request=request,
            user_id=user_id,
            session=session,
        )

    assert captured.value.status_code == 409
    assert captured.value.detail == {
        "code": "approval_not_resumable"
    }

    repository.get_by_id.assert_awaited_once_with(
        session,
        id=thread_id,
        user_id=user_id,
    )

    checkpointer.assert_not_called()
    client.start_as_current_observation.assert_not_called()
    session.rollback.assert_not_awaited()
