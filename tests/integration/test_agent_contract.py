import asyncio
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import text

from app.agents.execution import invoke_thread
from app.agents.graph import compile_agent_graph
from app.auth.tokens import create_access_token
from app.core.config import settings
from app.db.models import Agent, Thread, User
from app.db.repository import AgentRepository, ThreadRepository
from app.llm.models import LLMResponse, Usage


pytestmark = pytest.mark.asyncio


@pytest.fixture
async def owner(db_session):
    user = User(email=f"{uuid4()}@example.com", password_hash="test-only", is_owner=True)
    db_session.add(user)
    await db_session.commit()
    return user.id


@pytest.fixture
async def agent(db_session, owner):
    agent = Agent(user_id=owner, name="Original", instructions="First", allowed_tools=[])
    db_session.add(agent)
    await db_session.commit()
    return agent


def headers(owner):
    return {"Authorization": f"Bearer {create_access_token(owner)}"}


async def test_configuration_contract(client, db_session, owner, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "openai")
    original = {"name": "  " + "a" * 255 + " ", "instructions": "\n  " + "x" * 9996 + "\n"}
    response = await client.post("/agents", headers=headers(owner), json=original)
    assert response.status_code == 201
    saved = response.json()
    assert saved["name"] == "a" * 255
    assert saved["instructions"] == original["instructions"]
    url = "/agents/" + saved["id"]
    for invalid in (
        {"name": None}, {"instructions": None}, {"allowed_tools": None}, {"extra": 1},
        {"name": "  "}, {"name": "a\x00b"}, {"instructions": "a\x00b"},
        {"name": "a" * 256}, {"instructions": "\t\n"},
        {"instructions": "x" * 10001}, {"allowed_tools": ["send_email"]},
        {"allowed_tools": ["unknown"]}, {"allowed_tools": ["search_knowledge_base"]},
    ):
        assert (await client.post("/agents", headers=headers(owner), json=original | invalid)).status_code == 422
        assert (await client.patch(url, headers=headers(owner), json=invalid)).status_code == 422
    assert (await client.get("/agents", headers=headers(owner))).json() == [saved]
    patched = await client.patch(url, headers=headers(owner), json={"name": " New "})
    assert patched.status_code == 200
    assert patched.json()["name"] == "New"
    assert patched.json()["instructions"] == original["instructions"]
    assert (await client.delete(url, headers=headers(owner))).status_code == 204
    assert (await client.delete(url, headers=headers(owner))).status_code == 404


async def test_locked_instructions_and_history(setup_and_teardown_db, owner, agent):
    factory = setup_and_teardown_db
    gateway = AsyncMock()
    graph = compile_agent_graph(InMemorySaver(), gateway=gateway, model="mock-model")
    gateway.chat.return_value = LLMResponse(content="Response", model="mock-model",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2))
    async with factory() as run, factory() as mutation:
        thread = await ThreadRepository().create_thread(run, user_id=owner, agent_id=agent.id)
        await run.commit()
        stale = await run.get(Agent, agent.id)
        async with asyncio.timeout(10):
            async def provider(request):
                # A fresh transaction can lock the agent while the provider is running.
                await mutation.execute(text("SET LOCAL lock_timeout = '1s'"))
                with pytest.raises(HTTPException) as conflict:
                    await AgentRepository().update(mutation, id=agent.id, user_id=owner, name="Unsafe")
                assert conflict.value.status_code == 409
                await mutation.rollback()
                return gateway.chat.return_value
            gateway.chat.side_effect = provider
            for message in ("One", "Two"):
                await invoke_thread(run, thread_id=thread.id, user_id=owner, graph=graph, message=message)
                if message == "One":
                    await AgentRepository().update(mutation, id=agent.id, user_id=owner, instructions="Second")
                    await mutation.commit()
                    assert stale.instructions == "First"
        messages = [[(m.role, m.content) for m in call.args[0].messages] for call in gateway.chat.await_args_list]
        assert messages == [[("system", "First"), ("user", "One")],
                            [("system", "Second"), ("user", "One"), ("assistant", "Response"), ("user", "Two")]]
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(thread.id)}})
        assert [m.type for m in snapshot.values["messages"]] == ["human", "ai", "human", "ai"]
        assert (await mutation.get(Agent, agent.id)).name == "Original"


