from uuid import UUID

import pytest


@pytest.mark.parametrize(
    "method,path,payload,status,code",
    [
        ("GET", "/unknown-route", None, 404, "http_404"),
        ("POST", "/health", None, 405, "http_405"),
        ("POST", "/auth/refresh", None, 401, "csrf_failed"),
        ("POST", "/auth/register", {}, 422, "validation_error"),
    ],
)
async def test_problem_response_contract(
    client, method, path, payload, status, code
):
    response = await client.request(
        method,
        path,
        json=payload,
    )

    assert response.status_code == status
    assert response.headers["content-type"].startswith(
        "application/problem+json"
    )

    body = response.json()

    assert body["type"] == "about:blank"
    assert body["status"] == status
    assert body["code"] == code
    assert body["title"]

    request_id = body["request_id"]

    assert UUID(request_id).version == 4
    assert response.headers["X-Request-ID"] == request_id
    assert body["instance"] == f"urn:uuid:{request_id}"

    if status == 405:
        assert "GET" in response.headers["Allow"]

    if status == 422:
        assert body["errors"]


async def test_validation_error_excludes_raw_input(client):
    marker = "PRIVATE_INPUT_MARKER"

    response = await client.post(
        "/auth/register",
        json={
            "email": marker,
            "password": "short",
        },
    )

    assert response.status_code == 422
    assert marker not in response.text

    body = response.json()

    assert body["code"] == "validation_error"

    for error in body["errors"]:
        assert set(error) == {"type", "loc", "msg"}
        assert error["msg"] == "Invalid input"
