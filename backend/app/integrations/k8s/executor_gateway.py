"""Writes leave the read-only backend through an isolated executor service."""

from contextvars import ContextVar
from typing import Any

import httpx

from app.core.config import get_settings
from app.integrations.k8s.client import K8sError

local_executor: ContextVar[bool] = ContextVar("local_executor", default=False)


async def forward(method: str, path: str, *, query: Any, body: Any, content_type: str):
    settings = get_settings()
    if local_executor.get():
        return None
    if not settings.SECURITY_HARDENED and settings.K8S_ALLOW_LOCAL_EXECUTOR:
        return None
    if not settings.K8S_EXECUTOR_URL or len(settings.K8S_EXECUTOR_TOKEN) < 32:
        raise K8sError("Isolated executor is not configured; Kubernetes writes are disabled.")
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as client:
            response = await client.post(
                settings.K8S_EXECUTOR_URL.rstrip("/") + "/v1/operation",
                headers={"Authorization": "Bearer " + settings.K8S_EXECUTOR_TOKEN},
                json={
                    "method": method,
                    "path": path,
                    "query": query or [],
                    "body": body,
                    "content_type": content_type,
                },
            )
            response.raise_for_status()
            result = response.json()
        return int(result["status"]), result["data"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise K8sError(
            "Executor unavailable or rejected the operation; no local fallback."
        ) from exc