async def wait_for_blocked_session(session, pid):
    while not await session.scalar(text("select cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
        await asyncio.sleep(0.01)


async def test_admission_waits_for_configuration_commit(setup_and_teardown_db, agent, owner):
    async with setup_and_teardown_db() as mutation, setup_and_teardown_db() as run:
        thread = await ThreadRepository().create_thread(run, agent_id=agent.id, user_id=owner)
        await run.commit()
        stale = await run.get(Agent, agent.id)
        pid = await run.scalar(text("select pg_backend_pid()"))
        await run.execute(text("SET LOCAL lock_timeout = '5s'"))
        await AgentRepository().update(mutation, id=agent.id, user_id=owner, instructions="Committed")
        graph = AsyncMock()
        graph.ainvoke.return_value = {"messages": []}
        async with asyncio.timeout(8):
            task = asyncio.create_task(invoke_thread(
                run, thread_id=thread.id, user_id=owner, message="Hello", graph=graph
            ))
            try:
                await wait_for_blocked_session(mutation, pid)
                assert stale.instructions == "First"
                graph.ainvoke.assert_not_awaited()
                await mutation.commit()
                assert (await task)["status"] == "idle"
                assert graph.ainvoke.await_args.args[0]["instructions"] == "Committed"
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("delete_first", [True, False])
async def test_thread_creation_and_deletion_serialize(setup_and_teardown_db, agent, owner, delete_first):
    async with setup_and_teardown_db() as first, setup_and_teardown_db() as second:
        async def create(session):
            return await ThreadRepository().create_thread(session, agent_id=agent.id, user_id=owner)

        async def delete(session):
            return await AgentRepository().delete(session, id=agent.id, user_id=owner)

        leader, follower = (delete, create) if delete_first else (create, delete)
        async with asyncio.timeout(8):
            await second.execute(text("SET LOCAL lock_timeout = '5s'"))
            pid = await second.scalar(text("select pg_backend_pid()"))
            assert await leader(first)
            task = asyncio.create_task(follower(second))
            try:
                await wait_for_blocked_session(first, pid)
                await first.commit()
                if delete_first:
                    assert await task is None
                else:
                    with pytest.raises(HTTPException) as conflict:
                        await task
                    assert conflict.value.detail == {"code": "agent_has_threads"}
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_legacy_tools_and_pending_mutations(client, db_session, agent, owner):
    agent.allowed_tools = ["calculator"]
    thread = Thread(user_id=owner, agent_id=agent.id, status="idle")
    db_session.add(thread)
    await db_session.commit()
    auth = headers(owner)
    url = f"/agents/{agent.id}"
    assert (await client.get(url, headers=auth)).json()["allowed_tools"] == ["calculator"]
    refusal = await client.post(f"/threads/{thread.id}/invoke", headers=auth, json={"message": "hi"})
    assert refusal.status_code == 409
    assert refusal.json()["code"] == "unsupported_agent_tools"
    await db_session.refresh(thread)
    assert thread.status == "idle" and thread.run_id is None
    assert (await client.patch(url, headers=auth, json={"allowed_tools": []})).status_code == 200
    thread.status = "waiting_approval"
    await db_session.commit()
    assert (await client.patch(url, headers=auth, json={"instructions": "unsafe"})).status_code == 409
    assert (await client.delete(url, headers=auth)).status_code == 409
    await db_session.refresh(agent)
    await db_session.refresh(thread)
    assert thread.status == "waiting_approval" and agent.instructions == "First"
