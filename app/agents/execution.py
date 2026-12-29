import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import partial

from app.agents.history import (
    active_approval_evidence,
    assistant_response,
    collect_approval_map,
    snapshot_approval_evidence,
)
from uuid import UUID, uuid4
from langgraph.types import Command

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from langchain_core.messages import HumanMessage
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.idempotency import (
    complete_request,
    fail_request,
    find_replay,
    reserve_request,
)
from app.db.repository import (
    AgentRepository,
    ApprovalRepository,
    ThreadRepository,
)
from app.core.config import settings
from app.core.email_delivery import deliver_reserved_email, reserve_email, validate_real_email
from app.core.budget import BudgetError
from app.db.models import BudgetReservation, EmailDeliveryReservation
from app.db.session import rollback_session
from app.documents.ingestion import require_resource_capacity, resource_admission_blocked
from app.core.rate_limiter import active_timeout
from app.tools.registry import ToolExecutionError, get_tool, supports_tools
from app.tools.audit import execute_audited


thread_repo = ThreadRepository()
agent_repo = AgentRepository()
approval_repo = ApprovalRepository()


EXECUTION_TIMEOUT_SECONDS = 120
CLEANUP_TIMEOUT_SECONDS = 5


async def _rollback_bounded(session: AsyncSession) -> bool:
    return await rollback_session(session, timeout=CLEANUP_TIMEOUT_SECONDS)


@asynccontextmanager
async def execution_lifecycle(
    session,
    *,
    thread_id,
    user_id,
    run_id,
    uncertain=False,
    email_reservation_id: UUID | None = None,
    idempotency: dict | None = None,
):
    outer_timeout = active_timeout.get()
    try:
        async with asyncio.timeout(EXECUTION_TIMEOUT_SECONDS):
            yield
    except (Exception, asyncio.CancelledError) as exc:
        # Recovery cannot establish termination of a worker still marked running.
        timed_out = isinstance(exc, TimeoutError) or (
            isinstance(exc, asyncio.CancelledError)
            and outer_timeout is not None
            and outer_timeout.expired()
        )
        code = (
            "execution_timeout" if timed_out
            else "execution_cancelled" if isinstance(exc, asyncio.CancelledError)
            else "execution_failed"
        )
        outcome = "outcome_unknown" if uncertain or resource_admission_blocked.is_set() else "failed"
        if await _rollback_bounded(session):
            try:
                async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
                    if outcome == "failed" and email_reservation_id is not None:
                        email_outcome = await session.scalar(
                            select(EmailDeliveryReservation.outcome)
                            .where(EmailDeliveryReservation.id == email_reservation_id)
                        )
                        if email_outcome not in ("provider_accepted", "rejected"):
                            outcome = "outcome_unknown"
                    if outcome == "failed":
                        unresolved = await session.scalar(select(BudgetReservation.id).where(
                            BudgetReservation.user_id == user_id, BudgetReservation.operation_id == run_id,
                            BudgetReservation.status.in_(("reserved", "uncertain")),
                        ).limit(1))
                        if unresolved or (isinstance(exc, BudgetError) and
                                          exc.detail["code"] == "budget_reservation_uncertain"):
                            outcome = "outcome_unknown"
                    changed = await thread_repo.compare_and_set_status(
                        session, id=thread_id, user_id=user_id, run_id=run_id,
                        expected_status="running", new_status="blocked",
                        outcome=outcome, error_code=code,
                    )
                    if changed and idempotency is not None:
                        await fail_request(
                            session,
                            **idempotency,
                            status=outcome,
                            run_id=run_id,
                            commit=False,
                        )
                    await session.commit()
            except (Exception, asyncio.CancelledError):
                await _rollback_bounded(session)
        raise


def require_supported_tools(names):
    if not supports_tools(settings.llm_provider, names):
        raise HTTPException(409, detail={"code": "unsupported_agent_tools"})
    if "search_knowledge_base" in names and (
        not settings.openai_api_key or not settings.openai_api_key.strip()
    ):
        raise HTTPException(503, detail={"code": "embedding_provider_not_configured"})


