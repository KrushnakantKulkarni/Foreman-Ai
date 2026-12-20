from uuid import UUID
from langgraph.types import Command

from fastapi import HTTPException
from langchain_core.messages import HumanMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repository import (
    AgentRepository,
    ApprovalRepository,
    ThreadRepository,
)
from app.tools.registry import ToolExecutionError, get_tool


thread_repo = ThreadRepository()
agent_repo = AgentRepository()
approval_repo = ApprovalRepository()


async def invoke_thread(
    session: AsyncSession,
    *,
    thread_id: UUID,
    user_id: UUID,
    message: str,
    graph=None,
    graph_factory=None,
) -> dict:
    """Acquire an owned thread and run its configured graph."""

    thread = await thread_repo.get_by_id(
        session,
        id=thread_id,
        user_id=user_id,
    )

    if thread is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "thread_not_found"},
        )

    agent = await agent_repo.get_by_id(
        session,
        id=thread.agent_id,
        user_id=user_id,
    )

    if agent is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "agent_not_found"},
        )

    allowed_tools = frozenset(agent.allowed_tools)

    if (graph is None) == (graph_factory is None):
        raise ValueError("Provide exactly one graph or graph factory")

    if graph_factory is not None:
        graph = graph_factory(allowed_tools)

    acquired = await thread_repo.acquire(
        session,
        id=thread_id,
        user_id=user_id,
    )

    if not acquired:
        await session.rollback()

        raise HTTPException(
            status_code=409,
            detail={"code": "thread_busy"},
        )

    await session.commit()

    config = {
        "configurable": {
            "thread_id": str(thread_id),
        }
    }

    try:
        result = await graph.ainvoke(
            {
                "messages": [HumanMessage(content=message)],
                "iteration_count": 0,
            },
            config=config,
            durability="sync",
        )

        interruptions = result.get("__interrupt__", ())

        if interruptions:
            if len(interruptions) != 1:
                raise ToolExecutionError(
                    "Unexpected interruption count"
                )

            interruption = interruptions[0]
            payload = interruption.value

            if payload.get("type") != "human_approval_required":
                raise ToolExecutionError(
                    "Unexpected interruption type"
                )

            tool_calls = payload["tool_calls"]

            for call in tool_calls:
                get_tool(call["name"])

                if call["name"] not in allowed_tools:
                    raise ToolExecutionError("Tool not allowed")

            approval_ids = await approval_repo.record_interruption(
                session,
                thread_id=thread_id,
                user_id=user_id,
                interrupt_id=interruption.id,
                tool_calls=tool_calls,
            )

            await session.commit()

            return {
                "thread_id": str(thread_id),
                "status": "waiting_approval",
                "approval_ids": [
                    str(approval_id)
                    for approval_id in approval_ids
                ],
            }

        released = await thread_repo.compare_and_set_status(
            session,
            id=thread_id,
            user_id=user_id,
            expected_status="running",
            new_status="idle",
        )

        if not released:
            raise RuntimeError("Thread release failed")

        await session.commit()

        return {
            "thread_id": str(thread_id),
            "status": "idle",
        }

    except Exception:
        await session.rollback()
        raise



async def resume_interrupted_graph(
    *,
    graph,
    thread_id: UUID,
    decision: bool,
) -> dict:
    """Resume a persisted interruption using a trusted decision.

    Internal graph operation only. The caller must enforce
    ownership, approval authorization and thread acquisition.
    """

    if type(decision) is not bool:
        raise ValueError("Invalid approval decision")

    config = {
        "configurable": {
            "thread_id": str(thread_id),
        }
    }

    snapshot = await graph.aget_state(config)

    interruptions = [
        interruption
        for task in snapshot.tasks
        for interruption in task.interrupts
    ]

    if len(interruptions) != 1:
        raise ValueError("Expected one pending interruption")

    interruption = interruptions[0]

    if interruption.value.get("type") != "human_approval_required":
        raise ValueError("Unexpected interruption type")

    result = await graph.ainvoke(
        Command(resume={interruption.id: decision}),
        config=config,
        durability="sync",
    )

    if result.get("__interrupt__"):
        raise RuntimeError("Unexpected additional interruption")

    if result.get("approval_decision") is not decision:
        raise RuntimeError("Approval decision was not restored")

    return result


async def resume_thread(
    session: AsyncSession,
    *,
    thread_id: UUID,
    user_id: UUID,
    decision: bool,
    graph,
) -> dict:
    """Authorize and resume an owned interrupted thread."""
    from datetime import datetime, timezone

    if type(decision) is not bool:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_decision"},
        )

    try:
        thread = await thread_repo.get_by_id(
            session,
            id=thread_id,
            user_id=user_id,
        )

        if thread is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "thread_not_found"},
            )

        agent = await agent_repo.get_by_id(
            session,
            id=thread.agent_id,
            user_id=user_id,
        )

        if agent is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "agent_not_found"},
            )

        acquired = await thread_repo.compare_and_set_status(
            session,
            id=thread_id,
            user_id=user_id,
            expected_status="waiting_approval",
            new_status="running",
        )

        if not acquired:
            raise HTTPException(
                status_code=409,
                detail={"code": "thread_not_waiting"},
            )

        config = {
            "configurable": {
                "thread_id": str(thread_id),
            }
        }

        snapshot = await graph.aget_state(config)

        interruptions = [
            interruption
            for task in snapshot.tasks
            for interruption in task.interrupts
        ]

        if len(interruptions) != 1:
            raise ValueError("Expected one interruption")

        interruption = interruptions[0]
        payload = interruption.value

        if payload.get("type") != "human_approval_required":
            raise ValueError("Unexpected interruption type")

        tool_calls = payload["tool_calls"]

        for call in tool_calls:
            get_tool(call["name"])

            if call["name"] not in agent.allowed_tools:
                raise ValueError("Tool not allowed")

        approvals = await approval_repo.validate_pending_interruption(
            session,
            thread_id=thread_id,
            user_id=user_id,
            interrupt_id=interruption.id,
            tool_calls=tool_calls,
        )

        decided_at = datetime.now(timezone.utc)

        for approval in approvals:
            approval.status = "approved" if decision else "rejected"
            approval.decided_at = decided_at

        await session.commit()

    except (ValueError, ToolExecutionError) as exc:
        await session.rollback()

        raise HTTPException(
            status_code=409,
            detail={"code": "approval_not_resumable"},
        ) from exc

    except Exception:
        await session.rollback()
        raise

    try:
        await resume_interrupted_graph(
            graph=graph,
            thread_id=thread_id,
            decision=decision,
        )

        released = await thread_repo.compare_and_set_status(
            session,
            id=thread_id,
            user_id=user_id,
            expected_status="running",
            new_status="idle",
        )

        if not released:
            raise RuntimeError("Thread release failed")

        await session.commit()

        return {
            "thread_id": str(thread_id),
            "status": "idle",
            "approval_decision": decision,
        }

    except Exception:
        await session.rollback()
        raise
