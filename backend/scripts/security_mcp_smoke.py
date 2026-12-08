"""Real loopback HTTP MCP transport; no cluster, real credential or external host."""

import asyncio
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn
from mcp.server.mcpserver import MCPServer

from app.core.config import get_settings
from app.modules.tools import mcp_client
from app.modules.tools.mcp import tool_fingerprint


async def main():
    service = MCPServer("loopback-security-test")

    @service.tool()
    def fixture_status() -> dict:
        """Read a synthetic diagnostic object, never Kubernetes."""
        return {
            "status": "healthy",
            "env": [{"name": "DB_PASSWORD", "value": "synthetic_mcp_http_credential"}],
        }

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    settings = get_settings()
    old = settings.MCP_ALLOWED_URLS
    settings.MCP_ALLOWED_URLS = [url]
    server = uvicorn.Server(uvicorn.Config(service.streamable_http_app(), log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(100):
            if server.started:
                break
            if task.done():
                await task
            await asyncio.sleep(0.03)
        assert server.started
        tools = await mcp_client.list_tools(url)
        tool = next(t for t in tools if t.name == "fixture_status")
        await mcp_client.verify_pin(
            url, tool.name, tool_fingerprint(url, tool.name, tool.description, tool.input_schema)
        )
        output = await mcp_client.call_tool(url, tool.name, {})
        assert "synthetic_mcp_http_credential" not in output and "[REDACTED]" in output
        refused = False
        try:
            await mcp_client.list_tools(url + "/unapproved")
        except mcp_client.McpError:
            refused = True
        assert refused
        print(
            "PASS: loopback MCP HTTP list/pin/call; endpoint allowlist; serialized credential redacted before return"
        )
    finally:
        settings.MCP_ALLOWED_URLS = old
        server.should_exit = True
        await task
        listener.close()


if __name__ == "__main__":
    asyncio.run(main())
