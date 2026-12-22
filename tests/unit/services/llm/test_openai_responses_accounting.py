"""Offline governed accounting tests for OpenAI Responses API replies.

Places ``httpx.MockTransport`` behind the real ``ObservedAsyncTransport`` /
``ObservedSyncTransport`` so the real ``openai`` SDK, ``langchain-openai``
wrapper, pre-parse response observer, and governed accounting pipeline all run
end-to-end with zero network calls.
"""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from agentmap.exceptions import LLMResolvedCallError
from agentmap.models.llm_execution import LLMUsage
from agentmap.services.config.llm_routing_config_service import LLMRoutingConfigService
from agentmap.services.llm.cost_calculator import LLMCostCalculator
from agentmap.services.llm.observed_transports import (
    ObservedAsyncTransport,
    ObservedSyncTransport,
)
from agentmap.services.llm_service import LLMService
from agentmap.services.routing.cache import RoutingCache
from agentmap.services.routing.complexity_analyzer import PromptComplexityAnalyzer
from agentmap.services.routing.routing_service import LLMRoutingService
from tests.fresh_suite.unit.services.llm.test_attempt_lifecycle import Ledger
from tests.utils.mock_service_factory import MockServiceFactory

MODEL = "gpt-5"
RATES = {
    "models": {
        "openai": {
            MODEL: {
                "input_per_1m": "10.00",
                "output_per_1m": "20.00",
                "cache_read_per_1m": "1.00",
            }
        }
    }
}
TOOL_SPEC = [
    {
        "type": "function",
        "function": {
            "name": "roll_dice",
            "description": "Roll an N-sided die.",
            "parameters": {
                "type": "object",
                "properties": {"sides": {"type": "integer"}},
                "required": ["sides"],
            },
        },
    }
]


def _install_mock_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> list[httpx.Request]:
    """Wire ``httpx.MockTransport`` behind the real observed transports."""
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


def _make_service(activities: dict[str, Any]) -> LLMService:
    logging_service = MockServiceFactory.create_mock_logging_service()
    app_config = Mock()
    routing_dict = {
        "enabled": True,
        "routing_matrix": {
            "openai": {
                "low": MODEL,
                "medium": MODEL,
                "high": MODEL,
                "critical": MODEL,
            }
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
        "fallback": {"default_provider": "openai", "default_model": MODEL},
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
    app_config.get_llm_pricing_config.return_value = RATES

    models_config = Mock()
    models_config.get_fallback_model.return_value = MODEL
    models_config.get_default_model.return_value = MODEL

    routing_config = LLMRoutingConfigService(app_config, logging_service, models_config)
    routing_service = LLMRoutingService(
        routing_config,
        logging_service,
        RoutingCache(logging_service),
        PromptComplexityAnalyzer(app_config, logging_service),
    )

    service = LLMService(
        configuration=app_config,
        logging_service=logging_service,
        routing_service=routing_service,
        llm_models_config_service=models_config,
        features_registry_service=None,
        routing_config_service=routing_config,
    )
    service._provider_utils.get_available_providers = Mock(return_value=["openai"])
    service._provider_utils.get_provider_config = Mock(
        return_value={"api_key": "test-openai-key", "model": MODEL, "temperature": 0.7}
    )
    service._cost_calculator = LLMCostCalculator(RATES, logging_service)
    return service


def _responses_function_call_body() -> dict[str, Any]:
    return {
        "id": "resp_fc_123",
        "object": "response",
        "created_at": 1700000000,
        "status": "completed",
        "model": MODEL,
        "output": [
            {"id": "rs_1", "type": "reasoning", "summary": []},
            {
                "id": "fc_1",
                "type": "function_call",
                "call_id": "call_d20",
                "name": "roll_dice",
                "arguments": '{"sides": 20}',
                "status": "completed",
            },
        ],
        "usage": {
            "input_tokens": 1000,
            "input_tokens_details": {"cached_tokens": 400},
            "output_tokens": 150,
            "output_tokens_details": {"reasoning_tokens": 100},
            "total_tokens": 1150,
        },
    }


def _responses_text_body() -> dict[str, Any]:
    return {
        "id": "resp_txt_456",
        "object": "response",
        "created_at": 1700000001,
        "status": "completed",
        "model": MODEL,
        "output": [
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": "You rolled a 17.",
                        "annotations": [],
                    }
                ],
            }
        ],
        "usage": {
            "input_tokens": 1200,
            "input_tokens_details": {"cached_tokens": 800},
            "output_tokens": 40,
            "output_tokens_details": {"reasoning_tokens": 10},
            "total_tokens": 1240,
        },
    }


