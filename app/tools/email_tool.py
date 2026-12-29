import asyncio
import json
from dataclasses import dataclass
from typing import Literal

import httpx

from app.core.config import settings


ProviderOutcome = Literal["provider_accepted", "rejected", "uncertain"]
MAILGUN_ENDPOINTS = {"us": "https://api.mailgun.net", "eu": "https://api.eu.mailgun.net"}
MAILGUN_REJECTIONS = {400, 401, 402, 403, 404, 413, 415, 420, 422, 429}
MAX_RESPONSE_BYTES = 4096


@dataclass(frozen=True)
class MailgunResult:
    outcome: ProviderOutcome
    message_id: str | None = None


async def send_email(
    to: str,
    subject: str,
    body: str,
) -> dict:
    """Simulate email delivery without contacting an external service."""
    return {
        "status": "mocked",
        "to": to,
        "subject": subject,
    }


async def send_mailgun_email(*, to: str, subject: str, body: str) -> MailgunResult:
    """Dispatch once to the configured sandbox and return only sanitized evidence."""
    domain = settings.mailgun_sandbox_domain
    endpoint = f"{MAILGUN_ENDPOINTS[settings.mailgun_region]}/v3/{domain}/messages"
    fields = {
        "from": (None, f"postmaster@{domain}"),
        "to": (None, to),
        "subject": (None, subject),
        "text": (None, body),
    }

    try:
        async with asyncio.timeout(8):
            async with httpx.AsyncClient(
                auth=("api", settings.mailgun_api_key.get_secret_value()),
                transport=httpx.AsyncHTTPTransport(retries=0, verify=True, trust_env=False),
                timeout=5.0,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                async with client.stream("POST", endpoint, files=fields, headers={"Accept-Encoding": "identity"}) as response:
                    if response.status_code in MAILGUN_REJECTIONS:
                        return MailgunResult("rejected")
                    if response.status_code == 200 and response.headers.get("content-encoding", "identity") == "identity":
                        body_bytes = bytearray()
                        async for chunk in response.aiter_raw(chunk_size=MAX_RESPONSE_BYTES):
                            if len(body_bytes) + len(chunk) > MAX_RESPONSE_BYTES:
                                return MailgunResult("uncertain")
                            body_bytes.extend(chunk)
                        data = json.loads(body_bytes)
                        message_id = data.get("id") if isinstance(data, dict) else None
                        if (
                            isinstance(message_id, str) and 0 < len(message_id) <= 255
                            and message_id.isascii() and message_id.isprintable()
                            and not any(char.isspace() for char in message_id)
                        ):
                            return MailgunResult("provider_accepted", message_id)
    except (httpx.HTTPError, TimeoutError, ValueError):
        # The request may have reached Mailgun. Provider responses and errors
        # are deliberately omitted from exceptions, logs and audit evidence.
        pass
    return MailgunResult("uncertain")
