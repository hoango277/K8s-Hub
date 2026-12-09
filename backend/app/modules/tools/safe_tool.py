"""Sanitize at the callable boundary, BEFORE LangChain emits on_tool_end."""

from functools import wraps
from typing import Any

from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool, ToolException

from app.modules.tools.redact import redact_external_text, redact_object, redact_text


def safe_result(value: Any) -> Any:
    if isinstance(value, ToolMessage):
        return value.model_copy(update={"content": safe_result(value.content), "artifact": None})
    if isinstance(value, str):
        return redact_external_text(value)
    return redact_object(value)


def protect_tool(tool: BaseTool) -> BaseTool:
    if not isinstance(tool, StructuredTool):
        raise TypeError(f"Tool {tool.name} needs an audited StructuredTool callable")
    if (tool.metadata or {}).get("sanitized_boundary"):
        return tool
    updates: dict[str, Any] = {"metadata": {**(tool.metadata or {}), "sanitized_boundary": True}}
    if tool.coroutine:
        original = tool.coroutine

        @wraps(original)
        async def sanitized(*args, **kwargs):
            try:
                return safe_result(await original(*args, **kwargs))
            except Exception as exc:
                raise ToolException(redact_text(str(exc))) from None

        updates["coroutine"] = sanitized
    if tool.func:
        original_sync = tool.func

        @wraps(original_sync)
        def sanitized_sync(*args, **kwargs):
            try:
                return safe_result(original_sync(*args, **kwargs))
            except Exception as exc:
                raise ToolException(redact_text(str(exc))) from None

        updates["func"] = sanitized_sync
    return tool.model_copy(update=updates)