def _responses_incomplete_body(
    reason: str | None = "max_output_tokens",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "resp_inc_789",
        "object": "response",
        "created_at": 1700000002,
        "status": "incomplete",
        "model": MODEL,
        "output": [
            {
                "id": "msg_2",
                "type": "message",
                "role": "assistant",
                "status": "incomplete",
                "content": [
                    {"type": "output_text", "text": "Cut off...", "annotations": []}
                ],
            }
        ],
        "usage": {
            "input_tokens": 500,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 100,
            "output_tokens_details": {"reasoning_tokens": 20},
            "total_tokens": 600,
        },
    }
    if reason is not None:
        body["incomplete_details"] = {"reason": reason}
    return body


def _chat_completions_body() -> dict[str, Any]:
    return {
        "id": "chatcmpl-offline",
        "object": "chat.completion",
        "created": 1700000003,
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Chat reply."},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 150,
            "total_tokens": 1150,
            "prompt_tokens_details": {"cached_tokens": 400},
        },
    }


# ---------------------------------------------------------------------------
# 1. Responses API tool-call + final text round trip (usage, cost, request id)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_governed_responses_tool_call_and_final_text_accounting(
    monkeypatch: pytest.MonkeyPatch,
):
    bodies = iter([_responses_function_call_body(), _responses_text_body()])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(next(bodies)).encode(),
            headers={"content-type": "application/json"},
        )

    requests = _install_mock_transport(monkeypatch, handler)
    activities = {
        "gm_responses": {
            "any": {
                "primary": {
                    "provider": "openai",
                    "model": MODEL,
                    "options": {
                        "use_responses_api": True,
                        "reasoning_effort": "medium",
                    },
                }
            }
        }
    }
    service = _make_service(activities)
    ledger = Ledger("1")
    try:
        # Step 1: function-call reply
        r1 = await service.call_llm_async(
            messages=[{"role": "user", "content": "roll a d20"}],
            routing_context={"activity": "gm_responses"},
            tools=TOOL_SPEC,
            attempt_lifecycle=ledger,
        )
        # Step 2: final text reply after tool result
        r2 = await service.call_llm_async(
            messages=[
                {"role": "user", "content": "roll a d20"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "call_d20", "name": "roll_dice", "args": {"sides": 20}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call_d20", "content": "17"},
            ],
            routing_context={"activity": "gm_responses"},
            tools=TOOL_SPEC,
            attempt_lifecycle=ledger,
        )
    finally:
        await service.shutdown()

    assert [req.url.path for req in requests] == ["/v1/responses", "/v1/responses"]

    # Function-call reply: 1000 input (400 cached -> 600 non-cached @ $10/1M = 0.006,
    # 400 cached @ $1/1M = 0.0004), 150 output (reasoning already inside -> @ $20/1M = 0.003)
    # Total = 0.0094
    expected_usage_1 = LLMUsage(
        input_tokens=1000, output_tokens=150, cache_read_input_tokens=400
    )
    expected_cost_1 = Decimal("0.0094")
    assert r1.tool_calls is not None and len(r1.tool_calls) == 1
    assert r1.tool_calls[0].id == "call_d20"
    assert r1.tool_calls[0].name == "roll_dice"
    assert r1.tool_calls[0].arguments == {"sides": 20}
    assert r1.usage == expected_usage_1
    assert r1.cost is not None and r1.cost.total_cost == expected_cost_1
    assert r1.finish_reason is None
    row1 = ledger.rows["1"]
    assert row1.usage == expected_usage_1
    assert row1.cost_usd == expected_cost_1
    assert row1.provider_request_id == "resp_fc_123"

    # Final text reply: 1200 input (800 cached -> 400 non-cached @ $10/1M = 0.004,
    # 800 cached @ $1/1M = 0.0008), 40 output (@ $20/1M = 0.0008) -> Total = 0.0056
    expected_usage_2 = LLMUsage(
        input_tokens=1200, output_tokens=40, cache_read_input_tokens=800
    )
    expected_cost_2 = Decimal("0.0056")
    assert r2.text == "You rolled a 17."
    assert r2.usage == expected_usage_2
    assert r2.cost is not None and r2.cost.total_cost == expected_cost_2
    assert r2.finish_reason is None
    row2 = ledger.rows["2"]
    assert row2.usage == expected_usage_2
    assert row2.cost_usd == expected_cost_2
    assert row2.provider_request_id == "resp_txt_456"


# ---------------------------------------------------------------------------
# 2. Responses API incomplete / failed / cancelled finish reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_governed_responses_incomplete_finish_reason(
    monkeypatch: pytest.MonkeyPatch,
):
    body = _responses_incomplete_body("max_output_tokens")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        )

    _install_mock_transport(monkeypatch, handler)
    activities = {
        "gm_responses": {
            "any": {
                "primary": {
                    "provider": "openai",
                    "model": MODEL,
                    "options": {"use_responses_api": True},
                }
            }
        }
    }
    service = _make_service(activities)
    ledger = Ledger("1")
    try:
        result = await service.call_llm_async(
            messages=[{"role": "user", "content": "write an essay"}],
            routing_context={"activity": "gm_responses"},
            attempt_lifecycle=ledger,
        )
    finally:
        await service.shutdown()

    assert result.text == "Cut off..."
    assert result.finish_reason == "max_output_tokens"
    assert ledger.rows["1"].provider_request_id == "resp_inc_789"
    assert ledger.rows["1"].usage == LLMUsage(
        input_tokens=500, output_tokens=100, cache_read_input_tokens=0
    )


