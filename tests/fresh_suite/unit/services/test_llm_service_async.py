"""
Async contract tests for LLM service protocols and test doubles.
"""

import asyncio
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, Mock, create_autospec, patch

from agentmap.exceptions import LLMConfigurationError, LLMServiceError, LLMTimeoutError
from agentmap.exceptions.service_exceptions import (
    LLMBudgetExceededError,
    LLMResolvedCallError,
)
from agentmap.models.llm_cost import LLMBudgetCheck
from agentmap.models.llm_execution import LLMResponse
from agentmap.models.llm_tool_call import LLMToolCall
from agentmap.services.llm_service import LLMService
from agentmap.services.protocols import LLMServiceProtocol
from agentmap.services.telemetry.constants import GEN_AI_USAGE_COST
from tests.utils.mock_service_factory import MockServiceFactory


class TestLLMServiceAsyncProtocol(unittest.TestCase):
    """Contract tests for additive async LLM service protocol changes."""

    def test_protocol_autospec_preserves_sync_members(self):
        """Sync members remain available after adding async siblings."""
        mock_service = create_autospec(LLMServiceProtocol, instance=True)

        self.assertTrue(hasattr(mock_service, "call_llm"))
        self.assertTrue(hasattr(mock_service, "ask_vision"))

    def test_protocol_autospec_exposes_async_siblings(self):
        """Async protocol methods are available as awaitable mocks."""
        mock_service = create_autospec(LLMServiceProtocol, instance=True)

        self.assertTrue(hasattr(mock_service, "call_llm_async"))
        self.assertTrue(hasattr(mock_service, "ask_async"))
        self.assertIsInstance(mock_service.call_llm_async, AsyncMock)
        self.assertIsInstance(mock_service.ask_async, AsyncMock)


class TestMockLLMServiceAsync(unittest.IsolatedAsyncioTestCase):
    """Tests for async-capable LLM service test doubles."""

    async def test_mock_service_exposes_async_siblings(self):
        """MockServiceFactory creates a test double with awaitable async methods."""
        mock_service = MockServiceFactory.create_mock_llm_service()

        response = await mock_service.call_llm_async(
            messages=[{"role": "user", "content": "hello"}],
            provider="anthropic",
        )

        # call_llm_async returns LLMResponse; .text carries the response string.
        from agentmap.models.llm_execution import LLMResponse

        self.assertIsInstance(response, LLMResponse)
        self.assertEqual(response.text, "Mock LLM response")
        self.assertTrue(hasattr(mock_service, "ask"))
        self.assertTrue(hasattr(mock_service, "call_llm_async"))
        self.assertTrue(hasattr(mock_service, "ask_async"))

    async def test_mock_service_async_ask_matches_sync_default_response(self):
        """Async ask helper returns the same basic test-double response."""
        mock_service = MockServiceFactory.create_mock_llm_service()

        response = await mock_service.ask_async("hello")

        self.assertEqual(response, "Mock LLM response")


class TestLLMServiceAsync(unittest.IsolatedAsyncioTestCase):
    """Behavior tests for the async LLM service surface."""

    def setUp(self):
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 3,
                "backoff_base": 2.0,
                "backoff_max": 30.0,
                "jitter": False,
            },
            "circuit_breaker": {
                "failure_threshold": 3,
                "reset_timeout": 60,
            },
        }
        self.mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": f"{provider}-default-model",
            "api_key": "test-key",
            "temperature": 0.7,
        }
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )
        self.mock_routing_service = Mock()
        self.mock_routing_config_service = Mock()
        self.mock_routing_config_service.supports_prompt_caching.return_value = False

        self.service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=self.mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=self.mock_routing_config_service,
        )

    async def test_call_llm_async_uses_native_async_provider_surface(self):
        """Native async clients should be awaited instead of using sync invoke."""
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="async response"))
        mock_client.invoke = Mock()
        langchain_messages = [Mock()]

        with (
            patch.object(
                self.service._client_factory,
                "get_or_create_client",
                return_value=mock_client,
            ),
            patch.object(
                self.service._message_utils,
                "convert_messages_to_langchain",
                return_value=langchain_messages,
            ),
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hello"}],
                provider="openai",
                model="gpt-4o-mini",
                temperature=0.2,
                max_tokens=77,
            )

        self.assertIsInstance(result, LLMResponse)
        self.assertEqual(result.text, "async response")
        self.assertEqual(result.resolved_provider, "openai")
        mock_client.ainvoke.assert_awaited_once_with(langchain_messages)
        mock_client.invoke.assert_not_called()

    async def test_call_llm_async_preserves_cache_marked_structured_blocks(self):
        """Async provider invocation preserves structured cache blocks unchanged."""
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "prefix",
                        "cache_control": {"type": "ephemeral"},
                    },
                    {"type": "text", "text": "question"},
                ],
            }
        ]
        self.mock_routing_config_service.supports_prompt_caching.side_effect = (
            lambda provider: provider.lower() == "anthropic"
        )
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="async cached"))

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=messages,
                provider="anthropic",
            )

        self.assertEqual(result.text, "async cached")
        langchain_messages = mock_client.ainvoke.call_args.args[0]
        self.assertEqual(langchain_messages[0].content, messages[0]["content"])

    async def test_call_llm_async_rejects_prompt_caching_for_unsupported_provider(
        self,
    ):
        """Unsupported async providers fail before client creation."""
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "prefix",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        ]

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
        ) as mock_get_client:
            with self.assertRaises(LLMServiceError) as ctx:
                await self.service.call_llm_async(
                    messages=messages,
                    provider="google",
                )

        self.assertIn("prompt caching", str(ctx.exception).lower())
        self.assertIn("google", str(ctx.exception).lower())
        mock_get_client.assert_not_called()

    async def test_call_llm_async_offloads_sync_only_client_to_worker_thread(self):
        """Sync-only clients should be invoked through the thread-offload seam."""
        mock_client = Mock()
        mock_client.ainvoke = None  # No async surface — forces the to_thread path.
        mock_client.invoke.return_value = Mock(content="compat response")
        langchain_messages = [Mock()]

        async def fake_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch.object(
                self.service._client_factory,
                "get_or_create_client",
                return_value=mock_client,
            ),
            patch.object(
                self.service._message_utils,
                "convert_messages_to_langchain",
                return_value=langchain_messages,
            ),
            patch(
                "agentmap.services.llm_service.asyncio.to_thread",
                new=AsyncMock(side_effect=fake_to_thread),
            ) as mock_to_thread,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hello"}],
                provider="anthropic",
            )

        self.assertIsInstance(result, LLMResponse)
        self.assertEqual(result.text, "compat response")
        mock_to_thread.assert_awaited_once()
        mock_client.invoke.assert_called_once_with(langchain_messages)

    async def test_call_llm_async_routing_ignores_explicit_provider_and_model(self):
        """Routing should own provider/model selection and log sync-parity warnings."""
        mock_decision = Mock()
        mock_decision.provider = "anthropic"
        mock_decision.model = "claude-3-7-sonnet-20250219"
        mock_decision.complexity = "medium"
        mock_decision.confidence = 0.91
        mock_decision.max_tokens = 64
        mock_decision.cache_hit = False
        mock_decision.fallback_used = False
        self.mock_routing_service.route_request.return_value = mock_decision

        routed_response = LLMResponse(
            text="routed response",
            resolved_provider="anthropic",
            resolved_model="claude-3-7-sonnet-20250219",
            text_status="text",
        )
        with patch.object(
            self.service,
            "_call_llm_async_direct",
            new=AsyncMock(return_value=routed_response),
        ) as mock_direct:
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "complex task"}],
                provider="openai",
                model="ignored",
                routing_context={
                    "routing_enabled": True,
                    "provider_preference": ["anthropic"],
                    "fallback_provider": "google",
                    "max_tokens": 64,
                },
            )

        self.assertIsInstance(result, LLMResponse)
        self.assertEqual(result.text, "routed response")
        mock_direct.assert_awaited_once_with(
            provider="anthropic",
            messages=[{"role": "user", "content": "complex task"}],
            model="claude-3-7-sonnet-20250219",
            temperature=None,
            routing_context={
                "routing_enabled": True,
                "provider_preference": ["anthropic"],
                "fallback_provider": "google",
                "max_tokens": 64,
            },
            eligible_providers=["openai", "anthropic", "google", "openrouter"],
            cache_system_prompt=False,
            tools=None,
            max_tokens=64,
        )
        self.assertEqual(self.service._logger.warning.call_count, 2)

    async def test_call_llm_async_routing_failure_uses_fallback_provider(self):
        """Routing failure should preserve fallback-provider async behavior."""
        self.mock_routing_service.route_request.side_effect = Exception(
            "routing failed"
        )
        self.mock_routing_service.recover_route.return_value = Mock(
            provider="openai", model="openai-default-model"
        )

        fallback_response = LLMResponse(
            text="fallback response",
            resolved_provider="openai",
            resolved_model="openai-default-model",
            text_status="text",
        )
        with patch.object(
            self.service,
            "_call_llm_async_direct",
            new=AsyncMock(return_value=fallback_response),
        ) as mock_direct:
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "test"}],
                provider="anthropic",
                routing_context={
                    "routing_enabled": True,
                    "fallback_provider": "openai",
                    "max_tokens": 128,
                },
            )

        self.assertIsInstance(result, LLMResponse)
        self.assertEqual(result.text, "fallback response")
        mock_direct.assert_awaited_once_with(
            provider="openai",
            messages=[{"role": "user", "content": "test"}],
            model="openai-default-model",
            temperature=None,
            routing_context={
                "routing_enabled": True,
                "fallback_provider": "openai",
                "max_tokens": 128,
            },
            eligible_providers=["openai", "anthropic", "google", "openrouter"],
            cache_system_prompt=False,
            tools=None,
            max_tokens=128,
        )

    async def test_ask_async_defaults_provider_and_shapes_messages_like_ask(self):
        """ask_async should mirror ask() default provider and message shaping."""
        with patch.object(
            self.service,
            "call_llm_async",
            new=AsyncMock(
                return_value=LLMResponse(
                    text="default response",
                    resolved_provider="anthropic",
                    resolved_model="anthropic-default-model",
                    text_status="text",
                )
            ),
        ) as mock_call_llm_async:
            result = await self.service.ask_async("Hello", temperature=0.8)

        self.assertEqual(result, "default response")
        mock_call_llm_async.assert_awaited_once_with(
            provider="anthropic",
            messages=[{"role": "user", "content": "Hello"}],
            temperature=0.8,
        )

    async def test_call_llm_async_retries_with_async_sleep_and_records_success(self):
        """Retryable async failures should back off via asyncio.sleep and recover."""
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            side_effect=[
                RuntimeError("Connection timeout"),
                Mock(content="recovered"),
            ]
        )
        langchain_messages = [Mock()]

        with (
            patch.object(
                self.service._client_factory,
                "get_or_create_client",
                return_value=mock_client,
            ),
            patch.object(
                self.service._message_utils,
                "convert_messages_to_langchain",
                return_value=langchain_messages,
            ),
            patch(
                "agentmap.services.llm_service.asyncio.sleep",
                new=AsyncMock(),
            ) as mock_sleep,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hello"}],
                provider="openai",
                model="gpt-4o-mini",
            )

        self.assertIsInstance(result, LLMResponse)
        self.assertEqual(result.text, "recovered")
        self.assertEqual(mock_client.ainvoke.await_count, 2)
        mock_sleep.assert_awaited_once()
        self.assertEqual(self.service._circuit_breaker.failures, {})

    async def test_call_llm_async_non_retryable_failure_is_terminal(self):
        """Non-retryable async failures should preserve sync error classification."""
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(side_effect=RuntimeError("Invalid api_key"))

        with (
            patch.object(
                self.service._client_factory,
                "get_or_create_client",
                return_value=mock_client,
            ),
            patch.object(
                self.service._message_utils,
                "convert_messages_to_langchain",
                return_value=[Mock()],
            ),
            patch(
                "agentmap.services.llm_service.asyncio.sleep",
                new=AsyncMock(),
            ) as mock_sleep,
        ):
            # Non-retryable errors are wrapped in LLMResolvedCallError so
            # callers get both the resolved identity and the underlying cause.
            with self.assertRaises(LLMResolvedCallError) as ctx:
                await self.service.call_llm_async(
                    messages=[{"role": "user", "content": "hello"}],
                    provider="openai",
                    model="gpt-4o-mini",
                )
            self.assertIsInstance(ctx.exception.cause, LLMConfigurationError)
            self.assertRegex(str(ctx.exception.cause), "Invalid api_key|api_key")

        self.assertEqual(mock_client.ainvoke.await_count, 1)
        mock_sleep.assert_not_awaited()

    async def test_call_llm_async_uses_configured_fallback_handler(self):
        """Async direct-call failures should reuse configured tiered fallback logic."""
        mock_features_registry = Mock()
        mock_features_registry.get_available_providers.return_value = ["anthropic"]
        mock_routing_config = Mock()
        mock_routing_config.fallback = {"default_provider": "anthropic"}
        mock_routing_config.routing_matrix = {"anthropic": {"low": "claude-haiku"}}

        service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=self.mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            features_registry_service=mock_features_registry,
            routing_config_service=mock_routing_config,
        )
        service._provider_utils.normalize_provider = Mock(side_effect=lambda p: p)
        service._provider_utils.get_provider_config = Mock(
            side_effect=lambda provider: {
                "model": f"{provider}-default-model",
                "api_key": "test-key",
            }
        )
        service._message_utils.convert_messages_to_langchain = Mock(
            return_value=[Mock()]
        )

        failing_client = Mock()
        failing_client.ainvoke = AsyncMock(
            side_effect=RuntimeError("Connection timeout")
        )
        fallback_client = Mock()
        fallback_client.ainvoke = (
            None  # Sync-only fallback — forces the to_thread path.
        )
        fallback_client.invoke.return_value = Mock(content="fallback response")

        def fake_get_client(provider, config):
            return failing_client if provider == "openai" else fallback_client

        service._client_factory.get_or_create_client = Mock(side_effect=fake_get_client)

        result = await service.call_llm_async(
            messages=[{"role": "user", "content": "hello"}],
            provider="openai",
            model="gpt-4o-mini",
        )

        self.assertIsInstance(result, LLMResponse)
        self.assertEqual(result.text, "fallback response")

    async def test_call_llm_async_exhausted_retries_open_circuit(self):
        """Retry exhaustion should classify the error and open the circuit like sync."""
        self.service._resilience_config["retry"]["max_attempts"] = 3
        self.service._resilience_config["retry"]["jitter"] = False
        self.service._resilience_config["circuit_breaker"]["failure_threshold"] = 1
        self.service._circuit_breaker.threshold = 1

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(side_effect=RuntimeError("Connection timeout"))

        with (
            patch.object(
                self.service._client_factory,
                "get_or_create_client",
                return_value=mock_client,
            ),
            patch.object(
                self.service._message_utils,
                "convert_messages_to_langchain",
                return_value=[Mock()],
            ),
            patch(
                "agentmap.services.llm_service.asyncio.sleep",
                new=AsyncMock(),
            ) as mock_sleep,
        ):
            # call_llm_async propagates LLMResolvedCallError (which is a
            # LLMServiceError subclass) carrying the resolved identity and the
            # underlying LLMTimeoutError as .cause.
            with self.assertRaises(LLMResolvedCallError) as ctx:
                await self.service.call_llm_async(
                    messages=[{"role": "user", "content": "hello"}],
                    provider="openai",
                    model="gpt-4o-mini",
                )
            self.assertIsInstance(ctx.exception.cause, LLMTimeoutError)
            self.assertEqual(ctx.exception.resolved_provider, "openai")
            self.assertEqual(ctx.exception.resolved_model, "gpt-4o-mini")

        self.assertEqual(mock_client.ainvoke.await_count, 3)
        self.assertEqual(mock_sleep.await_count, 2)
        self.assertIn("openai:gpt-4o-mini", self.service._circuit_breaker.opened_at)


