"""Opt-in paid smoke: real OpenRouter + real chat graph, a clearly labelled pod fixture.

Run from backend: python -m scripts.smoke_openrouter --live
No database or Kubernetes credentials are needed. At most three model rounds;
no retries and at most 512 output tokens per call. Never prints the API key.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter

from langchain_core.messages import HumanMessage
from langchain_core.tools import tool

from app.core.config import apply_overrides, get_settings
from app.integrations.llm.catalog import list_models
from app.integrations.llm.streaming import StreamCollector, stream_graph_events
from app.modules.nl_command.agent import build_chat_graph
from app.schemas.events import EventStream


@tool
def get_pod_status(namespace: str, pod: str) -> str:
    """Read pod status from a SMOKE-TEST FIXTURE, never a real cluster."""
    return json.dumps({
        "source": "smoke-test fixture, not Kubernetes", "namespace": namespace, "name": pod,
        "phase": "Pending", "ready": False, "reason": "ImagePullBackOff",
        "event": "Failed to pull image example.invalid/web:missing; image does not exist",
    })


async def main() -> None:
    apply_overrides({"LLM_MAX_TOKENS": 512, "LLM_MAX_RETRIES": 0})
    cfg = get_settings()
    cfg.llm_api_key(provider="openrouter")
    catalog = await list_models("openrouter", refresh=True)
    expected = cfg.llm_model_name(provider="openrouter")
    if catalog.source != "api" or not any(m.id == expected for m in catalog.models):
        raise SystemExit("Default model not confirmed by the live catalog; skipping paid calls.")
    graph = build_chat_graph(provider="openrouter", tools=[get_pod_status])
    collector = StreamCollector()
    counts: Counter[str] = Counter()
    question = (
        "Đây là kiểm thử với dữ liệu pod GIẢ LẬP, không phải cluster thật. "
        "Dùng get_pod_status kiểm tra pod web-demo namespace demo đúng một lần, "
        "rồi giải thích ngắn bằng tiếng Việt tại sao pod chưa chạy. Không thay đổi gì."
    )
    async with asyncio.timeout(90):
        async for frame in stream_graph_events(
            graph, {"messages": [HumanMessage(content=question)]},
            stream=EventStream(), collector=collector, config={"recursion_limit": 7},
        ):
            counts[frame["event"]] += 1
    result = {
        "provider": "openrouter", "model": expected, "data_source": "fixture",
        "events": dict(counts), "tool_calls": [c.name for c in collector.tool_calls],
        "answer": collector.content, "error": collector.error,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if collector.error or not collector.content or not collector.tool_calls:
        raise SystemExit("Smoke failed: expected tool execution and a streamed answer.")
    if counts["token"] == 0 or counts["tool_call_end"] == 0:
        raise SystemExit("Smoke failed: missing answer/tool SSE events.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Allow small paid API calls")
    if not parser.parse_args().live:
        parser.error("Pass --live to explicitly allow paid API calls.")
    asyncio.run(main())
