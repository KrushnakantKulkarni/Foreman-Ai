from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from app.tools.email_tool import send_email


class ToolExecutionError(Exception):
    pass


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    sensitive: bool = False
    handler: Callable[..., Awaitable] | None = None
    proposal_provider: str | None = None


TOOL_REGISTRY: Mapping[str, ToolDefinition] = MappingProxyType({
    "web_search": ToolDefinition("web_search"),
    "calculator": ToolDefinition("calculator"),
    "code_interpreter": ToolDefinition(
        "code_interpreter", sensitive=True
    ),
    "search_knowledge_base": ToolDefinition(
        "search_knowledge_base", proposal_provider="anthropic"
    ),
    "send_email": ToolDefinition(
        "send_email",
        sensitive=True,
        handler=send_email,
        proposal_provider="anthropic",
    ),
})


def supports_tools(provider: str, names: Iterable[str]) -> bool:
    return all(
        name in TOOL_REGISTRY and TOOL_REGISTRY[name].proposal_provider == provider
        and (
            TOOL_REGISTRY[name].handler is not None
            or name == "search_knowledge_base"
        )
        for name in names
    )


def get_tool(name: str) -> ToolDefinition:
    tool = TOOL_REGISTRY.get(name)

    if tool is None:
        raise ToolExecutionError("Unknown tool")

    return tool


class ToolExecutor:
    def __init__(
        self,
        allowed_tools: Iterable[str],
        *,
        knowledge_search: Callable[..., Awaitable] | None = None,
    ) -> None:
        self._knowledge_search = knowledge_search
        self._allowed_tools = frozenset(allowed_tools)

    async def execute(self, name: str, arguments: dict):
        tool = get_tool(name)

        if name not in self._allowed_tools:
            raise ToolExecutionError("Tool not allowed")

        if tool.sensitive:
            raise ToolExecutionError("Tool requires approval")

        if name == "search_knowledge_base":
            if self._knowledge_search is None:
                raise ToolExecutionError("Tool not implemented")

            if (
                set(arguments) != {"query"}
                or not isinstance(arguments["query"], str)
                or not arguments["query"].strip()
                or len(arguments["query"]) > 1000
            ):
                raise ToolExecutionError("Invalid search arguments")

            return await self._knowledge_search(arguments["query"])

        if tool.handler is None:
            raise ToolExecutionError("Tool not implemented")

        return await tool.handler(**arguments)
