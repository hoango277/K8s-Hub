"""Isolated local classifier: uvicorn app.prompt_guard_main:app --port 8011.

No Kubernetes credentials or database connection. Requires the optional 'guard'
dependencies and authorized access to Meta's model. No remote fallback.
"""

import asyncio
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import get_settings

_engine = None
_busy = asyncio.Semaphore(1)
_LEGACY_LABEL_REVISION = "a8ded8e697ce7c355e395a0df51f94adb4a2fd27"


def malicious_label_index(config, revision: str) -> int:
    labels = {int(i): str(label).upper() for i, label in config.id2label.items()}
    named = [i for i, label in labels.items() if label == "MALICIOUS"]
    if len(named) == 1:
        return named[0]
    # This reviewed checkpoint omits id2label in config.json. Meta's official
    # Prompt Guard 2 inference utility uses softmax(logits)[0, 1]. Accept that
    # mapping only for this pinned two-class DeBERTa checkpoint, never guess
    # the meaning of generic labels for another revision or model head.
    if (
        revision == _LEGACY_LABEL_REVISION
        and labels == {0: "LABEL_0", 1: "LABEL_1"}
        and config.model_type == "deberta-v2"
        and config.num_labels == 2
    ):
        return 1
    raise RuntimeError("Unexpected classifier labels for the pinned revision")


def _load():
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    settings = get_settings()
    revision = settings.PROMPT_GUARD_MODEL_REVISION
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise RuntimeError(
            "Pin PROMPT_GUARD_MODEL_REVISION to the reviewed 40-character model commit"
        )
    name = "meta-llama/Llama-Prompt-Guard-2-86M"
    tokenizer = AutoTokenizer.from_pretrained(name, revision=revision, trust_remote_code=False)
    model = AutoModelForSequenceClassification.from_pretrained(
        name, revision=revision, trust_remote_code=False, use_safetensors=True
    )
    model.eval()
    malicious_label_index(model.config, revision)
    return tokenizer, model, revision


@asynccontextmanager
async def lifespan(_app):
    global _engine
    _engine = await asyncio.to_thread(_load)
    yield
    _engine = None


app = FastAPI(title="K8s-Hub local Prompt Guard", lifespan=lifespan, docs_url=None, redoc_url=None)


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=16000)


def classify(text: str) -> dict:
    import torch

    tokenizer, model, revision = _engine
    tokens = tokenizer.encode(text, add_special_tokens=False)
    # Leave room for special tokens, overlap so boundary-straddling instructions
    # are seen together. Never silently truncate the tail of a log.
    width = 512 - tokenizer.num_special_tokens_to_add(pair=False)
    chunks = token_windows(tokens, width)
    if len(chunks) > 32:
        return {"complete": False, "score": 0, "revision": revision}
    malicious = malicious_label_index(model.config, revision)
    scores = []
    with torch.inference_mode():
        for chunk in chunks:
            batch = tokenizer.prepare_for_model(
                chunk, return_tensors="pt", truncation=False, prepend_batch_axis=True
            )
            probabilities = model(**batch).logits.softmax(dim=-1)
            scores.append(float(probabilities[0, malicious]))
    return {"complete": True, "score": max(scores), "revision": revision, "chunks": len(chunks)}


def token_windows(tokens: list[int], width: int) -> list[list[int]]:
    if width <= 128:
        raise ValueError("Tokenizer has insufficient context for the configured overlap")
    return [tokens[i : i + width] for i in range(0, max(1, len(tokens)), width - 128)]


@app.get("/healthz")
def health():
    if _engine is None:
        raise HTTPException(503, "Model not loaded")
    return {"status": "ok", "revision": _engine[2]}


@app.post("/scan")
async def scan(payload: ScanRequest):
    if _engine is None:
        raise HTTPException(503, "Model not loaded")
    if _busy.locked():
        raise HTTPException(503, "Classifier busy; retry later")
    async with _busy:
        # Keep the semaphore until inference actually finishes, even if the
        # caller disconnects; no unbounded inference queue on timeouts.
        return await asyncio.to_thread(classify, payload.text)
