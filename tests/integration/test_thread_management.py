from uuid import uuid4

import pytest


async def create_account(client):
    email = f"{uuid4().hex}@example.com"
    password = "TestPassword123!"

    credentials = {
        "email": email,
        "password": password,
    }

    response = await client.post(
        "/auth/register", json=credentials
    )
    assert response.status_code in (200, 201), response.text

    response = await client.post(
        "/auth/login", json=credentials
    )
    assert response.status_code == 200, response.text

    return {
        "Authorization": f"Bearer {response.json()['access_token']}"
    }


async def create_agent(client, headers):
    response = await client.post(
        "/agents",
        headers=headers,
        json={
            "name": "Thread Test Agent",
            "instructions": "Answer questions.",
            "allowed_tools": [],
        },
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["id"]


async def create_thread(client, headers, agent_id):
    response = await client.post(
        "/threads",
        headers=headers,
        json={"agent_id": agent_id},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_create_and_retrieve_thread(client):
    headers = await create_account(client)
    agent_id = await create_agent(client, headers)

    thread = await create_thread(client, headers, agent_id)

    assert thread["agent_id"] == agent_id
    assert thread["status"] == "idle"
    assert thread["run_id"] is None
    assert "user_id" not in thread

    response = await client.get(
        f"/threads/{thread['id']}", headers=headers
    )
    assert response.status_code == 200
    assert response.json() == thread


async def test_thread_endpoints_require_authentication(client):
    thread_id = uuid4()

    assert (await client.post(
        "/threads", json={"agent_id": str(uuid4())}
    )).status_code == 401

    assert (await client.get("/threads")).status_code == 401

    assert (await client.get(
        f"/threads/{thread_id}"
    )).status_code == 401


async def test_foreign_agent_and_thread_rejected(client):
    owner = await create_account(client)
    attacker = await create_account(client)

    agent_id = await create_agent(client, owner)
    thread = await create_thread(client, owner, agent_id)

    response = await client.post(
        "/threads",
        headers=attacker,
        json={"agent_id": agent_id},
    )
    assert response.status_code == 404

    response = await client.get(
        f"/threads/{thread['id']}",
        headers=attacker,
    )
    assert response.status_code == 404

    response = await client.get(
        "/threads", headers=attacker
    )
    assert response.status_code == 200
    assert response.json() == []


async def test_missing_agent_and_thread(client):
    headers = await create_account(client)

    response = await client.post(
        "/threads",
        headers=headers,
        json={"agent_id": str(uuid4())},
    )
    assert response.status_code == 404

    response = await client.get(
        f"/threads/{uuid4()}", headers=headers
    )
    assert response.status_code == 404


@pytest.mark.parametrize(
    "field,value",
    [
        ("user_id", str(uuid4())),
        ("id", str(uuid4())),
        ("status", "running"),
        ("run_id", str(uuid4())),
    ],
)
async def test_protected_fields_rejected(client, field, value):
    headers = await create_account(client)
    agent_id = await create_agent(client, headers)

    response = await client.post(
        "/threads",
        headers=headers,
        json={"agent_id": agent_id, field: value},
    )
    assert response.status_code == 422

    response = await client.get(
        "/threads", headers=headers
    )
    assert response.status_code == 200
    assert response.json() == []


async def test_thread_pagination_and_isolation(client):
    owner = await create_account(client)
    other = await create_account(client)

    agent_id = await create_agent(client, owner)
    other_agent = await create_agent(client, other)

    first = await create_thread(client, owner, agent_id)
    second = await create_thread(client, owner, agent_id)
    await create_thread(client, other, other_agent)

    response = await client.get(
        "/threads?limit=1&offset=0", headers=owner
    )
    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["id"] == second["id"]

    response = await client.get(
        "/threads?limit=1&offset=1", headers=owner
    )
    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["id"] == first["id"]

    response = await client.get(
        "/threads?offset=2", headers=owner
    )
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize(
    "query",
    ["limit=0", "limit=101", "offset=-1", "offset=10001"],
)
async def test_invalid_pagination_rejected(client, query):
    headers = await create_account(client)

    response = await client.get(
        f"/threads?{query}", headers=headers
    )
    assert response.status_code == 422


async def test_thread_creation_with_deleted_agent(client):
    import asyncio

    headers = await create_account(client)
    agent_id = await create_agent(client, headers)

    creation, deletion = await asyncio.wait_for(
        asyncio.gather(
            client.post(
                "/threads",
                headers=headers,
                json={"agent_id": agent_id},
            ),
            client.delete(
                f"/agents/{agent_id}",
                headers=headers,
            ),
        ),
        timeout=10,
    )

    assert creation.status_code in (201, 404), creation.text
    assert deletion.status_code in (200, 204), deletion.text

    response = await client.get("/threads", headers=headers)
    assert response.status_code == 200
    assert response.json() == []


async def test_empty_thread_history(client):
    headers = await create_account(client)
    agent_id = await create_agent(client, headers)
    thread = await create_thread(client, headers, agent_id)

    response = await client.get(
        f"/threads/{thread['id']}/messages",
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json() == []


async def test_foreign_thread_history_rejected(client):
    owner = await create_account(client)
    attacker = await create_account(client)

    agent_id = await create_agent(client, owner)
    thread = await create_thread(client, owner, agent_id)

    response = await client.get(
        f"/threads/{thread['id']}/messages",
        headers=attacker,
    )

    assert response.status_code == 404


async def test_history_requires_authentication(client):
    response = await client.get(
        f"/threads/{uuid4()}/messages"
    )

    assert response.status_code == 401


async def test_new_thread_has_no_approvals(client):
    headers = await create_account(client)
    agent_id = await create_agent(client, headers)
    thread = await create_thread(client, headers, agent_id)

    response = await client.get(
        f"/threads/{thread['id']}/approvals",
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json() == {
        "thread_id": thread["id"],
        "run_id": None,
        "status": "idle",
        "actionable": False,
        "approvals": [],
    }


async def test_foreign_thread_approvals_rejected(client):
    owner = await create_account(client)
    attacker = await create_account(client)

    agent_id = await create_agent(client, owner)
    thread = await create_thread(client, owner, agent_id)

    response = await client.get(
        f"/threads/{thread['id']}/approvals",
        headers=attacker,
    )

    assert response.status_code == 404


async def test_approval_retrieval_requires_authentication(client):
    response = await client.get(
        f"/threads/{uuid4()}/approvals"
    )

    assert response.status_code == 401


@pytest.mark.parametrize("expired", [False, True])
async def test_persisted_approval_retrieval(
    client, db_session, expired
):
    from datetime import datetime, timedelta, timezone
    from uuid import UUID

    from app.db.models import Thread, Approval, ToolCall
    from app.db.repository import ApprovalRepository

    headers = await create_account(client)
    agent_id = await create_agent(client, headers)
    created = await create_thread(client, headers, agent_id)

    thread = await db_session.get(
        Thread, UUID(created["id"])
    )

    thread.status = "running"
    thread.run_id = uuid4()
    await db_session.flush()

    arguments = {
        "to": "recipient@example.com",
        "subject": "Meeting",
        "body": "Meeting tomorrow.",
    }

    approval_ids = await ApprovalRepository().record_interruption(
        db_session,
        thread_id=thread.id,
        user_id=thread.user_id,
        interrupt_id="test-interruption",
        tool_calls=[
            {
                "id": "call-1",
                "name": "send_email",
                "arguments": arguments,
            }
        ],
    )

    approval = await db_session.get(
        Approval, approval_ids[0]
    )

    if expired:
        approval.expires_at = (
            datetime.now(timezone.utc)
            - timedelta(seconds=1)
        )

    await db_session.commit()

    response = await client.get(
        f"/threads/{thread.id}/approvals",
        headers=headers,
    )

    assert response.status_code == 200, response.text

    data = response.json()

    assert data["run_id"] == str(thread.run_id)
    assert data["status"] == "waiting_approval"
    assert data["actionable"] is not expired
    assert len(data["approvals"]) == 1

    proposal = data["approvals"][0]

    assert proposal["id"] == str(approval.id)
    assert proposal["tool_name"] == "send_email"
    assert proposal["arguments"] == arguments
    assert proposal["status"] == "pending"
    assert proposal["expired"] is expired
    assert proposal["decided_at"] is None
    assert proposal["execution_started_at"] is None
    assert proposal["executed_at"] is None
    assert "result" not in proposal
    assert "user_id" not in proposal

    # Retrieval must not modify approval state.
    await db_session.refresh(approval)

    call = await db_session.get(
        ToolCall, approval.tool_call_id
    )

    assert approval.status == "pending"
    assert approval.execution_started_at is None
    assert approval.executed_at is None
    assert call.result is None

    # A previous run must not expose old approvals.
    thread.run_id = uuid4()
    thread.status = "idle"
    await db_session.commit()

    previous = await client.get(
        f"/threads/{thread.id}/approvals",
        headers=headers,
    )

    assert previous.status_code == 200
    assert previous.json()["approvals"] == []
    assert previous.json()["actionable"] is False


@pytest.mark.parametrize("mixed_batch", [False, True])
@pytest.mark.parametrize("foreign_record", ["approval", "tool_call"])
async def test_approval_record_tenant_isolation(
    client, db_session, foreign_record, mixed_batch
):
    from uuid import UUID

    from app.db.models import Thread, Approval, ToolCall
    from app.db.repository import ApprovalRepository

    owner = await create_account(client)
    attacker = await create_account(client)

    agent_id = await create_agent(client, owner)
    foreign_agent = await create_agent(client, attacker)

    created = await create_thread(client, owner, agent_id)
    foreign = await create_thread(client, attacker, foreign_agent)

    thread = await db_session.get(
        Thread, UUID(created["id"])
    )

    foreign_thread = await db_session.get(
        Thread, UUID(foreign["id"])
    )

    thread.status = "running"
    thread.run_id = uuid4()

    await db_session.flush()

    approval_ids = await ApprovalRepository().record_interruption(
        db_session,
        thread_id=thread.id,
        user_id=thread.user_id,
        interrupt_id="tenant-isolation-test",
        tool_calls=[
            {
                "id": "call-1",
                "name": "send_email",
                "arguments": {
                    "to": "private@example.com",
                    "subject": "Private subject",
                    "body": "Private content",
                },
            }
        ] + ([
            {
                "id": "call-2",
                "name": "send_email",
                "arguments": {
                    "to": "valid@example.com",
                    "subject": "Valid subject",
                    "body": "Valid content",
                },
            }
        ] if mixed_batch else []),
    )

    approval = await db_session.get(
        Approval, approval_ids[0]
    )

    tool_call = await db_session.get(
        ToolCall, approval.tool_call_id
    )

    if foreign_record == "approval":
        approval.user_id = foreign_thread.user_id
    else:
        tool_call.user_id = foreign_thread.user_id

    await db_session.commit()

    response = await client.get(
        f"/threads/{thread.id}/approvals",
        headers=owner,
    )

    assert response.status_code == 200
    proposals = response.json()["approvals"]

    if mixed_batch:
        assert len(proposals) == 1
        assert proposals[0]["id"] == str(approval_ids[1])
        assert proposals[0]["arguments"]["body"] == "Valid content"
    else:
        assert proposals == []
    assert response.json()["actionable"] is False

    assert "Private content" not in response.text
    assert "private@example.com" not in response.text

    response = await client.get(
        f"/threads/{thread.id}/approvals",
        headers=attacker,
    )

    assert response.status_code == 404
