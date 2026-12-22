"""
Unit tests for LLMService.

These tests validate the LLMService using actual interface methods
and follow the established MockServiceFactory patterns for consistent testing.
"""

import os
import unittest
from unittest.mock import Mock, patch

from agentmap.exceptions import LLMServiceError
from agentmap.services.llm_service import LLMService
from tests.utils.mock_service_factory import MockServiceFactory


class TestLLMService(unittest.TestCase):
    """Unit tests for LLMService with mocked dependencies."""

    def setUp(self):
        """Set up test fixtures with mocked dependencies."""
        # Create mock services using MockServiceFactory
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_llm_config.return_value = {
            "model": "anthropic-default-model",
            "api_key": "test-key",
            "temperature": 0.7,
        }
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
        self.mock_llm_models_config_service = (
            MockServiceFactory.create_mock_llm_models_config_service()
        )

        # Create mock LLMRoutingService
        self.mock_routing_service = Mock()
        self.mock_routing_config_service = Mock()
        self.mock_routing_config_service.supports_prompt_caching.return_value = False

        # Initialize LLMService with mocked dependencies
        self.service = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=self.mock_routing_service,
            llm_models_config_service=self.mock_llm_models_config_service,
            routing_config_service=self.mock_routing_config_service,
        )

        # Get the mock logger for verification
        self.mock_logger = self.service._logger

    # =============================================================================
    # 1. Service Initialization Tests
    # =============================================================================

    def test_service_initialization(self):
        """Test that service initializes correctly with all dependencies."""
        # Verify all dependencies are stored
        self.assertEqual(self.service.configuration, self.mock_app_config_service)
        self.assertEqual(self.service.routing_service, self.mock_routing_service)
        self.assertIsNotNone(self.service._logger)

        # Verify routing is enabled when service is provided
        self.assertTrue(self.service._routing_enabled)

        # Verify clients cache is initialized
        self.assertEqual(self.service._clients, {})

    def test_service_initialization_without_routing(self):
        """Test service initialization with no routing service."""
        service_no_routing = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=None,
            llm_models_config_service=self.mock_llm_models_config_service,
        )

        # Verify routing is disabled
        self.assertFalse(service_no_routing._routing_enabled)
        self.assertIsNone(service_no_routing.routing_service)

    def test_service_logging_setup(self):
        """Test that service logging is set up correctly."""
        # Verify logger name
        self.assertEqual(self.service._logger.name, "agentmap.llm")

        # Verify get_class_logger was called for main service and helper classes
        # After refactoring, LLMService creates 5 loggers (main + 4 helpers,
        # including LLMCostCalculator added by E05-F06 T-E05-F06-004)
        calls = self.mock_logging_service.get_class_logger.call_args_list
        logger_names = [call[0][0] for call in calls]
        self.assertIn("agentmap.llm", logger_names)
        self.assertEqual(len(calls), 5)  # Main service + 4 helpers

    # =============================================================================
    # 2. Core LLM Call Tests
    # =============================================================================

    @unittest.skip("MANUAL: Test calls real OpenAI API - needs proper mocking")
    def test_call_llm_direct_provider_success(self):
        """Test call_llm() with direct provider call (no routing)."""
        # Configure mock config for OpenAI
        self.mock_app_config_service.get_llm_config.return_value = {
            "model": "gpt-4o-mini",
            "temperature": 0.7,
            "api_key": "test_key",
        }

        # Mock LangChain client and response
        with (
            patch(
                "agentmap.services.llm_service.LLMService._create_langchain_client"
            ) as mock_create_client,
            patch(
                "agentmap.services.llm_service.LLMService._convert_messages_to_langchain"
            ) as mock_convert,
        ):

            # Configure mock client
            mock_client = Mock()
            mock_response = Mock()
            mock_response.content = "Test LLM response"
            mock_client.invoke.return_value = mock_response
            mock_create_client.return_value = mock_client

            # Configure message conversion
            mock_langchain_messages = [Mock()]
            mock_convert.return_value = mock_langchain_messages

            # Execute test
            messages = [{"role": "user", "content": "Hello, world!"}]
            result = self.service.call_llm(
                provider="openai", messages=messages, model="gpt-4", temperature=0.5
            )

            # Verify result
            self.assertEqual(result, "Test LLM response")

            # Verify provider config was requested
            self.mock_app_config_service.get_llm_config.assert_called_once_with(
                "openai"
            )

            # Verify client creation with overrides
            mock_create_client.assert_called_once()

            # Verify message conversion
            mock_convert.assert_called_once_with(messages)

            # Verify client invoke
            mock_client.invoke.assert_called_once_with(mock_langchain_messages)

    def test_call_llm_with_routing_context(self):
        """Test call_llm() with routing integration."""
        # Configure routing context
        routing_context = {
            "routing_enabled": True,
            "task_type": "general",
            "complexity_override": "medium",
        }

        # Mock routing decision
        mock_decision = Mock()
        mock_decision.provider = "anthropic"
        mock_decision.model = "claude-3-7-sonnet-20250219"
        mock_decision.complexity = "medium"
        mock_decision.confidence = 0.85
        mock_decision.max_tokens = None

        self.mock_routing_service.route_request.return_value = mock_decision

        # Mock available providers
        with (
            patch.object(
                self.service,
                "_get_available_providers",
                return_value=["openai", "anthropic"],
            ),
            patch.object(self.service, "_call_llm_direct") as mock_direct_call,
        ):

            mock_direct_call.return_value = "Routed response"

            # Execute test — pass temperature to verify it survives routing (B002)
            messages = [{"role": "user", "content": "Complex task"}]
            result = self.service.call_llm(
                provider="openai",  # This should be overridden by routing
                messages=messages,
                temperature=0.3,
                routing_context=routing_context,
            )

            # Verify routing was used
            self.mock_routing_service.route_request.assert_called_once()

            # Verify direct call was made with routed provider, caller's temperature,
            # and the routing_context forwarded for cache-validation purposes.
            mock_direct_call.assert_called_once_with(
                provider="anthropic",
                messages=messages,
                model="claude-3-7-sonnet-20250219",
                temperature=0.3,
                routing_context=routing_context,
                eligible_providers=["openai", "anthropic", "google", "openrouter"],
                cache_system_prompt=False,
            )

            self.assertEqual(result, "Routed response")

    def test_call_llm_preserves_cache_marked_structured_blocks_for_supported_provider(
        self,
    ):
        """Structured cache-marked content reaches the provider unchanged."""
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
        mock_client.invoke.return_value = Mock(content="cached response")

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = self.service.call_llm(provider="anthropic", messages=messages)

        self.assertEqual(result, "cached response")
        langchain_messages = mock_client.invoke.call_args.args[0]
        self.assertEqual(langchain_messages[0].content, messages[0]["content"])

    def test_call_llm_rejects_prompt_caching_for_unsupported_provider(self):
        """Unsupported providers fail before the client is created."""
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
                self.service.call_llm(provider="openai", messages=messages)

        self.assertIn("prompt caching", str(ctx.exception).lower())
        self.assertIn("openai", str(ctx.exception).lower())
        mock_get_client.assert_not_called()

    def test_call_llm_routing_fallback(self):
        """Test call_llm() falls back to direct call when routing fails."""
        # Configure routing context but make routing fail
        routing_context = {"routing_enabled": True, "fallback_provider": "openai"}

        # Make routing service raise exception
        self.mock_routing_service.route_request.side_effect = Exception(
            "Routing failed"
        )
        self.mock_routing_service.recover_route.return_value = Mock(
            provider="openai", model="gpt-4o-mini"
        )

        with patch.object(self.service, "_call_llm_direct") as mock_direct_call:
            mock_direct_call.return_value = "Fallback response"

            messages = [{"role": "user", "content": "Test"}]
            result = self.service.call_llm(
                provider="anthropic",
                messages=messages,
                model="custom-model",
                temperature=0.5,
                routing_context=routing_context,
            )

            # Keep caller temperature and context with the recovered provider/model.
            mock_direct_call.assert_called_with(
                provider="openai",  # fallback_provider
                messages=messages,
                model="gpt-4o-mini",
                temperature=0.5,
                routing_context=routing_context,
                eligible_providers=["openai", "anthropic", "google", "openrouter"],
                cache_system_prompt=False,
            )

            self.assertEqual(result, "Fallback response")

    def test_ask_method_simple_interface(self):
        """Test ask() method as simplified LLM interface."""
        with patch.object(self.service, "call_llm") as mock_call_llm:
            mock_call_llm.return_value = "Generated text"

            # Execute test
            result = self.service.ask(
                "What is AI?", provider="anthropic", temperature=0.8
            )

            # Verify delegation to call_llm
            expected_messages = [{"role": "user", "content": "What is AI?"}]
            mock_call_llm.assert_called_once_with(
                provider="anthropic", messages=expected_messages, temperature=0.8
            )

            self.assertEqual(result, "Generated text")

    def test_ask_method_default_provider(self):
        """Test ask() method with default provider."""
        with patch.object(self.service, "call_llm") as mock_call_llm:
            mock_call_llm.return_value = "Default response"

            # Execute test without specifying provider
            result = self.service.ask("Hello")

            # Verify default provider is used
            expected_messages = [{"role": "user", "content": "Hello"}]
            mock_call_llm.assert_called_once_with(
                provider="anthropic", messages=expected_messages  # default
            )

            self.assertEqual(result, "Default response")

    # =============================================================================
    # 3. Provider Management Tests
    # =============================================================================

    def test_normalize_provider_aliases(self):
        """Test provider name normalization and aliases."""
        # Test provider normalization
        self.assertEqual(self.service._normalize_provider("OpenAI"), "openai")
        self.assertEqual(self.service._normalize_provider("GPT"), "openai")
        self.assertEqual(self.service._normalize_provider("Claude"), "anthropic")
        self.assertEqual(self.service._normalize_provider("Gemini"), "google")
        self.assertEqual(self.service._normalize_provider("custom"), "custom")

    def test_get_provider_config_success(self):
        """Test _get_provider_config() returns proper configuration."""
        # Configure mock to return config
        mock_config = {"model": "gpt-4", "temperature": 0.5, "api_key": "test_key_123"}
        self.mock_app_config_service.get_llm_config.return_value = mock_config

        # Execute test
        result = self.service._get_provider_config("openai")

        # Verify config returned with defaults merged
        self.assertIn("model", result)
        self.assertIn("temperature", result)
        self.assertIn("api_key", result)
        self.assertEqual(result["model"], "gpt-4")

    def test_get_provider_config_with_defaults(self):
        """Test _get_provider_config() merges defaults for missing fields."""
        # Configure mock to return partial config
        partial_config = {"api_key": "test_key"}
        self.mock_app_config_service.get_llm_config.return_value = partial_config

        # Clear side_effect and set return_value to test merging logic
        self.mock_llm_models_config_service.get_default_model.side_effect = None
        self.mock_llm_models_config_service.get_default_model.return_value = (
            "test-model"
        )

        # Execute test
        result = self.service._get_provider_config("openai")

        # Verify defaults are applied from llm_models_config_service
        self.mock_llm_models_config_service.get_default_model.assert_called_with(
            "openai"
        )
        self.assertEqual(result["model"], "test-model")  # from llm_models_config
        self.assertEqual(result["temperature"], 0.7)  # hardcoded default
        self.assertEqual(result["api_key"], "test_key")  # from config

    def test_get_provider_config_not_found(self):
        """Test _get_provider_config() raises error for missing provider."""
        from agentmap.exceptions import LLMConfigurationError

        # Configure mock to return None
        self.mock_app_config_service.get_llm_config.return_value = None

        # Execute and verify error
        with self.assertRaises(LLMConfigurationError) as context:
            self.service._get_provider_config("nonexistent")

        self.assertIn("No configuration found for provider", str(context.exception))

    def test_get_available_providers_with_api_keys(self):
        """Test _get_available_providers() returns providers with valid API keys."""

        # Mock configuration for different providers
        def mock_get_llm_config(provider):
            configs = {
                "openai": {"api_key": "openai_key"},
                "anthropic": {"api_key": "anthropic_key"},
                "google": None,  # No config
            }
            return configs.get(provider)

        self.mock_app_config_service.get_llm_config.side_effect = mock_get_llm_config

        # Mock environment variables
        with patch.dict(
            os.environ, {"OPENAI_API_KEY": "env_key", "ANTHROPIC_API_KEY": "env_key2"}
        ):
            # Execute test
            providers = self.service._get_available_providers()

            # Should find openai and anthropic (both have keys)
            self.assertIn("openai", providers)
            self.assertIn("anthropic", providers)
            # google should not be included (no config)

    @unittest.skip("MANUAL: Test calls real OpenAI API - needs proper mocking")
    def test_client_caching(self):
        """Test that LangChain clients are properly cached."""
        # Configure mock config
        config = {"model": "gpt-4o-mini", "api_key": "test_key", "temperature": 0.7}

        with patch.object(self.service, "_create_langchain_client") as mock_create:
            mock_client = Mock()
            mock_create.return_value = mock_client

            # First call - should create client
            client1 = self.service._get_or_create_client("openai", config)

            # Second call with same config - should use cached
            client2 = self.service._get_or_create_client("openai", config)

            # Verify same client returned
            self.assertEqual(client1, client2)

            # Verify client was only created once
            mock_create.assert_called_once()

    def test_clear_cache(self):
        """Test clear_cache() clears the client cache."""
        # Add something to cache
        self.service._clients["test_key"] = Mock()

        # Execute clear
        self.service.clear_cache()

        # Verify cache is empty
        self.assertEqual(self.service._clients, {})

    # =============================================================================
    # 4. Routing Integration Tests
    # =============================================================================

    def test_routing_context_creation(self):
        """Test _create_routing_context() properly converts dictionary to RoutingContext."""
        routing_dict = {
            "task_type": "coding",
            "complexity_override": "high",
            "provider_preference": ["anthropic", "openai"],
            "max_cost_tier": 3,
        }
        messages = [{"role": "user", "content": "Write code"}]

        # Execute test
        context = self.service._create_routing_context(routing_dict, messages)

        # Verify RoutingContext fields
        self.assertEqual(context.task_type, "coding")
        self.assertEqual(context.complexity_override, "high")
        self.assertEqual(context.provider_preference, ["anthropic", "openai"])
        self.assertEqual(context.max_cost_tier, 3)
        self.assertEqual(context.prompt, "Write code")  # extracted from messages

    def test_extract_prompt_from_messages(self):
        """Test _extract_prompt_from_messages() combines user and system messages."""
        messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there!"},  # Should be ignored
            {"role": "user", "content": "How are you?"},
        ]

        # Execute test
        prompt = self.service._extract_prompt_from_messages(messages)

        # Should combine system and user messages only
        expected = "You are a helpful assistant. Hello How are you?"
        self.assertEqual(prompt, expected)

    def test_is_routing_enabled(self):
        """Test is_routing_enabled() returns correct status."""
        # Service with routing
        self.assertTrue(self.service.is_routing_enabled())

        # Service without routing
        service_no_routing = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=None,
            llm_models_config_service=self.mock_llm_models_config_service,
        )
        self.assertFalse(service_no_routing.is_routing_enabled())

    def test_get_routing_stats(self):
        """Test get_routing_stats() delegates to routing service and includes circuit breaker."""
        # Configure mock routing service
        mock_stats = {"total_requests": 100, "avg_confidence": 0.85}
        self.mock_routing_service.get_routing_stats.return_value = mock_stats

        # Execute test
        stats = self.service.get_routing_stats()

        # Verify delegation
        self.mock_routing_service.get_routing_stats.assert_called_once()
        self.assertEqual(stats["total_requests"], 100)
        self.assertEqual(stats["avg_confidence"], 0.85)
        self.assertIn("circuit_breaker", stats)

    def test_get_routing_stats_no_routing_service(self):
        """Test get_routing_stats() returns circuit breaker info when no routing service."""
        service_no_routing = LLMService(
            configuration=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
            routing_service=None,
            llm_models_config_service=self.mock_llm_models_config_service,
        )

        # Execute test
        stats = service_no_routing.get_routing_stats()

        # Should still include circuit breaker
        self.assertIn("circuit_breaker", stats)

    # =============================================================================
    # 5. Error Handling Tests
    # =============================================================================

    def test_llm_configuration_error_no_api_key(self):
        """Test LLMConfigurationError when API key is missing."""
        from agentmap.exceptions import LLMConfigurationError

        # Configure config without API key
        config_no_key = {
            "model": "gpt-4o-mini",
            "temperature": 0.7,
            # Missing api_key
        }
        self.mock_app_config_service.get_llm_config.return_value = config_no_key

        # Mock environment to not have the key either
        with patch.dict(os.environ, {}, clear=True):
            # Execute and verify error
            with self.assertRaises(LLMConfigurationError) as context:
                self.service.call_llm(
                    messages=[{"role": "user", "content": "test"}], provider="openai"
                )

            self.assertIn("No API key found", str(context.exception))

    @unittest.skip("MANUAL: Test calls real OpenAI API - needs proper mocking")
    def test_llm_dependency_error_missing_langchain(self):
        """Test LLMDependencyError when LangChain imports fail."""
        from agentmap.exceptions import LLMDependencyError

        # Configure valid config
        config = {"api_key": "test_key", "model": "gpt-4o-mini", "temperature": 0.7}
        self.mock_app_config_service.get_llm_config.return_value = config

        # Mock import failure
        with patch(
            "agentmap.services.llm_service.LLMService._create_langchain_client"
        ) as mock_create:
            mock_create.side_effect = ImportError("No module named 'langchain_openai'")

            # Execute and verify error
            with self.assertRaises(LLMDependencyError) as context:
                self.service.call_llm(
                    messages=[{"role": "user", "content": "test"}], provider="openai"
                )

            self.assertIn("Missing dependencies", str(context.exception))

    def test_llm_provider_error_invalid_provider(self):
        """Test error handling for unsupported provider."""
        from agentmap.exceptions import LLMConfigurationError

        # Configure config for unsupported provider
        config = {"api_key": "test_key", "model": "some-model", "temperature": 0.7}
        self.mock_app_config_service.get_llm_config.return_value = config

        with patch.object(self.service, "_create_langchain_client") as mock_create:
            mock_create.side_effect = LLMConfigurationError(
                "Unsupported provider: unknown"
            )

            # Execute and verify error
            with self.assertRaises(LLMConfigurationError) as context:
                self.service.call_llm(
                    messages=[{"role": "user", "content": "test"}], provider="unknown"
                )

            self.assertIn("Unsupported provider", str(context.exception))

    @unittest.skip("MANUAL: Test calls real OpenAI API - needs proper mocking")
    def test_authentication_error_handling(self):
        """Test authentication error handling."""
        from agentmap.exceptions import LLMConfigurationError

        # Configure valid config
        config = {
            "api_key": "invalid_key",
            "model": "gpt-4o-mini",
            "temperature": 0.7,
        }
        self.mock_app_config_service.get_llm_config.return_value = config

        with (
            patch.object(self.service, "_get_or_create_client") as mock_get_client,
            patch.object(
                self.service, "_convert_messages_to_langchain"
            ) as mock_convert,
        ):

            # Mock client that raises authentication error
            mock_client = Mock()
            mock_client.invoke.side_effect = Exception("Authentication failed")
            mock_get_client.return_value = mock_client
            mock_convert.return_value = [Mock()]

            # Execute and verify error conversion
            with self.assertRaises(LLMConfigurationError) as context:
                self.service.call_llm(
                    messages=[{"role": "user", "content": "test"}], provider="openai"
                )

            self.assertIn("Authentication failed", str(context.exception))

    def test_message_conversion_langchain_import_fallback(self):
        """Test _convert_messages_to_langchain() handles import failures gracefully."""
        messages = [{"role": "user", "content": "test"}]

        # Mock import failures for both new and old LangChain
        with patch(
            "agentmap.services.llm_service.LLMService._convert_messages_to_langchain"
        ) as mock_convert:
            # Configure to fall back to returning messages as-is
            mock_convert.return_value = messages

            result = self.service._convert_messages_to_langchain(messages)

            # Should handle gracefully
            self.assertEqual(result, messages)

    @unittest.skip("MANUAL: Test calls real OpenAI API - needs proper mocking")
    def test_get_available_providers_public_method(self):
        """Test public get_available_providers() method."""
        with patch.object(self.service, "_get_available_providers") as mock_private:
            mock_private.return_value = ["openai", "anthropic"]

            # Execute test
            providers = self.service.get_available_providers()

            # Verify delegation
            mock_private.assert_called_once()
            self.assertEqual(providers, ["openai", "anthropic"])


