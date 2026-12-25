import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import SQLAlchemyError

from app.agents.execution import invoke_thread, require_supported_tools
from app.agents.graph import compile_agent_graph
from app.api.deps import get_current_user
from app.checkpointer.postgres_saver import get_checkpointer
from app.core.budget import paid_stage
from app.core.config import settings
from app.core.demo_access import require_demo_access
from app.core.feature_flags import require_invokes_enabled
from app.core.idempotency import find_replay
from app.core.rate_limiter import enforce_rate_limit, invoke_concurrency
from app.core.observability import observe, execution_metadata
from app.db.repository import AgentRepository, ApprovalRepository, ThreadRepository
from app.db.session import get_session, AsyncSessionLocal
from app.documents.ingestion import wait_for_cleanup
from app.llm.metering import metered_chat, record_embedding_usage
from app.llm.openai_adapter import OpenAIAdapter
from app.llm.anthropic_adapter import AnthropicAdapter
from app.tools.rag_tool import RAGTool
from app.tools.audit import execute_audited
from app.tools.registry import ToolExecutor
from app.llm.embeddings import EmbeddingError, EmbeddingTimeout


router = APIRouter(prefix="/threads", tags=["threads"])

thread_repo = ThreadRepository()
agent_repo = AgentRepository()


class ThreadCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: UUID


class ThreadResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    agent_id: UUID
    status: str
    run_id: UUID | None
    execution_outcome: str | None = None
    execution_error_code: str | None = None
    created_at: datetime
    updated_at: datetime


@router.post("", status_code=201, response_model=ThreadResponse)
async def create_thread(
    payload: ThreadCreateRequest,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    thread = await thread_repo.create_thread(
        session,
        user_id=current_user,
        agent_id=payload.agent_id,
    )

    if thread is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "agent_not_found"},
        )

    return ThreadResponse.model_validate(thread)


@router.get("", response_model=list[ThreadResponse])
async def list_threads(
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10000),
):
    return await thread_repo.list_threads(
        session,
        user_id=current_user,
        limit=limit,
        offset=offset,
    )


@router.get("/{thread_id}", response_model=ThreadResponse)
async def get_thread(
    thread_id: UUID,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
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

    return thread


class ConversationMessage(BaseModel):
    role: str
    content: str


@router.get(
    "/{thread_id}/messages",
    response_model=list[ConversationMessage],
)
async def get_thread_messages(
    thread_id: UUID,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10000),
):
    from app.agents.history import public_history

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

    if thread.status == "running":
        raise HTTPException(
            status_code=409,
            detail={"code": "thread_busy"},
        )

    if thread.run_id is None:
        return []

    run_id = str(thread.run_id)

    await session.rollback()

    checkpointer = get_checkpointer()

    try:
        await checkpointer.setup()
        graph = compile_agent_graph(checkpointer.saver)

        snapshot = await graph.aget_state({
            "configurable": {
                "thread_id": str(thread_id),
            }
        })

        if snapshot.values.get("run_id") != run_id:
            raise HTTPException(
                status_code=409,
                detail={"code": "history_unavailable"},
            )

        latest = await thread_repo.lock_owned_thread(
            session,
            id=thread_id,
            user_id=current_user,
        )

        if latest is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "thread_not_found"},
            )

        if latest.status == "running":
            raise HTTPException(
                status_code=409,
                detail={"code": "thread_busy"},
            )

        if str(latest.run_id) != run_id:
            raise HTTPException(
                status_code=409,
                detail={"code": "history_unavailable"},
            )

        messages = public_history(
            snapshot.values.get("messages", [])
        )

        return messages[offset:offset + limit]

    finally:
        await checkpointer.close()


class ApprovalProposal(BaseModel):
    id: UUID
    tool_name: str
    arguments: dict[str, str]
    status: str
    expired: bool
    expires_at: datetime
    decided_at: datetime | None
    execution_started_at: datetime | None
    executed_at: datetime | None


class ThreadApprovalsResponse(BaseModel):
    thread_id: UUID
    run_id: UUID | None
    status: str
    actionable: bool
    approvals: list[ApprovalProposal]