def test_extract_finish_reason_maps_incomplete_failed_cancelled_and_completed():
    assert (
        LLMService._extract_finish_reason(
            SimpleNamespace(
                response_metadata={
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                }
            )
        )
        == "max_output_tokens"
    )
    assert (
        LLMService._extract_finish_reason(
            SimpleNamespace(response_metadata={"status": "incomplete"})
        )
        == "incomplete"
    )
    assert (
        LLMService._extract_finish_reason(
            SimpleNamespace(response_metadata={"status": "failed"})
        )
        == "failed"
    )
    assert (
        LLMService._extract_finish_reason(
            SimpleNamespace(response_metadata={"status": "cancelled"})
        )
        == "cancelled"
    )
    assert (
        LLMService._extract_finish_reason(
            SimpleNamespace(response_metadata={"status": "completed"})
        )
        is None
    )


# ---------------------------------------------------------------------------
# 3. Counterfactual: Chat Completions replies keep identical usage, cost, finish_reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_completions_counterfactual_usage_cost_and_finish_reason(
    monkeypatch: pytest.MonkeyPatch,
):
    body = _chat_completions_body()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        )

    requests = _install_mock_transport(monkeypatch, handler)
    service = _make_service({})
    ledger = Ledger("1")
    try:
        result = await service.call_llm_async(
            messages=[{"role": "user", "content": "hi"}],
            provider="openai",
            model=MODEL,
            attempt_lifecycle=ledger,
        )
    finally:
        await service.shutdown()

    assert [req.url.path for req in requests] == ["/v1/chat/completions"]
    expected_usage = LLMUsage(
        input_tokens=1000, output_tokens=150, cache_read_input_tokens=400
    )
    expected_cost = Decimal("0.0094")
    assert result.text == "Chat reply."
    assert result.finish_reason == "stop"
    assert result.usage == expected_usage
    assert result.cost is not None and result.cost.total_cost == expected_cost
    assert ledger.rows["1"].usage == expected_usage
    assert ledger.rows["1"].cost_usd == expected_cost


# ---------------------------------------------------------------------------
# 4. HTTP 400 JSON error body yields usage is None (vs real usage unchanged)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_governed_400_json_error_body_yields_usage_none(
    monkeypatch: pytest.MonkeyPatch,
):
    err_body = {
        "error": {
            "message": "Function tools with reasoning require /v1/responses",
            "type": "invalid_request_error",
            "code": "unsupported_endpoint",
        }
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            content=json.dumps(err_body).encode(),
            headers={"content-type": "application/json"},
        )

    _install_mock_transport(monkeypatch, handler)
    service = _make_service({})
    ledger = Ledger("1")
    try:
        with pytest.raises(LLMResolvedCallError):
            await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="openai",
                model=MODEL,
                attempt_lifecycle=ledger,
            )
    finally:
        await service.shutdown()

    row = ledger.rows["1"]
    assert row.classification == "provider_error"
    assert row.response_evidence.http_status == 400
    assert row.usage is None
    assert row.cost_usd is None
