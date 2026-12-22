"""Offline tests for the OpenRouter provider (OpenAI Chat Completions wire path).

Places ``httpx.MockTransport`` behind the real ``ObservedAsyncTransport`` /
``ObservedSyncTransport`` so the real ``openai`` SDK, ``langchain-openai``
wrapper, routing service, pre-parse response observer, cost calculator, and
JSONL call log all execute end-to-end with zero network calls.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from agentmap.exceptions import LLMConfigurationError, LLMResolvedCallError
from agentmap.models.llm_execution import LLMUsage
from agentmap.services.config.llm_routing_config_service import LLMRoutingConfigService
from agentmap.services.llm.observed_transports import (
    ObservedAsyncTransport,
    ObservedSyncTransport,
)
from agentmap.services.llm_attempt_file_logger import LLMAttemptFileLogger
from agentmap.services.llm_service import LLMService
from agentmap.services.routing.cache import RoutingCache
from agentmap.services.routing.complexity_analyzer import PromptComplexityAnalyzer
from agentmap.services.routing.routing_service import LLMRoutingService
from tests.fresh_suite.unit.services.llm.test_attempt_lifecycle import Ledger
from tests.utils.mock_service_factory import MockServiceFactory

OR_MODEL = "qwen/qwen3-32b"
OPENAI_MODEL = "gpt-5-mini"
RATES = {
    "models": {
        "openrouter": {
            OR_MODEL: {
                "input_per_1m": "1.00",
                "output_per_1m": "2.00",
                "cache_read_per_1m": "0.10",
            }
        },
        "openai": {
            OPENAI_MODEL: {
                "input_per_1m": "0.25",
                "output_per_1m": "2.00",
            }
        },
    }
}
TOOL_SPEC = [
    {
        "type": "function",
        "function": {
            "name": "lookup_lore",
            "description": "Look up a world lore entry.",
            "parameters": {
                "type": "object",
                "properties": {"topic": {"type": "string"}},
                "required": ["topic"],
            },
        },
    }
]


def _install_mock_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    mock_transport = httpx.MockTransport(recording_handler)
    orig_async_init = ObservedAsyncTransport.__init__
    orig_sync_init = ObservedSyncTransport.__init__

    def patched_async_init(self: ObservedAsyncTransport, proxy: str | None = None):
        orig_async_init(self, proxy=proxy)
        self._async = httpx.AsyncClient(transport=mock_transport)

    def patched_sync_init(self: ObservedSyncTransport, proxy: str | None = None):
        orig_sync_init(self, proxy=proxy)
        self._sync = httpx.Client(transport=mock_transport)

    monkeypatch.setattr(ObservedAsyncTransport, "__init__", patched_async_init)
    monkeypatch.setattr(ObservedSyncTransport, "__init__", patched_sync_init)
    return requests


def _make_service(
    *,
    activities: dict[str, Any],
    provider_configs: dict[str, dict[str, Any]],
    available_providers: list[str],
    pricing: dict[str, Any] = RATES,
    attempt_file_logger: LLMAttemptFileLogger | None = None,
    real_logger: logging.Logger | None = None,
) -> LLMService:
    logging_service = MockServiceFactory.create_mock_logging_service()
    if real_logger is not None:
        logging_service.get_class_logger.side_effect = None
        logging_service.get_class_logger.return_value = real_logger

    app_config = Mock()
    routing_dict = {
        "enabled": True,
        "routing_matrix": {
            "openai": {
                "low": OPENAI_MODEL,
                "medium": OPENAI_MODEL,
                "high": OPENAI_MODEL,
                "critical": OPENAI_MODEL,
            },
            "openrouter": {
                "low": OR_MODEL,
                "medium": OR_MODEL,
                "high": OR_MODEL,
                "critical": OR_MODEL,
            },
        },
        "task_types": {
            "general": {
                "provider_preference": ["openai"],
                "default_complexity": "medium",
            }
        },
        "activities": activities,
        "complexity_analysis": {
            "prompt_length_thresholds": {"low": 100, "medium": 500, "high": 2000}
        },
        "fallback": {"default_provider": "openai", "default_model": OPENAI_MODEL},
        "performance": {"enable_routing_cache": False},
    }
    app_config.get_routing_config.return_value = routing_dict
    app_config.get_llm_resilience_config.return_value = {
        "retry": {
            "max_attempts": 1,
            "backoff_base": 1.0,
            "backoff_max": 1.0,
            "jitter": False,
        },
        "circuit_breaker": {"failure_threshold": 5, "reset_timeout": 60},
    }
    app_config.get_llm_pricing_config.return_value = pricing
    app_config.get_llm_config.side_effect = lambda provider: dict(
        provider_configs.get(provider, {})
    )

    models_config = Mock()
    models_config.get_fallback_model.return_value = OPENAI_MODEL
    models_config.get_default_model.return_value = OPENAI_MODEL

    routing_config = LLMRoutingConfigService(app_config, logging_service, models_config)
    routing_service = LLMRoutingService(
        routing_config,
        logging_service,
        RoutingCache(logging_service),
        PromptComplexityAnalyzer(app_config, logging_service),
    )

    features_registry = Mock()
    features_registry.is_feature_enabled.return_value = True
    features_registry.is_provider_available.side_effect = (
        lambda _feature, provider: provider in available_providers
    )

    service = LLMService(
        configuration=app_config,
        logging_service=logging_service,
        routing_service=routing_service,
        llm_models_config_service=models_config,
        features_registry_service=features_registry,
        attempt_lifecycle=attempt_file_logger,
    )
    return service


def _chat_completion_response(
    *,
    content: str | None = "The tavern falls silent.",
    model: str = OR_MODEL,
    prompt_tokens: int = 1000,
    completion_tokens: int = 500,
    cached_tokens: int = 200,
    provider_cost: float | None = 0.987654,
    finish_reason: str = "stop",
    tool_calls: list[dict[str, Any]] | None = None,
    response_id: str = "gen-1734740000-abc123",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    usage: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": cached_tokens},
    }
    if provider_cost is not None:
        usage["cost"] = provider_cost
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    payload = {
        "id": response_id,
        "object": "chat.completion",
        "created": 1734740000,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage,
    }
    return httpx.Response(200, json=payload, headers=headers or {})


def _read_call_log(log_dir: Path) -> list[dict[str, Any]]:
    files = sorted(log_dir.glob("llm-calls-*.jsonl"))
    assert len(files) == 1
    return [
        json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()
    ]


@pytest.mark.asyncio
async def test_openrouter_routed_activity_sends_request_records_configured_and_reported_cost(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-secret")
    requests = _install_mock_transport(
        monkeypatch,
        lambda _req: _chat_completion_response(
            prompt_tokens=1000,
            completion_tokens=500,
            cached_tokens=200,
            provider_cost=0.987654,
            response_id="gen-openrouter-req-42",
        ),
    )

    activities = {
        "gm_openrouter": {
            "any": {
                "primary": {
                    "provider": "openrouter",
                    "model": OR_MODEL,
                }
            }
        }
    }
    logging_service = MockServiceFactory.create_mock_logging_service()
    file_logger = LLMAttemptFileLogger(tmp_path, logging_service)
    service = _make_service(
        activities=activities,
        provider_configs={
            "openrouter": {
                "http_referer": "https://example.invalid/wwgm",
                "app_title": "WWGM Spike",
            }
        },
        available_providers=["openrouter"],
        attempt_file_logger=file_logger,
    )
    ledger = Ledger()

    response = await service.call_llm_async(
        messages=[{"role": "user", "content": "Describe the dockside."}],
        routing_context={"routing_enabled": True, "activity": "gm_openrouter"},
        attempt_lifecycle=ledger,
    )

    assert len(requests) == 1
    req = requests[0]
    assert str(req.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-or-test-key-secret"
    assert req.headers["http-referer"] == "https://example.invalid/wwgm"
    assert req.headers["x-title"] == "WWGM Spike"
    sent_body = json.loads(req.content)
    assert sent_body["model"] == OR_MODEL

    assert response.text == "The tavern falls silent."
    assert response.resolved_provider == "openrouter"
    assert response.resolved_model == OR_MODEL
    assert response.finish_reason == "stop"
    assert response.usage == LLMUsage(
        input_tokens=1000,
        output_tokens=500,
        cache_read_input_tokens=200,
    )

    # Configured pricing: (800 non-cached * 1.00 + 200 cached * 0.10 + 500 output * 2.00) / 1e6
    # = (800 + 20 + 1000) / 1_000_000 = 0.001820 USD (NOT OpenRouter's reported 0.987654).
    expected_cost = Decimal("0.001820")
    assert response.cost is not None
    assert response.cost.total_cost == expected_cost

    assert len(ledger.rows) == 1
    outcome = ledger.rows["1"]
    assert outcome.classification == "text"
    assert outcome.cost_usd == expected_cost
    assert outcome.cost_amount == expected_cost
    assert outcome.provider_reported_cost == Decimal("0.987654")
    assert outcome.provider_request_id == "gen-openrouter-req-42"

    records = _read_call_log(tmp_path)
    assert len(records) == 1
    rec = records[0]
    assert rec["provider"] == "openrouter"
    assert rec["was_success"] is True
    assert rec["input_tokens"] == 1000
    assert rec["output_tokens"] == 500
    assert Decimal(rec["cost_usd"]) == expected_cost
    assert Decimal(rec["cost_amount"]) == expected_cost
    assert Decimal(rec["provider_reported_cost"]) == Decimal("0.987654")


@pytest.mark.asyncio
async def test_openrouter_unpriced_model_returns_none_cost_no_silent_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-secret")
    _install_mock_transport(
        monkeypatch,
        lambda _req: _chat_completion_response(
            model="meta-llama/llama-3.3-70b-instruct",
            provider_cost=0.0042,
        ),
    )

    activities = {
        "gm_unpriced": {
            "any": {
                "primary": {
                    "provider": "openrouter",
                    "model": "meta-llama/llama-3.3-70b-instruct",
                }
            }
        }
    }
    logging_service = MockServiceFactory.create_mock_logging_service()
    file_logger = LLMAttemptFileLogger(tmp_path, logging_service)
    service = _make_service(
        activities=activities,
        provider_configs={},
        available_providers=["openrouter"],
        pricing=RATES,
        attempt_file_logger=file_logger,
    )
    ledger = Ledger()

    response = await service.call_llm_async(
        messages=[{"role": "user", "content": "Hello"}],
        routing_context={"routing_enabled": True, "activity": "gm_unpriced"},
        attempt_lifecycle=ledger,
    )

    assert response.cost is None
    outcome = ledger.rows["1"]
    assert outcome.cost_usd is None
    assert outcome.cost_amount is None
    assert outcome.provider_reported_cost == Decimal("0.0042")

    records = _read_call_log(tmp_path)
    assert records[0]["cost_usd"] is None
    assert Decimal(records[0]["provider_reported_cost"]) == Decimal("0.0042")


@pytest.mark.asyncio
async def test_openrouter_tool_calling_and_request_id_header(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-secret")
    requests = _install_mock_transport(
        monkeypatch,
        lambda _req: _chat_completion_response(
            content=None,
            finish_reason="tool_calls",
            tool_calls=[
                {
                    "id": "call_lore_1",
                    "type": "function",
                    "function": {
                        "name": "lookup_lore",
                        "arguments": json.dumps({"topic": "dockside"}),
                    },
                }
            ],
            headers={"x-request-id": "req-or-header-99"},
        ),
    )

    service = _make_service(
        activities={
            "gm_tools": {
                "any": {"primary": {"provider": "openrouter", "model": OR_MODEL}}
            }
        },
        provider_configs={},
        available_providers=["openrouter"],
    )
    ledger = Ledger()

    response = await service.call_llm_async(
        messages=[{"role": "user", "content": "Check dockside lore."}],
        routing_context={"routing_enabled": True, "activity": "gm_tools"},
        tools=TOOL_SPEC,
        attempt_lifecycle=ledger,
    )

    assert len(requests) == 1
    sent_body = json.loads(requests[0].content)
    assert sent_body["tools"][0]["function"]["name"] == "lookup_lore"
    assert response.finish_reason == "tool_calls"
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].name == "lookup_lore"
    assert response.tool_calls[0].arguments == {"topic": "dockside"}
    assert response.tool_calls[0].id == "call_lore_1"
    outcome = ledger.rows["1"]
    assert outcome.classification == response.text_status
    assert outcome.provider_request_id == "gen-1734740000-abc123"
    assert (
        LLMService._extract_provider_request_id(
            {"headers": {"x-request-id": "req-or-header-99"}, "id": "gen-fallback"},
            "openrouter",
        )
        == "req-or-header-99"
    )


@pytest.mark.asyncio
async def test_openrouter_4xx_keeps_provider_error_evidence_and_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-supersecretkeyvalue123456")
    _install_mock_transport(
        monkeypatch,
        lambda _req: httpx.Response(
            402,
            json={
                "error": {
                    "code": 402,
                    "message": "Insufficient credits for key sk-or-v1-supersecretkeyvalue123456",
                }
            },
            headers={"x-request-id": "req-or-402"},
        ),
    )

    logging_service = MockServiceFactory.create_mock_logging_service()
    file_logger = LLMAttemptFileLogger(tmp_path, logging_service)
    service = _make_service(
        activities={
            "gm_openrouter": {
                "any": {"primary": {"provider": "openrouter", "model": OR_MODEL}}
            }
        },
        provider_configs={},
        available_providers=["openrouter"],
        attempt_file_logger=file_logger,
    )
    ledger = Ledger()

    with pytest.raises(LLMResolvedCallError):
        await service.call_llm_async(
            messages=[{"role": "user", "content": "Trigger 402."}],
            routing_context={"routing_enabled": True, "activity": "gm_openrouter"},
            attempt_lifecycle=ledger,
        )

    assert len(ledger.rows) == 1
    outcome = ledger.rows["1"]
    assert outcome.classification == "provider_error"
    assert outcome.response_evidence.http_status == 402
    assert outcome.usage is None
    assert "sk-or-v1-supersecretkeyvalue123456" not in (outcome.error_message or "")

    records = _read_call_log(tmp_path)
    assert len(records) == 1
    rec = records[0]
    assert rec["provider"] == "openrouter"
    assert rec["was_success"] is False
    assert rec["http_status"] == 402
    assert "402" in (rec["error_message"] or "")
    assert "sk-or-v1-supersecretkeyvalue123456" not in (rec["error_message"] or "")


@pytest.mark.asyncio
async def test_openrouter_missing_key_fails_closed_and_warns_activity_and_provider(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-present")
    requests = _install_mock_transport(
        monkeypatch,
        lambda _req: _chat_completion_response(),
    )

    real_logger = logging.getLogger("test.openrouter.fail_closed")
    service = _make_service(
        activities={
            "gm_openrouter_only": {
                "any": {
                    "primary": {"provider": "openrouter", "model": OR_MODEL},
                }
            }
        },
        provider_configs={"openai": {"api_key": "sk-openai-present"}},
        available_providers=["openai", "openrouter"],
        real_logger=real_logger,
    )

    with caplog.at_level(logging.WARNING, logger="test.openrouter.fail_closed"):
        with pytest.raises(LLMConfigurationError, match="gm_openrouter_only"):
            await service.call_llm_async(
                messages=[{"role": "user", "content": "Should not fall back."}],
                routing_context={
                    "routing_enabled": True,
                    "activity": "gm_openrouter_only",
                },
            )

    assert requests == []
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("gm_openrouter_only" in msg and "openrouter" in msg for msg in warnings)


@pytest.mark.asyncio
async def test_openrouter_missing_key_warns_before_explicit_activity_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-present")
    requests = _install_mock_transport(
        monkeypatch,
        lambda _req: _chat_completion_response(
            content="Fallback reply",
            model=OPENAI_MODEL,
            provider_cost=None,
        ),
    )

    real_logger = logging.getLogger("test.openrouter.explicit_fallback")
    service = _make_service(
        activities={
            "gm_with_fallback": {
                "any": {
                    "primary": {"provider": "openrouter", "model": OR_MODEL},
                    "fallbacks": [{"provider": "openai", "model": OPENAI_MODEL}],
                }
            }
        },
        provider_configs={"openai": {"api_key": "sk-openai-present"}},
        available_providers=["openai", "openrouter"],
        real_logger=real_logger,
    )
    ledger = Ledger()

    with caplog.at_level(logging.WARNING, logger="test.openrouter.explicit_fallback"):
        response = await service.call_llm_async(
            messages=[{"role": "user", "content": "Use declared fallback."}],
            routing_context={
                "routing_enabled": True,
                "activity": "gm_with_fallback",
            },
            attempt_lifecycle=ledger,
        )

    assert response.resolved_provider == "openai"
    assert response.resolved_model == OPENAI_MODEL
    assert len(requests) == 1
    assert "api.openai.com" in str(requests[0].url)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("gm_with_fallback" in msg and "openrouter" in msg for msg in warnings)


@pytest.mark.asyncio
async def test_openrouter_direct_call_missing_key_fails_loudly(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    requests = _install_mock_transport(
        monkeypatch,
        lambda _req: _chat_completion_response(),
    )

    service = _make_service(
        activities={},
        provider_configs={},
        available_providers=["openrouter"],
    )

    with pytest.raises(LLMResolvedCallError, match="openrouter") as exc_info:
        await service.call_llm_async(
            provider="openrouter",
            model=OR_MODEL,
            messages=[{"role": "user", "content": "Direct call without key."}],
        )
    assert isinstance(exc_info.value.__cause__, LLMConfigurationError)

    assert requests == []
