import base64
import json
import re
from typing import Literal
from urllib.parse import urlsplit

from email_validator import EmailNotValidError, validate_email
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def validate_local_redis_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "redis"
            or parsed.hostname not in {"localhost", "127.0.0.1", "::1", "redis"}
            or parsed.port != 6379
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
    except ValueError:
        raise ValueError("Invalid local Redis endpoint") from None
    return url


def _looks_like_der(value: str) -> bool:
    # Common hex/base64 encodings of a complete DER SEQUENCE (keys and certificates).
    try:
        data = bytes.fromhex(value)
    except ValueError:
        try:
            data = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        except ValueError:
            return False
    if len(data) < 3 or data[0] != 0x30:
        return False
    size = data[1]
    if size < 128:
        return size == len(data) - 2
    count = size - 128
    return 1 <= count <= 4 and int.from_bytes(data[2:2 + count], "big") == len(data) - 2 - count


def is_single_mailbox(value: str) -> bool:
    if not value or len(value) > 255 or not value.isprintable() or value != value.strip():
        return False
    try:
        validate_email(value, check_deliverability=False, allow_smtputf8=False)
    except EmailNotValidError:
        return False
    return True


class Settings(BaseSettings):
    environment: str = "local"
    database_url: str = Field(repr=False, default="postgresql+psycopg://foreman:foreman@db:5432/foreman")
    log_level: str = "DEBUG"
    checkpoint_auto_setup: bool = False
    SECRET_KEY: str = Field(repr=False)

    @model_validator(mode="after")
    def validate_symmetric_secret(self):
        key = self.SECRET_KEY
        if not key or not key.isprintable() or key != key.strip():
            raise ValueError("Invalid symmetric secret")
        if self.environment not in {"local", "test"} and len(key.encode("utf-8")) < 32:
            raise ValueError("HS256 requires at least 32 bytes")
        # python-jose interprets JSON as key material during verification.
        try:
            json.loads(key, parse_int=str, parse_float=str)
        except json.JSONDecodeError:
            pass
        else:
            raise ValueError("JSON secrets are unsupported")
        if (key.startswith(("{", "[", '"')) or "-----BEGIN " in key.upper()
                or "---- BEGIN " in key.upper()
                or any(tag in key.lower() for tag in ("ssh-", "ecdsa-sha2-", "-cert-v01@openssh.com"))
                or _looks_like_der(key)):
            raise ValueError("Expected a symmetric secret")
        return self

    llm_provider: Literal["openai", "anthropic"] = "openai"
    openai_api_key: str | None = Field(repr=False, default=None)
    anthropic_api_key: str | None = Field(repr=False, default=None)
    llm_model: str | None = None

    langfuse_enabled: bool = False
    langfuse_public_key: str | None = Field(repr=False, default=None)
    langfuse_secret_key: str | None = Field(repr=False, default=None)
    langfuse_host: str = Field(repr=False, default="https://cloud.langfuse.com")

    upstash_redis_rest_url: str | None = Field(repr=False, default=None)
    upstash_redis_rest_token: str | None = Field(default=None, repr=False)
    local_redis_url: str | None = Field(default=None, repr=False)
    redis_timeout_seconds: float = 3.0
    cors_allowed_origins: list[str] = []

    demo_intake_enabled: bool = False
    demo_intake_relay_secret: SecretStr | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def validate_demo_intake(self):
        if self.demo_intake_enabled:
            secret = self.demo_intake_relay_secret
            value = secret.get_secret_value() if secret else ""
            # Provision at least 32 random bytes encoded as hex or base64; length cannot prove entropy.
            if not (43 <= len(value) <= 256 and value.isascii()
                    and value.isprintable() and not any(char.isspace() for char in value)):
                raise ValueError("Invalid demo intake relay configuration")
        return self

    demo_daily_budget_microusd: int = Field(default=100_000, ge=0, le=2**63 - 1)
    owner_daily_budget_microusd: int = Field(default=1_000_000, ge=0, le=2**63 - 1)
    platform_daily_budget_microusd: int = Field(default=2_000_000, ge=0, le=2**63 - 1)

    @field_validator("demo_daily_budget_microusd", "owner_daily_budget_microusd",
                     "platform_daily_budget_microusd", mode="before")
    @classmethod
    def validate_microusd(cls, value):
        if type(value) is int or (isinstance(value, str) and value.isascii() and value.isdecimal()):
            return value
        raise ValueError("Budget must be a whole number of micro-USD")

    email_delivery_mode: Literal["simulated", "real"] = "simulated"
    email_recipient_allowlist: list[str] = Field(default_factory=list, repr=False)
    mailgun_sandbox_domain: str = ""
    mailgun_region: Literal["us", "eu"] = "us"
    mailgun_api_key: SecretStr | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def validate_email_delivery(self):
        if self.email_delivery_mode == "real":
            key = self.mailgun_api_key.get_secret_value() if self.mailgun_api_key else ""
            allowlist = self.email_recipient_allowlist
            if (
                not re.fullmatch(r"sandbox[a-z0-9]{1,56}\.mailgun\.org", self.mailgun_sandbox_domain)
                or not self.audit_enabled
                or not key or not key.isascii() or not key.isprintable()
                or any(char.isspace() for char in key)
                or not 1 <= len(allowlist) <= 5
                or len(set(allowlist)) != len(allowlist)
                or not all(is_single_mailbox(address) for address in allowlist)
            ):
                raise ValueError("Invalid live email configuration")
        return self

    audit_enabled: bool = False
    audit_data_dir: str = "~/.foreman/audit"

    @model_validator(mode="after")
    def validate_redis_mode(self):
        if self.local_redis_url:
            if self.environment != "local":
                raise ValueError("Native Redis is local-only")
            validate_local_redis_url(self.local_redis_url)
            if self.upstash_redis_rest_url or self.upstash_redis_rest_token:
                raise ValueError("Redis connection modes are mutually exclusive")
        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

settings = Settings()
