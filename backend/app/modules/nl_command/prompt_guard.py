"""Optional local classifier. A missing/failed/incomplete scan is never 'clean'."""

import asyncio
import hashlib
import math
import time
from collections import OrderedDict
from typing import Any

import httpx

from app.core.config import get_settings

_cache: OrderedDict[tuple, tuple[float, dict[str, Any]]] = OrderedDict()
# The isolated CPU worker admits one inference at a time. Serialize this
# backend's callers instead of turning normal parallel tool reads into 503s.
_limit = asyncio.Semaphore(1)


async def assess(text: str) -> dict[str, Any]:
    settings = get_settings()
    digest = hashlib.sha256(text.encode()).hexdigest()
    base = {"hash": digest, "mode": settings.PROMPT_GUARD_MODE}
    if not settings.PROMPT_GUARD_URL:
        return {**base, "status": "unscanned", "reason": "classifier_not_configured"}
    key = (
        digest,
        settings.PROMPT_GUARD_URL,
        settings.PROMPT_GUARD_MODEL_REVISION,
        settings.PROMPT_GUARD_MODE,
        settings.PROMPT_GUARD_THRESHOLD,
    )
    cached = _cache.get(key)
    if cached and cached[0] > time.monotonic():
        _cache.move_to_end(key)
        return dict(cached[1])
    try:
        async with (
            _limit,
            httpx.AsyncClient(
                timeout=settings.PROMPT_GUARD_TIMEOUT_SECONDS,
                follow_redirects=False,
                trust_env=False,
            ) as client,
        ):
            response = await client.post(
                settings.PROMPT_GUARD_URL.rstrip("/") + "/scan", json={"text": text}
            )
            response.raise_for_status()
            result = response.json()
        score = float(result["score"])
        if (
            not math.isfinite(score)
            or not 0 <= score <= 1
            or result.get("complete") is not True
            or result.get("revision") != settings.PROMPT_GUARD_MODEL_REVISION
        ):
            raise ValueError("Incomplete classifier response")
        status = "flagged" if score >= settings.PROMPT_GUARD_THRESHOLD else "clean"
        if status == "flagged" and settings.PROMPT_GUARD_MODE == "shadow":
            status = "shadow"
        out = {**base, "status": status, "score": score, "revision": result["revision"]}
        _cache[key] = (time.monotonic() + 300, out)
        _cache.move_to_end(key)
        while len(_cache) > 512:
            _cache.popitem(last=False)
        return out
    except (httpx.HTTPError, ValueError, KeyError, TypeError, asyncio.TimeoutError):
        return {**base, "status": "unscanned", "reason": "classifier_unavailable_or_incomplete"}
