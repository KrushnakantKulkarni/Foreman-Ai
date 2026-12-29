from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings, settings
from app.tools import audit, email_tool


def test_email_configuration_is_mock_default_and_fails_closed():
    assert Settings(_env_file=None).email_delivery_mode == "simulated"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, email_delivery_mode="real")
    options = {
        "email_delivery_mode": "real",
        "audit_enabled": True,
        "mailgun_sandbox_domain": "sandbox01234.mailgun.org",
        "email_recipient_allowlist": ["confirmed@example.com"],
        "mailgun_api_key": "dummy-mailgun-key",
    }
    assert "dummy-mailgun-key" not in repr(Settings(_env_file=None, **options))
    for field, value in (
        ("mailgun_sandbox_domain", "sandbox01234.mailgun.org/../api"),
        ("mailgun_sandbox_domain", "example.com"),
        ("email_recipient_allowlist", ["a@example.com,b@example.com"]),
        ("email_recipient_allowlist", ["a@example.com", "a@example.com"]),
        ("mailgun_api_key", "input with spaces"),
        ("audit_enabled", False),
    ):
        with pytest.raises(ValidationError) as exc:
            Settings(_env_file=None, **(options | {field: value}))
        assert "dummy-mailgun-key" not in str(exc.value)


@pytest.mark.parametrize(
    "status,content,expected",
    [
        (200, b'{"id":"<sample@provider>"}', "provider_accepted"),
        (200, b'{"message":"without id"}', "uncertain"),
        (200, b"x" * 5000, "uncertain"),
        (302, b"", "uncertain"),
        (400, b"private-provider-error", "rejected"),
        (429, b"rate-limited", "rejected"),
        (503, b"provider-error", "uncertain"),
        (None, b"", "uncertain"),
    ],
)
async def test_transport_is_one_bounded_sandbox_request(monkeypatch, status, content, expected):
    monkeypatch.setattr(settings, "mailgun_sandbox_domain", "sandbox01234.mailgun.org")
    monkeypatch.setattr(settings, "mailgun_region", "eu")
    monkeypatch.setattr(settings, "mailgun_api_key", SecretStr("dummy-mailgun-key"))
    dispatches = []

    def handler(request):
        dispatches.append(request)
        assert str(request.url) == "https://api.eu.mailgun.net/v3/sandbox01234.mailgun.org/messages"
        assert request.method == "POST"
        assert request.headers["authorization"].startswith("Basic ")
        assert all(value in request.content for value in (
            b'name="to"', b"confirmed@example.com", b'name="subject"', b'name="text"',
        ))
        assert request.content.count(b'name="to"') == 1
        assert not any(field in request.content for field in (
            b'name="cc"', b'name="bcc"', b'name="html"', b'name="attachment"',
        ))
        if status is None:
            raise httpx.ConnectError("private-provider-error")
        return httpx.Response(status, stream=httpx.ByteStream(content), headers={"Location": "https://example.com"})

    def transport(**kwargs):
        assert kwargs == {"retries": 0, "verify": True, "trust_env": False}
        return httpx.MockTransport(handler)

    monkeypatch.setattr(email_tool.httpx, "AsyncHTTPTransport", transport)
    result = await email_tool.send_mailgun_email(to="confirmed@example.com", subject="Demo", body="Text")
    assert result.outcome == expected
    assert result.message_id == ("<sample@provider>" if expected == "provider_accepted" else None)
    assert len(dispatches) == 1


async def test_audit_sees_only_correlation_and_sanitized_outcome(monkeypatch):
    monkeypatch.setattr(settings, "audit_enabled", True)
    evidence = {}

    def trace(*, tool_name):
        assert tool_name == "send_email"

        def decorate(fn):
            async def observe_call(**kwargs):
                evidence.update(kwargs)
                evidence.update(await fn(**kwargs))
            return observe_call
        return decorate

    @asynccontextmanager
    async def session(**kwargs):
        yield

    monkeypatch.setattr(audit.rootsign, "trace", trace)
    monkeypatch.setattr(audit.rootsign, "session", session)
    identifiers = {key: uuid4() for key in ("user_id", "thread_id", "run_id", "approval_id")}
    handler = AsyncMock(return_value={"status": "provider_accepted"})
    arguments = {"to": "private@example.com", "subject": "private-subject", "body": "private-content"}
    assert await audit.execute_audited(
        tool_name="send_email", handler=handler, arguments=arguments, **identifiers,
    ) == {"status": "provider_accepted"}
    handler.assert_awaited_once_with(**arguments)
    assert evidence == {key: str(value) for key, value in identifiers.items()} | {
        "status": "completed", "delivery_outcome": "provider_accepted",
    }