class TestLLMServiceAsyncAttemptTimeout(unittest.IsolatedAsyncioTestCase):
    """TD-028: per-attempt idle timeout for the non-streaming async resilience loop."""

    def setUp(self):
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 2,
                "backoff_base": 0.01,
                "backoff_max": 0.01,
                "jitter": False,
                "attempt_timeout": 0.05,
            },
            "circuit_breaker": {
                "failure_threshold": 3,
                "reset_timeout": 60,
            },
        }
        self.mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": f"{provider}-default-model",
            "api_key": "test-key",
            "temperature": 0.7,
        }
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )
        self.mock_routing_service = Mock()
        self.mock_routing_config_service = Mock()
        self.mock_routing_config_service.supports_prompt_caching.return_value = False

        self.service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=self.mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=self.mock_routing_config_service,
        )

    async def test_hanging_attempt_times_out_and_is_retried(self):
        """A provider call that never returns is converted to a retryable
        LLMTimeoutError after ``attempt_timeout`` and the loop retries --
        proving the idle timeout engages retry/CB machinery instead of
        hanging indefinitely.
        """
        call_count = 0

        async def hang_then_succeed(_messages):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Simulate a provider that connects but never returns.
                await asyncio.sleep(5)
            return Mock(content="recovered")

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(side_effect=hang_then_succeed)
        mock_client.invoke = Mock()

        cb_mock = MagicMock()
        cb_mock.is_open.return_value = False
        cb_mock.reset = 60
        self.service._circuit_breaker = cb_mock

        with (
            patch.object(
                self.service._client_factory,
                "get_or_create_client",
                return_value=mock_client,
            ),
            patch.object(
                self.service._message_utils,
                "convert_messages_to_langchain",
                return_value=[Mock()],
            ),
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hello"}],
                provider="openai",
                model="gpt-4o-mini",
            )

        self.assertEqual(result.text, "recovered")
        self.assertEqual(
            call_count, 2, "the hung first attempt must be retried, not hang forever"
        )
        # Idle timeout on a non-terminal attempt must NOT record a circuit
        # breaker failure -- only the eventual success is recorded.
        cb_mock.record_failure.assert_not_called()
        cb_mock.record_success.assert_called_once_with("openai", "gpt-4o-mini")

    async def test_hanging_attempt_terminal_exhaustion_opens_circuit_breaker(self):
        """When every attempt hangs, the final timeout is terminal: it is
        classified as LLMTimeoutError, propagates, and records a circuit
        breaker failure like any other terminal retry-loop failure.
        """
        self.service._resilience_config["retry"]["max_attempts"] = 1
        self.service._resilience_config["circuit_breaker"]["failure_threshold"] = 1
        self.service._circuit_breaker.threshold = 1

        async def always_hangs(_messages):
            await asyncio.sleep(5)
            return Mock(content="unreachable")

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(side_effect=always_hangs)
        mock_client.invoke = Mock()

        with (
            patch.object(
                self.service._client_factory,
                "get_or_create_client",
                return_value=mock_client,
            ),
            patch.object(
                self.service._message_utils,
                "convert_messages_to_langchain",
                return_value=[Mock()],
            ),
        ):
            with self.assertRaises(LLMResolvedCallError) as ctx:
                await self.service.call_llm_async(
                    messages=[{"role": "user", "content": "hello"}],
                    provider="openai",
                    model="gpt-4o-mini",
                )

        self.assertIsInstance(ctx.exception.cause, LLMTimeoutError)
        self.assertIn("openai:gpt-4o-mini", self.service._circuit_breaker.opened_at)

    def test_string_typed_attempt_timeout_is_coerced_not_crashed(self):
        """attempt_timeout resolved via env:VAR substitution comes back as a
        str -- _resolve_retry_config() must coerce it to float rather than
        pass it unchanged into asyncio.timeout(), which raises TypeError.
        """
        self.service._resilience_config["retry"]["attempt_timeout"] = "0.05"

        _, _, _, _, attempt_timeout = self.service._resolve_retry_config()

        self.assertEqual(attempt_timeout, 0.05)
        self.assertIsInstance(attempt_timeout, float)

    def test_non_numeric_attempt_timeout_raises_configuration_error(self):
        self.service._resilience_config["retry"]["attempt_timeout"] = "not-a-number"

        with self.assertRaises(LLMConfigurationError):
            self.service._resolve_retry_config()

    def test_non_positive_attempt_timeout_raises_configuration_error(self):
        self.service._resilience_config["retry"]["attempt_timeout"] = -1

        with self.assertRaises(LLMConfigurationError):
            self.service._resolve_retry_config()


