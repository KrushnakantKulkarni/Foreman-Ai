import os
from collections.abc import Awaitable, Callable
from uuid import UUID

import rootsign

from app.core.config import settings
from app.core.observability import observe


async def execute_audited(
    *,
    tool_name: str,
    handler: Callable[..., Awaitable],
    arguments: dict,
    user_id: UUID,
    thread_id: UUID,
    run_id: UUID,
    approval_id: UUID | None = None,
):
    """Record sanitized evidence around an authorized tool execution."""

    async def execute_handler():
        with observe(tool_name, as_type="tool"):
            return await handler(**arguments)

    if not settings.audit_enabled:
        return await execute_handler()

    result = None

    @rootsign.trace(tool_name=tool_name)
    async def execute(
        user_id: str,
        thread_id: str,
        run_id: str,
        approval_id: str | None,
    ):
        nonlocal result

        result = await execute_handler()
        evidence = {"status": "completed"}
        if tool_name == "send_email" and isinstance(result, dict) and result.get("status") in (
            "provider_accepted", "rejected", "uncertain",
        ):
            evidence["delivery_outcome"] = result["status"]
        return evidence

    async with rootsign.session(
        user_id=str(user_id),
        objective="Foreman authorized tool execution",
    ):
        await execute(
            user_id=str(user_id),
            thread_id=str(thread_id),
            run_id=str(run_id),
            approval_id=(
                str(approval_id) if approval_id is not None else None
            ),
        )

    return result



def initialize_audit() -> None:
    if not settings.audit_enabled:
        return

    environments = {
        "local": "development",
        "test": "development",
        "development": "development",
        "staging": "staging",
        "prod": "production",
        "production": "production",
    }
    if settings.environment not in environments:
        raise ValueError("Unsupported audit environment")

    os.environ["ROOTSIGN_BACKEND"] = "jsonl"
    os.environ["ROOTSIGN_DATA_DIR"] = settings.audit_data_dir
    os.environ["ROOTSIGN_ON_RECORD_LOSS"] = "fail"

    rootsign.init(
        agent="foreman",
        environment=environments[settings.environment],
        framework="langgraph",
        risk_tier="high",
        permitted_tools=[
            "search_knowledge_base",
            "send_email",
        ],
    )
