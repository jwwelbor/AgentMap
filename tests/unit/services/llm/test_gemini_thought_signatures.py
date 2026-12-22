"""Offline governed tool-loop tests for Gemini thought signature round-tripping.

Places ``httpx.MockTransport`` behind the real ``ObservedTransport`` so the real
``google-genai`` SDK, ``langchain-google-genai`` wrapper, pre-parse response
observer, and ``LLMMessageService`` conversion all execute end-to-end with zero
network calls.
"""

from __future__ import annotations

import base64
import json
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from langchain_core.messages import AIMessage

from agentmap.services.llm.cost_calculator import LLMCostCalculator
from agentmap.services.llm.observed_transports import ObservedTransport
from agentmap.services.llm_message_service import LLMMessageService
from agentmap.services.llm_service import LLMService
from tests.fresh_suite.unit.services.llm.test_attempt_lifecycle import Ledger
from tests.utils.mock_service_factory import MockServiceFactory

MODEL = "gemini-3-pro-preview"
SIG_KEY = "__gemini_function_call_thought_signatures__"
TOOLS = [
    {
        "name": "read_pages",
        "description": "Read a page from the rules.",
        "parameters": {
            "type": "object",
            "properties": {"page": {"type": "integer"}},
            "required": ["page"],
        },
    }
]


def _install_mock_google_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> list[dict[str, Any]]:
    """Wire ``httpx.MockTransport`` behind the real ``ObservedTransport``."""
    sent_bodies: list[dict[str, Any]] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(request.content.decode()))
        return handler(request)

    mock_transport = httpx.MockTransport(recording_handler)
    orig_init = ObservedTransport.__init__

    def patched_init(self: ObservedTransport, proxy: str | None = None) -> None:
        orig_init(self, proxy=proxy)
        self._sync_client = httpx.Client(transport=mock_transport)
        self._async_client = httpx.AsyncClient(transport=mock_transport)

    monkeypatch.setattr(ObservedTransport, "__init__", patched_init)
    return sent_bodies


def _make_google_service() -> LLMService:
    logging_service = MockServiceFactory.create_mock_logging_service()
    app_config = Mock()
    app_config.get_llm_resilience_config.return_value = {
        "retry": {
            "max_attempts": 1,
            "backoff_base": 1.0,
            "backoff_max": 1.0,
            "jitter": False,
        },
        "circuit_breaker": {"failure_threshold": 5, "reset_timeout": 60},
    }
    rates = {
        "models": {
            "google": {
                MODEL: {
                    "input_per_1m": "1.00",
                    "output_per_1m": "2.00",
                }
            }
        }
    }
    app_config.get_llm_pricing_config.return_value = rates

    models_config = Mock()
    models_config.get_default_model.return_value = MODEL

    service = LLMService(
        configuration=app_config,
        logging_service=logging_service,
        routing_service=None,  # type: ignore[arg-type]
        llm_models_config_service=models_config,
        features_registry_service=None,
        routing_config_service=None,
    )
    service._provider_utils.get_provider_config = Mock(
        return_value={"api_key": "test-google-key", "model": MODEL, "temperature": 0.7}
    )
    service._cost_calculator = LLMCostCalculator(rates, logging_service)
    return service


def _gemini_tool_reply(calls: list[tuple[str, dict[str, Any], str]]) -> dict[str, Any]:
    parts = [
        {
            "functionCall": {"name": name, "args": args},
            "thoughtSignature": sig_b64,
        }
        for name, args, sig_b64 in calls
    ]
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 100,
            "candidatesTokenCount": 30,
            "totalTokenCount": 130,
        },
    }


def _gemini_text_reply(text: str) -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": text}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 200,
            "candidatesTokenCount": 15,
            "totalTokenCount": 215,
        },
    }


def _model_fc_parts(request_body: dict[str, Any]) -> list[dict[str, Any]]:
    """Return functionCall parts from the model turn in a Gemini request."""
    for content in request_body.get("contents", []):
        if content.get("role") == "model":
            return [p for p in content.get("parts", []) if "functionCall" in p]
    return []


