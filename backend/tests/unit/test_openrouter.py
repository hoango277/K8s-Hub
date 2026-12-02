"""OpenRouter contracts: credentials, price caps and tool-capable model discovery."""

from copy import deepcopy

import httpx
import pytest

from app.core import config
from app.core.config import Settings
from app.integrations.llm import catalog
from app.integrations.llm.provider import build_params, create_chat_model


def settings(**kwargs):
    return Settings(_env_file=None, GROQ_API_KEY="", GOOGLE_API_KEY="",
                    OPENROUTER_API_KEY="test-only", **kwargs)


def model(**kwargs):
    return {
        "id": "openai/gpt-6-luna", "name": "GPT-6 Luna", "context_length": 128000,
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
        "supported_parameters": ["tools", "tool_choice", "max_tokens"],
        "pricing": {"prompt": "0.0000001", "completion": "0.0000005"},
        **kwargs,
    }


def test_openrouter_model_and_caps_are_applied_to_model_overrides():
    cfg = settings(LLM_MAX_TOKENS=6000, LLM_MAX_RETRIES=4)
    params = build_params(cfg, "openrouter", model="vendor/another-model")
    assert params["model"] == "vendor/another-model"
    assert params["max_tokens"] is None
    assert params["extra_body"]["max_tokens"] == 2048
    assert params["max_retries"] == 1
    assert params["use_responses_api"] is False
    assert params["base_url"] == "https://openrouter.ai/api/v1"
    assert params["extra_body"]["provider"] == {
        "sort": "price", "require_parameters": True,
        "max_price": {"prompt": 0.20, "completion": 1.0},
    }
    assert build_params(cfg, "openrouter", max_tokens=64)["extra_body"]["max_tokens"] == 64
    assert cfg.llm_model_name(provider="openrouter") == "openai/gpt-6-luna"


def test_real_sdk_keeps_base_url_tools_streaming_and_price_caps():
    llm = create_chat_model("openrouter", config=settings(), max_tokens=128)
    bound = llm.bind_tools([{
        "type": "function", "function": {"name": "read_pod", "description": "Read pod",
        "parameters": {"type": "object", "properties": {}}},
    }])
    assert bound.kwargs["tools"][0]["function"]["name"] == "read_pod"
    assert llm.openai_api_base == "https://openrouter.ai/api/v1"
    assert llm.extra_body["provider"]["require_parameters"] is True
    assert llm.max_tokens is None
    assert llm.extra_body["max_tokens"] == 128
    payload = llm._get_request_payload([{"role": "user", "content": "Check pod"}])
    assert "temperature" not in payload
    assert "max_completion_tokens" not in payload


def test_openrouter_key_hot_reload_is_redacted(monkeypatch):
    cfg = settings()
    for name, value in {
        "_base": cfg, "_effective": cfg, "_overrides": {},
        "_store": config.MemoryOverrideStore(), "_callbacks": [],
    }.items():
        monkeypatch.setattr(config, name, value)
    config.apply_overrides({"OPENROUTER_API_KEY": "test-new-secret"})
    field = next(f for f in config.editable_fields() if f["name"] == "OPENROUTER_API_KEY")
    assert field["secret"] and field["is_set"] and field["value"] is None
    assert config.runtime_overrides()["OPENROUTER_API_KEY"] == "***"
    assert "test-new-secret" not in repr(config.get_settings())
    assert config.get_settings().llm_api_key(provider="openrouter") == "test-new-secret"


@pytest.mark.parametrize("change", [
    {"supported_parameters": []},
    {"architecture": {"input_modalities": ["text"], "output_modalities": ["image"]}},
    {"architecture": {"input_modalities": ["audio"], "output_modalities": ["text"]}},
    {"context_length": 512}, {"active": False},
])
def test_catalog_excludes_models_that_cannot_run_the_agent(change):
    assert catalog._parse_openrouter({"data": [model(**change)]}) == []


@pytest.mark.parametrize("pricing", [
    {}, None, {"prompt": "NaN", "completion": "0"},
    {"prompt": "-1", "completion": "0"},
    {"prompt": "0", "completion": "Infinity"},
    {"prompt": "0.000001", "completion": "0.00001"},
])
def test_catalog_rejects_unknown_or_over_budget_prices(pricing):
    assert not catalog._within_openrouter_budget(model(pricing=pricing), 0.2, 1.0)


@pytest.mark.asyncio
async def test_model_catalog_filters_real_response_shape_and_auth(monkeypatch):
    cfg = settings()
    monkeypatch.setattr(catalog, "get_settings", lambda: cfg)
    cheap = model()
    costly = deepcopy(cheap)
    costly.update(id="expensive/model", pricing={"prompt": "0.0001", "completion": "0.001"})
    requests = []

    async def handle(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer test-only"
        data = [cheap, costly, model(id="image", supported_parameters=[])]
        return httpx.Response(200, json={"data": data})

    original = httpx.AsyncClient
    monkeypatch.setattr(catalog.httpx, "AsyncClient", lambda **kw: original(
        transport=httpx.MockTransport(handle), **kw,
    ))
    catalog.clear_cache()
    try:
        result = await catalog.list_models("openrouter", refresh=True)
        assert result.source == "api" and result.error is None
        assert [m.id for m in result.models] == [cheap["id"]]
        assert str(requests[0].url) == "https://openrouter.ai/api/v1/models/user"
    finally:
        catalog.clear_cache()


@pytest.mark.asyncio
async def test_invalid_openrouter_key_is_reported_without_echoing_provider_body(monkeypatch):
    monkeypatch.setattr(catalog, "get_settings", settings)
    original = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(
        401, json={"error": {"message": "Bad key: test-only"}},
    ))
    monkeypatch.setattr(catalog.httpx, "AsyncClient", lambda **kw: original(
        transport=transport, **kw,
    ))
    catalog.clear_cache()
    try:
        result = await catalog.list_models("openrouter", refresh=True)
        assert result.source == "config"
        assert "401" in result.error
        assert "test-only" not in result.model_dump_json()
    finally:
        catalog.clear_cache()
