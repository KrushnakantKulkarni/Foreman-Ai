from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.repository import AgentRepository
from app.db.session import get_session
from app.models.agent import AgentCreate, AgentResponse, AgentUpdate


router = APIRouter(prefix="/agents", tags=["agents"])
agent_repo = AgentRepository()


@router.post(
    "",
    response_model=AgentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent(
    payload: AgentCreate,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    agent = await agent_repo.create(
        session,
        user_id=current_user,
        name=payload.name,
        instructions=payload.instructions,
        allowed_tools=payload.allowed_tools,
    )
    await session.commit()
    await session.refresh(agent)
    return agent


@router.get(
    "",
    response_model=list[AgentResponse],
    status_code=status.HTTP_200_OK,
)
async def list_agents(
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    return await agent_repo.list_for_user(
        session,
        user_id=current_user,
    )


@router.get(
    "/{id}",
    response_model=AgentResponse,
    status_code=status.HTTP_200_OK,
)
async def get_agent(
    id: UUID,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    agent = await agent_repo.get_by_id(
        session,
        id=id,
        user_id=current_user,
    )
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return agent


@router.patch(
    "/{id}",
    response_model=AgentResponse,
    status_code=status.HTTP_200_OK,
)
async def update_agent(
    id: UUID,
    payload: AgentUpdate,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    fields = payload.model_dump(exclude_unset=True)

    agent = await agent_repo.update(
        session,
        id=id,
        user_id=current_user,
        **fields,
    )
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    await session.commit()
    await session.refresh(agent)
    return agent


@router.delete(
    "/{id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_agent(
    id: UUID,
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    deleted = await agent_repo.delete(
        session,
        id=id,
        user_id=current_user,
    )
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)