import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete

from app.main import app
from app.db.session import get_session, AsyncSessionLocal
from app.db.models import Agent, User


# ─────────────────────────────────────────────────────────────
# Fixtures (matching test_auth.py pattern)
# ─────────────────────────────────────────────────────────────

@pytest.fixture
async def db_session():
    """Yields a real async DB session and rolls back after the test."""
    async with AsyncSessionLocal() as session:
        yield session
        await session.rollback()


@pytest.fixture
async def client(db_session: AsyncSession):
    """Overrides the FastAPI dependency to use our test DB session."""
    async def override_get_session():
        yield db_session
    
    app.dependency_overrides[get_session] = override_get_session
    
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
        
    app.dependency_overrides.clear()


@pytest.fixture
async def user_a(client: AsyncClient, db_session: AsyncSession):
    """Creates User A and returns their credentials and token."""
    email = "usera@example.com"
    password = "CorrectHorseBatteryStaple1!"
    
    await client.post("/auth/register", json={"email": email, "password": password})
    login_resp = await client.post("/auth/login", json={"email": email, "password": password})
    token = login_resp.json()["access_token"]
    
    result = await db_session.execute(select(User).where(User.email == email))
    user = result.scalar_one()
    
    yield {"email": email, "password": password, "id": user.id, "token": token}
    
    # Cleanup
    await db_session.execute(delete(Agent).where(Agent.user_id == user.id))
    await db_session.execute(delete(User).where(User.id == user.id))
    await db_session.commit()


@pytest.fixture
async def user_b(client: AsyncClient, db_session: AsyncSession):
    """Creates User B and returns their credentials and token."""
    email = "userb@example.com"
    password = "CorrectHorseBatteryStaple2!"
    
    await client.post("/auth/register", json={"email": email, "password": password})
    login_resp = await client.post("/auth/login", json={"email": email, "password": password})
    token = login_resp.json()["access_token"]
    
    result = await db_session.execute(select(User).where(User.email == email))
    user = result.scalar_one()
    
    yield {"email": email, "password": password, "id": user.id, "token": token}
    
    # Cleanup
    await db_session.execute(delete(Agent).where(Agent.user_id == user.id))
    await db_session.execute(delete(User).where(User.id == user.id))
    await db_session.commit()


def auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ─────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_01_user_a_creates_agent_successfully(client: AsyncClient, user_a: dict):
    payload = {
        "name": "Research Assistant",
        "instructions": "You are a helpful research agent.",
        "allowed_tools": ["web_search", "calculator"],
    }
    resp = await client.post("/agents", json=payload, headers=auth_header(user_a["token"]))

    assert resp.status_code == 201
    data = resp.json()
    assert "id" in data
    assert data["name"] == payload["name"]
    assert data["instructions"] == payload["instructions"]
    assert set(data["allowed_tools"]) == set(payload["allowed_tools"])
    
    user_a["agent_id"] = data["id"]


@pytest.mark.asyncio
async def test_02_user_b_cannot_get_user_a_agent_returns_404(client: AsyncClient, user_a: dict, user_b: dict):
    # User A creates an agent
    create = await client.post(
        "/agents",
        json={
            "name": "Private Agent",
            "instructions": "Secret instructions",
            "allowed_tools": ["web_search"],
        },
        headers=auth_header(user_a["token"]),
    )
    assert create.status_code == 201
    agent_id = create.json()["id"]

    # User B tries to read it
    resp = await client.get(f"/agents/{agent_id}", headers=auth_header(user_b["token"]))
    assert resp.status_code == 404          # MUST be 404
    assert resp.status_code != 403          # explicitly not 403


@pytest.mark.asyncio
async def test_03_user_b_cannot_patch_user_a_agent_returns_404(client: AsyncClient, user_a: dict, user_b: dict):
    create = await client.post(
        "/agents",
        json={
            "name": "Original Name",
            "instructions": "Do not change me",
            "allowed_tools": [],
        },
        headers=auth_header(user_a["token"]),
    )
    agent_id = create.json()["id"]

    resp = await client.patch(
        f"/agents/{agent_id}",
        json={"name": "Hacked"},
        headers=auth_header(user_b["token"]),
    )
    assert resp.status_code == 404

    # Verify the agent was not modified
    get_a = await client.get(f"/agents/{agent_id}", headers=auth_header(user_a["token"]))
    assert get_a.status_code == 200
    assert get_a.json()["name"] == "Original Name"


@pytest.mark.asyncio
async def test_04_user_b_cannot_delete_user_a_agent_returns_404(client: AsyncClient, user_a: dict, user_b: dict):
    create = await client.post(
        "/agents",
        json={
            "name": "Keep Me",
            "instructions": "I should survive",
            "allowed_tools": [],
        },
        headers=auth_header(user_a["token"]),
    )
    agent_id = create.json()["id"]

    resp = await client.delete(f"/agents/{agent_id}", headers=auth_header(user_b["token"]))
    assert resp.status_code == 404

    # Still exists for owner
    get_a = await client.get(f"/agents/{agent_id}", headers=auth_header(user_a["token"]))
    assert get_a.status_code == 200


@pytest.mark.asyncio
async def test_05_user_b_list_does_not_contain_user_a_agent(client: AsyncClient, user_a: dict, user_b: dict):
    # User A creates Agent X
    create_x = await client.post(
        "/agents",
        json={
            "name": "Agent X",
            "instructions": "Owned by A",
            "allowed_tools": ["web_search"],
        },
        headers=auth_header(user_a["token"]),
    )
    assert create_x.status_code == 201
    agent_x_id = create_x.json()["id"]

    # User B creates Agent Y
    create_y = await client.post(
        "/agents",
        json={
            "name": "Agent Y",
            "instructions": "Owned by B",
            "allowed_tools": ["calculator"],
        },
        headers=auth_header(user_b["token"]),
    )
    assert create_y.status_code == 201
    agent_y_id = create_y.json()["id"]

    # User B lists agents
    resp = await client.get("/agents", headers=auth_header(user_b["token"]))
    assert resp.status_code == 200
    agents = resp.json()

    assert len(agents) == 1
    assert agents[0]["id"] == agent_y_id
    assert agent_x_id not in [a["id"] for a in agents]


@pytest.mark.asyncio
async def test_06_unknown_tool_validation_returns_422(client: AsyncClient, user_a: dict, db_session: AsyncSession):
    # Count existing agents for this user
    result = await db_session.execute(select(Agent).where(Agent.user_id == user_a["id"]))
    before_count = len(result.scalars().all())

    resp = await client.post(
        "/agents",
        json={
            "name": "Hacker Agent",
            "instructions": "Try to use a forbidden tool",
            "allowed_tools": ["web_search", "fake_hacking_tool"],
        },
        headers=auth_header(user_a["token"]),
    )

    assert resp.status_code == 422
    
    # No agent was created
    result_after = await db_session.execute(select(Agent).where(Agent.user_id == user_a["id"]))
    after_count = len(result_after.scalars().all())
    assert after_count == before_count