class TestLLMServiceCachePassthroughAsync(unittest.IsolatedAsyncioTestCase):
    """UAT-01 / UAT-02 (async): routing_context with requires_prompt_caching
    survives both the normal routed path and the routing-failure fallback path
    and triggers cache validation in _call_llm_async_direct."""

    def setUp(self):
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 1,
                "backoff_base": 2.0,
                "backoff_max": 30.0,
                "jitter": False,
            },
            "circuit_breaker": {
                "failure_threshold": 3,
                "reset_timeout": 60,
            },
        }
        self.mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": f"{provider}-default-model",
            "api_key": "test-key",
            "temperature": 0.7,
        }
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )
        self.mock_routing_service = Mock()
        # routing_config that does NOT support caching for any provider
        self.mock_routing_config_service = Mock()
        self.mock_routing_config_service.supports_prompt_caching.return_value = False

        self.service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=self.mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=self.mock_routing_config_service,
        )

    async def test_async_routed_path_propagates_requires_prompt_caching_flag(self):
        """UAT-01: _call_llm_async_with_routing passes routing_context to
        _call_llm_async_direct so requires_prompt_caching is validated even when
        messages contain no embedded cache_control blocks."""
        # Plain-text messages — no cache_control blocks embedded
        messages = [{"role": "user", "content": "plain text prompt"}]

        # Routing resolves a provider that does not support caching
        mock_decision = Mock()
        mock_decision.provider = "openai"
        mock_decision.model = "gpt-4o-mini"
        mock_decision.complexity = "low"
        mock_decision.confidence = 0.9
        mock_decision.max_tokens = None
        mock_decision.cache_hit = False
        mock_decision.fallback_used = False
        self.mock_routing_service.route_request.return_value = mock_decision

        routing_context = {
            "routing_enabled": True,
            "requires_prompt_caching": True,
        }

        # _call_llm_async_direct should raise LLMServiceError because openai
        # does not support prompt caching (mock returns False for all providers).
        with self.assertRaises(LLMServiceError) as ctx:
            await self.service.call_llm_async(
                messages=messages,
                routing_context=routing_context,
            )

        self.assertIn("prompt caching", str(ctx.exception).lower())

    async def test_async_routing_fallback_propagates_requires_prompt_caching_flag(
        self,
    ):
        """UAT-02 (async): routing failure fallback passes routing_context to
        _call_llm_async_direct so requires_prompt_caching is validated even when
        messages contain no embedded cache_control blocks."""
        # Plain-text messages — no cache_control blocks embedded
        messages = [{"role": "user", "content": "plain text prompt"}]

        # Force routing to fail so the fallback path is exercised
        self.mock_routing_service.route_request.side_effect = RuntimeError(
            "routing unavailable"
        )

        routing_context = {
            "routing_enabled": True,
            "requires_prompt_caching": True,
            "fallback_provider": "openai",
        }

        # _call_llm_async_direct should raise LLMServiceError because openai
        # does not support prompt caching (mock returns False for all providers).
        with self.assertRaises(LLMServiceError) as ctx:
            await self.service.call_llm_async(
                messages=messages,
                routing_context=routing_context,
            )

        self.assertIn("prompt caching", str(ctx.exception).lower())


class TestCacheSystemPromptAsyncWiring(unittest.IsolatedAsyncioTestCase):
    """Async path tests for cache_system_prompt kwarg wiring.

    Covers TC-006 and TC-014 from E05-F05 test plan.
    """

    def setUp(self):
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 1,
                "backoff_base": 2.0,
                "backoff_max": 30.0,
                "jitter": False,
            },
            "circuit_breaker": {
                "failure_threshold": 3,
                "reset_timeout": 60,
            },
        }
        self.mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": f"{provider}-model",
            "api_key": "test-key",
            "temperature": 0.7,
        }
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )
        self.mock_routing_service = None  # no routing for direct calls
        self.mock_routing_config_service = Mock()
        # Anthropic supports caching; google and openai do not
        self.mock_routing_config_service.supports_prompt_caching.side_effect = (
            lambda provider: provider == "anthropic"
        )

        self.service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=self.mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=self.mock_routing_config_service,
        )

    async def test_tc006_call_llm_async_anthropic_injects_cache_control(self):
        """TC-006: call_llm_async with cache_system_prompt=True for Anthropic injects
        cache_control on the system message -- identical to TC-005 (sync parity).
        inject_cache_metadata is NOT mocked -- the real injection runs in async path.
        Counter-factual: an impl wiring injection only in sync would fail this test.
        """
        messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "What is 2+2?"},
        ]
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="4"))

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=messages,
                provider="anthropic",
                cache_system_prompt=True,
            )

        self.assertIsInstance(result, LLMResponse)
        self.assertEqual(result.text, "4")
        langchain_messages = mock_client.ainvoke.call_args.args[0]
        system_content = langchain_messages[0].content
        self.assertIsInstance(system_content, list)
        self.assertTrue(
            any(
                isinstance(block, dict) and "cache_control" in block
                for block in system_content
            ),
            f"Expected cache_control in system message content, got: {system_content}",
        )

    async def test_tc014_call_llm_async_unsupported_provider_raises_llmservice_error(
        self,
    ):
        """TC-014: call_llm_async with provider='google' and cache_system_prompt=True
        raises LLMServiceError -- same as sync path (TC-012), async parity.
        Counter-factual: an impl that only validates in sync would not raise here.
        """
        messages = [{"role": "user", "content": "hello"}]

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
        ) as mock_get_client:
            with self.assertRaises(LLMServiceError) as ctx:
                await self.service.call_llm_async(
                    messages=messages,
                    provider="google",
                    cache_system_prompt=True,
                )

        error_msg = str(ctx.exception).lower()
        self.assertIn("google", error_msg)
        # Error message contains "caching" (the feature name used in the error message)
        self.assertIn("cach", error_msg)
        mock_get_client.assert_not_called()


# ---------------------------------------------------------------------------
# T-E05-F06-004: cost wired onto the async receipt (TC-001/TC-002 rerun
# against the live LLMService path, not just LLMCostCalculator in isolation).
# ---------------------------------------------------------------------------


class TestLLMServiceCostReceiptWiring(unittest.IsolatedAsyncioTestCase):
    """TC-001 / TC-002 rerun against ``LLMService.call_llm_async`` -- proves the
    real ``LLMCostCalculator`` is wired into the async receipt-construction
    path, not merely unit-testable in isolation (that's T-E05-F06-003).

    Caller-Path Contract (test-plan.md TC-001/TC-002):
      - Entrypoint: ``LLMService.call_llm_async(messages, provider=..., model=...)``
      - Lowest allowed mock seam: ``_client_factory.get_or_create_client``
        returning a client whose ``ainvoke`` carries ``usage_metadata``.
      - Forbidden mocks: ``LLMCostCalculator.calculate`` and
        ``_invoke_with_resilience_async`` are never mocked here -- real cost
        computation must run from the real ``usage_metadata`` extraction path.
    """

    PRICING_CATALOG = {
        "catalog_version": "2026-08-01",
        "currency": "USD",
        "models": {
            "anthropic": {
                "claude-sonnet-4-5": {
                    "input_per_1m": "3.00",
                    "output_per_1m": "15.00",
                    "cache_write_per_1m": "3.75",
                    "cache_read_per_1m": "0.30",
                }
            }
        },
    }

    def setUp(self):
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 1,
                "backoff_base": 2.0,
                "backoff_max": 30.0,
                "jitter": False,
            },
            "circuit_breaker": {
                "failure_threshold": 3,
                "reset_timeout": 60,
            },
        }
        self.mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": f"{provider}-default-model",
            "api_key": "test-key",
            "temperature": 0.7,
        }
        self.mock_app_config_service.get_llm_pricing_config.return_value = (
            self.PRICING_CATALOG
        )
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )
        self.mock_routing_config_service = Mock()
        self.mock_routing_config_service.supports_prompt_caching.return_value = False

        self.service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=Mock(),
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=self.mock_routing_config_service,
        )

    async def test_tc001_full_four_bucket_cost_computation_on_live_receipt(self):
        """TC-001: response.cost.total_cost sums all four buckets, quantized to
        6 decimal places, driven through the real async receipt path."""
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content="ok",
                usage_metadata={
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cache_creation_input_tokens": 200,
                    "cache_read_input_tokens": 400,
                },
                response_metadata={},
            )
        )
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
                model="claude-sonnet-4-5",
            )

        # Expected total per REQ-F-001: sum of tokens/1e6*rate across all four
        # buckets, quantized to 6 places. Computed here (not hardcoded) so the
        # assertion is self-checking against the formula, independent of any
        # transcription error in a worked example:
        #   1000/1e6*3.00 + 500/1e6*15.00 + 200/1e6*3.75 + 400/1e6*0.30
        #   = 0.003 + 0.0075 + 0.00075 + 0.00012 = 0.01137
        expected_total = (
            (Decimal(1000) / Decimal(1_000_000) * Decimal("3.00"))
            + (Decimal(500) / Decimal(1_000_000) * Decimal("15.00"))
            + (Decimal(200) / Decimal(1_000_000) * Decimal("3.75"))
            + (Decimal(400) / Decimal(1_000_000) * Decimal("0.30"))
        ).quantize(Decimal("0.000001"))

        self.assertIsNotNone(result.cost)
        self.assertIsInstance(result.cost.total_cost, Decimal)
        self.assertEqual(result.cost.total_cost, expected_total)
        self.assertEqual(result.cost.currency, "USD")
        self.assertEqual(result.cost.catalog_version, "2026-08-01")

    async def test_tc002_two_bucket_usage_cache_buckets_absent(self):
        """TC-002: cache buckets absent (None) contribute zero, not skipped --
        cache_write_cost/cache_read_cost are Decimal("0"), total reflects only
        input/output."""
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content="ok",
                usage_metadata={
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "cache_creation_input_tokens": None,
                    "cache_read_input_tokens": None,
                },
                response_metadata={},
            )
        )
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
                model="claude-sonnet-4-5",
            )

        expected_total = (Decimal(100) / Decimal(1_000_000) * Decimal("3.00")) + (
            Decimal(50) / Decimal(1_000_000) * Decimal("15.00")
        )
        self.assertEqual(
            result.cost.total_cost, expected_total.quantize(Decimal("0.000001"))
        )
        self.assertEqual(result.cost.cache_write_cost, Decimal("0"))
        self.assertEqual(result.cost.cache_read_cost, Decimal("0"))


