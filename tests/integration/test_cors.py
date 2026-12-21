import httpx
import pytest

from app.core.cors import configure_cors
from app.main import app


ALLOWED_ORIGIN = "http://localhost:5173"


@pytest.mark.parametrize(
    "origin,expected_status",
    [
        (ALLOWED_ORIGIN, 200),
        ("https://untrusted.example", 400),
    ],
)
async def test_cors_preflight(origin, expected_status):
    wrapped = configure_cors(app, [ALLOWED_ORIGIN])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wrapped),
        base_url="http://test",
    ) as client:
        response = await client.options(
            "/auth/login",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": (
                    "authorization,content-type,idempotency-key"
                ),
            },
        )

    assert response.status_code == expected_status

    if expected_status == 200:
        assert response.headers[
            "Access-Control-Allow-Origin"
        ] == ALLOWED_ORIGIN

        assert response.headers[
            "Access-Control-Allow-Credentials"
        ] == "true"
    else:
        assert "Access-Control-Allow-Origin" not in response.headers


async def test_cors_on_structured_error():
    wrapped = configure_cors(app, [ALLOWED_ORIGIN])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wrapped),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/unknown-route",
            headers={"Origin": ALLOWED_ORIGIN},
        )

    assert response.status_code == 404
    assert response.json()["code"] == "http_404"

    assert response.headers[
        "Access-Control-Allow-Origin"
    ] == ALLOWED_ORIGIN

    assert "X-Request-ID" in response.headers[
        "Access-Control-Expose-Headers"
    ]


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "https://*.example.com",
        "https://example.com/path",
        "https://user:password@example.com",
        "null",
    ],
)
def test_invalid_cors_origin_rejected(origin):
    with pytest.raises(ValueError):
        configure_cors(app, [origin])
