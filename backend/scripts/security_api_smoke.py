"""Real local PostgreSQL + HTTP auth/dependencies/SSE, without any LLM/cluster call.

Creates and cleans one temporary account/conversation. Does not start the main
app lifespan or change persisted settings, roles, existing chats or approvals.
Guard absence is explicitly simulated in this test process, independent of
whether the separate real guard is running on the developer's machine.
"""

import secrets
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from sqlalchemy import delete, select

from app.api.v1 import approvals, auth, chat, rca
from app.core.config import get_settings
from app.core.security import create_access_token
from app.db.models.thread import ChatThread
from app.db.models.user import User
from app.db.session import dispose_engine, get_sessionmaker
from app.modules.nl_command.injection import make_tool_guard
from app.modules.nl_command.state import ChatState
from app.modules.tools.registry import registry


def fake_graph(**_kwargs):
    graph = StateGraph(ChatState)
    graph.add_node(
        "request_tool",
        lambda _state: {
            "messages": [
                AIMessage(
                    "",
                    tool_calls=[
                        {
                            "name": "list_pods",
                            "args": {"namespace": "payments"},
                            "id": "synthetic-read",
                        }
                    ],
                )
            ]
        },
    )
    graph.add_node(
        "tools",
        ToolNode(
            [registry.get("list_pods").tool],
            awrap_tool_call=make_tool_guard(untrusted={"list_pods"}, write_tools=set()),
        ),
    )
    graph.add_edge(START, "request_tool")
    graph.add_edge("request_tool", "tools")
    graph.add_edge("tools", END)
    return graph.compile()


def main():
    assert urlsplit(get_settings().DATABASE_URL).hostname in {"localhost", "127.0.0.1", "::1"}
    app = FastAPI()
    for router, prefix in [
        (auth.router, "auth"),
        (chat.router, "chat"),
        (approvals.router, "approvals"),
        (rca.router, "rca"),
    ]:
        app.include_router(router, prefix="/api/v1/" + prefix)
    email = "security-smoke-" + uuid.uuid4().hex + "@example.com"
    user_id = None
    old_builder = chat.build_chat_graph
    chat.build_chat_graph = fake_graph
    settings = get_settings()
    old_guard_url = settings.PROMPT_GUARD_URL
    settings.PROMPT_GUARD_URL = ""
    with TestClient(app) as client:
        try:
            assert client.get("/api/v1/approvals").status_code == 401
            response = client.post(
                "/api/v1/auth/register",
                json={
                    "email": email,
                    "display_name": "Local security smoke",
                    "password": secrets.token_urlsafe(24),
                },
            )
            assert response.status_code == 201, response.status_code
            pair = response.json()
            user_id = uuid.UUID(pair["user"]["id"])
            headers = {"Authorization": "Bearer " + pair["access_token"]}
            assert pair["user"]["role"] == "user"
            result = client.get("/api/v1/rca/targets", headers=headers)
            assert result.status_code == 200 and result.json()["namespaces"] == []
            queue = client.get("/api/v1/approvals", headers=headers)
            assert queue.status_code == 200 and queue.json()["total"] == 0
            created = client.post(
                "/api/v1/chat/threads", headers=headers, json={"title": "Temporary security test"}
            )
            assert created.status_code == 201
            thread_id = created.json()["id"]
            streamed = client.post(
                f"/api/v1/chat/threads/{thread_id}/stream",
                headers=headers,
                json={"content": "Synthetic namespace isolation test"},
            )
            assert streamed.status_code == 200
            assert "no namespace grants" in streamed.text
            assert "security_notice" in streamed.text and "event: done" in streamed.text
            messages = client.get(
                f"/api/v1/chat/threads/{thread_id}/messages", headers=headers
            ).json()
            assert any(m.get("security_flags") for m in messages)

            async def stored_flags():
                async with get_sessionmaker()() as db:
                    return (
                        await db.scalar(
                            select(ChatThread).where(ChatThread.id == uuid.UUID(thread_id))
                        )
                    ).security_flags

            assert client.portal.call(stored_flags)[0]["status"] == "unscanned"
            # A JWT role is not an authorization shortcut: DB still says user.
            forged_role = {
                "Authorization": "Bearer " + create_access_token(user_id=user_id, role="admin")
            }
            denial = client.post(
                "/api/v1/approvals/00000000-0000-0000-0000-000000000001/approve",
                headers=forged_role,
            )
            assert denial.status_code == 403
            print(
                "PASS: real HTTP auth; namespace denial survives SSE; warning/message/thread provenance persisted; scoped approval list; JWT role cannot override DB role"
            )
        finally:
            settings.PROMPT_GUARD_URL = old_guard_url

            async def cleanup():
                async with get_sessionmaker()() as db:
                    if user_id:
                        await db.execute(
                            delete(User).where(User.id == user_id, User.email == email)
                        )
                        await db.commit()
                await dispose_engine()

            client.portal.call(cleanup)
            chat.build_chat_graph = old_builder


if __name__ == "__main__":
    main()