class TestLLMServiceCostTelemetry(unittest.IsolatedAsyncioTestCase):
    """TC-022 / TC-023 / TC-024: cost span attribute, error-isolated (REQ-F-010).

    Caller-Path Contract (test-plan.md TC-022):
      - Entrypoint: ``LLMService(..., telemetry_service=telemetry).call_llm_async(...)``
        with ``telemetry_service`` passed at construction -- matching the
        established pattern at ``test_llm_service_streaming.py:63,72``
        (``_make_llm_service(telemetry_service=...)``).
      - Lowest allowed mock seam: ``_client_factory.get_or_create_client`` for
        the provider client; ``telemetry.set_span_attributes`` is asserted via
        call-argument inspection.
      - Forbidden mocks: ``_set_current_span_attributes`` is NOT mocked into a
        no-op -- it internally calls the real ``opentelemetry.trace.get_current_span``,
        so that OTel API is patched to return a recording fake span (the
        established pattern in ``tests/unit/services/test_llm_service_telemetry.py::TestTokenCountExtraction``),
        and assertions run against the mocked ``telemetry.set_span_attributes``
        call arguments.
      - Counter-factual: an impl that computes ``response.cost`` correctly but
        never calls the span-attribute helper (or uses the wrong key) would
        still pass a test that only checked ``response.cost`` -- asserting on
        the telemetry mock's call arguments catches that.
    """

    PRICING_CATALOG = {
        "catalog_version": "2026-08-01",
        "currency": "USD",
        "models": {
            "anthropic": {
                "claude-sonnet-4-5": {
                    "input_per_1m": "3.00",
                    "output_per_1m": "15.00",
                },
            },
        },
    }
    EMPTY_CATALOG = {"catalog_version": None, "currency": "USD", "models": {}}

    def _make_service(self, pricing_config, telemetry_service):
        mock_logging_service = MockServiceFactory.create_mock_logging_service()
        mock_app_config_service = MockServiceFactory.create_mock_app_config_service()
        mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 1,
                "backoff_base": 2.0,
                "backoff_max": 30.0,
                "jitter": False,
            },
            "circuit_breaker": {
                "failure_threshold": 3,
                "reset_timeout": 60,
            },
        }
        mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": f"{provider}-default-model",
            "api_key": "test-key",
            "temperature": 0.7,
        }
        mock_app_config_service.get_llm_pricing_config.return_value = pricing_config
        mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )
        mock_routing_config_service = Mock()
        mock_routing_config_service.supports_prompt_caching.return_value = False

        return LLMService(
            configuration=mock_app_config_service,
            logging_service=mock_logging_service,
            routing_service=Mock(),
            llm_models_config_service=mock_llm_models_config_service,
            routing_config_service=mock_routing_config_service,
            telemetry_service=telemetry_service,
        )

    @staticmethod
    def _mock_recording_span():
        mock_span = MagicMock()
        mock_span.is_recording.return_value = True
        return mock_span

    @staticmethod
    def _collect_span_attributes(telemetry):
        all_attrs = {}
        for call in telemetry.set_span_attributes.call_args_list:
            call_args = call[0]
            if len(call_args) > 1:
                all_attrs.update(call_args[1])
        return all_attrs

    @patch("opentelemetry.trace.get_current_span")
    async def test_tc022_priced_call_records_cost_span_attribute(self, mock_get_span):
        """TC-022: priced call + enabled telemetry -> set_span_attributes is
        called with a cost attribute equal to float(response.cost.total_cost)."""
        mock_get_span.return_value = self._mock_recording_span()
        telemetry = MagicMock(name="telemetry_service")
        service = self._make_service(self.PRICING_CATALOG, telemetry)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content="ok",
                usage_metadata={
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cache_creation_input_tokens": None,
                    "cache_read_input_tokens": None,
                },
                response_metadata={},
            )
        )
        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
                model="claude-sonnet-4-5",
            )

        self.assertIsNotNone(result.cost)
        all_attrs = self._collect_span_attributes(telemetry)
        self.assertIn(GEN_AI_USAGE_COST, all_attrs)
        self.assertEqual(all_attrs[GEN_AI_USAGE_COST], float(result.cost.total_cost))

    @patch("opentelemetry.trace.get_current_span")
    async def test_tc023_unpriced_call_does_not_set_cost_attribute(self, mock_get_span):
        """TC-023: no pricing catalog configured -> cost is None -> no cost
        attribute is set (absence is meaningful; zero is not), even though
        other attributes (e.g. token counts) are legitimately recorded on the
        same span."""
        mock_get_span.return_value = self._mock_recording_span()
        telemetry = MagicMock(name="telemetry_service")
        service = self._make_service(self.EMPTY_CATALOG, telemetry)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content="ok",
                usage_metadata={
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cache_creation_input_tokens": None,
                    "cache_read_input_tokens": None,
                },
                response_metadata={},
            )
        )
        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
                model="claude-sonnet-4-5",
            )

        self.assertIsNone(result.cost)
        all_attrs = self._collect_span_attributes(telemetry)
        self.assertNotIn(GEN_AI_USAGE_COST, all_attrs)

    @patch("opentelemetry.trace.get_current_span")
    async def test_tc024_telemetry_failure_does_not_fail_the_call(self, mock_get_span):
        """TC-024: telemetry.set_span_attributes raises -> call_llm_async still
        returns the real successful LLMResponse (error-isolation swallows the
        telemetry failure), not an exception and not a degraded response."""
        mock_get_span.return_value = self._mock_recording_span()
        telemetry = MagicMock(name="telemetry_service")
        telemetry.set_span_attributes.side_effect = RuntimeError("otel exporter down")
        service = self._make_service(self.PRICING_CATALOG, telemetry)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content="ok",
                usage_metadata={
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cache_creation_input_tokens": None,
                    "cache_read_input_tokens": None,
                },
                response_metadata={},
            )
        )
        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
                model="claude-sonnet-4-5",
            )

        self.assertEqual(result.text, "ok")
        self.assertIsNotNone(result.cost)

    @patch("opentelemetry.trace.get_current_span")
    async def test_tc024_provider_failure_not_masked_by_telemetry_failure(
        self, mock_get_span
    ):
        """TC-024 (negative cross-check): when BOTH the provider call and
        telemetry fail, the exception surfaced is the provider's failure --
        never the telemetry RuntimeError -- proving telemetry failure never
        masquerades as or replaces the real outcome."""
        mock_get_span.return_value = self._mock_recording_span()
        telemetry = MagicMock(name="telemetry_service")
        telemetry.set_span_attributes.side_effect = RuntimeError("otel exporter down")
        service = self._make_service(self.PRICING_CATALOG, telemetry)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(side_effect=RuntimeError("Invalid api_key"))

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            with self.assertRaises(LLMResolvedCallError) as ctx:
                await service.call_llm_async(
                    messages=[{"role": "user", "content": "hi"}],
                    provider="anthropic",
                    model="claude-sonnet-4-5",
                )

        self.assertIsInstance(ctx.exception.cause, LLMConfigurationError)
        self.assertNotIn("otel exporter down", str(ctx.exception))


