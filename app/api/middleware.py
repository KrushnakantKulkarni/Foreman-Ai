import secrets
from uuid import uuid4

from app.core.observability import request_id_var
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from starlette._utils import get_route_path
from app.core.errors import problem_response


CSRF_COOKIE_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"


async def csrf_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    path = get_route_path(request.scope)

    protected_path = (
        path == "/auth/refresh"
        or path.startswith("/auth/logout")
    )

    if not protected_path:
        return await call_next(request)

    cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
    header_token = request.headers.get(CSRF_HEADER_NAME)

    if (
        not cookie_token
        or not header_token
        or not secrets.compare_digest(cookie_token, header_token)
    ):
        return problem_response(
            request,
            status_code=401,
            code="csrf_failed",
        )

    return await call_next(request)

async def request_id_middleware(request: Request, call_next):
    request_id = str(uuid4())
    request.state.request_id = request_id
    token = request_id_var.set(request_id)

    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        request_id_var.reset(token)
