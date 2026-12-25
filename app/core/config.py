from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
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

class Settings(BaseSettings):
    environment: str = "local"
    database_url: str = "postgresql+psycopg://foreman:foreman@db:5432/foreman"
    log_level: str = "DEBUG"
    checkpoint_auto_setup: bool = True
    SECRET_KEY: str  # No default — must be set in .env; app will fail to start if missing

    llm_provider: Literal["openai", "anthropic"] = "openai"
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    llm_model: str | None = None

    langfuse_enabled: bool = False
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_host: str = "https://cloud.langfuse.com"

    upstash_redis_rest_url: str | None = None
    upstash_redis_rest_token: str | None = Field(default=None, repr=False)
    local_redis_url: str | None = Field(default=None, repr=False)
    redis_timeout_seconds: float = 3.0
    cors_allowed_origins: list[str] = []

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