class TestLLMServiceToolCallAndTextNormalizationWiring(
    unittest.IsolatedAsyncioTestCase
):
    """TC-013 / TC-026 / TC-027 / TC-028 / TC-028a / TC-029 (T-E05-F06-005):
    ``extract_tool_calls`` / ``normalize_response_content`` wired into the live
    async receipt-construction path (``_invoke_with_resilience_async``), not
    merely unit-testable in isolation (that's ``test_tool_call_extraction.py``).

    Caller-Path Contract:
      - Entrypoint: ``LLMService.call_llm_async(messages, provider=..., ...)``
        (``ask_async`` for TC-029).
      - Lowest allowed mock seam: ``_client_factory.get_or_create_client``
        returning a client whose ``ainvoke`` resolves to a raw response
        object carrying ``.tool_calls`` / list-or-str ``.content`` directly.
      - Forbidden mocks: ``extract_tool_calls`` / ``normalize_response_content``
        are never mocked here -- the real extraction/normalization must run.

    Scope-boundary note (TC-013): TC-013's own Caller-Path Contract also
    declares a ``bind_tools`` call assertion, part of REQ-F-006's
    tool-definition send path -- explicitly out of this task's scope (T-005
    Scope Boundary: "Do NOT implement tools=/bind_tools here -- that is
    T-E05-F06-006"). ``tools=`` is still passed here (accepted harmlessly via
    ``call_llm_async``'s ``**kwargs``, since ``LLMService`` does not yet
    reject/consume it) to preserve the literal entrypoint shape, but no
    ``bind_tools`` assertion is made; that assertion is TC-014/TC-014a's,
    covered by T-E05-F06-006.
    """

    PRICING_CATALOG = {
        "catalog_version": "2026-09-11",
        "currency": "USD",
        "models": {
            "anthropic": {
                "anthropic-default-model": {
                    "input_per_1m": "3.00",
                    "output_per_1m": "15.00",
                }
            }
        },
    }

    def setUp(self):
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 1,
                "backoff_base": 2.0,
                "backoff_max": 30.0,
                "jitter": False,
            },
            "circuit_breaker": {
                "failure_threshold": 3,
                "reset_timeout": 60,
            },
        }
        self.mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": f"{provider}-default-model",
            "api_key": "test-key",
            "temperature": 0.7,
        }
        self.mock_app_config_service.get_llm_pricing_config.return_value = (
            self.PRICING_CATALOG
        )
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )
        self.mock_routing_config_service = Mock()
        self.mock_routing_config_service.supports_prompt_caching.return_value = False

        self.service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=Mock(),
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=self.mock_routing_config_service,
        )

    async def test_tc013_one_tool_call_in_normalized_channel_populates_tool_calls(
        self,
    ):
        """TC-013: response.tool_calls == [LLMToolCall(...)], response.text
        unaffected (cross-checked with TC-026), finish_reason unchanged."""
        mock_client = Mock()
        # T-E05-F06-006 now really binds tools on a tool-bound call; self-return
        # keeps this receive-side test's ``.ainvoke`` wiring intact.
        mock_client.bind_tools = Mock(return_value=mock_client)
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content="Let me check.",
                tool_calls=[
                    {
                        "id": "toolu_1",
                        "name": "get_weather",
                        "args": {"city": "Oslo"},
                        "type": "tool_call",
                    }
                ],
                response_metadata={"stop_reason": "tool_use"},
            )
        )
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "weather in Oslo?"}],
                provider="anthropic",
                tools=[
                    {
                        "name": "get_weather",
                        "description": "...",
                        "parameters": {},
                    }
                ],
            )

        self.assertEqual(
            result.tool_calls,
            [LLMToolCall(id="toolu_1", name="get_weather", arguments={"city": "Oslo"})],
        )
        self.assertEqual(result.text, "Let me check.")
        self.assertEqual(result.finish_reason, "tool_use")

    async def test_tc013_edge_plain_text_response_tool_calls_is_none(self):
        """TC-013 edge case: no tool_calls attribute -> response.tool_calls
        is None, never []."""
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="hello"))
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
            )

        self.assertIsNone(result.tool_calls)

    async def test_tc026_block_list_content_with_text_block_concatenates(self):
        """TC-026: block-list content -> response.text is the concatenated
        text-block string, isinstance(response.text, str)."""
        mock_client = Mock()
        # T-E05-F06-006 now really binds tools on a tool-bound call; self-return
        # keeps this receive-side test's ``.ainvoke`` wiring intact.
        mock_client.bind_tools = Mock(return_value=mock_client)
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content=[
                    {"type": "text", "text": "Let me check."},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "get_weather",
                        "input": {},
                    },
                ],
            )
        )
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "weather in Oslo?"}],
                provider="anthropic",
                tools=[{"name": "get_weather", "description": "...", "parameters": {}}],
            )

        self.assertEqual(result.text, "Let me check.")
        self.assertIsInstance(result.text, str)

    async def test_b005_tool_use_only_response_is_explicitly_non_text(self):
        """B005: a successful non-text response is not indistinguishable
        from an ordinary empty textual response in the receipt."""
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content=[
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "get_weather",
                        "input": {},
                    }
                ],
                tool_calls=[
                    {
                        "id": "toolu_1",
                        "name": "get_weather",
                        "args": {"city": "Oslo"},
                    }
                ],
                response_metadata={"stop_reason": "tool_use"},
                usage_metadata={"input_tokens": 100, "output_tokens": 20},
            )
        )
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "weather in Oslo?"}],
                provider="anthropic",
            )

        self.assertEqual(result.text, "")
        self.assertEqual(result.text_status, "non_text")
        self.assertEqual(result.finish_reason, "tool_use")
        self.assertEqual(result.usage.input_tokens, 100)
        self.assertEqual(result.usage.output_tokens, 20)
        self.assertIsNotNone(result.cost)
        self.assertEqual(result.cost.total_cost, Decimal("0.000600"))
        self.assertEqual(
            result.tool_calls,
            [LLMToolCall(id="toolu_1", name="get_weather", arguments={"city": "Oslo"})],
        )

    async def test_cc005_non_text_receipt_logs_safe_block_type_diagnostic(self):
        """CC-005: the real async caller path records only metadata needed
        to identify a future non-text response; provider payloads stay private."""
        secret = "do-not-log-this-provider-payload"
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content=[
                    {"type": "thinking", "thinking": secret},
                    {"type": "redacted_thinking", "data": secret},
                ],
                response_metadata={
                    "id": "msg_safe_diagnostic",
                    "stop_reason": "end_turn",
                },
                usage_metadata={"input_tokens": 100, "output_tokens": 20},
            )
        )
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "Continue"}],
                provider="anthropic",
            )

        self.assertEqual(result.text_status, "non_text")
        diagnostics = [
            call
            for call in self.service._logger.calls
            if call[0] == "debug" and call[1] == "LLM non-text response diagnostic: %s"
        ]
        self.assertEqual(len(diagnostics), 1)
        _, _, args, _ = diagnostics[0]
        self.assertEqual(
            args,
            (
                {
                    "provider": "anthropic",
                    "model": "anthropic-default-model",
                    "request_id": "msg_safe_diagnostic",
                    "finish_reason": "end_turn",
                    "usage_present": True,
                    "block_count": 2,
                    "block_types": ["thinking", "redacted_thinking"],
                },
            ),
        )
        self.assertNotIn(secret, repr(diagnostics))

    async def test_cc005_non_text_diagnostic_redacts_unknown_block_types(self):
        secret = "do-not-log-this-provider-type"
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content=[{"type": secret, "payload": {"secret": secret}}],
                response_metadata={"stop_reason": "end_turn"},
            )
        )
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            await self.service.call_llm_async(
                messages=[{"role": "user", "content": "Continue"}],
                provider="anthropic",
            )

        diagnostics = [
            call
            for call in self.service._logger.calls
            if call[0] == "debug" and call[1] == "LLM non-text response diagnostic: %s"
        ]
        self.assertEqual(diagnostics[0][2][0]["block_types"], ["unknown"])
        self.assertNotIn(secret, repr(diagnostics))

    async def test_b005_structured_provider_content_never_reaches_receipt_text(self):
        """B005 caller-path guard: structured provider values never reach text."""
        secret = "do-not-expose-this-provider-payload"
        for content in (
            {"type": "thinking", "secret": secret},
            [{"type": "text", "text": {"secret": secret}}],
            [{"type": "text", "text": [secret]}],
            [{"type": "text", "text": 123}],
        ):
            with self.subTest(content=content):
                mock_client = Mock()
                mock_client.ainvoke = AsyncMock(
                    return_value=Mock(
                        content=content,
                        response_metadata={"stop_reason": "tool_use"},
                    )
                )
                with patch.object(
                    self.service._client_factory,
                    "get_or_create_client",
                    return_value=mock_client,
                ):
                    result = await self.service.call_llm_async(
                        messages=[{"role": "user", "content": "Use a tool"}],
                        provider="anthropic",
                    )

                self.assertEqual(result.text, "")
                self.assertEqual(result.text_status, "non_text")
                self.assertNotIn(secret, result.text)

    async def test_tc028_plain_string_content_unchanged(self):
        """TC-028: plain string content -> response.text unchanged
        (regression -- the common path)."""
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="hello"))
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
            )

        self.assertEqual(result.text, "hello")

    async def test_tc028a_malformed_block_list_content_degrades_gracefully(self):
        """TC-028a: non-dict list entry is skipped, not raised."""
        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content=["plain string entry", {"type": "text", "text": "b"}],
            )
        )
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
            )

        self.assertEqual(result.text, "b")

    async def test_tc029_ask_async_returns_str_on_a_tool_bound_call(self):
        """TC-029: await ask_async(...) returns a str on a tool-bound call
        (production convenience wrapper, not call_llm_async directly)."""
        mock_client = Mock()
        # T-E05-F06-006 now really binds tools on a tool-bound call; self-return
        # keeps this receive-side test's ``.ainvoke`` wiring intact.
        mock_client.bind_tools = Mock(return_value=mock_client)
        mock_client.ainvoke = AsyncMock(
            return_value=Mock(
                content=[
                    {"type": "text", "text": "Let me check."},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "get_weather",
                        "input": {},
                    },
                ],
            )
        )
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = await self.service.ask_async(
                "weather in Oslo?",
                provider="anthropic",
                tools=[{"name": "get_weather", "description": "...", "parameters": {}}],
            )

        self.assertIsInstance(result, str)
        self.assertEqual(result, "Let me check.")


class TestLLMServiceToolDefinitionSendPath(unittest.IsolatedAsyncioTestCase):
    """TC-014 / TC-014a / TC-018 / TC-019 (T-E05-F06-006): the SEND side of
    tool support -- ``call_llm_async(..., tools=...)`` binds definitions to
    the resolved provider client before invocation, rejects clients with no
    ``bind_tools``, and suppresses the fallback ladder for tool-bound calls
    (REQ-F-006/REQ-F-008, spec.md Decision 9).

    Caller-Path Contract:
      - Entrypoint: ``LLMService.call_llm_async(messages, provider=..., tools=...)``.
      - Lowest allowed mock seam: ``_client_factory.get_or_create_client``.
      - Forbidden mocks: never mock ``LLMFallbackHandler.try_with_fallback_async``
        directly to force "not called" -- the real ``tools``-non-empty branch
        must skip it on its own.
    """

    def setUp(self):
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 1,
                "backoff_base": 2.0,
                "backoff_max": 30.0,
                "jitter": False,
            },
            "circuit_breaker": {
                "failure_threshold": 3,
                "reset_timeout": 60,
            },
        }
        self.mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": f"{provider}-default-model",
            "api_key": "test-key",
            "temperature": 0.7,
        }
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )
        self.mock_routing_service = Mock()
        self.mock_routing_config_service = Mock()
        self.mock_routing_config_service.supports_prompt_caching.return_value = False

        self.service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=self.mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=self.mock_routing_config_service,
        )

    async def test_tc014_client_without_bind_tools_raises_before_invocation(self):
        """TC-014: a resolved client exposing no callable ``bind_tools`` raises
        ``LLMServiceError`` naming the provider and "tool" before invocation."""
        mock_client = Mock(spec=[])  # no bind_tools, no ainvoke, no invoke

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ) as mock_get_client:
            with self.assertRaises(LLMServiceError) as ctx:
                await self.service.call_llm_async(
                    messages=[{"role": "user", "content": "weather?"}],
                    provider="google",
                    tools=[
                        {"name": "get_weather", "description": "...", "parameters": {}}
                    ],
                )

        message = str(ctx.exception).lower()
        self.assertIn("google", message)
        self.assertIn("tool", message)
        mock_get_client.assert_called_once()

    async def test_tc014a_tools_none_or_empty_never_binds_on_capable_client(self):
        """TC-014a: ``tools=None``/``tools=[]`` on a tool-CAPABLE client never
        calls ``bind_tools``; the unbound client itself is invoked."""
        for tools_value in (None, []):
            with self.subTest(tools=tools_value):
                mock_client = Mock()
                mock_client.bind_tools = Mock()
                mock_client.ainvoke = AsyncMock(return_value=Mock(content="hi"))

                with patch.object(
                    self.service._client_factory,
                    "get_or_create_client",
                    return_value=mock_client,
                ):
                    result = await self.service.call_llm_async(
                        messages=[{"role": "user", "content": "hi"}],
                        provider="anthropic",
                        tools=tools_value,
                    )

                mock_client.bind_tools.assert_not_called()
                mock_client.ainvoke.assert_awaited_once()
                self.assertEqual(result.text, "hi")

    async def test_tc018_tool_bound_primary_failure_raises_without_fallback(self):
        """TC-018: tools=[...] + failing primary + enabled fallback config ->
        LLMResolvedCallError carrying the primary tier's identity; no fallback
        tier client is ever created; a warning names the suppression."""
        mock_features_registry = Mock()
        mock_features_registry.is_provider_available.return_value = True
        mock_routing_config = Mock()
        mock_routing_config.fallback = {"default_provider": "anthropic"}
        mock_routing_config.routing_matrix = {"anthropic": {"low": "claude-haiku"}}
        mock_routing_config.supports_prompt_caching.return_value = False

        service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=self.mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            features_registry_service=mock_features_registry,
            routing_config_service=mock_routing_config,
        )

        failing_client = Mock()
        failing_client.bind_tools = Mock(return_value=failing_client)
        failing_client.ainvoke = AsyncMock(side_effect=RuntimeError("boom"))

        with patch.object(
            service._client_factory,
            "get_or_create_client",
            return_value=failing_client,
        ) as mock_get_client:
            with self.assertRaises(LLMResolvedCallError) as ctx:
                await service.call_llm_async(
                    messages=[{"role": "user", "content": "weather?"}],
                    provider="anthropic",
                    model="claude-sonnet-4-5",
                    tools=[
                        {"name": "get_weather", "description": "...", "parameters": {}}
                    ],
                )

        self.assertEqual(ctx.exception.resolved_provider, "anthropic")
        self.assertEqual(ctx.exception.resolved_model, "claude-sonnet-4-5")
        # Only the primary tier's client is ever resolved -- fallback branch
        # is skipped entirely, not merely allowed to fail.
        mock_get_client.assert_called_once()

        warning_text = " ".join(
            str(call.args[0]) if call.args else ""
            for call in service._logger.warning.call_args_list
        ).lower()
        self.assertIn("tool-bound call, fallback suppressed", warning_text)
        self.assertIn("anthropic", warning_text)

    async def test_tc019_non_tool_bound_failure_uses_existing_fallback_ladder(self):
        """TC-019 (regression): without tools=, a failing primary still reaches
        and succeeds via the existing fallback ladder -- unchanged pre-F06
        behavior."""
        mock_features_registry = Mock()
        mock_features_registry.get_available_providers.return_value = ["anthropic"]
        mock_routing_config = Mock()
        mock_routing_config.fallback = {"default_provider": "anthropic"}
        mock_routing_config.routing_matrix = {"anthropic": {"low": "claude-haiku"}}
        mock_routing_config.supports_prompt_caching.return_value = False

        service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=self.mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            features_registry_service=mock_features_registry,
            routing_config_service=mock_routing_config,
        )
        service._provider_utils.normalize_provider = Mock(side_effect=lambda p: p)
        service._provider_utils.get_provider_config = Mock(
            side_effect=lambda provider: {
                "model": f"{provider}-default-model",
                "api_key": "test-key",
            }
        )
        service._message_utils.convert_messages_to_langchain = Mock(
            return_value=[Mock()]
        )

        failing_client = Mock()
        failing_client.ainvoke = AsyncMock(
            side_effect=RuntimeError("Connection timeout")
        )
        fallback_client = Mock()
        fallback_client.ainvoke = None  # Sync-only fallback -- to_thread path.
        fallback_client.invoke.return_value = Mock(content="fallback response")

        def fake_get_client(provider, config):
            return failing_client if provider == "openai" else fallback_client

        service._client_factory.get_or_create_client = Mock(side_effect=fake_get_client)

        result = await service.call_llm_async(
            messages=[{"role": "user", "content": "hello"}],
            provider="openai",
            model="gpt-4o-mini",
        )

        self.assertIsInstance(result, LLMResponse)
        self.assertEqual(result.text, "fallback response")
        self.assertEqual(result.resolved_provider, "anthropic")