@router.get(
    "/{thread_id}/approvals",
    response_model=ThreadApprovalsResponse,
)
async def get_thread_approvals(
    thread_id: UUID,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    thread = await thread_repo.lock_owned_thread(
        session,
        id=thread_id,
        user_id=current_user,
    )

    if thread is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "thread_not_found"},
        )

    run_id = thread.run_id
    thread_status = thread.status

    rows = []
    total_approvals = 0

    if run_id is not None:
        approval_repo = ApprovalRepository()

        total_approvals = await approval_repo.count_current_approvals(
            session,
            thread_id=thread_id,
            user_id=current_user,
            run_id=run_id,
        )

        rows = await approval_repo.list_current_approvals(
            session,
            thread_id=thread_id,
            user_id=current_user,
            run_id=run_id,
        )

    now = datetime.now(timezone.utc)
    proposals = []
    actionable = (
        thread_status == "waiting_approval"
        and bool(rows)
        and len(rows) == total_approvals
    )

    for approval, tool_call in rows:
        arguments = {}

        valid_arguments = (
            tool_call.tool_name == "send_email"
            and isinstance(tool_call.arguments, dict)
            and set(tool_call.arguments) == {
                "to", "subject", "body"
            }
            and all(
                isinstance(value, str) and value.strip()
                for value in tool_call.arguments.values()
            )
        )

        if valid_arguments:
            arguments = {
                key: tool_call.arguments[key]
                for key in ("to", "subject", "body")
            }

        expired = (
            approval.status == "pending"
            and approval.expires_at <= now
        )

        actionable = actionable and (
            valid_arguments
            and approval.status == "pending"
            and not expired
            and approval.decided_at is None
            and approval.execution_started_at is None
            and approval.executed_at is None
            and tool_call.result is None
        )

        proposals.append(ApprovalProposal(
            id=approval.id,
            tool_name=tool_call.tool_name,
            arguments=arguments,
            status=approval.status,
            expired=expired,
            expires_at=approval.expires_at,
            decided_at=approval.decided_at,
            execution_started_at=approval.execution_started_at,
            executed_at=approval.executed_at,
        ))

    return ThreadApprovalsResponse(
        thread_id=thread_id,
        run_id=run_id,
        status=thread_status,
        actionable=actionable,
        approvals=proposals,
    )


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

    require_supported_tools(agent.allowed_tools)
    await require_invokes_enabled(session)

    api_key = (
        settings.anthropic_api_key
        if settings.llm_provider == "anthropic"
        else settings.openai_api_key
    )

    if not api_key or not settings.llm_model:
        raise HTTPException(
            status_code=503,
            detail={"code": "llm_not_configured"},
        )

    await session.rollback()

    query_usage = []
    retrieval_closed = False

    async def account_query(agent_id):
        if retrieval_closed:
            await record_embedding_usage(query_usage, user_id=current_user, agent_id=agent_id)

    async with AsyncExitStack() as accounting, invoke_concurrency(current_user):
        checkpointer = get_checkpointer()

        try:
            await checkpointer.setup()

            from app.agents.history import collect_approval_map, supports_text_history

            locked_thread = await thread_repo.lock_owned_thread(
                session,
                id=thread_id,
                user_id=current_user,
            )

            if locked_thread is None:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "thread_not_found"},
                )

            if idempotency_key is not None:
                replay = await find_replay(
                    session, **idempotency_scope
                )
                if replay is not None:
                    return replay

            if locked_thread.status != "idle":
                raise HTTPException(
                    status_code=409,
                    detail={"code": "thread_busy"},
                )

            history_graph = compile_agent_graph(
                checkpointer.saver
            )

            snapshot = await history_graph.aget_state({
                "configurable": {
                    "thread_id": str(thread_id),
                }
            })

            expected_run = (
                str(locked_thread.run_id)
                if locked_thread.run_id is not None
                else None
            )

            if snapshot.values.get("run_id") != expected_run:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "history_unavailable"},
                )

            approval_rows = await ApprovalRepository().list_thread_approvals(
                session,
                thread_id=thread_id,
                user_id=current_user,
            )
            approval_map = (
                await collect_approval_map(
                    history_graph,
                    {"configurable": {"thread_id": str(thread_id)}},
                    thread_id,
                )
                if approval_rows
                else {}
            )

            if not supports_text_history(
                snapshot.values.get("messages", []),
                approval_rows=approval_rows,
                approval_map=approval_map,
            ):
                raise HTTPException(
                    status_code=409,
                    detail={"code": "unsupported_history"},
                )

            run_id = uuid4()
            metering_agent_id = locked_thread.agent_id
            accounting.push_async_callback(account_query, metering_agent_id)

            async def search_handler(query: str):
                nonlocal retrieval_closed
                retrieval_session = AsyncSessionLocal()

                async def close_retrieval():
                    nonlocal retrieval_closed
                    await retrieval_session.close()
                    retrieval_closed = True

                try:
                    rag = RAGTool(api_key=settings.openai_api_key)
                    try:
                        with paid_stage(current_user, run_id, "query"):
                            chunks = await rag.search_documents(
                                query=query, user_id=current_user,
                                session=retrieval_session, limit=5, usage=query_usage,
                            )
                        bounded = [chunk.__dict__ | {"content": chunk.content[:1000]} for chunk in chunks]
                        return jsonable_encoder(bounded)
                    finally:
                        await wait_for_cleanup(asyncio.create_task(close_retrieval()))
                except HTTPException:
                    raise
                except EmbeddingTimeout:
                    raise HTTPException(504, detail={"code": "knowledge_search_timeout"}) from None
                except EmbeddingError:
                    raise HTTPException(503, detail={"code": "knowledge_search_provider_failed"}) from None
                except SQLAlchemyError:
                    raise HTTPException(503, detail={"code": "knowledge_search_database_failed"}) from None
                except Exception:
                    raise HTTPException(503, detail={"code": "knowledge_search_failed"}) from None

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
                if settings.llm_provider == "anthropic":
                    gateway = AnthropicAdapter(
                        api_key=api_key,
                        allowed_tools=frozenset(allowed_tools),
                    )
                else:
                    gateway = OpenAIAdapter(api_key=api_key)

                class MeteredGateway:
                    async def chat(self, request):
                        with paid_stage(current_user, run_id, "chat"):
                            return await metered_chat(
                                gateway=gateway,
                                request=request,
                                session=session,
                                user_id=current_user,
                                agent_id=metering_agent_id,
                                provider=settings.llm_provider,
                            )

                synthesis_gateway = None
                if "search_knowledge_base" in allowed_tools:
                    synthesis_adapter = AnthropicAdapter(api_key=api_key, allowed_tools=frozenset())

                    class MeteredSynthesisGateway:
                        async def chat(self, request):
                            with paid_stage(current_user, run_id, "synthesis"):
                                return await metered_chat(
                                    gateway=synthesis_adapter, request=request, session=None,
                                    user_id=current_user, agent_id=metering_agent_id,
                                    provider="anthropic",
                                )
                    synthesis_gateway = MeteredSynthesisGateway()

                return compile_agent_graph(
                    checkpointer.saver,
                    gateway=MeteredGateway(),
                    model=settings.llm_model,
                    executor=ToolExecutor(
                        allowed_tools,
                        knowledge_search=(
                            knowledge_search
                            if settings.openai_api_key
                            else None
                        ),
                    ),
                    synthesis_gateway=synthesis_gateway,
                )

            with observe(
                "foreman.invoke",
                as_type="agent",
                metadata=execution_metadata(current_user, thread_id, run_id),
            ):
                return await invoke_thread(
                    session,
                    thread_id=thread_id,
                    user_id=current_user,
                    message=payload.message,
                    graph_factory=graph_factory,
                    run_id=run_id,
                    idempotency=idempotency_scope if idempotency_key is not None else None,
                )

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
    from app.agents.execution import (
        CLEANUP_TIMEOUT_SECONDS,
        EXECUTION_TIMEOUT_SECONDS,
        resume_thread,
    )
    from app.core.rate_limiter import active_timeout

    timeout = asyncio.timeout(EXECUTION_TIMEOUT_SECONDS)
    token = active_timeout.set(timeout)
    checkpointer = None

    try:
        async with timeout:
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

            if request.decision:
                await require_demo_access(session, user_id)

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

            checkpointer = get_checkpointer()
            await checkpointer.setup()

            graph = compile_agent_graph(
                checkpointer.saver,
            )

            with observe(
                "foreman.resume",
                as_type="agent",
                metadata=execution_metadata(user_id, thread_id, trusted_run_id),
            ):
                return await resume_thread(
                    session,
                    thread_id=thread_id,
                    user_id=user_id,
                    run_id=request.run_id,
                    approval_ids=request.approval_ids,
                    decision=request.decision,
                    graph=graph,
                    idempotency=idempotency_scope if idempotency_key is not None else None,
                )

    except TimeoutError:
        raise HTTPException(
            status_code=504,
            detail={"code": "resume_timeout"},
        ) from None

    finally:
        active_timeout.reset(token)
        if checkpointer is not None:
            try:
                async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
                    await checkpointer.close()
            except Exception:
                pass


class ExpireApprovalsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: UUID
    approval_ids: list[UUID] = Field(min_length=1, max_length=10)


@router.post("/{thread_id}/approvals/expire")
async def expire_thread_approvals(
    thread_id: UUID,
    request: ExpireApprovalsRequest,
    user_id: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key")
    ] = None,
):
    from app.agents.execution import (
        CLEANUP_TIMEOUT_SECONDS,
        EXECUTION_TIMEOUT_SECONDS,
        resume_thread,
    )
    from app.core.rate_limiter import active_timeout

    timeout = asyncio.timeout(EXECUTION_TIMEOUT_SECONDS)
    token = active_timeout.set(timeout)
    checkpointer = None

    try:
        async with timeout:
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

            idempotency_scope = {
                "user_id": user_id,
                "thread_id": thread_id,
                "operation": "expire",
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

            checkpointer = get_checkpointer()
            await checkpointer.setup()
            graph = compile_agent_graph(checkpointer.saver)

            with observe(
                "foreman.expire_approvals",
                as_type="agent",
                metadata=execution_metadata(user_id, thread_id, trusted_run_id),
            ):
                return await resume_thread(
                    session,
                    thread_id=thread_id,
                    user_id=user_id,
                    run_id=request.run_id,
                    approval_ids=request.approval_ids,
                    decision=False,
                    graph=graph,
                    expire=True,
                    idempotency=idempotency_scope if idempotency_key is not None else None,
                )

    except TimeoutError:
        raise HTTPException(
            status_code=504,
            detail={"code": "resume_timeout"},
        ) from None

    finally:
        active_timeout.reset(token)
        if checkpointer is not None:
            try:
                async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
                    await checkpointer.close()
            except Exception:
                pass


class RecoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID


@router.post("/{thread_id}/recover", response_model=ThreadResponse)
async def recover_thread(
    thread_id: UUID,
    request: RecoverRequest,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    thread = await thread_repo.lock_owned_thread(session, id=thread_id, user_id=current_user)
    if thread is None:
        raise HTTPException(404, detail={"code": "thread_not_found"})
    if thread.run_id != request.run_id:
        raise HTTPException(409, detail={"code": "execution_run_mismatch"})
    # Running includes crashed workers whose termination is unverified.
    if thread.status != "blocked":
        raise HTTPException(409, detail={"code": "execution_not_recoverable"})
    checkpointer = get_checkpointer()
    try:
        await checkpointer.setup()
        graph = compile_agent_graph(checkpointer.saver)
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(thread_id)}})
        from app.agents.history import (
            assistant_response,
            collect_approval_map,
            supports_text_history,
        )
        approval_rows = await ApprovalRepository().list_thread_approvals(
            session, thread_id=thread_id, user_id=current_user,
        )
        approval_map = (
            await collect_approval_map(
                graph,
                {"configurable": {"thread_id": str(thread_id)}},
                thread_id,
            )
            if approval_rows
            else {}
        )
        if (snapshot.values.get("run_id") != str(request.run_id)
                or snapshot.next or snapshot.tasks
                or assistant_response(snapshot.values.get("messages", [])) is None
                or not supports_text_history(
                    snapshot.values.get("messages", []),
                    approval_rows=approval_rows,
                    approval_map=approval_map,
                )):
            raise HTTPException(409, detail={"code": "checkpoint_inconsistent"})
        if await ApprovalRepository().count_current_approvals(
            session, thread_id=thread_id, user_id=current_user, run_id=request.run_id,
        ):
            raise HTTPException(409, detail={"code": "approval_not_resumable"})
        changed = await thread_repo.compare_and_set_status(
            session, id=thread_id, user_id=current_user, run_id=request.run_id,
            expected_status="blocked", new_status="idle",
            outcome=thread.execution_outcome, error_code=thread.execution_error_code,
        )
        if not changed:
            raise HTTPException(409, detail={"code": "execution_not_recoverable"})
        await session.commit()
        await session.refresh(thread)
        return thread
    finally:
        await checkpointer.close()