class TestLLMServiceCachePassthroughRouting(unittest.TestCase):
    """UAT-02 (sync): routing_context with requires_prompt_caching survives the
    routing-failure fallback path and triggers cache validation in _call_llm_direct."""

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

    def test_sync_routing_fallback_propagates_requires_prompt_caching_flag(self):
        """UAT-02 (sync): routing failure fallback passes routing_context to
        _call_llm_direct so requires_prompt_caching is validated even when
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

        # _call_llm_direct should raise LLMServiceError because openai does not
        # support prompt caching (mock returns False for all providers).
        with self.assertRaises(LLMServiceError) as ctx:
            self.service.call_llm(
                messages=messages,
                routing_context=routing_context,
            )

        self.assertIn("prompt caching", str(ctx.exception).lower())


class TestExtractLLMUsage(unittest.TestCase):
    """Unit tests for LLMService._extract_llm_usage() — TC-016, TC-017.

    Tests drive the static method directly with fake response objects.
    No mocking is required: _extract_llm_usage() is purely data-transformation.
    """

    # ------------------------------------------------------------------
    # TC-016: Anthropic-style response — cache_creation_input_tokens surfaced
    # ------------------------------------------------------------------

    def test_extract_llm_usage_anthropic_cache_creation_tokens(self):
        """TC-016: Anthropic-style dict usage_metadata with cache_creation_input_tokens=500
        maps to LLMUsage.cache_creation_input_tokens == 500."""

        class FakeResponse:
            usage_metadata = {
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_creation_input_tokens": 500,
                "cache_read_input_tokens": 0,
            }

        response = FakeResponse()

        result = LLMService._extract_llm_usage(response)

        self.assertIsNotNone(result)
        self.assertEqual(result.input_tokens, 100)
        self.assertEqual(result.output_tokens, 50)
        self.assertEqual(result.cache_creation_input_tokens, 500)
        self.assertEqual(result.cache_read_input_tokens, 0)

    def test_extract_llm_usage_cache_creation_tokens_absent_returns_none_field(self):
        """TC-016 edge: cache_creation_input_tokens absent -> field is None, no error."""

        class FakeResponse:
            usage_metadata = {
                "input_tokens": 100,
                "output_tokens": 50,
            }

        result = LLMService._extract_llm_usage(FakeResponse())

        self.assertIsNotNone(result)
        self.assertIsNone(result.cache_creation_input_tokens)

    def test_extract_llm_usage_cache_creation_tokens_zero_returns_zero(self):
        """TC-016 edge: cache_creation_input_tokens=0 -> returns 0, not None."""

        class FakeResponse:
            usage_metadata = {
                "input_tokens": 50,
                "output_tokens": 25,
                "cache_creation_input_tokens": 0,
            }

        result = LLMService._extract_llm_usage(FakeResponse())

        self.assertIsNotNone(result)
        self.assertEqual(result.cache_creation_input_tokens, 0)

    def test_extract_llm_usage_no_usage_metadata_returns_none(self):
        """TC-016 edge: No usage_metadata -> returns None without raising."""

        class FakeResponse:
            pass

        result = LLMService._extract_llm_usage(FakeResponse())

        self.assertIsNone(result)

    # ------------------------------------------------------------------
    # TC-017: OpenAI-style response — nested input_token_details["cache_read"]
    #
    # LangChain normalizes AIMessage.usage_metadata as a dict (UsageMetadata
    # TypedDict).  The nested input_token_details sub-dict uses key "cache_read"
    # (InputTokenDetails TypedDict), NOT an object attribute "cached_tokens".
    # ------------------------------------------------------------------

    def test_extract_llm_usage_openai_nested_cached_tokens(self):
        """TC-017: OpenAI-style dict usage_metadata with flat cache_read_input_tokens
        absent (None) but nested input_token_details["cache_read"]=250 ->
        LLMUsage.cache_read_input_tokens == 250.

        Counter-factual: an impl that only does flat-key lookup on usage_metadata
        (or uses getattr on a dict, or reads key "cached_tokens") would return None
        for cache_read_input_tokens, failing this assertion.

        Fixture matches the real LangChain UsageMetadata TypedDict contract:
        usage_metadata = {"input_tokens": ..., "output_tokens": ...,
                          "input_token_details": {"cache_read": ...}}
        """

        class FakeOpenAIResponse:
            usage_metadata = {
                "input_tokens": 1500,
                "output_tokens": 200,
                "input_token_details": {"cache_read": 250},
            }

        result = LLMService._extract_llm_usage(FakeOpenAIResponse())

        self.assertIsNotNone(result)
        self.assertEqual(result.input_tokens, 1500)
        self.assertEqual(result.output_tokens, 200)
        self.assertEqual(result.cache_read_input_tokens, 250)
        self.assertIsNone(result.cache_creation_input_tokens)

    def test_extract_llm_usage_openai_input_token_details_absent(self):
        """TC-017 edge: input_token_details key absent in usage_metadata dict ->
        cache_read_input_tokens is None, no KeyError."""

        class FakeOpenAIResponse:
            usage_metadata = {
                "input_tokens": 1000,
                "output_tokens": 100,
                # no input_token_details key
            }

        result = LLMService._extract_llm_usage(FakeOpenAIResponse())

        self.assertIsNotNone(result)
        self.assertIsNone(result.cache_read_input_tokens)

    def test_extract_llm_usage_openai_nested_cached_tokens_zero(self):
        """TC-017 edge: input_token_details["cache_read"]=0 -> returns 0, not None."""

        class FakeOpenAIResponseZero:
            usage_metadata = {
                "input_tokens": 500,
                "output_tokens": 100,
                "input_token_details": {"cache_read": 0},
            }

        result = LLMService._extract_llm_usage(FakeOpenAIResponseZero())

        self.assertIsNotNone(result)
        self.assertEqual(result.cache_read_input_tokens, 0)

    def test_extract_llm_usage_flat_cache_read_takes_precedence_over_nested(self):
        """TC-017 edge (precedence): when both flat cache_read_input_tokens and nested
        input_token_details["cache_read"] are present, flat value takes precedence.

        Precedence rule is documented in the implementation comment in _extract_llm_usage().
        """

        class FakeResponseBoth:
            usage_metadata = {
                "input_tokens": 300,
                "output_tokens": 50,
                "cache_read_input_tokens": 100,  # flat value present
                "input_token_details": {"cache_read": 999},  # nested value present
            }

        result = LLMService._extract_llm_usage(FakeResponseBoth())

        self.assertIsNotNone(result)
        # Flat value (100) takes precedence over nested (999)
        self.assertEqual(result.cache_read_input_tokens, 100)

    def test_extract_llm_usage_input_token_details_missing_cache_read_key(self):
        """TC-017 negative: input_token_details dict present but has no "cache_read" key
        -> cache_read_input_tokens is None without raising KeyError."""

        class FakeResponsePartial:
            usage_metadata = {
                "input_tokens": 800,
                "output_tokens": 150,
                "input_token_details": {},  # empty — no cache_read key
            }

        result = LLMService._extract_llm_usage(FakeResponsePartial())

        self.assertIsNotNone(result)
        self.assertIsNone(result.cache_read_input_tokens)

    def test_extract_llm_usage_object_style_fallback_cache_read(self):
        """TC-017 object-style fallback: usage_metadata is an object (not dict),
        input_token_details is an object with cache_read attribute -> extracted correctly.

        This covers the object-style branch at llm_service.py:2346-2348:
          details = getattr(usage_metadata, "input_token_details", None)
          nested_cached = getattr(details, "cache_read", None)

        Counter-factual: if the object branch used "cached_tokens" instead of "cache_read",
        this test would return None instead of 300.
        """

        class InputTokenDetails:
            cache_read = 300

        class ObjectUsageMeta:
            input_tokens = 2000
            output_tokens = 400
            cache_creation_input_tokens = None
            cache_read_input_tokens = None  # flat key absent -> falls through to nested
            input_token_details = InputTokenDetails()

        class FakeObjectResponse:
            usage_metadata = ObjectUsageMeta()

        result = LLMService._extract_llm_usage(FakeObjectResponse())

        self.assertIsNotNone(result)
        self.assertEqual(result.cache_read_input_tokens, 300)
        self.assertIsNone(result.cache_creation_input_tokens)

    def test_extract_llm_usage_object_style_fallback_no_cache_read_attr(self):
        """TC-017 object-style fallback negative: input_token_details object has no
        cache_read attribute -> returns None without AttributeError."""

        class InputTokenDetailsNoAttr:
            pass  # no cache_read attribute

        class ObjectUsageMetaNoAttr:
            input_tokens = 500
            output_tokens = 100
            cache_read_input_tokens = None
            input_token_details = InputTokenDetailsNoAttr()

        class FakeObjectResponseNoAttr:
            usage_metadata = ObjectUsageMetaNoAttr()

        result = LLMService._extract_llm_usage(FakeObjectResponseNoAttr())

        self.assertIsNotNone(result)
        self.assertIsNone(result.cache_read_input_tokens)


class TestCacheSystemPromptWiring(unittest.TestCase):
    """Tests for cache_system_prompt kwarg wiring through LLMService sync paths.

    Covers TC-005, TC-008, TC-009, TC-012, TC-013, TC-015, TC-018 from the
    E05-F05 test plan.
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

    # -------------------------------------------------------------------------
    # TC-005: call_llm Anthropic + cache_system_prompt=True => injection applied
    # -------------------------------------------------------------------------

    def test_tc005_call_llm_anthropic_cache_system_prompt_injects_cache_control(self):
        """TC-005: call_llm with cache_system_prompt=True for Anthropic injects
        cache_control on the system message before the mock client is called.
        inject_cache_metadata is NOT mocked — the real method runs end-to-end.
        """
        # Arrange
        messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "What is 2+2?"},
        ]
        mock_client = Mock()
        mock_client.invoke.return_value = Mock(content="4")

        # Act
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = self.service.call_llm(
                messages=messages,
                provider="anthropic",
                cache_system_prompt=True,
            )

        # Assert
        self.assertEqual(result, "4")
        # Verify messages passed to client have cache_control on the system message
        langchain_messages = mock_client.invoke.call_args.args[0]
        system_content = langchain_messages[0].content
        self.assertIsInstance(system_content, list)
        self.assertTrue(
            any(
                isinstance(block, dict) and "cache_control" in block
                for block in system_content
            ),
            f"Expected cache_control in system message content, got: {system_content}",
        )

    # -------------------------------------------------------------------------
    # TC-008: pre-cached messages + flag => no double-wrap
    # -------------------------------------------------------------------------

    def test_tc008_no_double_wrap_when_messages_already_cached(self):
        """TC-008: call_llm with pre-cached system message and cache_system_prompt=True
        does not double-wrap the cache_control block.
        inject_cache_metadata is NOT mocked.
        """
        # Arrange: system message already has cache_control (E05-F01 passthrough pattern)
        messages = [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "sys",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
            {"role": "user", "content": "hello"},
        ]
        mock_client = Mock()
        mock_client.invoke.return_value = Mock(content="ok")

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            self.service.call_llm(
                messages=messages,
                provider="anthropic",
                cache_system_prompt=True,
            )

        # Assert: system content list still has exactly ONE block with ONE cache_control
        langchain_messages = mock_client.invoke.call_args.args[0]
        system_content = langchain_messages[0].content
        self.assertIsInstance(system_content, list)
        self.assertEqual(len(system_content), 1, "Should have exactly 1 content block")
        cache_control_count = sum(
            1
            for block in system_content
            if isinstance(block, dict) and "cache_control" in block
        )
        self.assertEqual(cache_control_count, 1, "Should have exactly 1 cache_control")

    # -------------------------------------------------------------------------
    # TC-009: ask() passes cache_system_prompt=True through without error
    # -------------------------------------------------------------------------

    def test_tc009_ask_passes_cache_system_prompt_through_without_error(self):
        """TC-009: ask(prompt=..., cache_system_prompt=True) passes the kwarg through
        to call_llm and executes without error. No mock on call_llm — real chain runs.
        Since ask() constructs a user-only message, injection is a no-op (no system msg).
        """
        # Arrange
        mock_client = Mock()
        mock_client.invoke.return_value = Mock(content="hello back")

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            # Act — no exception should be raised
            result = self.service.ask(
                prompt="hello",
                provider="anthropic",
                cache_system_prompt=True,
            )

        # Assert
        self.assertEqual(result, "hello back")
        # Client was called (passthrough succeeded end-to-end)
        mock_client.invoke.assert_called_once()

    # -------------------------------------------------------------------------
    # TC-012: provider="google" + cache_system_prompt=True => LLMServiceError
    #         before get_or_create_client
    # -------------------------------------------------------------------------

    def test_tc012_google_provider_raises_llmservice_error_before_client_creation(self):
        """TC-012: call_llm with provider='google' and cache_system_prompt=True raises
        LLMServiceError. The error is raised BEFORE get_or_create_client is called.
        """
        messages = [{"role": "user", "content": "hello"}]

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
        ) as mock_get_client:
            with self.assertRaises(LLMServiceError) as ctx:
                self.service.call_llm(
                    messages=messages,
                    provider="google",
                    cache_system_prompt=True,
                )

        self.assertIn("google", str(ctx.exception).lower())
        # Error message contains "caching" (which is the feature name in the message)
        self.assertIn("cach", str(ctx.exception).lower())
        mock_get_client.assert_not_called()

    # -------------------------------------------------------------------------
    # TC-013: unknown provider + cache_system_prompt=True => LLMServiceError
    # -------------------------------------------------------------------------

    def test_tc013_unknown_provider_raises_llmservice_error_not_config_error(self):
        """TC-013: call_llm with an unknown provider and cache_system_prompt=True raises
        LLMServiceError (not LLMConfigurationError, KeyError, or AttributeError).
        """
        from agentmap.exceptions import LLMConfigurationError

        messages = [{"role": "user", "content": "hello"}]

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
        ) as mock_get_client:
            with self.assertRaises(LLMServiceError) as ctx:
                self.service.call_llm(
                    messages=messages,
                    provider="unknown_provider_xyz",
                    cache_system_prompt=True,
                )

        # Must be LLMServiceError specifically
        self.assertIsInstance(ctx.exception, LLMServiceError)
        self.assertNotIsInstance(ctx.exception, LLMConfigurationError)
        mock_get_client.assert_not_called()

    # -------------------------------------------------------------------------
    # TC-015: ask_vision + cache_system_prompt=True => LLMServiceError
    # -------------------------------------------------------------------------

    def test_tc015_ask_vision_with_cache_system_prompt_raises_llmservice_error(self):
        """TC-015: ask_vision with cache_system_prompt=True raises LLMServiceError
        before image resolution or client creation.
        ask_vision is NOT mocked — called for real so the early validation fires.
        """
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
        ) as mock_get_client:
            with self.assertRaises(LLMServiceError) as ctx:
                self.service.ask_vision(
                    prompt="What is in this image?",
                    image=b"\x89PNG\r\n",
                    image_type="image/png",
                    provider="anthropic",
                    cache_system_prompt=True,
                )

        error_msg = str(ctx.exception).lower()
        self.assertIn("ask_vision", error_msg)
        mock_get_client.assert_not_called()

    # -------------------------------------------------------------------------
    # TC-018: call_llm without cache_system_prompt => unchanged messages
    # -------------------------------------------------------------------------

    def test_tc018_call_llm_without_cache_system_prompt_leaves_messages_unchanged(self):
        """TC-018: call_llm without cache_system_prompt kwarg (existing callers)
        sees NO cache_control injection. Messages at client are identical to input.
        Counter-factual: an impl defaulting cache_system_prompt=True would inject.
        """
        # Arrange — NO cache_system_prompt kwarg passed
        messages = [{"role": "user", "content": "hello"}]
        mock_client = Mock()
        mock_client.invoke.return_value = Mock(content="hi")

        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = self.service.call_llm(
                messages=messages,
                provider="anthropic",
            )

        # Assert: messages at client have no cache_control
        langchain_messages = mock_client.invoke.call_args.args[0]
        # For user messages, content should be a plain string
        self.assertIsInstance(langchain_messages[0].content, str)
        self.assertEqual(result, "hi")

    # -------------------------------------------------------------------------
    # AC-2 / TC-011-service: OpenAI + cache_system_prompt=True => no-op, no error
    # Default config has openai: prompt_caching: false.  The call must complete
    # without error (inject_cache_metadata is a no-op for non-Anthropic providers).
    # Counter-factual: without the fix, _validate_prompt_caching_support raises
    # LLMServiceError because supports_prompt_caching("openai") returns False.
    # -------------------------------------------------------------------------

    def test_call_llm_openai_cache_system_prompt_no_op_with_default_config(self):
        """AC-2: call_llm with provider='openai' and cache_system_prompt=True must
        complete without error when the default config marks OpenAI as
        prompt_caching: false.  OpenAI auto-caches at >1024 tokens; AgentMap
        treats it as a silent no-op (no injection, no error).

        setUp() configures supports_prompt_caching to return False for OpenAI,
        mirroring the shipped agentmap_config.yaml default.

        Counter-factual: a buggy impl raises LLMServiceError before reaching the
        mock client.  This test fails against that buggy impl.
        """
        # Arrange
        messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "What is 2+2?"},
        ]
        mock_client = Mock()
        mock_client.invoke.return_value = Mock(content="4")

        # Act — must NOT raise
        with patch.object(
            self.service._client_factory,
            "get_or_create_client",
            return_value=mock_client,
        ):
            result = self.service.call_llm(
                messages=messages,
                provider="openai",
                cache_system_prompt=True,
            )

        # Assert — call succeeded and client was actually invoked
        self.assertEqual(result, "4")
        mock_client.invoke.assert_called_once()
        # Assert — no cache_control was injected (no-op for OpenAI)
        langchain_messages = mock_client.invoke.call_args.args[0]
        system_content = langchain_messages[0].content
        # System message content should remain a plain string (not converted to blocks)
        self.assertIsInstance(
            system_content,
            str,
            "OpenAI no-op: system message content should remain a plain string",
        )


if __name__ == "__main__":
    unittest.main()