class TestLLMServiceToolBindingFactoryCacheIntegrity(unittest.IsolatedAsyncioTestCase):
    """TC-032 / TC-032a (T-E05-F06-006): ``bind_tools()`` output is a
    call-local value and is never written back into ``LLMClientFactory``'s
    shared cache (spec.md AC-21, Component Change 8).

    Caller-Path Contract:
      - Entrypoint: sequential ``LLMService.call_llm_async(...)`` calls
        against the same provider/model.
      - Lowest allowed mock seam: ``LLMClientFactory.get_or_create_client`` is
        the REAL factory (not mocked away); only the underlying provider
        client class construction (``ChatAnthropic``) is mocked, matching
        ``test_llm_client_factory.py``'s own pattern.
      - Forbidden mocks: ``LLMClientFactory`` itself is never mocked.
    """

    def setUp(self):
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 1,
                "backoff_base": 2.0,
                "backoff_max": 30.0,
                "jitter": False,
            },
            "circuit_breaker": {
                "failure_threshold": 3,
                "reset_timeout": 60,
            },
        }
        self.mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": "claude-sonnet-4-5",
            "api_key": "test-key-12345678",
            "temperature": 0.7,
        }
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )
        self.mock_routing_config_service = Mock()
        self.mock_routing_config_service.supports_prompt_caching.return_value = False

        self.service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=Mock(),
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=self.mock_routing_config_service,
        )

    async def test_tc032_bind_tools_output_never_written_back_to_factory_cache(self):
        """TC-032: tool-bound call then tools-less call against the same
        provider/model -- the factory's cached client instance is unchanged."""
        with patch("langchain_anthropic.ChatAnthropic") as mock_cls:
            underlying_client = mock_cls.return_value
            underlying_client.ainvoke = AsyncMock(return_value=Mock(content="ok"))
            bound_runnable = Mock()
            bound_runnable.ainvoke = AsyncMock(
                return_value=Mock(content="tool response")
            )
            underlying_client.bind_tools = Mock(return_value=bound_runnable)

            await self.service.call_llm_async(
                messages=[{"role": "user", "content": "weather?"}],
                provider="anthropic",
                tools=[{"name": "get_weather", "description": "...", "parameters": {}}],
            )
            config = self.service._provider_utils.get_provider_config("anthropic")
            client_after_tool_call = self.service._client_factory.get_or_create_client(
                "anthropic", config
            )

            await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hi again"}],
                provider="anthropic",
            )
            client_after_toolless_call = (
                self.service._client_factory.get_or_create_client("anthropic", config)
            )

        underlying_client.bind_tools.assert_called_once()
        mock_cls.assert_called_once()  # Client constructed once -- cache reused.
        self.assertIs(client_after_tool_call, underlying_client)
        self.assertIs(client_after_toolless_call, underlying_client)

    async def test_tc032a_reverse_order_leak_freedom_holds(self):
        """TC-032a sub-case 1: tools-less, then tool-bound, then tools-less --
        leak-freedom is not an artifact of call ordering."""
        with patch("langchain_anthropic.ChatAnthropic") as mock_cls:
            underlying_client = mock_cls.return_value
            underlying_client.ainvoke = AsyncMock(return_value=Mock(content="ok"))
            bound_runnable = Mock()
            bound_runnable.ainvoke = AsyncMock(
                return_value=Mock(content="tool response")
            )
            underlying_client.bind_tools = Mock(return_value=bound_runnable)

            await self.service.call_llm_async(
                messages=[{"role": "user", "content": "first"}],
                provider="anthropic",
            )
            config = self.service._provider_utils.get_provider_config("anthropic")
            client_first = self.service._client_factory.get_or_create_client(
                "anthropic", config
            )

            await self.service.call_llm_async(
                messages=[{"role": "user", "content": "second"}],
                provider="anthropic",
                tools=[{"name": "get_weather", "description": "...", "parameters": {}}],
            )

            await self.service.call_llm_async(
                messages=[{"role": "user", "content": "third"}],
                provider="anthropic",
            )
            client_third = self.service._client_factory.get_or_create_client(
                "anthropic", config
            )

        self.assertIs(client_first, client_third)
        self.assertIs(client_first, underlying_client)

    async def test_tc032a_cross_schema_leak_two_tool_bound_calls_stay_distinct(
        self,
    ):
        """TC-032a sub-case 2: back-to-back tool-bound calls with different
        schemas -- bind_tools sees each schema distinctly, never a merged or
        leaked-over union."""
        schema_a = [{"name": "get_weather", "description": "...", "parameters": {}}]
        schema_b = [{"name": "get_time", "description": "...", "parameters": {}}]

        with patch("langchain_anthropic.ChatAnthropic") as mock_cls:
            underlying_client = mock_cls.return_value
            bound_runnable = Mock()
            bound_runnable.ainvoke = AsyncMock(
                return_value=Mock(content="tool response")
            )
            underlying_client.bind_tools = Mock(return_value=bound_runnable)

            await self.service.call_llm_async(
                messages=[{"role": "user", "content": "weather?"}],
                provider="anthropic",
                tools=schema_a,
            )
            await self.service.call_llm_async(
                messages=[{"role": "user", "content": "time?"}],
                provider="anthropic",
                tools=schema_b,
            )

        self.assertEqual(underlying_client.bind_tools.call_count, 2)
        self.assertEqual(
            underlying_client.bind_tools.call_args_list[0].args[0], schema_a
        )
        self.assertEqual(
            underlying_client.bind_tools.call_args_list[1].args[0], schema_b
        )

    async def test_tc032a_bind_tools_failure_does_not_corrupt_cache(self):
        """TC-032a sub-case 3: a bind_tools failure (reusing TC-014's
        no-bind_tools client setup) must not poison the factory cache for the
        immediately following tools-less call."""
        with patch("langchain_anthropic.ChatAnthropic") as mock_cls:
            underlying_client = mock_cls.return_value
            underlying_client.ainvoke = AsyncMock(return_value=Mock(content="ok"))
            del underlying_client.bind_tools  # No callable bind_tools.

            with self.assertRaises(LLMServiceError):
                await self.service.call_llm_async(
                    messages=[{"role": "user", "content": "weather?"}],
                    provider="anthropic",
                    tools=[
                        {
                            "name": "get_weather",
                            "description": "...",
                            "parameters": {},
                        }
                    ],
                )

            result = await self.service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
            )

        self.assertEqual(result.text, "ok")


