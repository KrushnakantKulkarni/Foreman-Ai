from app.agents.history import assistant_response
from uuid import UUID, uuid4
from langgraph.types import Command

from fastapi import HTTPException
from langchain_core.messages import HumanMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repository import (
    AgentRepository,
    ApprovalRepository,
    ThreadRepository,
)
from app.core.config import settings
from app.tools.registry import ToolExecutionError, get_tool, supports_tools
from app.tools.audit import execute_audited


thread_repo = ThreadRepository()
agent_repo = AgentRepository()
approval_repo = ApprovalRepository()


def require_supported_tools(names):
    if not supports_tools(settings.llm_provider, names):
        raise HTTPException(409, detail={"code": "unsupported_agent_tools"})


async def invoke_thread(
    session: AsyncSession,
    *,
    thread_id: UUID,
    user_id: UUID,
    message: str,
    graph=None,
    graph_factory=None,
    run_id: UUID | None = None,
) -> dict:
    """Acquire an owned thread and run its configured graph."""

    thread = await thread_repo.lock_owned_thread(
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
        for_update=True,
        user_id=user_id,
    )

    if agent is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "agent_not_found"},
        )

    allowed_tools = frozenset(agent.allowed_tools)
    instructions = agent.instructions
    require_supported_tools(allowed_tools)

    if (graph is None) == (graph_factory is None):
        raise ValueError("Provide exactly one graph or graph factory")

    if graph_factory is not None:
        graph = graph_factory(allowed_tools)

    run_id = run_id or uuid4()

    acquired = await thread_repo.acquire(
        session,
        id=thread_id,
        user_id=user_id,
        run_id=run_id,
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
                "instructions": instructions,
                "run_id": str(run_id),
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
                "run_id": str(run_id),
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
            "assistant_response": assistant_response(
                result.get("messages", [])
            ),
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
    run_id: UUID,
    approval_ids: list[UUID],
    graph,
) -> dict:
    """Authorize and resume an owned interrupted thread."""

    if type(decision) is not bool:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_decision"},
        )

    try:
        thread = await thread_repo.lock_owned_thread(
            session,
            id=thread_id,
            user_id=user_id,
        )

        if thread is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "thread_not_found"},
            )

        if thread.run_id != run_id:
            raise ValueError("Thread run mismatch")

        agent = await agent_repo.get_by_id(
            session,
            id=thread.agent_id,
            for_update=True,
            user_id=user_id,
        )

        if agent is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "agent_not_found"},
            )

        if decision:
            require_supported_tools(agent.allowed_tools)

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

        await session.refresh(thread)

        if thread.run_id != run_id:
            raise ValueError("Thread run changed")

        snapshot = await graph.aget_state(config)

        if snapshot.values.get("run_id") != str(run_id):
            raise ValueError("Checkpoint run mismatch")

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

        prepared = []

        for call in tool_calls:
            tool = get_tool(call["name"])

            if call["name"] not in agent.allowed_tools:
                raise ValueError("Tool not allowed")

            if not tool.sensitive:
                if decision:
                    raise ValueError("Mixed approval batch unsupported")
                continue

            arguments = call["arguments"]

            if decision:
                if tool.name != "send_email" or tool.handler is None:
                    raise ValueError("Sensitive tool unavailable")

                if (
                    not isinstance(arguments, dict)
                    or set(arguments) != {"to", "subject", "body"}
                    or any(
                        not isinstance(value, str) or not value.strip()
                        for value in arguments.values()
                    )
                ):
                    raise ValueError("Invalid sensitive tool arguments")

            prepared.append((tool.handler, dict(arguments)))

        approvals = await approval_repo.validate_pending_interruption(
            session,
            thread_id=thread_id,
            user_id=user_id,
            interrupt_id=interruption.id,
            tool_calls=tool_calls,
            run_id=run_id,
        )

        expected_ids = [approval.id for approval in approvals]

        if (
            len(approval_ids) != len(expected_ids)
            or len(set(approval_ids)) != len(approval_ids)
            or set(approval_ids) != set(expected_ids)
        ):
            raise ValueError("Approval identity mismatch")

        for approval_id in expected_ids:
            changed = await approval_repo.decide_pending(
                session,
                approval_id=approval_id,
                thread_id=thread_id,
                user_id=user_id,
                run_id=run_id,
                decision=decision,
            )

            if not changed:
                raise ValueError("Approval decision conflict")

            if decision:
                claimed = await approval_repo.claim_execution(
                    session,
                    approval_id=approval_id,
                    thread_id=thread_id,
                    user_id=user_id,
                    run_id=run_id,
                )

                if not claimed:
                    raise ValueError("Execution claim conflict")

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
        if decision:
            for approval_id, (handler, arguments) in zip(
                expected_ids, prepared, strict=True
            ):
                result = await execute_audited(
                    tool_name="send_email",
                    handler=handler,
                    arguments=arguments,
                    user_id=user_id,
                    thread_id=thread_id,
                    run_id=run_id,
                    approval_id=approval_id,
                )

                await approval_repo.complete_execution(
                    session,
                    approval_id=approval_id,
                    thread_id=thread_id,
                    user_id=user_id,
                    run_id=run_id,
                    result=result,
                )

                await session.commit()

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
