from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.execution import invoke_thread
from app.agents.graph import compile_agent_graph
from app.api.deps import get_current_user
from app.checkpointer.postgres_saver import get_checkpointer
from app.core.config import settings
from app.core.demo_access import require_demo_access
from app.core.feature_flags import require_invokes_enabled
from app.core.idempotency import (
    find_replay,
    reserve_request,
    complete_request,
)
from app.core.rate_limiter import enforce_rate_limit, invoke_concurrency
from app.core.observability import observe, execution_metadata
from app.db.repository import AgentRepository, ThreadRepository
from app.db.session import get_session
from app.llm.openai_adapter import OpenAIAdapter
from app.tools.rag_tool import RAGTool
from app.tools.audit import execute_audited
from app.tools.registry import ToolExecutor


router = APIRouter(prefix="/threads", tags=["threads"])

thread_repo = ThreadRepository()
agent_repo = AgentRepository()


class InvokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=20000)


@router.post("/{thread_id}/invoke")
async def invoke(
    thread_id: UUID,
    payload: InvokeRequest,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key")
    ] = None,
):
    await enforce_rate_limit(
        "invoke", str(current_user), limit=10
    )

    thread = await thread_repo.get_by_id(
        session,
        id=thread_id,
        user_id=current_user,
    )

    if thread is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "thread_not_found"},
        )

    await require_demo_access(session, current_user)

    idempotency_scope = {
        "user_id": current_user,
        "thread_id": thread_id,
        "operation": "invoke",
        "key": idempotency_key,
        "payload": payload.model_dump(mode="json"),
    }

    if idempotency_key is not None:
        replay = await find_replay(session, **idempotency_scope)
        if replay is not None:
            return replay

    if thread.status != "idle":
        raise HTTPException(
            status_code=409,
            detail={"code": "thread_busy"},
        )

    agent = await agent_repo.get_by_id(
        session,
        id=thread.agent_id,
        user_id=current_user,
    )

    if agent is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "agent_not_found"},
        )

    await require_invokes_enabled(session)

    if not settings.openai_api_key or not settings.llm_model:
        raise HTTPException(
            status_code=503,
            detail={"code": "llm_not_configured"},
        )

    await session.rollback()

    async with invoke_concurrency(current_user):
        if idempotency_key is not None:
            replay = await reserve_request(
                session, **idempotency_scope
            )
            if replay is not None:
                return replay

        checkpointer = get_checkpointer()

        try:
            await checkpointer.setup()

            gateway = OpenAIAdapter(
                api_key=settings.openai_api_key,
            )

            run_id = uuid4()

            async def search_handler(query: str):
                rag = RAGTool(api_key=settings.openai_api_key)

                chunks = await rag.search_documents(
                    query=query,
                    user_id=current_user,
                    session=session,
                )

                return jsonable_encoder(chunks)

            async def knowledge_search(query: str):
                return await execute_audited(
                    tool_name="search_knowledge_base",
                    handler=search_handler,
                    arguments={"query": query},
                    user_id=current_user,
                    thread_id=thread_id,
                    run_id=run_id,
                )

            def graph_factory(allowed_tools):
                return compile_agent_graph(
                    checkpointer.saver,
                    gateway=gateway,
                    model=settings.llm_model,
                    executor=ToolExecutor(
                        allowed_tools,
                        knowledge_search=knowledge_search,
                    ),
                )

            with observe(
                "foreman.invoke",
                as_type="agent",
                metadata=execution_metadata(current_user, thread_id, run_id),
            ):
                result = await invoke_thread(
                    session,
                    thread_id=thread_id,
                    user_id=current_user,
                    message=payload.message,
                    graph_factory=graph_factory,
                    run_id=run_id,
                )

                if idempotency_key is not None:
                    await complete_request(
                        session,
                        **idempotency_scope,
                        response=jsonable_encoder(result),
                    )

                return result

        finally:
            await checkpointer.close()


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: UUID
    approval_ids: list[UUID] = Field(min_length=1, max_length=10)
    decision: bool = Field(strict=True)


@router.post("/{thread_id}/resume")
async def resume_agent_thread(
    thread_id: UUID,
    request: ResumeRequest,
    user_id: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key")
    ] = None,
):
    from app.agents.execution import resume_thread

    thread = await ThreadRepository().get_by_id(
        session,
        id=thread_id,
        user_id=user_id,
    )

    if thread is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "thread_not_found"},
        )

    idempotency_scope = {
        "user_id": user_id,
        "thread_id": thread_id,
        "operation": "resume",
        "key": idempotency_key,
        "payload": request.model_dump(mode="json"),
    }

    if idempotency_key is not None:
        replay = await find_replay(session, **idempotency_scope)
        if replay is not None:
            return replay

    if thread.run_id != request.run_id:
        raise HTTPException(
            status_code=409,
            detail={"code": "approval_not_resumable"},
        )

    trusted_run_id = thread.run_id

    await session.rollback()

    if idempotency_key is not None:
        replay = await reserve_request(
            session, **idempotency_scope
        )
        if replay is not None:
            return replay

    checkpointer = get_checkpointer()

    try:
        await checkpointer.setup()

        graph = compile_agent_graph(
            checkpointer.saver,
        )

        with observe(
            "foreman.resume",
            as_type="agent",
            metadata=execution_metadata(user_id, thread_id, trusted_run_id),
        ):
            result = await resume_thread(
                session,
                thread_id=thread_id,
                user_id=user_id,
                run_id=request.run_id,
                approval_ids=request.approval_ids,
                decision=request.decision,
                graph=graph,
            )

            if idempotency_key is not None:
                await complete_request(
                    session,
                    **idempotency_scope,
                    response=jsonable_encoder(result),
                )

            return result

    finally:
        await checkpointer.close()
