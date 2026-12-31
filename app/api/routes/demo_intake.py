import ipaddress
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from app.api.routes.demo_requests import DemoRequestInput
from app.core.config import settings
from app.core.demo_intake import admit_public_demo
from app.db.demo_repository import create_demo_request
from app.db.session import get_session


router = APIRouter(prefix="/internal/demo-requests", tags=["demo-intake"])
MAX_BODY_BYTES = 16 * 1024


def single_header(request: Request, name: str, maximum: int, code: str) -> str:
    values = request.headers.getlist(name)
    if len(values) != 1 or not 1 <= len(values[0]) <= maximum:
        raise HTTPException(403, detail={"code": code})
    return values[0]


def relay_client_identity(request: Request) -> str:
    value = single_header(request, "X-Foreman-Demo-Client-IP", 45, "demo_identity_invalid")
    try:
        if "%" in value:
            raise ValueError
        address = ipaddress.ip_address(value)
    except ValueError:
        raise HTTPException(403, detail={"code": "demo_identity_invalid"}) from None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return str(address)


@router.post("/intake", status_code=202)
async def intake_demo_request(request: Request, session: AsyncSession = Depends(get_session)):
    if not settings.demo_intake_enabled:
        raise HTTPException(404)

    supplied = single_header(request, "X-Foreman-Demo-Relay-Secret", 256, "demo_relay_forbidden")
    configured = settings.demo_intake_relay_secret
    expected = configured.get_secret_value() if configured else ""
    if (not 43 <= len(expected) <= 256 or not expected.isascii()
            or not expected.isprintable() or any(char.isspace() for char in expected)
            or not supplied.isascii() or not supplied.isprintable()
            or not secrets.compare_digest(supplied.encode("ascii"), expected.encode("ascii"))):
        raise HTTPException(403, detail={"code": "demo_relay_forbidden"})

    identity = relay_client_identity(request)
    content_types = request.headers.getlist("content-type")
    if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, detail={"code": "demo_media_type_unsupported"})

    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(chunk) > MAX_BODY_BYTES - len(body):
                raise HTTPException(413, detail={"code": "demo_body_too_large"})
            body.extend(chunk)
    except ClientDisconnect:
        raise HTTPException(400, detail={"code": "demo_body_invalid"}) from None
    try:
        payload = DemoRequestInput.model_validate_json(body)
    except (ValidationError, ValueError):
        raise HTTPException(422, detail={"code": "validation_error"}) from None

    await admit_public_demo(identity)
    await create_demo_request(session, email=str(payload.email), name=payload.name, reason=payload.reason)
    return {"status": "accepted"}
