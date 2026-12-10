"""MCP client: list and call the tools of an external MCP server (Streamable HTTP).

A connection per call, not a long-lived session: tool calls are rare, and a
held session would break silently whenever the remote server restarts or a
proxy drops idle connections. Opening one costs a single extra round trip.

Nothing an MCP server says about itself is trusted for safety decisions: its
`readOnlyHint` is shown to the engineer as a hint only. Every external tool
starts DISABLED and REQUIRING APPROVAL; only an engineer/admin can enable it
or let it run without approval (see registry.py and tool_service.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from app.core.config import get_settings
from app.modules.tools.redact import redact_external_text, redact_object

TIMEOUT = 20.0
MAX_OUTPUT = 8000


class McpError(RuntimeError):
    """The server is unreachable, refused, or the tool failed. Message is user-facing."""


def check_url(url: str) -> None:
    parsed = urlparse(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise McpError(
            "MCP requires an HTTP(S) URL without embedded credentials, query or fragment."
        )
    settings = get_settings()
    if settings.SECURITY_HARDENED and url not in settings.MCP_ALLOWED_URLS:
        raise McpError("MCP endpoint is not in the startup MCP_ALLOWED_URLS allowlist.")


@dataclass
class RemoteTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only_hint: bool | None


def _client(url: str, token: str | None):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    check_url(url)

    async def check_request(request):
        check_url(str(request.url))

    http = httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"} if token else {},
        follow_redirects=False, trust_env=False, timeout=TIMEOUT,
        event_hooks={"request": [check_request]},
    )
    return Client(streamable_http_client(url, http_client=http), read_timeout_seconds=TIMEOUT)


def _unwrap(exc: BaseException) -> BaseException:
    """anyio task groups wrap the real error in (nested) ExceptionGroups."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


async def list_tools(
    url: str, token: str | None = None, *, _server: Any = None
) -> list[RemoteTool]:
    """`_server` lets tests pass an in-process MCPServer instead of a URL."""
    from mcp import Client

    try:
        async with Client(_server) if _server is not None else _client(url, token) as client:
            result = await client.list_tools()
    except BaseException as exc:  # noqa: BLE001 - ExceptionGroup from anyio
        real = _unwrap(exc)
        if isinstance(real, (KeyboardInterrupt, SystemExit)):
            raise
        raise McpError(
            redact_external_text(f"Could not list tools from {url}: {type(real).__name__}: {real}")
        ) from real
    return [
        RemoteTool(
            name=t.name,
            description=(t.description or "").strip(),
            input_schema=dict(t.input_schema or {"type": "object", "properties": {}}),
            read_only_hint=getattr(t.annotations, "read_only_hint", None)
            if t.annotations
            else None,
        )
        for t in result.tools
    ]


def _text_of(result: Any) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        parts.append(
            redact_external_text(text)
            if text is not None
            else f"[{getattr(item, 'type', 'content')}]"
        )
    if not parts and getattr(result, "structured_content", None) is not None:
        parts.append(str(redact_object(result.structured_content)))
    out = redact_external_text("\n".join(parts).strip()) or "(the tool returned no content)"
    return out if len(out) <= MAX_OUTPUT else out[:MAX_OUTPUT] + "\n… (output cut)"


async def call_tool(
    url: str, name: str, args: dict[str, Any], token: str | None = None, *, _server: Any = None
) -> str:
    from mcp import Client

    try:
        async with Client(_server) if _server is not None else _client(url, token) as client:
            result = await client.call_tool(name, args)
    except BaseException as exc:  # noqa: BLE001
        real = _unwrap(exc)
        if isinstance(real, (KeyboardInterrupt, SystemExit)):
            raise
        raise McpError(
            redact_external_text(f"Calling {name} on {url} failed: {type(real).__name__}: {real}")
        ) from real
    text = _text_of(result)
    if getattr(result, "is_error", False):
        raise McpError(f"The tool {name} reported an error: {text}")
    return text


async def verify_pin(url: str, name: str, fingerprint: str, token: str | None = None) -> None:
    """Refresh the remote declaration before a call; never silently trust a changed schema."""
    from app.modules.tools.mcp import tool_fingerprint

    if not get_settings().SECURITY_HARDENED:
        return
    for tool in await list_tools(url, token):
        if tool.name == name:
            if tool_fingerprint(url, name, tool.description, tool.input_schema) == fingerprint:
                return
            break
    raise McpError("Remote MCP definition changed or disappeared; refresh and review the tool.")


__all__ = ["McpError", "RemoteTool", "call_tool", "list_tools"]
