from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.execution import invoke_thread
from app.agents.graph import compile_agent_graph
from app.api.deps import get_current_user
from app.checkpointer.postgres_saver import get_checkpointer
from app.core.config import settings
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

    if not settings.openai_api_key or not settings.llm_model:
        raise HTTPException(
            status_code=503,
            detail={"code": "llm_not_configured"},
        )


    await session.rollback()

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
            return await invoke_thread(
                session,
                thread_id=thread_id,
                user_id=current_user,
                message=payload.message,
                graph_factory=graph_factory,
                run_id=run_id,
            )

    finally:
        await checkpointer.close()

class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: UUID
    approval_ids: list[UUID] = Field(min_length=1)
    decision: bool = Field(strict=True)


@router.post("/{thread_id}/resume")
async def resume_agent_thread(
    thread_id: UUID,
    request: ResumeRequest,
    user_id: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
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

    if thread.run_id != request.run_id:
        raise HTTPException(
            status_code=409,
            detail={"code": "approval_not_resumable"},
        )

    trusted_run_id = thread.run_id

    await session.rollback()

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
            return await resume_thread(
                session,
                thread_id=thread_id,
                user_id=user_id,
                run_id=request.run_id,
                approval_ids=request.approval_ids,
                decision=request.decision,
                graph=graph,
            )

    finally:
        await checkpointer.close()
