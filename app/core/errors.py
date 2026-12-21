from http import HTTPStatus

from fastapi import Request
from fastapi.responses import JSONResponse


def problem_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    headers: dict | None = None,
    errors: list | None = None,
) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)

    try:
        title = HTTPStatus(status_code).phrase
    except ValueError:
        title = "Request failed"

    content = {
        "type": "about:blank",
        "title": title,
        "status": status_code,
        "code": code,
    }

    response_headers = dict(headers or {})

    if request_id is not None:
        content["request_id"] = request_id
        content["instance"] = f"urn:uuid:{request_id}"
        response_headers["X-Request-ID"] = request_id

    if errors is not None:
        content["errors"] = errors

    return JSONResponse(
        status_code=status_code,
        content=content,
        headers=response_headers,
        media_type="application/problem+json",
    )
