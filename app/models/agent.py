from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


from app.tools.registry import TOOL_REGISTRY


ALLOWED_TOOLS = frozenset(TOOL_REGISTRY)


def _validate_allowed_tools(
    value: list[str] | None,
) -> list[str] | None:
    if value is None:
        return None

    unknown_tools = sorted(set(value) - ALLOWED_TOOLS)
    if unknown_tools:
        raise ValueError(
            f"Unknown tool(s): {', '.join(unknown_tools)}. "
            f"Allowed tools are: {', '.join(sorted(ALLOWED_TOOLS))}"
        )

    return value


class AgentCreate(BaseModel):
    name: str
    instructions: str
    allowed_tools: list[str] = Field(default_factory=list)

    _validate_tools = field_validator("allowed_tools")(
        _validate_allowed_tools
    )


class AgentUpdate(BaseModel):
    name: str | None = None
    instructions: str | None = None
    allowed_tools: list[str] | None = None

    _validate_tools = field_validator("allowed_tools")(
        _validate_allowed_tools
    )


class AgentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    instructions: str
    allowed_tools: list[str]
    created_at: datetime
    updated_at: datetime
