import pytest


@pytest.mark.skip(reason="Thread endpoint not implemented yet")
@pytest.mark.asyncio
async def test_b_cannot_get_a_thread(client, user_a_and_b):
    response = await client.get(
        f"/threads/{user_a_and_b['thread_a_id']}",
        headers={"Authorization": user_a_and_b['token_b']}
    )
    assert response.status_code == 404


@pytest.mark.skip(reason="Agent invocation endpoint not implemented yet")
@pytest.mark.asyncio
async def test_b_cannot_invoke_a_agent(client, user_a_and_b):
    response = await client.post(
        f"/agents/{user_a_and_b['agent_a_id']}/invoke",
        headers={"Authorization": user_a_and_b['token_b']},
        json={"message": "Hello"}
    )
    assert response.status_code == 403
