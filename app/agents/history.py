from langchain_core.messages import AIMessage, HumanMessage


def assistant_response(messages) -> str | None:
    """Return the final text response, never an internal tool result."""
    if not messages:
        return None

    message = messages[-1]

    if not isinstance(message, AIMessage):
        return None

    if message.tool_calls or message.invalid_tool_calls:
        return None

    if not isinstance(message.content, str):
        return None

    return message.content


def public_history(messages) -> list[dict[str, str]]:
    """Expose only user-visible conversation text."""
    history = []

    for message in messages:
        if not isinstance(message.content, str):
            continue

        if isinstance(message, HumanMessage):
            role = "user"

        elif isinstance(message, AIMessage):
            if message.tool_calls or message.invalid_tool_calls:
                continue
            role = "assistant"

        else:
            continue

        history.append({
            "role": role,
            "content": message.content,
        })

    return history


def supports_text_history(messages) -> bool:
    from langchain_core.messages import SystemMessage

    for message in messages:
        if not isinstance(
            message, (HumanMessage, AIMessage, SystemMessage)
        ):
            return False

        if not isinstance(message.content, str):
            return False

        if isinstance(message, AIMessage):
            if message.tool_calls or message.invalid_tool_calls:
                return False

    return True
