"""Unit tests for per-activity provider options across routing, client factory,
fallback, config validation, and governed streaming.

No external network calls are made; all LangChain clients are inspected
locally or exercised against a loopback server on 127.0.0.1.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock, patch

import anthropic
import httpx
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, HumanMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI

from agentmap.exceptions import LLMConfigurationError, LLMProviderError
from agentmap.models.llm_execution import LLMStreamChunk, LLMUsage
from agentmap.services.config.llm_routing_config_service import LLMRoutingConfigService
from agentmap.services.llm.provider_options import KNOWN_PROVIDER_OPTIONS
from agentmap.services.llm_client_factory import LLMClientFactory
from agentmap.services.llm_service import LLMService
from agentmap.services.routing.cache import RoutingCache
from agentmap.services.routing.complexity_analyzer import PromptComplexityAnalyzer
from agentmap.services.routing.routing_service import LLMRoutingService
from tests.unit.services.llm.test_governed_streaming_anthropic_http import (
    MESSAGES as STREAM_MESSAGES,
)
from tests.unit.services.llm.test_governed_streaming_anthropic_http import (
    MODEL as STREAM_MODEL,
)
from tests.unit.services.llm.test_governed_streaming_anthropic_http import (
    Host,
    LocalAnthropic,
    json_message,
    message_events,
)
from tests.utils.mock_service_factory import MockServiceFactory

ROUTING_MATRIX = {
    "anthropic": {
        "low": "claude-haiku-4-5",
        "medium": "claude-sonnet-4-6",
        "high": "claude-sonnet-4-6",
        "critical": "claude-opus-4-6",
    },
    "openai": {
        "low": "gpt-5-mini",
        "medium": "gpt-5-mini",
        "high": "gpt-5",
        "critical": "gpt-5",
    },
    "google": {
        "low": "gemini-2.5-flash",
        "medium": "gemini-2.5-flash",
        "high": "gemini-2.5-pro",
        "critical": "gemini-3-pro-preview",
    },
}

PROVIDER_CONFIGS: dict[str, dict[str, Any]] = {
    "anthropic": {
        "api_key": "test-anthropic-key",
        "model": "claude-sonnet-4-6",
        "temperature": 0.7,
        "max_tokens": 1024,
    },
    "openai": {
        "api_key": "test-openai-key",
        "model": "gpt-5-mini",
        "temperature": 0.7,
        "max_tokens": 1024,
    },
    "google": {
        "api_key": "test-google-key",
        "model": "gemini-2.5-flash",
        "temperature": 0.7,
        "max_tokens": 1024,
    },
}


def _make_routing_config_service(
    activities: dict[str, Any],
    *,
    enable_routing_cache: bool = True,
) -> LLMRoutingConfigService:
    app_config = Mock()
    app_config.get_routing_config.return_value = {
        "enabled": True,
        "routing_matrix": ROUTING_MATRIX,
        "task_types": {
            "general": {
                "provider_preference": ["anthropic", "openai", "google"],
                "default_complexity": "medium",
            }
        },
        "activities": activities,
        "complexity_analysis": {
            "prompt_length_thresholds": {"low": 100, "medium": 500, "high": 2000}
        },
        "fallback": {
            "default_provider": "openai",
            "default_model": "gpt-5-mini",
        },
        "performance": {
            "enable_routing_cache": enable_routing_cache,
            "max_cache_size": 100,
            "cache_ttl": 300,
        },
    }
    models_config = Mock()
    models_config.get_fallback_model.return_value = "gpt-5-mini"
    models_config.get_default_model.side_effect = lambda p: PROVIDER_CONFIGS.get(
        p, {}
    ).get("model")
    logging_service = MockServiceFactory.create_mock_logging_service()
    return LLMRoutingConfigService(app_config, logging_service, models_config)


def _make_llm_service(
    activities: dict[str, Any],
    *,
    available_providers: list[str] | None = None,
    enable_routing_cache: bool = True,
) -> LLMService:
    providers = (
        list(available_providers)
        if available_providers is not None
        else ["anthropic", "openai", "google"]
    )
    logging_service = MockServiceFactory.create_mock_logging_service()
    routing_config = _make_routing_config_service(
        activities, enable_routing_cache=enable_routing_cache
    )
    routing_cache = RoutingCache(logging_service)
    analyzer = PromptComplexityAnalyzer(
        Mock(get_routing_config=Mock(return_value=routing_config.config_dict)),
        logging_service,
    )
    routing_service = LLMRoutingService(
        routing_config, logging_service, routing_cache, analyzer
    )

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
    app_config.get_llm_pricing_config.return_value = {}
    app_config.get_provider_config.side_effect = lambda p: dict(PROVIDER_CONFIGS[p])

    models_config = Mock()
    models_config.get_default_model.side_effect = lambda p: PROVIDER_CONFIGS.get(
        p, {}
    ).get("model")

    features_registry = Mock()
    features_registry.is_provider_available.side_effect = (
        lambda feature, p: feature == "llm" and p in providers
    )
    features_registry.get_available_providers.return_value = providers

    service = LLMService(
        configuration=app_config,
        logging_service=logging_service,
        routing_service=routing_service,
        llm_models_config_service=models_config,
        features_registry_service=features_registry,
        routing_config_service=routing_config,
    )
    service._provider_utils.get_available_providers = Mock(return_value=providers)
    service._provider_utils.get_provider_config = Mock(
        side_effect=lambda p: dict(PROVIDER_CONFIGS[p])
    )
    return service


# ---------------------------------------------------------------------------
# 1. Per-provider client construction with activity options (no network)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anthropic_activity_options_build_client_and_http_body():
    activities = {
        "gm_simple": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                    "options": {
                        "thinking": {"type": "disabled"},
                        "output_config": {"effort": "low"},
                        "top_k": 40,
                    },
                }
            }
        }
    }
    service = _make_llm_service(activities)
    seen_clients: list[Any] = []

    async def capture_invoke(client: Any, messages: list[Any]) -> AIMessage:
        seen_clients.append(client)
        return AIMessage(content="ok")

    service._invoke_provider_async = capture_invoke  # type: ignore[method-assign]

    resp = await service.call_llm_async(
        messages=[{"role": "user", "content": "roll initiative"}],
        routing_context={"activity": "gm_simple"},
    )

    assert resp.text == "ok"
    assert len(seen_clients) == 1
    client = seen_clients[0]
    assert isinstance(client, ChatAnthropic)
    assert client.thinking == {"type": "disabled"}
    assert client.top_k == 40
    assert client.model_kwargs == {"extra_body": {"output_config": {"effort": "low"}}}

    payload = client._get_request_payload([HumanMessage(content="roll initiative")])
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["top_k"] == 40
    assert payload["extra_body"] == {"output_config": {"effort": "low"}}

    # Verify the real Anthropic SDK serializes output_config into the HTTP body
    captured_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-4-5",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    sdk = anthropic.Client(
        api_key="test-anthropic-key",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    sdk.messages.create(**payload)
    assert captured_bodies[0]["thinking"] == {"type": "disabled"}
    assert captured_bodies[0]["output_config"] == {"effort": "low"}
    assert captured_bodies[0]["top_k"] == 40


@pytest.mark.asyncio
async def test_openai_activity_options_build_client_and_request_payload():
    activities = {
        "gm_complex": {
            "any": {
                "primary": {
                    "provider": "openai",
                    "model": "gpt-5-mini",
                    "options": {
                        "reasoning_effort": "medium",
                        "seed": 42,
                        "service_tier": "flex",
                    },
                }
            }
        }
    }
    service = _make_llm_service(activities)
    seen_clients: list[Any] = []

    async def capture_invoke(client: Any, messages: list[Any]) -> AIMessage:
        seen_clients.append(client)
        return AIMessage(content="ok")

    service._invoke_provider_async = capture_invoke  # type: ignore[method-assign]

    resp = await service.call_llm_async(
        messages=[{"role": "user", "content": "resolve tactical encounter"}],
        routing_context={"activity": "gm_complex"},
    )

    assert resp.text == "ok"
    assert len(seen_clients) == 1
    client = seen_clients[0]
    assert isinstance(client, ChatOpenAI)
    assert client.reasoning_effort == "medium"
    assert client.seed == 42
    assert client.service_tier == "flex"

    payload = client._get_request_payload([HumanMessage(content="resolve")])
    assert payload["reasoning_effort"] == "medium"
    assert payload["seed"] == 42
    assert payload["service_tier"] == "flex"


@pytest.mark.asyncio
async def test_google_activity_options_build_client_for_budget_and_level():
    activities = {
        "gm_budget": {
            "any": {
                "primary": {
                    "provider": "google",
                    "model": "gemini-2.5-flash",
                    "options": {
                        "thinking_budget": 0,
                        "include_thoughts": False,
                    },
                }
            }
        },
        "gm_level": {
            "any": {
                "primary": {
                    "provider": "google",
                    "model": "gemini-3-pro-preview",
                    "options": {
                        "thinking_level": "low",
                    },
                }
            }
        },
    }
    service = _make_llm_service(activities)
    seen_clients: list[Any] = []

    async def capture_invoke(client: Any, messages: list[Any]) -> AIMessage:
        seen_clients.append(client)
        return AIMessage(content="ok")

    service._invoke_provider_async = capture_invoke  # type: ignore[method-assign]

    await service.call_llm_async(
        messages=[{"role": "user", "content": "same prompt"}],
        routing_context={"activity": "gm_budget"},
    )
    await service.call_llm_async(
        messages=[{"role": "user", "content": "same prompt"}],
        routing_context={"activity": "gm_level"},
    )

    budget_client, level_client = seen_clients
    assert isinstance(budget_client, ChatGoogleGenerativeAI)
    assert budget_client.thinking_budget == 0
    assert budget_client.include_thoughts is False
    budget_cfg = budget_client._build_thinking_config()
    if hasattr(budget_cfg, "model_dump"):
        # langchain-google-genai 4.6+ strips thinking_budget=0 for gemini-2.5-flash
        # because Gemini API serves it with gemini-3.5-flash-lite (rejects budget=0).
        budget_cfg = budget_cfg.model_dump(exclude_none=True)
        assert budget_cfg == {"include_thoughts": False}
    else:
        assert budget_cfg == {
            "thinking_budget": 0,
            "include_thoughts": False,
        }

    assert isinstance(level_client, ChatGoogleGenerativeAI)
    assert level_client.thinking_level == "low"
    level_cfg = level_client._build_thinking_config()
    if hasattr(level_cfg, "model_dump"):
        level_val = level_cfg.model_dump(exclude_none=True)["thinking_level"]
        assert str(level_val).upper().endswith("LOW")
    else:
        assert level_cfg == {"thinking_level": "low"}


# ---------------------------------------------------------------------------
# 2. Activity without options matches existing client construction exactly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,model,cls_path",
    [
        ("anthropic", "claude-haiku-4-5", "langchain_anthropic.ChatAnthropic"),
        ("openai", "gpt-5-mini", "langchain_openai.ChatOpenAI"),
        (
            "google",
            "gemini-2.5-flash",
            "langchain_google_genai.ChatGoogleGenerativeAI",
        ),
    ],
)
async def test_activity_without_options_produces_identical_client_to_today(
    provider: str, model: str, cls_path: str
):
    activities = {
        "plain_activity": {
            "any": {
                "primary": {
                    "provider": provider,
                    "model": model,
                }
            }
        }
    }
    service = _make_llm_service(activities)
    captured_clients: list[Any] = []

    async def capture_invoke(client: Any, messages: list[Any]) -> AIMessage:
        captured_clients.append(client)
        return AIMessage(content="ok")

    service._invoke_provider_async = capture_invoke  # type: ignore[method-assign]

    with patch(cls_path) as mock_cls:
        fake_client = Mock(name=f"{provider}_client")
        mock_cls.return_value = fake_client

        await service.call_llm_async(
            messages=[{"role": "user", "content": "hi"}],
            routing_context={"activity": "plain_activity"},
        )
        activity_kwargs = dict(mock_cls.call_args.kwargs)
        activity_cache_keys = list(service._client_factory._clients.keys())

        # Direct call with the same provider/model hits the exact same cache key
        await service.call_llm_async(
            messages=[{"role": "user", "content": "hi"}],
            provider=provider,
            model=model,
        )
        assert mock_cls.call_count == 1
        assert captured_clients[0] is captured_clients[1]
        assert "_options_" not in activity_cache_keys[0]
        assert "thinking" not in activity_kwargs
        assert "model_kwargs" not in activity_kwargs
        assert "reasoning_effort" not in activity_kwargs
        assert "thinking_budget" not in activity_kwargs
        assert "thinking_level" not in activity_kwargs


# ---------------------------------------------------------------------------
# 3. Two activities, same model, different options -> distinct cached clients
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_activities_same_model_different_options_get_distinct_clients():
    activities = {
        "gm_fast": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                    "options": {"thinking": {"type": "disabled"}},
                }
            }
        },
        "gm_deep": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                    "options": {"thinking": {"type": "enabled", "budget_tokens": 2048}},
                }
            }
        },
        "gm_default": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                }
            }
        },
    }
    service = _make_llm_service(activities, enable_routing_cache=True)
    seen_clients: list[ChatAnthropic] = []

    async def capture_invoke(client: Any, messages: list[Any]) -> AIMessage:
        seen_clients.append(client)
        return AIMessage(content="ok")

    service._invoke_provider_async = capture_invoke  # type: ignore[method-assign]

    prompt = [{"role": "user", "content": "identical prompt"}]
    await service.call_llm_async(prompt, routing_context={"activity": "gm_fast"})
    await service.call_llm_async(prompt, routing_context={"activity": "gm_deep"})
    await service.call_llm_async(prompt, routing_context={"activity": "gm_default"})
    await service.call_llm_async(prompt, routing_context={"activity": "gm_fast"})

    fast_1, deep, default, fast_2 = seen_clients
    assert fast_1 is not deep
    assert fast_1 is not default
    assert deep is not default
    assert fast_1 is fast_2  # cache hit for identical activity options

    assert fast_1.thinking == {"type": "disabled"}
    assert deep.thinking == {"type": "enabled", "budget_tokens": 2048}
    assert default.thinking is None  # options did not leak from prior calls


def test_client_factory_cache_key_is_order_independent_for_options():
    factory = LLMClientFactory(MockServiceFactory.create_mock_logging_service())
    cfg_a = {
        "api_key": "test-openai-key",
        "model": "gpt-5-mini",
        "temperature": 0.7,
        "options": {"reasoning_effort": "medium", "seed": 7},
    }
    cfg_b = {
        "api_key": "test-openai-key",
        "model": "gpt-5-mini",
        "temperature": 0.7,
        "options": {"seed": 7, "reasoning_effort": "medium"},
    }
    client_a = factory.get_or_create_client("openai", cfg_a)
    client_b = factory.get_or_create_client("openai", cfg_b)
    assert client_a is client_b


# ---------------------------------------------------------------------------
# 4. Fallback target's own options are used when fallback is taken
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_routing_fallback_uses_fallback_target_options():
    activities = {
        "gm_simple": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                    "options": {"thinking": {"type": "disabled"}},
                },
                "fallbacks": [
                    {
                        "provider": "openai",
                        "model": "gpt-5-mini",
                        "options": {"reasoning_effort": "low"},
                    }
                ],
            }
        }
    }
    # Anthropic unavailable -> router selects the configured fallback target
    service = _make_llm_service(activities, available_providers=["openai"])
    seen_clients: list[Any] = []

    async def capture_invoke(client: Any, messages: list[Any]) -> AIMessage:
        seen_clients.append(client)
        return AIMessage(content="fallback-ok")

    service._invoke_provider_async = capture_invoke  # type: ignore[method-assign]

    resp = await service.call_llm_async(
        messages=[{"role": "user", "content": "hi"}],
        routing_context={"activity": "gm_simple"},
    )

    assert resp.text == "fallback-ok"
    assert resp.resolved_provider == "openai"
    assert len(seen_clients) == 1
    assert isinstance(seen_clients[0], ChatOpenAI)
    assert seen_clients[0].reasoning_effort == "low"


@pytest.mark.asyncio
async def test_runtime_fallback_uses_fallback_target_options_not_primary():
    activities = {
        "gm_simple": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                    "options": {"thinking": {"type": "disabled"}},
                },
                "fallbacks": [
                    {
                        "provider": "openai",
                        "model": "gpt-5-mini",
                        "options": {"reasoning_effort": "low"},
                    }
                ],
            }
        }
    }
    service = _make_llm_service(activities, available_providers=["anthropic", "openai"])
    seen_clients: list[Any] = []

    async def fail_primary_then_succeed(client: Any, messages: list[Any]) -> AIMessage:
        seen_clients.append(client)
        if isinstance(client, ChatAnthropic):
            raise LLMProviderError("anthropic temporarily overloaded")
        return AIMessage(content="recovered")

    service._invoke_provider_async = fail_primary_then_succeed  # type: ignore[method-assign]

    resp = await service.call_llm_async(
        messages=[{"role": "user", "content": "hi"}],
        routing_context={"activity": "gm_simple"},
    )

    assert resp.text == "recovered"
    assert resp.resolved_provider == "openai"
    assert resp.resolved_model == "gpt-5-mini"
    assert len(seen_clients) == 2
    assert isinstance(seen_clients[0], ChatAnthropic)
    assert seen_clients[0].thinking == {"type": "disabled"}
    assert isinstance(seen_clients[1], ChatOpenAI)
    assert seen_clients[1].reasoning_effort == "low"


@pytest.mark.asyncio
async def test_runtime_fallback_without_options_does_not_inherit_primary_options():
    activities = {
        "gm_simple": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-6",
                    "options": {"thinking": {"type": "disabled"}},
                },
                "fallbacks": [
                    {
                        "provider": "anthropic",
                        "model": "claude-haiku-4-5",
                    }
                ],
            }
        }
    }
    service = _make_llm_service(activities, available_providers=["anthropic"])
    seen_clients: list[ChatAnthropic] = []

    async def fail_sonnet_succeed_haiku(client: Any, messages: list[Any]) -> AIMessage:
        seen_clients.append(client)
        if client.model == "claude-sonnet-4-6":
            raise LLMProviderError("sonnet overloaded")
        return AIMessage(content="haiku-ok")

    service._invoke_provider_async = fail_sonnet_succeed_haiku  # type: ignore[method-assign]

    resp = await service.call_llm_async(
        messages=[{"role": "user", "content": "hi"}],
        routing_context={"activity": "gm_simple"},
    )

    assert resp.text == "haiku-ok"
    assert len(seen_clients) == 2
    assert seen_clients[0].thinking == {"type": "disabled"}
    assert seen_clients[1].model == "claude-haiku-4-5"
    assert seen_clients[1].thinking is None


# ---------------------------------------------------------------------------
# 5. Bad options fail at config load, naming the activity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_options", ["disabled", ["thinking"], 42, True])
def test_non_mapping_options_fail_at_config_load_naming_activity(bad_options: Any):
    activities = {
        "gm_bad_shape": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                    "options": bad_options,
                }
            }
        }
    }
    with pytest.raises(ValueError) as exc_info:
        _make_routing_config_service(activities)

    message = str(exc_info.value)
    assert "gm_bad_shape" in message
    assert "mapping" in message


@pytest.mark.parametrize(
    "activity_name,provider,model,bad_key,bad_value",
    [
        (
            "gm_wrong_anthropic",
            "anthropic",
            "claude-haiku-4-5",
            "reasoning_effort",
            "medium",
        ),
        (
            "gm_wrong_openai",
            "openai",
            "gpt-5-mini",
            "thinking",
            {"type": "disabled"},
        ),
        (
            "gm_wrong_google",
            "google",
            "gemini-2.5-flash",
            "invented_knob",
            True,
        ),
    ],
)
def test_unknown_option_key_fails_at_config_load_naming_activity(
    activity_name: str, provider: str, model: str, bad_key: str, bad_value: Any
):
    activities = {
        activity_name: {
            "any": {
                "primary": {
                    "provider": provider,
                    "model": model,
                    "options": {bad_key: bad_value},
                }
            }
        }
    }
    with pytest.raises(ValueError) as exc_info:
        _make_routing_config_service(activities)

    message = str(exc_info.value)
    assert activity_name in message
    assert bad_key in message


def test_bad_fallback_options_fail_at_config_load_naming_activity():
    activities = {
        "gm_bad_fallback": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                    "options": {"thinking": {"type": "disabled"}},
                },
                "fallbacks": [
                    {
                        "provider": "openai",
                        "model": "gpt-5-mini",
                        "options": {"thinking_budget": 100},
                    }
                ],
            }
        }
    }
    with pytest.raises(ValueError) as exc_info:
        _make_routing_config_service(activities)

    message = str(exc_info.value)
    assert "gm_bad_fallback" in message
    assert "fallbacks[0]" in message
    assert "thinking_budget" in message


def test_valid_options_and_provider_aliases_pass_config_load():
    activities = {
        "gm_aliases": {
            "low": {
                "primary": {
                    "provider": "claude",
                    "model": "claude-haiku-4-5",
                    "options": {
                        "thinking": {"type": "disabled"},
                        "output_config": {"effort": "low"},
                    },
                },
                "fallbacks": [
                    {
                        "provider": "gpt",
                        "model": "gpt-5-mini",
                        "options": {"reasoning_effort": "low"},
                    },
                    {
                        "provider": "gemini",
                        "model": "gemini-2.5-flash",
                        "options": {"thinking_budget": 0},
                    },
                ],
            }
        }
    }
    cfg = _make_routing_config_service(activities)
    assert "gm_aliases" in cfg.get_activities_config()
    assert set(KNOWN_PROVIDER_OPTIONS) == {
        "anthropic",
        "openai",
        "google",
        "openrouter",
    }


def test_client_factory_rejects_unknown_option_directly():
    factory = LLMClientFactory(MockServiceFactory.create_mock_logging_service())
    with pytest.raises(LLMConfigurationError, match="bogus_option"):
        factory.get_or_create_client(
            "openai",
            {
                "api_key": "test-openai-key",
                "model": "gpt-5-mini",
                "options": {"bogus_option": 1},
            },
        )


# ---------------------------------------------------------------------------
# 6. Streaming and governed streaming carry activity options
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_governed_stream_call_sends_activity_options_in_anthropic_http_body(
    monkeypatch: pytest.MonkeyPatch,
):
    server = LocalAnthropic()
    url = await server.start()
    monkeypatch.setenv("ANTHROPIC_API_URL", url)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    try:
        server.script.append(("sse", message_events(("Hi", "!")), "end"))
        activities = {
            "gm_stream_simple": {
                "any": {
                    "primary": {
                        "provider": "anthropic",
                        "model": STREAM_MODEL,
                        "options": {
                            "thinking": {"type": "disabled"},
                            "output_config": {"effort": "low"},
                        },
                    }
                }
            }
        }
        service = _make_llm_service(activities, available_providers=["anthropic"])
        host = Host()

        chunks: list[LLMStreamChunk] = []
        async for chunk in service.call_llm_stream_async(
            STREAM_MESSAGES,
            routing_context={"activity": "gm_stream_simple"},
            attempt_lifecycle=host,
        ):
            chunks.append(chunk)

        assert "".join(c.text_delta for c in chunks if not c.is_final) == "Hi!"
        assert len(host.descriptions) == 1
        assert len(host.outcomes) == 1
        assert host.outcomes[0].classification == "text"

        assert len(server.bodies) == 1
        body = server.bodies[0]
        assert body["stream"] is True
        assert body["model"] == STREAM_MODEL
        assert body["thinking"] == {"type": "disabled"}
        assert body["output_config"] == {"effort": "low"}
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_openai_stream_call_forwards_activity_options():
    activities = {
        "gm_stream_openai": {
            "any": {
                "primary": {
                    "provider": "openai",
                    "model": "gpt-5-mini",
                    "options": {"reasoning_effort": "medium"},
                }
            }
        }
    }
    service = _make_llm_service(activities, available_providers=["openai"])
    observed_calls: list[dict[str, Any]] = []

    async def fake_stream_provider(
        provider: str,
        messages: Any,
        params: dict[str, Any],
        *,
        client: Any = None,
        credentials: Any = None,
    ):
        observed_calls.append(
            {"provider": provider, "params": dict(params), "client": client}
        )
        yield LLMStreamChunk(text_delta="ok", chunk_index=0, is_final=False)
        yield LLMStreamChunk(
            text_delta="",
            chunk_index=1,
            is_final=True,
            usage=LLMUsage(input_tokens=5, output_tokens=2),
            finish_reason="stop",
            resolved_provider=provider,
            resolved_model=params["model"],
            stream_complete=True,
        )

    with patch(
        "agentmap.services.llm_service.stream_provider",
        side_effect=fake_stream_provider,
    ):
        chunks = [
            c
            async for c in service.call_llm_stream_async(
                messages=[{"role": "user", "content": "plan next move"}],
                routing_context={"activity": "gm_stream_openai"},
            )
        ]

    assert [c.text_delta for c in chunks if not c.is_final] == ["ok"]
    assert len(observed_calls) == 1
    call = observed_calls[0]
    assert isinstance(call["client"], ChatOpenAI)
    assert call["client"].reasoning_effort == "medium"
    assert call["params"]["reasoning_effort"] == "medium"
    assert "options" not in call["params"]


def test_sync_call_llm_runtime_fallback_uses_fallback_target_options():
    activities = {
        "gm_sync": {
            "any": {
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                    "options": {"thinking": {"type": "disabled"}},
                },
                "fallbacks": [
                    {
                        "provider": "openai",
                        "model": "gpt-5-mini",
                        "options": {"reasoning_effort": "low"},
                    }
                ],
            }
        }
    }
    service = _make_llm_service(activities, available_providers=["anthropic", "openai"])
    seen_clients: list[Any] = []

    def fail_primary_then_succeed(
        client: Any, messages: list[Any], provider: str, model: str
    ) -> str:
        seen_clients.append(client)
        if isinstance(client, ChatAnthropic):
            raise LLMProviderError("anthropic down")
        return "sync-fallback-ok"

    service._invoke_with_resilience = fail_primary_then_succeed  # type: ignore[method-assign]
    service._fallback_handler._invoke_fn = fail_primary_then_succeed

    result = service.call_llm(
        messages=[{"role": "user", "content": "hi"}],
        routing_context={"activity": "gm_sync"},
    )

    assert result == "sync-fallback-ok"
    assert len(seen_clients) == 2
    assert isinstance(seen_clients[0], ChatAnthropic)
    assert seen_clients[0].thinking == {"type": "disabled"}
    assert isinstance(seen_clients[1], ChatOpenAI)
    assert seen_clients[1].reasoning_effort == "low"


@pytest.mark.asyncio
async def test_governed_non_streaming_call_sends_options_and_separates_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    server = LocalAnthropic()
    url = await server.start()
    monkeypatch.setenv("ANTHROPIC_API_URL", url)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    try:
        server.script.append(("json", json_message("first")))
        server.script.append(("json", json_message("second")))
        activities = {
            "gm_gov_off": {
                "any": {
                    "primary": {
                        "provider": "anthropic",
                        "model": STREAM_MODEL,
                        "options": {"thinking": {"type": "disabled"}},
                    }
                }
            },
            "gm_gov_effort": {
                "any": {
                    "primary": {
                        "provider": "anthropic",
                        "model": STREAM_MODEL,
                        "options": {
                            "thinking": {"type": "disabled"},
                            "output_config": {"effort": "low"},
                        },
                    }
                }
            },
        }
        service = _make_llm_service(activities, available_providers=["anthropic"])
        host = Host()
        try:
            r1 = await service.call_llm_async(
                STREAM_MESSAGES,
                routing_context={"activity": "gm_gov_off"},
                attempt_lifecycle=host,
            )
            r2 = await service.call_llm_async(
                STREAM_MESSAGES,
                routing_context={"activity": "gm_gov_effort"},
                attempt_lifecycle=host,
            )
        finally:
            await service.shutdown()

        assert r1.text == "first"
        assert r2.text == "second"
        assert len(server.bodies) == 2
        assert server.bodies[0]["thinking"] == {"type": "disabled"}
        assert "output_config" not in server.bodies[0]
        assert server.bodies[1]["thinking"] == {"type": "disabled"}
        assert server.bodies[1]["output_config"] == {"effort": "low"}
    finally:
        await server.stop()


def test_universal_tool_choice_validation_exclusion_and_normalization():
    from agentmap.services.llm.provider_options import (
        build_native_stream_params,
        build_provider_option_kwargs,
        normalize_tool_choice,
        validate_provider_options,
    )

    for prov in ("anthropic", "openai", "openrouter", "google"):
        assert validate_provider_options(prov, {"tool_choice": "required"}, prov) == []
        assert "tool_choice" not in build_provider_option_kwargs(
            prov, {"tool_choice": "required"}
        )
        assert "tool_choice" not in build_native_stream_params(
            prov, {"tool_choice": "required"}
        )

    assert normalize_tool_choice("anthropic", "required") == "any"
    assert normalize_tool_choice("anthropic", "any") == "any"
    assert normalize_tool_choice("google", "required") == "any"
    assert normalize_tool_choice("google", "any") == "any"
    assert normalize_tool_choice("openai", "required") == "required"
    assert normalize_tool_choice("openai", "any") == "required"
    assert normalize_tool_choice("openrouter", "any") == "required"
    for prov in ("anthropic", "openai", "google"):
        assert normalize_tool_choice(prov, "auto") == "auto"
        assert normalize_tool_choice(prov, "none") == "none"
        assert normalize_tool_choice(prov, "roll_dice") == "roll_dice"
        assert normalize_tool_choice(prov, None) is None
