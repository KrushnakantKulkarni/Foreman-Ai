from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator


from app.core.config import settings
from app.tools.registry import supports_tools


class AgentConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("name", "instructions", "allowed_tools", mode="before", check_fields=False)
    @classmethod
    def reject_null(cls, value):
        if value is None:
            raise ValueError("Configuration fields cannot be null")
        return value

    @field_validator("name", "instructions", check_fields=False)
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Invalid configuration text")
        return value

    @field_validator("allowed_tools", check_fields=False)
    @classmethod
    def validate_tools(cls, value: list[str]) -> list[str]:
        if not supports_tools(settings.llm_provider, value):
            raise ValueError("Unsupported tool selection")
        return value


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Instructions = Annotated[str, StringConstraints(min_length=1, max_length=10000)]


class AgentCreate(AgentConfiguration):
    name: Name
    instructions: Instructions
    allowed_tools: list[str] = Field(default_factory=list)


class AgentUpdate(AgentConfiguration):
    name: Name | None = None
    instructions: Instructions | None = None
    allowed_tools: list[str] | None = None


class AgentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    instructions: str
    allowed_tools: list[str]
    created_at: datetime
    updated_at: datetime
