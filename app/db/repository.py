from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import bindparam, select, update, delete, func
from app.db.models import Agent, Approval, Document, DocumentUpload, Thread, ToolCall, User
import uuid
from datetime import datetime, timedelta, timezone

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
        for_update: bool = False,
    ) -> Agent | None:
        query = select(Agent).where(Agent.id == id, Agent.user_id == user_id)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await session.scalar(query)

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
            for_update=True,
            user_id=user_id,
        )
        if agent is None:
            return None

        active = select(Thread.id).where(
            Thread.agent_id == id,
            Thread.status.in_(("running", "waiting_approval")),
        )
        if await session.scalar(select(active.exists())):
            raise HTTPException(409, detail={"code": "agent_busy"})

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
            for_update=True,
            user_id=user_id,
        )
        if agent is None:
            return False

        associated = select(Thread.id).where(Thread.agent_id == id)
        if await session.scalar(select(associated.exists())):
            raise HTTPException(409, detail={"code": "agent_has_threads"})

        await session.delete(agent)
        await session.flush()
        return True


class ThreadRepository:
    """Ownership-scoped thread access and atomic status transitions."""

    async def create_thread(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        agent_id: uuid.UUID,
    ) -> Thread | None:
        agent = await session.scalar(
            select(Agent)
            .where(
                Agent.id == agent_id,
                Agent.user_id == user_id,
            )
            .with_for_update()
        )

        if agent is None:
            return None

        thread = Thread(
            user_id=user_id,
            agent_id=agent_id,
            status="idle",
        )
        session.add(thread)
        await session.flush()
        await session.refresh(thread)
        return thread

    async def list_threads(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Thread]:
        result = await session.execute(
            select(Thread)
            .where(Thread.user_id == user_id)
            .order_by(Thread.updated_at.desc(), Thread.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())



    async def get_by_id(
        self,
        session: AsyncSession,
        *,
        id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> Thread | None:
        result = await session.execute(
            select(Thread).where(
                Thread.id == id,
                Thread.user_id == user_id,
            )
        )
        return result.scalar_one_or_none()

    async def compare_and_set_status(
        self,
        session: AsyncSession,
        *,
        id: uuid.UUID,
        user_id: uuid.UUID,
        expected_status: str,
        new_status: str,
        run_id: uuid.UUID | None = None,
        outcome: str | None = None,
        error_code: str | None = None,
    ) -> bool:
        result = await session.execute(
            update(Thread)
            .where(
                Thread.id == id,
                Thread.user_id == user_id,
                Thread.status == expected_status,
                *([Thread.run_id == run_id] if run_id is not None else []),
            )
            .values(status=new_status, execution_outcome=outcome, execution_error_code=error_code)
            .returning(Thread.id)
        )
        return result.scalar_one_or_none() is not None

    async def lock_owned_thread(
        self,
        session: AsyncSession,
        *,
        id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> Thread | None:
        result = await session.execute(
            select(Thread)
            .where(
                Thread.id == id,
                Thread.user_id == user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def acquire(
        self,
        session: AsyncSession,
        *,
        id: uuid.UUID,
        user_id: uuid.UUID,
        run_id: uuid.UUID | None = None,
    ) -> bool:
        result = await session.execute(
            update(Thread)
            .where(
                Thread.id == id,
                Thread.user_id == user_id,
                Thread.status == "idle",
            )
            .values(
                status="running",
                execution_outcome="running",
                execution_error_code=None,
                run_id=run_id or uuid.uuid4(),
            )
            .returning(Thread.id)
        )
        return result.scalar_one_or_none() is not None



class ApprovalRepository:
    """Persist sensitive proposals within an owned thread transaction."""

    async def count_current_approvals(
        self,
        session: AsyncSession,
        *,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
        run_id: uuid.UUID,
    ) -> int:
        result = await session.execute(
            select(func.count(Approval.id))
            .join(Thread, Approval.thread_id == Thread.id)
            .where(
                Thread.id == thread_id,
                Thread.user_id == user_id,
                Thread.run_id == run_id,
                Approval.run_id == run_id,
            )
        )
        return result.scalar_one()

    async def list_current_approvals(
        self,
        session: AsyncSession,
        *,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
        run_id: uuid.UUID,
    ) -> list[tuple[Approval, ToolCall]]:
        result = await session.execute(
            select(Approval, ToolCall)
            .join(
                ToolCall,
                Approval.tool_call_id == ToolCall.id,
            )
            .join(
                Thread,
                Approval.thread_id == Thread.id,
            )
            .where(
                Thread.id == thread_id,
                Thread.user_id == user_id,
                Thread.run_id == run_id,
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
                Approval.run_id == run_id,
                ToolCall.thread_id == thread_id,
                ToolCall.user_id == user_id,
            )
            .order_by(Approval.id)
        )

        return [
            (approval, tool_call)
            for approval, tool_call in result.all()
        ]

    async def list_thread_approvals(
        self,
        session: AsyncSession,
        *,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> list[tuple[Approval, ToolCall | None]]:
        """Return all ownership-scoped approval evidence on a thread."""
        result = await session.execute(
            select(Approval, ToolCall)
            .outerjoin(
                ToolCall,
                (Approval.tool_call_id == ToolCall.id)
                & (ToolCall.thread_id == thread_id)
                & (ToolCall.user_id == user_id),
            )
            .join(
                Thread,
                Approval.thread_id == Thread.id,
            )
            .where(
                Thread.id == thread_id,
                Thread.user_id == user_id,
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
            )
            .order_by(Approval.created_at, ToolCall.created_at, Approval.id)
        )
        return list(result.all())

    async def record_interruption(
        self,
        session: AsyncSession,
        *,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
        interrupt_id: str,
        tool_calls: list[dict],
        run_id: uuid.UUID | None = None,
        email_delivery_mode: str = "simulated",
    ) -> list[uuid.UUID]:
        from app.tools.registry import get_tool

        result = await session.execute(
            select(Thread)
            .where(
                Thread.id == thread_id,
                Thread.user_id == user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        thread = result.scalar_one_or_none()

        if thread is None:
            raise LookupError("Thread not found")

        if run_id is not None and thread.run_id != run_id:
            raise ValueError("Thread run mismatch")

        if thread.status not in {"running", "waiting_approval"}:
            raise ValueError("Invalid thread status")

        if not isinstance(interrupt_id, str) or not interrupt_id.strip():
            raise ValueError("Invalid interruption ID")

        sensitive_calls = [
            call for call in tool_calls
            if get_tool(call["name"]).sensitive
        ]

        if not sensitive_calls:
            raise ValueError("No sensitive proposals")

        if thread.run_id is None:
            raise ValueError("Missing thread run identity")

        if thread.status == "waiting_approval":
            approvals = await self.validate_pending_interruption(
                session,
                thread_id=thread_id,
                user_id=user_id,
                interrupt_id=interrupt_id,
                tool_calls=tool_calls,
                run_id=thread.run_id,
            )
            return [approval.id for approval in approvals]

        approval_ids = []

        for call in sensitive_calls:
            approval_id = uuid.uuid5(
                thread_id,
                f"{thread.run_id}:{interrupt_id}:{call['id']}",
            )

            existing = await session.execute(
                select(Approval).where(
                    Approval.id == approval_id,
                    Approval.user_id == user_id,
                    Approval.thread_id == thread_id,
                )
            )

            if existing.scalar_one_or_none() is not None:
                raise ValueError("Unexpected existing approval")

            if thread.status != "running":
                raise ValueError("Unexpected interruption")

            tool_call = ToolCall(
                id=uuid.uuid4(),
                user_id=user_id,
                thread_id=thread_id,
                tool_name=call["name"],
                arguments=call["arguments"],
            )
            session.add(tool_call)
            await session.flush()

            approval = Approval(
                id=approval_id,
                user_id=user_id,
                thread_id=thread_id,
                tool_call_id=tool_call.id,
                status="pending",
                run_id=thread.run_id,
                delivery_mode=email_delivery_mode if call["name"] == "send_email" else None,
                expires_at=(
                    datetime.now(timezone.utc)
                    + timedelta(hours=24)
                ),
            )

            session.add(approval)
            approval_ids.append(approval_id)

        if thread.status == "running":
            thread.status = "waiting_approval"
            thread.execution_outcome = "waiting_approval"
            thread.execution_error_code = None

        await session.flush()
        return approval_ids

    async def validate_pending_interruption(
        self,
        session: AsyncSession,
        *,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
        interrupt_id: str,
        tool_calls: list[dict],
        run_id: uuid.UUID,
        require_expired: bool = False,
        allow_expired: bool = False,
        now: datetime | None = None,
    ) -> list[Approval]:
        from app.tools.registry import get_tool

        approvals = []
        now = datetime.now(timezone.utc) if now is None else now

        for call in tool_calls:
            if not get_tool(call["name"]).sensitive:
                continue

            approval_id = uuid.uuid5(
                thread_id,
                f"{run_id}:{interrupt_id}:{call['id']}",
            )

            result = await session.execute(
                select(Approval, ToolCall)
                .join(
                    ToolCall,
                    Approval.tool_call_id == ToolCall.id,
                )
                .where(
                    Approval.id == approval_id,
                    Approval.user_id == user_id,
                    Approval.thread_id == thread_id,
                    ToolCall.user_id == user_id,
                    ToolCall.thread_id == thread_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )

            row = result.one_or_none()

            if row is None:
                raise ValueError("Approval not found")

            approval, tool_call = row

            if approval.run_id != run_id:
                raise ValueError("Approval run mismatch")

            if approval.execution_started_at is not None:
                raise ValueError("Execution already claimed")

            if tool_call.result is not None:
                raise ValueError("Tool result already exists")

            if approval.status != "pending":
                raise ValueError("Approval is not pending")

            if require_expired:
                if approval.expires_at > now:
                    raise ValueError("Approval not expired")
            elif not allow_expired and approval.expires_at <= now:
                raise ValueError("Approval expired")

            if approval.decided_at is not None:
                raise ValueError("Approval already decided")

            if approval.executed_at is not None:
                raise ValueError("Approval already executed")

            if (
                tool_call.tool_name != call["name"]
                or tool_call.arguments != call["arguments"]
            ):
                raise ValueError("Approval proposal mismatch")

            approvals.append(approval)

        if not approvals:
            raise ValueError("No pending sensitive approvals")

        expected_ids = {approval.id for approval in approvals}

        if len(expected_ids) != len(approvals):
            raise ValueError("Duplicate approval proposals")

        result = await session.execute(
            select(Approval.id).where(
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
                Approval.run_id == run_id,
                Approval.status == "pending",
            )
        )

        if set(result.scalars().all()) != expected_ids:
            raise ValueError("Incomplete approval batch")

        return approvals

    async def decide_pending(
        self,
        session: AsyncSession,
        *,
        approval_id: uuid.UUID,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
        run_id: uuid.UUID,
        decision: bool,
        now: datetime | None = None,
    ) -> bool:
        if type(decision) is not bool:
            raise ValueError("Invalid approval decision")

        now = datetime.now(timezone.utc) if now is None else now

        result = await session.execute(
            update(Approval)
            .where(
                Approval.id == approval_id,
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
                Approval.run_id == run_id,
                Approval.status == "pending",
                Approval.expires_at > now,
                Approval.decided_at.is_(None),
                Approval.execution_started_at.is_(None),
                Approval.executed_at.is_(None),
            )
            .values(
                status="approved" if decision else "rejected",
                decided_at=now,
            )
            .returning(Approval.id)
        )

        return result.scalar_one_or_none() is not None

    async def expire_pending(
        self,
        session: AsyncSession,
        *,
        approval_id: uuid.UUID,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
        run_id: uuid.UUID,
        now: datetime | None = None,
    ) -> bool:
        now = datetime.now(timezone.utc) if now is None else now

        result = await session.execute(
            update(Approval)
            .where(
                Approval.id == approval_id,
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
                Approval.run_id == run_id,
                Approval.status == "pending",
                Approval.expires_at <= now,
                Approval.decided_at.is_(None),
                Approval.execution_started_at.is_(None),
                Approval.executed_at.is_(None),
            )
            .values(
                status="expired",
                decided_at=now,
            )
            .returning(Approval.id)
        )

        return result.scalar_one_or_none() is not None

    async def claim_execution(
        self,
        session: AsyncSession,
        *,
        approval_id: uuid.UUID,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
        run_id: uuid.UUID,
    ) -> bool:
        result = await session.execute(
            update(Approval)
            .where(
                Approval.id == approval_id,
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
                Approval.run_id == run_id,
                Approval.status == "approved",
                Approval.decided_at.is_not(None),
                Approval.execution_started_at.is_(None),
                Approval.executed_at.is_(None),
            )
            .values(
                execution_started_at=datetime.now(timezone.utc),
            )
            .returning(Approval.id)
        )

        return result.scalar_one_or_none() is not None

    async def complete_execution(
        self,
        session: AsyncSession,
        *,
        approval_id: uuid.UUID,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
        run_id: uuid.UUID,
        result: dict,
    ) -> None:
        statement = (
            select(Approval, ToolCall)
            .join(
                ToolCall,
                Approval.tool_call_id == ToolCall.id,
            )
            .where(
                Approval.id == approval_id,
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
                Approval.run_id == run_id,
                Approval.status == "approved",
                Approval.execution_started_at.is_not(None),
                Approval.executed_at.is_(None),
                ToolCall.user_id == user_id,
                ToolCall.thread_id == thread_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        row = (await session.execute(statement)).one_or_none()

        if row is None:
            raise ValueError("Execution cannot be completed")

        approval, tool_call = row

        if tool_call.result is not None:
            raise ValueError("Tool result already exists")

        tool_call.result = result
        approval.executed_at = datetime.now(timezone.utc)

        await session.flush()


class DocumentRepository:
    """Ownership-scoped document upload and chunk persistence."""

    async def lock_user(self, session: AsyncSession, *, user_id: uuid.UUID) -> None:
        await session.execute(select(User.id).where(User.id == user_id).with_for_update())

    async def create_upload_with_chunks(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        filename: str,
        content_type: str,
        size_bytes: int,
        chunks: list[dict],
        status: str = "parsed",
    ) -> DocumentUpload:
        upload = DocumentUpload(
            id=uuid.uuid4(),
            user_id=user_id,
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            status=status,
        )
        session.add(upload)
        await session.flush()

        for chunk in chunks:
            session.add(
                Document(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    upload_id=upload.id,
                    filename=filename,
                    content=chunk["content"],
                    chunk_index=chunk["chunk_index"],
                    page_number=chunk.get("page_number"),
                    embedding=None,
                )
            )
        await session.flush()
        return upload

    async def get_upload_by_id(
        self,
        session: AsyncSession,
        *,
        id: uuid.UUID,
        user_id: uuid.UUID,
        lock: bool = False,
    ) -> DocumentUpload | None:
        query = select(DocumentUpload).where(
            DocumentUpload.id == id, DocumentUpload.user_id == user_id,
        )
        return await session.scalar(query.with_for_update() if lock else query)

    async def has_processing_upload(self, session: AsyncSession, user_id: uuid.UUID) -> bool:
        query = select(DocumentUpload.id).where(
            DocumentUpload.user_id == user_id, DocumentUpload.status == "processing",
        )
        return await session.scalar(query.limit(1)) is not None

    async def embedding_chunks(self, session: AsyncSession, upload: DocumentUpload, *, lock=False):
        query = (
            select(Document.id, Document.chunk_index, Document.content)
            .where(Document.user_id == upload.user_id, Document.upload_id == upload.id)
            .order_by(Document.chunk_index)
            .limit(1001)
        )
        return (await session.execute(query.with_for_update() if lock else query)).all()

    async def interrupted_embedding_is_empty(self, session: AsyncSession, upload: DocumentUpload, *, lock: bool):
        if upload.embedding_model is not None:
            return False
        query = (
            select(Document.chunk_index, Document.embedding.is_not(None))
            .where(Document.upload_id == upload.id, Document.user_id == upload.user_id)
            .order_by(Document.chunk_index)
            .limit(1001)
        )
        rows = (await session.execute(query.with_for_update() if lock else query)).all()
        return 0 < len(rows) <= 1000 and all(
            index == position and not has_vector
            for position, (index, has_vector) in enumerate(rows)
        )

    async def store_embeddings(self, session: AsyncSession, upload: DocumentUpload, chunks, vectors):
        table = Document.__table__
        await session.execute(
            table.update().where(
                table.c.user_id == upload.user_id,
                table.c.upload_id == upload.id,
                table.c.id == bindparam("chunk_id"),
            ),
            [{"chunk_id": chunk.id, "embedding": vector} for chunk, vector in zip(chunks, vectors, strict=True)],
        )

    def _uploads_with_chunk_count(self, user_id: uuid.UUID):
        return (
            select(DocumentUpload, func.count(Document.id))
            .outerjoin(
                Document,
                (Document.upload_id == DocumentUpload.id) & (Document.user_id == user_id),
            )
            .where(DocumentUpload.user_id == user_id)
            .group_by(DocumentUpload.id)
        )

    async def get_upload_with_chunk_count(
        self, session: AsyncSession, *, id: uuid.UUID, user_id: uuid.UUID,
    ) -> tuple[DocumentUpload, int] | None:
        result = await session.execute(
            self._uploads_with_chunk_count(user_id).where(DocumentUpload.id == id)
        )
        row = result.one_or_none()
        return (row[0], row[1]) if row is not None else None

    async def list_uploads(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> list[tuple[DocumentUpload, int]]:
        result = await session.execute(
            self._uploads_with_chunk_count(user_id)
            .order_by(DocumentUpload.created_at, DocumentUpload.id)
            .limit(limit)
            .offset(offset)
        )
        return [(upload, count) for upload, count in result.all()]

    async def count_uploads(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
    ) -> int:
        return await session.scalar(
            select(func.count(DocumentUpload.id)).where(
                DocumentUpload.user_id == user_id
            )
        )

    async def delete_upload(
        self,
        session: AsyncSession,
        *,
        id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> bool:
        result = await session.execute(
            delete(DocumentUpload)
            .where(
                DocumentUpload.id == id,
                DocumentUpload.user_id == user_id,
                DocumentUpload.status != "processing",
            )
            .returning(DocumentUpload.id)
        )
        return result.scalar_one_or_none() is not None