async def invoke_thread(
    session: AsyncSession,
    *,
    thread_id: UUID,
    user_id: UUID,
    message: str,
    graph=None,
    graph_factory=None,
    run_id: UUID | None = None,
    idempotency: dict | None = None,
) -> dict:
    """Acquire an owned thread and run its configured graph."""

    try:
        # Strict lock order: threads -> agents -> idempotency_keys.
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

        if idempotency is not None:
            replay = await find_replay(session, **idempotency)
            if replay is not None:
                await _rollback_bounded(session)
                return replay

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
            raise HTTPException(
                status_code=409,
                detail={"code": "thread_busy"},
            )

        if idempotency is not None:
            replay = await reserve_request(
                session,
                **idempotency,
                run_id=run_id,
                commit=False,
            )
            if replay is not None:
                await _rollback_bounded(session)
                return replay

        approval_evidence = snapshot_approval_evidence(
            await approval_repo.list_thread_approvals(
                session,
                thread_id=thread_id,
                user_id=user_id,
            )
        )
        approval_map = (
            await collect_approval_map(graph, {"configurable": {"thread_id": str(thread_id)}}, thread_id)
            if approval_evidence
            else {}
        )

        await session.commit()

    except BaseException:
        await _rollback_bounded(session)
        raise

    config = {
        "configurable": {
            "thread_id": str(thread_id),
        }
    }

    async with execution_lifecycle(
        session,
        thread_id=thread_id,
        user_id=user_id,
        run_id=run_id,
        uncertain=False,
        idempotency=idempotency,
    ):
        evidence_token = active_approval_evidence.set((approval_evidence, approval_map))
        try:
            result = await graph.ainvoke(
                {
                    "messages": [HumanMessage(content=message)],
                    "iteration_count": 0,
                    "instructions": instructions,
                    "run_id": str(run_id),
                    "allowed_tools": tuple(sorted(allowed_tools)),
                    "rag_used": False,
                    "rag_sources": [],
                },
                config=config,
                durability="sync",
            )
        finally:
            active_approval_evidence.reset(evidence_token)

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

            delivery_mode = settings.email_delivery_mode
            if delivery_mode == "real" and any(call["name"] == "send_email" for call in tool_calls):
                if len(tool_calls) != 1:
                    raise HTTPException(422, detail={"code": "email_invalid_payload"})
                validate_real_email(tool_calls[0]["arguments"])

            approval_ids = await approval_repo.record_interruption(
                session,
                email_delivery_mode=delivery_mode,
                thread_id=thread_id,
                user_id=user_id,
                interrupt_id=interruption.id,
                tool_calls=tool_calls,
                run_id=run_id,
            )

            response = {
                "thread_id": str(thread_id),
                "status": "waiting_approval",
                "run_id": str(run_id),
                "approval_ids": [
                    str(approval_id)
                    for approval_id in approval_ids
                ],
            }

            if idempotency is not None:
                await complete_request(
                    session,
                    **idempotency,
                    response=jsonable_encoder(response),
                    run_id=run_id,
                    commit=False,
                )

            await session.commit()

            return response

        released = await thread_repo.compare_and_set_status(
            session,
            id=thread_id,
            user_id=user_id,
            expected_status="running",
            run_id=run_id,
            outcome="completed",
            new_status="idle",
        )

        if not released:
            raise RuntimeError("Thread release failed")

        response = {
            "thread_id": str(thread_id),
            "status": "idle",
            "run_id": str(run_id),
            "assistant_response": assistant_response(
                result.get("messages", [])
            ),
        }
        if result.get("rag_used") is True:
            response["sources"] = result.get("rag_sources", [])

        if idempotency is not None:
            await complete_request(
                session,
                **idempotency,
                response=jsonable_encoder(response),
                run_id=run_id,
                commit=False,
            )

        await session.commit()

        return response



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
    expire: bool = False,
    idempotency: dict | None = None,
) -> dict:
    """Authorize and resume an owned interrupted thread."""

    if type(decision) is not bool or (expire and decision):
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_decision"},
        )

    try:
        # Strict lock order: threads -> agents -> approvals/tool_calls -> idempotency_keys.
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

        if idempotency is not None:
            replay = await find_replay(session, **idempotency)
            if replay is not None:
                await _rollback_bounded(session)
                return replay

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
            run_id=run_id,
            outcome="running",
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

            prepared.append((tool.name, tool.handler, dict(arguments)))

        now = datetime.now(timezone.utc)

        approvals = await approval_repo.validate_pending_interruption(
            session,
            thread_id=thread_id,
            user_id=user_id,
            interrupt_id=interruption.id,
            tool_calls=tool_calls,
            run_id=run_id,
            require_expired=expire,
            allow_expired=not decision and not expire,
            now=now,
        )

        expected_ids = [approval.id for approval in approvals]

        if (
            len(approval_ids) != len(expected_ids)
            or len(set(approval_ids)) != len(approval_ids)
            or set(approval_ids) != set(expected_ids)
        ):
            raise ValueError("Approval identity mismatch")

        expired_ids = []
        rejected_ids = []
        email_deliveries = []
        reservation_id = None

        if decision and any(approval.delivery_mode == "real" for approval in approvals):
            if len(tool_calls) != 1 or len(approvals) != 1 or prepared[0][0] != "send_email":
                raise HTTPException(422, detail={"code": "email_invalid_payload"})

        for approval, (name, _, arguments) in zip(approvals, prepared, strict=True):
            approval_id = approval.id
            if expire or (not decision and approval.expires_at <= now):
                changed = await approval_repo.expire_pending(
                    session,
                    approval_id=approval_id,
                    thread_id=thread_id,
                    user_id=user_id,
                    run_id=run_id,
                    now=now,
                )
                expired_ids.append(approval_id)
            else:
                changed = await approval_repo.decide_pending(
                    session,
                    approval_id=approval_id,
                    thread_id=thread_id,
                    user_id=user_id,
                    run_id=run_id,
                    decision=decision,
                    now=now,
                )
                if not decision:
                    rejected_ids.append(approval_id)
                    if name == "send_email":
                        email_deliveries.append({
                            "approval_id": str(approval_id),
                            "delivery_mode": approval.delivery_mode or "simulated",
                            "delivery_outcome": "rejected",
                        })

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

                if approval.delivery_mode == "real":
                    reservation_id = await reserve_email(
                        session, user_id=user_id, approval_id=approval_id,
                        run_id=run_id, arguments=arguments,
                    )

        if idempotency is not None:
            replay = await reserve_request(
                session,
                **idempotency,
                run_id=run_id,
                commit=False,
            )
            if replay is not None:
                await _rollback_bounded(session)
                return replay

        await session.commit()

    except (ValueError, ToolExecutionError) as exc:
        await _rollback_bounded(session)

        raise HTTPException(
            status_code=409,
            detail={"code": "approval_not_resumable"},
        ) from exc

    except BaseException:
        # Never undo a claim that commit() may already have made durable.
        await _rollback_bounded(session)
        raise

    async with execution_lifecycle(
        session,
        thread_id=thread_id,
        user_id=user_id,
        run_id=run_id,
        uncertain=decision and reservation_id is None,
        email_reservation_id=reservation_id,
        idempotency=idempotency,
    ):
        if decision:
            for approval_id, (_, handler, arguments) in zip(expected_ids, prepared, strict=True):
                require_resource_capacity()
                if reservation_id is not None:
                    handler = partial(deliver_reserved_email, reservation_id=reservation_id, user_id=user_id)

                result = await execute_audited(
                    tool_name="send_email",
                    handler=handler,
                    arguments=arguments,
                    user_id=user_id,
                    thread_id=thread_id,
                    run_id=run_id,
                    approval_id=approval_id,
                )

                delivery_outcome = result["status"] if reservation_id is not None else "simulated"
                if delivery_outcome == "uncertain":
                    raise HTTPException(502, detail={"code": "email_delivery_uncertain"})

                email_deliveries.append({
                    "approval_id": str(approval_id),
                    "delivery_mode": "real" if reservation_id is not None else "simulated",
                    "delivery_outcome": delivery_outcome,
                })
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

        outcome = (
            "completed" if decision
            else "expired" if expired_ids and not rejected_ids
            else "rejected_with_expired" if expired_ids
            else "rejected"
        )

        released = await thread_repo.compare_and_set_status(
            session,
            id=thread_id,
            user_id=user_id,
            expected_status="running",
            run_id=run_id,
            outcome=outcome,
            new_status="idle",
        )

        if not released:
            raise RuntimeError("Thread release failed")

        if expire:
            response = {
                "thread_id": str(thread_id),
                "status": "idle",
                "run_id": str(run_id),
                "execution_outcome": "expired",
                "approval_ids": [str(aid) for aid in expected_ids],
            }
        else:
            response = {
                "thread_id": str(thread_id),
                "status": "idle",
                "run_id": str(run_id),
                "approval_decision": decision,
            }
            if email_deliveries:
                response["email_deliveries"] = email_deliveries

        if idempotency is not None:
            await complete_request(
                session,
                **idempotency,
                response=jsonable_encoder(response),
                run_id=run_id,
                commit=False,
            )

        await session.commit()

        return response