# ---------------------------------------------------------------------------
# 1. Single function call: signature exposed opaquely & round-tripped back
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_single_function_call_signature_round_trips(
    monkeypatch: pytest.MonkeyPatch,
):
    sig_b64 = base64.b64encode(b"opaque-gemini-sig-single").decode("ascii")
    replies = iter(
        [
            _gemini_tool_reply([("read_pages", {"page": 4}, sig_b64)]),
            _gemini_text_reply("Page 4 says roll 2d6."),
            _gemini_text_reply("Without metadata."),
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(next(replies)).encode(),
            headers={"content-type": "application/json"},
        )

    sent_bodies = _install_mock_google_transport(monkeypatch, handler)
    service = _make_google_service()
    ledger = Ledger("1")
    try:
        r1 = await service.call_llm_async(
            messages=[{"role": "user", "content": "check page 4"}],
            provider="google",
            model=MODEL,
            tools=TOOLS,
            attempt_lifecycle=ledger,
        )

        assert r1.tool_calls is not None and len(r1.tool_calls) == 1
        tc = r1.tool_calls[0]
        assert tc.name == "read_pages"
        assert tc.arguments == {"page": 4}
        assert r1.provider_metadata == {SIG_KEY: {tc.id: sig_b64}}
        # Opaque: never leaked via repr/str
        assert sig_b64 not in repr(r1)
        assert sig_b64 not in str(r1)

        # Turn 2 WITH provider_metadata echoed back
        assistant_msg = {
            "role": "assistant",
            "content": r1.text,
            "tool_calls": [
                {"id": tc.id, "name": tc.name, "args": tc.arguments},
            ],
            "provider_metadata": r1.provider_metadata,
        }
        tool_msg = {"role": "tool", "tool_call_id": tc.id, "content": "roll 2d6"}
        r2 = await service.call_llm_async(
            messages=[
                {"role": "user", "content": "check page 4"},
                assistant_msg,
                tool_msg,
            ],
            provider="google",
            model=MODEL,
            tools=TOOLS,
            attempt_lifecycle=ledger,
        )

        # Counterfactual: Turn 2 WITHOUT provider_metadata lacks the signature
        assistant_without_meta = {
            "role": "assistant",
            "content": r1.text,
            "tool_calls": [
                {"id": tc.id, "name": tc.name, "args": tc.arguments},
            ],
        }
        await service.call_llm_async(
            messages=[
                {"role": "user", "content": "check page 4"},
                assistant_without_meta,
                tool_msg,
            ],
            provider="google",
            model=MODEL,
            tools=TOOLS,
            attempt_lifecycle=ledger,
        )
    finally:
        await service.shutdown()

    assert r2.text == "Page 4 says roll 2d6."
    assert r2.provider_metadata is None

    # Request 2 (with provider_metadata) carries the exact original signature
    turn2_fc_parts = _model_fc_parts(sent_bodies[1])
    assert len(turn2_fc_parts) == 1
    assert turn2_fc_parts[0]["functionCall"] == {
        "name": "read_pages",
        "args": {"page": 4},
    }
    assert turn2_fc_parts[0]["thoughtSignature"] == sig_b64

    # Request 3 (without provider_metadata) does NOT carry the original signature
    turn3_fc_parts = _model_fc_parts(sent_bodies[2])
    assert len(turn3_fc_parts) == 1
    assert turn3_fc_parts[0].get("thoughtSignature") != sig_b64


# ---------------------------------------------------------------------------
# 2. Two function calls in one reply keep their own signatures, in order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_two_function_calls_keep_distinct_signatures_in_order(
    monkeypatch: pytest.MonkeyPatch,
):
    sig1 = base64.b64encode(b"sig-first-call").decode("ascii")
    sig2 = base64.b64encode(b"sig-second-call").decode("ascii")
    replies = iter(
        [
            _gemini_tool_reply(
                [
                    ("read_pages", {"page": 1}, sig1),
                    ("read_pages", {"page": 2}, sig2),
                ]
            ),
            _gemini_text_reply("Read both pages."),
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(next(replies)).encode(),
            headers={"content-type": "application/json"},
        )

    sent_bodies = _install_mock_google_transport(monkeypatch, handler)
    service = _make_google_service()
    ledger = Ledger("1")
    try:
        r1 = await service.call_llm_async(
            messages=[{"role": "user", "content": "read pages 1 and 2"}],
            provider="google",
            model=MODEL,
            tools=TOOLS,
            attempt_lifecycle=ledger,
        )

        assert r1.tool_calls is not None and len(r1.tool_calls) == 2
        tc1, tc2 = r1.tool_calls
        assert r1.provider_metadata == {SIG_KEY: {tc1.id: sig1, tc2.id: sig2}}

        r2 = await service.call_llm_async(
            messages=[
                {"role": "user", "content": "read pages 1 and 2"},
                {
                    "role": "assistant",
                    "content": r1.text,
                    "tool_calls": [
                        {"id": tc1.id, "name": tc1.name, "args": tc1.arguments},
                        {"id": tc2.id, "name": tc2.name, "args": tc2.arguments},
                    ],
                    "provider_metadata": r1.provider_metadata,
                },
                {"role": "tool", "tool_call_id": tc1.id, "content": "page 1 body"},
                {"role": "tool", "tool_call_id": tc2.id, "content": "page 2 body"},
            ],
            provider="google",
            model=MODEL,
            tools=TOOLS,
            attempt_lifecycle=ledger,
        )
    finally:
        await service.shutdown()

    assert r2.text == "Read both pages."
    fc_parts = _model_fc_parts(sent_bodies[1])
    assert len(fc_parts) == 2
    assert fc_parts[0]["functionCall"] == {"name": "read_pages", "args": {"page": 1}}
    assert fc_parts[0]["thoughtSignature"] == sig1
    assert fc_parts[1]["functionCall"] == {"name": "read_pages", "args": {"page": 2}}
    assert fc_parts[1]["thoughtSignature"] == sig2


# ---------------------------------------------------------------------------
# 3. Anthropic and OpenAI assistant dicts convert identically to before
# ---------------------------------------------------------------------------


def test_anthropic_and_openai_assistant_dicts_convert_identically():
    plain_assistant = {"role": "assistant", "content": "Hello from Claude"}
    tool_assistant = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "call_oai_1", "name": "get_weather", "args": {"city": "Portland"}}
        ],
    }
    none_meta_assistant = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "toolu_ant_1", "name": "get_weather", "args": {"city": "Seattle"}}
        ],
        "provider_metadata": None,
    }
    unknown_key_assistant = {
        "role": "assistant",
        "content": "Safe",
        "provider_metadata": {"arbitrary_untrusted_key": "should-be-dropped"},
    }

    converted = LLMMessageService.convert_messages_to_langchain(
        [plain_assistant, tool_assistant, none_meta_assistant, unknown_key_assistant]
    )

    assert converted[0] == AIMessage(content="Hello from Claude")
    assert converted[0].additional_kwargs == {}

    assert converted[1] == AIMessage(
        content="",
        tool_calls=[
            {"id": "call_oai_1", "name": "get_weather", "args": {"city": "Portland"}}
        ],
    )
    assert converted[1].additional_kwargs == {}

    assert converted[2] == AIMessage(
        content="",
        tool_calls=[
            {"id": "toolu_ant_1", "name": "get_weather", "args": {"city": "Seattle"}}
        ],
    )
    assert converted[2].additional_kwargs == {}

    # Unknown keys are not injected into AIMessage.additional_kwargs
    assert converted[3] == AIMessage(content="Safe")
    assert converted[3].additional_kwargs == {}