class TestLLMServiceBudgetGuard(unittest.IsolatedAsyncioTestCase):
    """T-E05-F06-008: pre-dispatch budget guard + post-completion observation.

    Covers test-plan.md TC-007, TC-007a, TC-007b, TC-008, TC-009, TC-010,
    TC-010b, TC-011, TC-012, TC-030, TC-033.

    Caller-Path Contract (shared across all tests in this class):
      - Entrypoint: ``LLMService(..., budget_guard=guard).call_llm_async(
        messages, provider=...)``.
      - Lowest allowed mock seam: ``_client_factory.get_or_create_client``
        returning tier-specific mock clients; ``guard.check_before_dispatch``
        / ``guard.observe_receipt`` are ``AsyncMock``.
      - Forbidden mocks: never mock ``_invoke_with_resilience_async``,
        ``_call_llm_async_core``, ``LLMFallbackHandler``, or
        ``_build_tier_plan`` -- the real dispatch/fallback/observation
        wiring must drive every assertion in this class.
    """

    def setUp(self):
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_resilience_config.return_value = {
            "retry": {
                "max_attempts": 2,
                "backoff_base": 2.0,
                "backoff_max": 30.0,
                "jitter": False,
            },
            "circuit_breaker": {
                "failure_threshold": 5,
                "reset_timeout": 60,
            },
        }
        self.mock_app_config_service.get_llm_config.side_effect = lambda provider: {
            "model": f"{provider}-default-model",
            "api_key": "test-key",
        }
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )

    def _make_guard(self) -> Mock:
        guard = Mock()
        guard.check_before_dispatch = AsyncMock(return_value=None)
        guard.observe_receipt = AsyncMock(return_value=None)
        return guard

    def _make_simple_service(self, guard, telemetry_service=None) -> LLMService:
        """A guard-registered service with no fallback ladder configured."""
        return LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=Mock(),
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=Mock(
                supports_prompt_caching=Mock(return_value=False)
            ),
            budget_guard=guard,
            telemetry_service=telemetry_service,
        )

    def _make_fallback_service(self, guard) -> LLMService:
        """A guard-registered service with a live one-tier fallback ladder:
        primary ``openai`` -> fallback ``anthropic`` (mirrors TC-019's setup)."""
        mock_features_registry = Mock()
        mock_features_registry.get_available_providers.return_value = ["anthropic"]
        mock_routing_config = Mock()
        mock_routing_config.fallback = {"default_provider": "anthropic"}
        mock_routing_config.routing_matrix = {"anthropic": {"low": "claude-haiku"}}
        mock_routing_config.supports_prompt_caching.return_value = False

        service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=Mock(),
            llm_models_config_service=self.mock_llm_models_config_service,
            features_registry_service=mock_features_registry,
            routing_config_service=mock_routing_config,
            budget_guard=guard,
        )
        service._provider_utils.normalize_provider = Mock(side_effect=lambda p: p)
        service._provider_utils.get_provider_config = Mock(
            side_effect=lambda provider: {
                "model": f"{provider}-default-model",
                "api_key": "test-key",
            }
        )
        return service

    @staticmethod
    def _fallback_clients():
        """Primary (openai) fails every attempt; fallback (anthropic) succeeds
        on its first (sync-only, to-thread) invocation."""
        failing_client = Mock()
        failing_client.ainvoke = AsyncMock(
            side_effect=RuntimeError("Connection timeout")
        )
        fallback_client = Mock()
        fallback_client.ainvoke = None  # Sync-only fallback -- to_thread path.
        fallback_client.invoke.return_value = Mock(content="fallback response")

        def fake_get_client(provider, config):
            return failing_client if provider == "openai" else fallback_client

        return failing_client, fallback_client, fake_get_client

    # -- REQ-F-003 / AC-4/AC-5: pre-dispatch refusal --------------------

    async def test_tc007_guard_refusal_blocks_dispatch_before_any_provider_call(
        self,
    ):
        """TC-007: a typed LLMBudgetExceededError from check_before_dispatch
        propagates to the caller and the provider client is never invoked."""
        guard = self._make_guard()
        guard.check_before_dispatch = AsyncMock(
            side_effect=LLMBudgetExceededError("over budget")
        )
        service = self._make_simple_service(guard)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="never"))
        mock_client.invoke = Mock()

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            with self.assertRaises(LLMBudgetExceededError):
                await service.call_llm_async(
                    messages=[{"role": "user", "content": "hi"}],
                    provider="anthropic",
                )

        mock_client.ainvoke.assert_not_called()
        mock_client.invoke.assert_not_called()

    async def test_tc007a_untyped_guard_exception_still_fails_closed(self):
        """TC-007a: an untyped RuntimeError from check_before_dispatch still
        propagates unchanged and still blocks dispatch -- fail-closed does
        not depend on the guard raising the "right" exception type."""
        guard = self._make_guard()
        guard.check_before_dispatch = AsyncMock(side_effect=RuntimeError("boom"))
        service = self._make_simple_service(guard)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="never"))
        mock_client.invoke = Mock()

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            with self.assertRaises(RuntimeError):
                await service.call_llm_async(
                    messages=[{"role": "user", "content": "hi"}],
                    provider="anthropic",
                )

        mock_client.ainvoke.assert_not_called()
        mock_client.invoke.assert_not_called()

    async def test_tc008_guard_returns_normally_provider_invoked_once(self):
        """TC-008: a guard that returns normally lets dispatch proceed;
        provider invoked exactly once, guard awaited exactly once."""
        guard = self._make_guard()
        service = self._make_simple_service(guard)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="ok"))

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
            )

        self.assertEqual(result.text, "ok")
        mock_client.ainvoke.assert_awaited_once()
        guard.check_before_dispatch.assert_awaited_once()

    async def test_tc009_fallback_ladder_guard_awaited_once_per_tier_not_per_retry(
        self,
    ):
        """TC-009: primary fails (retried, exhausted) then a fallback tier
        succeeds -- guard.check_before_dispatch is awaited exactly twice
        (once per attempted tier), never once per retry attempt, and each
        call's LLMBudgetCheck carries that tier's own resolved identity."""
        guard = self._make_guard()
        service = self._make_fallback_service(guard)
        _, _, fake_get_client = self._fallback_clients()
        service._client_factory.get_or_create_client = Mock(side_effect=fake_get_client)

        with patch("agentmap.services.llm_service.asyncio.sleep", new=AsyncMock()):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="openai",
                model="gpt-4o-mini",
            )

        self.assertEqual(result.text, "fallback response")
        self.assertEqual(guard.check_before_dispatch.await_count, 2)
        checks = [c.args[0] for c in guard.check_before_dispatch.await_args_list]
        self.assertEqual(checks[0].resolved_provider, "openai")
        self.assertEqual(checks[0].attempt_kind, "primary")
        self.assertEqual(checks[1].resolved_provider, "anthropic")
        self.assertEqual(checks[1].resolved_model, "claude-haiku")
        self.assertEqual(checks[1].attempt_kind, "fallback")

    async def test_tc007b_pre_dispatch_log_line_precedes_guard_await(self):
        """TC-007b (Codex-added observability case): a debug-level log
        naming resolved_provider/resolved_model/attempt_kind is emitted at
        the check site immediately before check_before_dispatch is awaited,
        for both the primary and the fallback tier."""
        events = []

        async def _record_guard_call(check):
            events.append(("guard", check.attempt_kind))

        guard = self._make_guard()
        guard.check_before_dispatch = AsyncMock(side_effect=_record_guard_call)
        service = self._make_fallback_service(guard)
        _, _, fake_get_client = self._fallback_clients()
        service._client_factory.get_or_create_client = Mock(side_effect=fake_get_client)
        service._logger.debug = Mock(
            side_effect=lambda msg, *a, **kw: events.append(("log", msg))
        )

        with patch("agentmap.services.llm_service.asyncio.sleep", new=AsyncMock()):
            await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="openai",
                model="gpt-4o-mini",
            )

        guard_events = [
            (i, kind) for i, (etype, kind) in enumerate(events) if etype == "guard"
        ]
        self.assertEqual([kind for _, kind in guard_events], ["primary", "fallback"])
        for index, attempt_kind in guard_events:
            self.assertGreater(
                index,
                0,
                "a log event must precede every guard event",
            )
            preceding_type, preceding_msg = events[index - 1]
            self.assertEqual(preceding_type, "log")
            self.assertIn(
                "openai" if attempt_kind == "primary" else "anthropic", preceding_msg
            )
            self.assertIn(attempt_kind, preceding_msg)

    # -- REQ-F-004 / AC-6: post-completion observation, error-isolated --

    async def test_tc010_success_observe_receipt_awaited_once_with_response(self):
        """TC-010: on a successful direct call, observe_receipt is awaited
        exactly once with the actual returned LLMResponse."""
        guard = self._make_guard()
        service = self._make_simple_service(guard)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="ok"))

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
            )

        guard.observe_receipt.assert_awaited_once_with(result)

    async def test_tc011_observe_receipt_raises_swallowed_call_succeeds_warns(
        self,
    ):
        """TC-011: observe_receipt raising does not fail the call -- the
        caller still receives the LLMResponse -- and a warning is logged
        (the documented NFR-F-003 deviation from the uniform
        try/except Exception: pass telemetry pattern)."""
        guard = self._make_guard()
        guard.observe_receipt = AsyncMock(side_effect=RuntimeError("ledger down"))
        service = self._make_simple_service(guard)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="ok"))

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
            )

        self.assertEqual(result.text, "ok")
        guard.observe_receipt.assert_awaited_once()
        warning_calls = [c for c in service._logger.calls if c[0] == "warning"]
        self.assertTrue(
            warning_calls, "observe_receipt failure must be logged at warning level"
        )

    async def test_tc010b_fallback_success_observes_winning_fallback_receipt_once(
        self,
    ):
        """TC-010b: a call that recovers on its fallback tier produces
        exactly one observe_receipt call, carrying the fallback tier's
        identity -- not the failed primary's, and not one call per tier."""
        guard = self._make_guard()
        service = self._make_fallback_service(guard)
        _, _, fake_get_client = self._fallback_clients()
        service._client_factory.get_or_create_client = Mock(side_effect=fake_get_client)

        with patch("agentmap.services.llm_service.asyncio.sleep", new=AsyncMock()):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="openai",
                model="gpt-4o-mini",
            )

        self.assertEqual(result.resolved_provider, "anthropic")
        self.assertEqual(guard.observe_receipt.await_count, 1)
        observed = guard.observe_receipt.await_args_list[0].args[0]
        self.assertEqual(observed.resolved_provider, "anthropic")
        self.assertEqual(observed.resolved_model, "claude-haiku")
        self.assertEqual(guard.check_before_dispatch.await_count, 2)

    async def test_tc012_terminal_failure_observe_receipt_not_called(self):
        """TC-012: when the call fails terminally (no fallback configured,
        non-retryable provider error), observe_receipt is never awaited --
        there is no receipt to observe."""
        guard = self._make_guard()
        service = self._make_simple_service(guard)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(side_effect=RuntimeError("Invalid api_key"))

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            with self.assertRaises(LLMResolvedCallError):
                await service.call_llm_async(
                    messages=[{"role": "user", "content": "hi"}],
                    provider="anthropic",
                )

        guard.observe_receipt.assert_not_awaited()

    # -- AC-19: fallback-tier guard payload accepted None fields --------

    async def test_tc030_fallback_tier_payload_accepted_none_fields(self):
        """TC-030: on the fallback tier's LLMBudgetCheck, attempt_kind ==
        "fallback" and max_output_tokens / max_possible_output_cost are
        None (accepted v1 limitation), while resolved_provider /
        resolved_model reflect the fallback tier's own identity."""
        guard = self._make_guard()
        service = self._make_fallback_service(guard)
        _, _, fake_get_client = self._fallback_clients()
        service._client_factory.get_or_create_client = Mock(side_effect=fake_get_client)

        with patch("agentmap.services.llm_service.asyncio.sleep", new=AsyncMock()):
            await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="openai",
                model="gpt-4o-mini",
            )

        fallback_check = guard.check_before_dispatch.await_args_list[1].args[0]
        self.assertIsInstance(fallback_check, LLMBudgetCheck)
        self.assertEqual(fallback_check.attempt_kind, "fallback")
        self.assertIsNone(fallback_check.max_output_tokens)
        self.assertIsNone(fallback_check.max_possible_output_cost)
        self.assertEqual(fallback_check.resolved_provider, "anthropic")
        self.assertEqual(fallback_check.resolved_model, "claude-haiku")

    # -- Fail-closed on a FALLBACK tier (T-E05-F06-008 rework -- code ------
    # -- review Finding 1: a fallback-tier guard refusal must stop the -----
    # -- ladder and propagate, not be absorbed as an ordinary tier failure -

    async def test_tc033_fallback_tier_guard_refusal_stops_ladder_and_propagates(
        self,
    ):
        """TC-033: the primary tier's guard check passes and its provider
        call fails (triggering the fallback ladder); the FALLBACK tier's own
        guard check then raises. The fallback provider client must never be
        invoked, and the guard's raw exception must reach the caller of
        call_llm_async unchanged -- not be logged and absorbed as an
        ordinary tier failure with the ladder continuing (there is only one
        fallback tier here, but the defect this guards against is the
        ladder continuing past a refusal at all, not just exhausting)."""
        guard = self._make_guard()

        async def _refuse_on_fallback(check):
            if check.attempt_kind == "fallback":
                raise RuntimeError("fallback tier over budget")
            return None

        guard.check_before_dispatch = AsyncMock(side_effect=_refuse_on_fallback)
        service = self._make_fallback_service(guard)
        _, fallback_client, fake_get_client = self._fallback_clients()
        service._client_factory.get_or_create_client = Mock(side_effect=fake_get_client)

        with patch("agentmap.services.llm_service.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(RuntimeError) as ctx:
                await service.call_llm_async(
                    messages=[{"role": "user", "content": "hi"}],
                    provider="openai",
                    model="gpt-4o-mini",
                )

        # The guard's raw exception reaches the caller unchanged -- not
        # wrapped in LLMResolvedCallError (which is what a buggy
        # implementation that treats the refusal as an ordinary tier
        # failure and exhausts the ladder would raise instead).
        self.assertEqual(str(ctx.exception), "fallback tier over budget")
        self.assertNotIsInstance(ctx.exception, LLMResolvedCallError)

        # The fallback client was never invoked -- the guard refusal
        # blocked dispatch before any network call on this tier.
        fallback_client.ainvoke.assert_not_called() if fallback_client.ainvoke else None
        fallback_client.invoke.assert_not_called()

        # Guard awaited exactly once per attempted tier: primary (passes),
        # then fallback (refuses) -- the refusal does not trigger a second
        # fallback attempt or re-check.
        self.assertEqual(guard.check_before_dispatch.await_count, 2)
        checks = [c.args[0] for c in guard.check_before_dispatch.await_args_list]
        self.assertEqual(checks[0].attempt_kind, "primary")
        self.assertEqual(checks[1].attempt_kind, "fallback")

    async def test_no_guard_registered_byte_identical_pre_f06_behavior(self):
        """Regression: with no budget_guard registered, no guard-related code
        path executes -- a plain successful call behaves exactly as before
        F06 (no AttributeError, no unexpected awaits, normal LLMResponse)."""
        service = self._make_simple_service(None)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="ok"))

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
            )

        self.assertEqual(result.text, "ok")

    async def test_routing_path_untyped_guard_exception_propagates_unchanged(
        self,
    ):
        """Regression: a guard's untyped exception raised while dispatching
        through the ROUTING path (``routing_context=...``) must propagate to
        the caller unchanged too -- not be swallowed by
        ``_call_llm_async_with_routing``'s own broad except-Exception net and
        silently retried against a different ``fallback_provider``."""
        guard = self._make_guard()
        guard.check_before_dispatch = AsyncMock(side_effect=RuntimeError("boom"))

        mock_routing_service = Mock()
        mock_decision = Mock()
        mock_decision.provider = "anthropic"
        mock_decision.model = "claude-sonnet"
        mock_decision.complexity = "low"
        mock_decision.confidence = 0.5
        mock_decision.max_tokens = None
        mock_decision.cache_hit = False
        mock_decision.fallback_used = False
        mock_routing_service.route_request.return_value = mock_decision

        service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=Mock(
                supports_prompt_caching=Mock(return_value=False)
            ),
            budget_guard=guard,
        )
        service._provider_utils.get_available_providers = Mock(
            return_value=["anthropic"]
        )

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="never"))
        mock_client.invoke = Mock()

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            with self.assertRaises(RuntimeError):
                await service.call_llm_async(
                    messages=[{"role": "user", "content": "hi"}],
                    routing_context={
                        "routing_enabled": True,
                        "fallback_provider": "openai",
                    },
                )

        mock_client.ainvoke.assert_not_called()
        mock_client.invoke.assert_not_called()

    @patch("opentelemetry.trace.get_current_span")
    async def test_telemetry_enabled_untyped_guard_exception_not_double_dispatched(
        self, mock_get_span
    ):
        """Regression: with telemetry enabled, an untyped guard exception must
        not be mistaken for a telemetry-infrastructure failure by
        ``_call_llm_async_with_telemetry``'s "retry without instrumentation"
        branch -- that would re-check the guard (and re-attempt dispatch) a
        second time for what should be a single, final refusal."""
        mock_span = MagicMock()
        mock_span.is_recording.return_value = True
        mock_get_span.return_value = mock_span
        telemetry = MagicMock(name="telemetry_service")

        guard = self._make_guard()
        guard.check_before_dispatch = AsyncMock(side_effect=RuntimeError("boom"))
        service = self._make_simple_service(guard, telemetry_service=telemetry)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="never"))
        mock_client.invoke = Mock()

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            with self.assertRaises(RuntimeError):
                await service.call_llm_async(
                    messages=[{"role": "user", "content": "hi"}],
                    provider="anthropic",
                )

        self.assertEqual(guard.check_before_dispatch.await_count, 1)
        mock_client.ainvoke.assert_not_called()
        mock_client.invoke.assert_not_called()

    # -- T-E05-F06-008 round-4 UAT Finding 2: telemetry/log leakage -----

    @patch("opentelemetry.trace.get_current_span")
    async def test_span_exception_does_not_leak_guard_message(self, mock_get_span):
        """A budget-guard refusal's span-exception recording must not carry
        the host guard's raw exception text (which may contain tenant ids,
        remaining budget, spend caps) -- only a class-name-only marker.

        Regression for the round-4 UAT finding: pre-fix, ``_record_span_
        exception_safe`` was called with the raw ``BudgetGuardRefusal``
        wrapper (caught by the telemetry wrapper's blanket ``except
        Exception`` before ``_dispatch_call_llm_async`` unwraps it), whose
        message and ``__cause__`` chain both carried the guard's own text.
        """
        sentinel = "tenant=acme-42 remaining_budget=$3.10 spend_cap=$100.00"
        mock_span = MagicMock()
        mock_span.is_recording.return_value = True
        mock_get_span.return_value = mock_span
        telemetry = MagicMock(name="telemetry_service")

        guard = self._make_guard()
        guard.check_before_dispatch = AsyncMock(side_effect=RuntimeError(sentinel))
        service = self._make_simple_service(guard, telemetry_service=telemetry)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="never"))
        mock_client.invoke = Mock()

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            with self.assertRaises(RuntimeError) as ctx:
                await service.call_llm_async(
                    messages=[{"role": "user", "content": "hi"}],
                    provider="anthropic",
                )

        # The caller of call_llm_async still gets the real, unredacted
        # guard exception -- only telemetry recording is sanitized.
        self.assertEqual(str(ctx.exception), sentinel)

        telemetry.record_exception.assert_called_once()
        _recorded_span, recorded_exc = telemetry.record_exception.call_args[0]
        self.assertNotIn(sentinel, str(recorded_exc))
        self.assertIsNone(
            recorded_exc.__cause__,
            "a __cause__ chain here would still leak the guard's message "
            "through OTEL's chained traceback formatting even with a "
            "sanitized top-level message (the actual round-4 UAT gap)",
        )
        self.assertIn("RuntimeError", str(recorded_exc))

    async def test_observe_receipt_failure_log_does_not_leak_message(self):
        """T-E05-F06-008 round-4 UAT Finding 2: the ``observe_receipt``
        warning log must not echo the host guard's raw exception message --
        only its class name. Regression for TC-011's sibling scenario."""
        sentinel = "tenant=acme-42 remaining_budget=$3.10 spend_cap=$100.00"
        guard = self._make_guard()
        guard.observe_receipt = AsyncMock(side_effect=RuntimeError(sentinel))
        service = self._make_simple_service(guard)

        mock_client = Mock()
        mock_client.ainvoke = AsyncMock(return_value=Mock(content="ok"))

        with patch.object(
            service._client_factory, "get_or_create_client", return_value=mock_client
        ):
            result = await service.call_llm_async(
                messages=[{"role": "user", "content": "hi"}],
                provider="anthropic",
            )

        self.assertEqual(result.text, "ok")
        guard.observe_receipt.assert_awaited_once()
        warning_calls = [c for c in service._logger.calls if c[0] == "warning"]
        self.assertTrue(warning_calls, "observe_receipt failure must be logged")
        for _level, message, _args, _kwargs in warning_calls:
            self.assertNotIn(sentinel, message)
        self.assertTrue(
            any("RuntimeError" in message for _l, message, _a, _k in warning_calls),
            "the warning should still name the exception class for diagnosability",
        )
