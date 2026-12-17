from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.db.models import Agent, User
import uuid

class UserRepository:
    """
    The ownership choke point. Even on Day 3, we do not instantiate 
    User models directly in the API route. 
    """
    
    async def create_user(
        self, 
        session: AsyncSession, 
        *, 
        email: str, 
        hashed_password: str
    ) -> User:
        user = User(id=uuid.uuid4(), email=email, hashed_password=hashed_password)
        session.add(user)
        await session.flush()
        return user

    async def get_user_by_email(
        self, 
        session: AsyncSession, 
        *, 
        email: str
    ) -> User | None:
        result = await session.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()


class AgentRepository:
    """
    Ownership choke point for Agent access.
    Every read and write is scoped by user_id.
    """

    _UPDATABLE_FIELDS = {"name", "instructions", "allowed_tools"}

    async def create(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        name: str,
        instructions: str,
        allowed_tools: list[str],
    ) -> Agent:
        agent = Agent(
            user_id=user_id,
            name=name,
            instructions=instructions,
            allowed_tools=allowed_tools,
        )
        session.add(agent)
        await session.flush()
        return agent

    async def get_by_id(
        self,
        session: AsyncSession,
        *,
        id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> Agent | None:
        result = await session.execute(
            select(Agent).where(
                Agent.id == id,
                Agent.user_id == user_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_for_user(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
    ) -> list[Agent]:
        result = await session.execute(
            select(Agent)
            .where(Agent.user_id == user_id)
            .order_by(Agent.created_at)
        )
        return list(result.scalars().all())

    async def update(
        self,
        session: AsyncSession,
        *,
        id: uuid.UUID,
        user_id: uuid.UUID,
        **fields,
    ) -> Agent | None:
        unknown_fields = set(fields) - self._UPDATABLE_FIELDS
        if unknown_fields:
            raise ValueError(
                f"Unsupported Agent fields: {sorted(unknown_fields)}"
            )

        agent = await self.get_by_id(
            session,
            id=id,
            user_id=user_id,
        )
        if agent is None:
            return None

        for field, value in fields.items():
            setattr(agent, field, value)

        await session.flush()
        return agent

    async def delete(
        self,
        session: AsyncSession,
        *,
        id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> bool:
        agent = await self.get_by_id(
            session,
            id=id,
            user_id=user_id,
        )
        if agent is None:
            return False

        await session.delete(agent)
        await session.flush()
        return True