"""
LLM Service for centralized LLM calling in AgentMap.

Provides a unified interface for calling different LLM providers while
handling configuration, error handling, provider abstraction, tiered fallback,
and resilience (retry with backoff + circuit breaker).
"""

import asyncio
import base64
import copy
import math
import mimetypes
import random
import re
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterator,
    Dict,
    List,
    NoReturn,
    Optional,
    Tuple,
    Union,
)
from uuid import uuid4

from agentmap.exceptions import (
    AttemptLifecycleRefusal,
    LLMConfigurationError,
    LLMDependencyError,
    LLMProviderError,
    LLMResolvedCallError,
    LLMServiceError,
    LLMTimeoutError,
)
from agentmap.models.llm_attempt import (
    LLMAttemptDescription,
    LLMAttemptOutcome,
    LLMResponseEvidence,
)
from agentmap.models.llm_batch import (
    LLMBatchHandle,
    LLMBatchResult,
    LLMBatchStatus,
    LLMBatchSubmitRequest,
)
from agentmap.models.llm_cost import LLMBudgetCheck, LLMCostBreakdown
from agentmap.models.llm_execution import (
    LLMExecutionError,
    LLMFanoutResult,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMUsage,
)
from agentmap.services.config import AppConfigService
from agentmap.services.config.llm_models_config_service import LLMModelsConfigService
from agentmap.services.config.llm_routing_config_service import LLMRoutingConfigService
from agentmap.services.features_registry_service import FeaturesRegistryService
from agentmap.services.llm._budget_guard_refusal import (
    BudgetGuardRefusal,
    consume_budget_guard_refusal_context,
    is_budget_guard_refusal,
    mark_as_budget_guard_refusal,
    mark_budget_guard_refusal_context,
    telemetry_safe_marker,
)
from agentmap.services.llm.attempt_lifecycle import (
    attempt_lifecycle as _attempt_lifecycle,
)
from agentmap.services.llm.attempt_lifecycle import (
    compose_attempt_lifecycles,
)
from agentmap.services.llm.attempt_lifecycle import (
    file_attempt_logger as _file_attempt_logger,
)
from agentmap.services.llm.attempt_lifecycle import (
    get_async_client,
    provider_error_response_datetime,
    run_governed_invocation,
)
from agentmap.services.llm.batch_lifecycle import reject_batch_lifecycle_options
from agentmap.services.llm.cost_calculator import LLMCostCalculator
from agentmap.services.llm.governed_accounting import (
    governed_rates,
    invoke_accounted_attempt,
)
from agentmap.services.llm.usage_presence import parse_non_negative_decimal
from agentmap.services.llm.governed_stream import GovernedStreamAttempt, open_attempts
from agentmap.services.llm.invocation_lease import (
    dispatch_plain_sync_call,
    invoke_provider_async,
)
from agentmap.services.llm.provider_options import (
    build_native_stream_params,
    normalize_tool_choice,
)
from agentmap.services.llm.response_observer import observe_successful_receipt
from agentmap.services.llm.stream_lifecycle import (
    close_async_stream_preserving_primary,
    create_llm_stream_async,
    isolated_llm_stream,
)
from agentmap.services.llm.stream_seam import stream_provider
from agentmap.services.llm.telemetry_lifecycle import (
    call_with_telemetry,
    call_with_telemetry_async,
    close_span_preserving_primary,
)
from agentmap.services.llm.tool_call_extraction import (
    extract_provider_metadata,
    extract_tool_calls,
    normalize_response_content,
)
from agentmap.services.llm_attempt_file_logger import LLMAttemptFileLogger
from agentmap.services.llm_batch_errors import (
    LLMBatchCancelNotSupportedError,
    LLMBatchExpiredError,
    LLMBatchNotReadyError,
    LLMBatchUnsupportedProviderError,
)
from agentmap.services.llm_batch_repository import BatchHandleRepository
from agentmap.services.llm_client_factory import LLMClientFactory
from agentmap.services.llm_error_utils import (
    _sanitize_error_message,
    classify_llm_error,
    extract_provider_error_message,
    extract_provider_http_status,
    is_retryable,
)
from agentmap.services.llm_fallback_handler import LLMFallbackHandler
from agentmap.services.llm_message_service import LLMMessageService
from agentmap.services.llm_provider_utils import LLMProviderUtils
from agentmap.services.logging_service import LoggingService
from agentmap.services.protocols.service_protocols import (
    LLMAttemptLifecycleProtocol,
    LLMBudgetGuardProtocol,
)
from agentmap.services.routing.circuit_breaker import CircuitBreaker
from agentmap.services.routing.model_selector import filter_excluded_providers
from agentmap.services.routing.routing_service import LLMRoutingService
from agentmap.services.routing.types import RoutingContext
from agentmap.services.telemetry.constants import (
    GEN_AI_PROMPT_CONTENT,
    GEN_AI_PROVIDER_REQUEST_ID,
    GEN_AI_REQUEST_MAX_TOKENS,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_RESPONSE_CONTENT,
    GEN_AI_RESPONSE_MODEL,
    GEN_AI_SYSTEM,
    GEN_AI_SYSTEM_FINGERPRINT,
    GEN_AI_USAGE_COST,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    LLM_CALL_SPAN,
    METRIC_DIM_BATCH_STATUS,
    METRIC_DIM_ERROR_TYPE,
    METRIC_DIM_MODEL,
    METRIC_DIM_PROVIDER,
    METRIC_DIM_TIER,
    METRIC_LLM_BATCH_CANCEL_COUNT,
    METRIC_LLM_BATCH_POLL_COUNT,
    METRIC_LLM_BATCH_RESULTS_FETCHED_COUNT,
    METRIC_LLM_BATCH_SUBMITTED_COUNT,
    METRIC_LLM_CIRCUIT_BREAKER,
    METRIC_LLM_DURATION,
    METRIC_LLM_ERRORS,
    METRIC_LLM_FALLBACK,
    METRIC_LLM_ROUTING_CACHE_HIT,
    METRIC_LLM_TOKENS_INPUT,
    METRIC_LLM_TOKENS_OUTPUT,
    METRIC_LLM_TTFT,
    ROUTING_CACHE_HIT,
    ROUTING_CIRCUIT_BREAKER_STATE,
    ROUTING_COMPLEXITY,
    ROUTING_CONFIDENCE,
    ROUTING_FALLBACK_TIER,
    ROUTING_MODEL,
    ROUTING_PROVIDER,
)

_SAFE_NON_TEXT_BLOCK_TYPES = frozenset(
    {
        "audio",
        "document",
        "function_call",
        "function_response",
        "image",
        "redacted_thinking",
        "text",
        "thinking",
        "tool_result",
        "tool_use",
        "video",
    }
)

# Keys that ``call_llm_async`` accepts as explicit parameters.  If any of these
# appear in ``LLMRequest.request_options`` they would collide with the explicit
# keyword arguments in ``_execute_fan_out_item``, causing a TypeError at runtime.
_RESERVED_KEYS: frozenset[str] = frozenset(
    {
        "messages",
        "provider",
        "model",
        "temperature",
        "routing_context",
        "cache_system_prompt",
        "attempt_lifecycle",
    }
)


def _metadata_string(metadata: Mapping[str, Any], key: str) -> Optional[str]:
    """Read a string-valued field from provider-supplied response metadata."""
    value = metadata.get(key)
    return value if isinstance(value, str) else None


# NOTE: the budget-guard refusal marker (``BudgetGuardRefusal``) lives in
# ``agentmap.services.llm._budget_guard_refusal`` rather than here, so that
# the async fallback ladder (``services/llm/fallback_ladder.py``, composed
# into ``LLMFallbackHandler``) can import and re-raise it ahead of its own
# per-tier ``except Exception`` without creating a circular import (this
# module imports ``LLMFallbackHandler`` below). See that module's docstring
# for the full rationale.


class LLMService:
    """
    Centralized service for making LLM calls across different providers.

    Handles provider abstraction, configuration loading, error handling,
    and tiered fallback strategies while maintaining a simple interface for callers.
    """

    def __init__(
        self,
        configuration: AppConfigService,
        logging_service: LoggingService,
        routing_service: LLMRoutingService,
        llm_models_config_service: LLMModelsConfigService,
        features_registry_service: Optional[FeaturesRegistryService] = None,
        routing_config_service: Optional[LLMRoutingConfigService] = None,
        telemetry_service: Optional[Any] = None,
        batch_adapter: Optional[Any] = None,
        batch_adapters: Optional[Dict[str, Any]] = None,
        batch_repo: Optional[BatchHandleRepository] = None,
        budget_guard: Optional[LLMBudgetGuardProtocol] = None,
        attempt_lifecycle: Optional[LLMAttemptLifecycleProtocol] = None,
    ):
        """
        Initialize the LLM service.

        Args:
            configuration: Application configuration service
            logging_service: Logging service
            routing_service: LLM routing service
            llm_models_config_service: LLM models configuration service
            features_registry_service: Optional features registry service
            routing_config_service: Optional routing configuration service
            telemetry_service: Optional telemetry service for span management.
                When None, all telemetry helpers silently no-op.
            budget_guard: Optional host-registered ``LLMBudgetGuardProtocol``
                (E05-F06 REQ-F-003/REQ-F-004). This is the single
                registration path (Decision 4) -- there is no competing
                per-call ``budget_guard=`` kwarg. When ``None`` (default),
                no guard-related code path executes and async dispatch
                behavior is byte-identical to the pre-F06 path.
        """
        self.configuration = configuration
        self._logger = logging_service.get_class_logger("agentmap.llm")
        self.routing_service = routing_service
        self.llm_models_config = llm_models_config_service
        self.features_registry = features_registry_service
        self.routing_config = routing_config_service
        self._telemetry_service = telemetry_service
        self._capture_llm_prompts: bool = False
        self._capture_llm_responses: bool = False
        # E05-F06 REQ-F-003/REQ-F-004: opt-in pre-dispatch budget refusal and
        # post-completion receipt observation. None => no guard-related code
        # path executes (NFR-F-002/AC pre-F06 byte-identical behavior).
        self._budget_guard: Optional[LLMBudgetGuardProtocol] = budget_guard
        self._attempt_lifecycle = attempt_lifecycle

        # Initialize helper components
        self._client_factory = LLMClientFactory(logging_service)
        self._provider_utils = LLMProviderUtils(
            configuration, llm_models_config_service, logging_service
        )
        # Use lambda so the fallback handler always dispatches through the
        # current binding of _invoke_with_resilience_async (important for
        # tests that patch the method after construction). attempt_kind is
        # pinned to "fallback" here -- every tier the fallback handler drives
        # re-enters this seam, which is what gives the budget guard per-tier
        # coverage "for free" (Decision 3). Governed calls additionally carry
        # each fallback tier's own configured output limit. Ungoverned budget
        # guards retain their existing None limit on fallback tiers.
        self._fallback_handler = LLMFallbackHandler(
            logging_service,
            routing_config_service,
            features_registry_service,
            invoke_fn=self._invoke_with_resilience,
            invoke_async_fn=lambda client, msgs, provider, model, **limits: (
                self._invoke_with_resilience_async(
                    client,
                    msgs,
                    provider,
                    model,
                    attempt_kind="fallback",
                    **limits,
                )
            ),
        )
        self._message_utils = LLMMessageService()

        # Deterministic per-call cost (E05-F06 REQ-F-001/REQ-F-002): never
        # estimated, never read from a provider response.
        self._cost_calculator = LLMCostCalculator(
            configuration.get_llm_pricing_config(), logging_service
        )

        # Resilience: retry + circuit breaker
        self._resilience_config = configuration.get_llm_resilience_config()
        cb_cfg = self._resilience_config.get("circuit_breaker", {})
        self._circuit_breaker = CircuitBreaker(
            failures_threshold=cb_cfg.get("failure_threshold", 5),
            reset_seconds=cb_cfg.get("reset_timeout", 60),
        )

        # Track whether routing is enabled
        self._routing_enabled = routing_service is not None

        # Metrics instruments (created once, reused per call) -- ADR-E02F07-003
        self._metric_duration = None
        self._metric_tokens_input = None
        self._metric_tokens_output = None
        self._metric_errors = None
        self._metric_cache_hit = None
        self._metric_circuit_breaker = None
        self._metric_fallback = None
        self._metric_batch_submitted = None
        self._metric_batch_poll = None
        self._metric_batch_results_fetched = None
        self._metric_batch_cancel = None
        self._metric_ttft = None  # E06-F03: streaming time-to-first-token histogram
        if telemetry_service is not None:
            try:
                self._metric_duration = telemetry_service.create_histogram(
                    METRIC_LLM_DURATION,
                    unit="s",
                    description="LLM call duration",
                )
                self._metric_ttft = telemetry_service.create_histogram(
                    METRIC_LLM_TTFT,
                    unit="s",
                    description="LLM streaming time-to-first-token",
                )
                self._metric_tokens_input = telemetry_service.create_counter(
                    METRIC_LLM_TOKENS_INPUT,
                    unit="token",
                    description="LLM input tokens",
                )
                self._metric_tokens_output = telemetry_service.create_counter(
                    METRIC_LLM_TOKENS_OUTPUT,
                    unit="token",
                    description="LLM output tokens",
                )
                self._metric_errors = telemetry_service.create_counter(
                    METRIC_LLM_ERRORS,
                    unit="1",
                    description="LLM call errors",
                )
                self._metric_cache_hit = telemetry_service.create_counter(
                    METRIC_LLM_ROUTING_CACHE_HIT,
                    unit="1",
                    description="Routing cache hits",
                )
                self._metric_circuit_breaker = telemetry_service.create_up_down_counter(
                    METRIC_LLM_CIRCUIT_BREAKER,
                    unit="1",
                    description="Open circuit breakers",
                )
                self._metric_fallback = telemetry_service.create_counter(
                    METRIC_LLM_FALLBACK,
                    unit="1",
                    description="Fallback activations",
                )
                self._metric_batch_submitted = telemetry_service.create_counter(
                    METRIC_LLM_BATCH_SUBMITTED_COUNT,
                    unit="1",
                    description="Batch submissions",
                )
                self._metric_batch_poll = telemetry_service.create_counter(
                    METRIC_LLM_BATCH_POLL_COUNT,
                    unit="1",
                    description="Batch polls",
                )
                self._metric_batch_results_fetched = telemetry_service.create_counter(
                    METRIC_LLM_BATCH_RESULTS_FETCHED_COUNT,
                    unit="1",
                    description="Batch result fetches",
                )
                self._metric_batch_cancel = telemetry_service.create_counter(
                    METRIC_LLM_BATCH_CANCEL_COUNT,
                    unit="1",
                    description="Batch cancellation requests",
                )
            except Exception:
                pass  # Instrument creation failure silently ignored

        # Batch execution dependencies (E05-F04) — provider→adapter registry.
        # batch_adapters takes precedence; batch_adapter (single) kept for
        # backwards-compat with F03 DI wiring (wraps it as {"anthropic": adapter}).
        if batch_adapters is not None:
            self._batch_adapters: Dict[str, Any] = dict(batch_adapters)
        elif batch_adapter is not None:
            self._batch_adapters = {"anthropic": batch_adapter}
        else:
            self._batch_adapters = {}
        self._batch_repo = batch_repo

    @property
    def _clients(self) -> Dict[str, Any]:
        """Backwards compatibility accessor for client cache."""
        return self._client_factory._clients

    def _normalize_provider(self, provider: str) -> str:
        """Backwards compatibility wrapper for normalize_provider."""
        return self._provider_utils.normalize_provider(provider)

    def _get_provider_config(self, provider: str) -> Dict[str, Any]:
        """Backwards compatibility wrapper for get_provider_config."""
        return self._provider_utils.get_provider_config(provider)

    def _get_available_providers(self) -> List[str]:
        """Backwards compatibility wrapper for get_available_providers."""
        return self._provider_utils.get_available_providers()

    def _create_langchain_client(self, provider: str, config: Dict[str, Any]) -> Any:
        """Backwards compatibility wrapper for create_langchain_client."""
        return self._client_factory._create_langchain_client(provider, config)

    def _get_or_create_client(self, provider: str, config: Dict[str, Any]) -> Any:
        """Backwards compatibility wrapper for get_or_create_client."""
        return self._client_factory.get_or_create_client(provider, config)

    def _convert_messages_to_langchain(self, messages: List[LLMMessage]) -> List[Any]:
        """Backwards compatibility wrapper for convert_messages_to_langchain."""
        return self._message_utils.convert_messages_to_langchain(messages)

    def _extract_prompt_from_messages(self, messages: List[LLMMessage]) -> str:
        """Backwards compatibility wrapper for extract_prompt_from_messages."""
        return self._message_utils.extract_prompt_from_messages(messages)

    def _is_prompt_caching_requested(
        self,
        messages: List[Dict[str, Any]],
        routing_context: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Return True when caller input requests prompt caching."""
        if routing_context and routing_context.get("requires_prompt_caching", False):
            return True
        return LLMMessageService.has_prompt_caching(messages)

    # Providers where cache_system_prompt=True is a documented silent no-op.
    # inject_cache_metadata returns messages unchanged for these providers;
    # the capability check is skipped so callers do not receive a spurious error.
    # E05-F05 spec: "OpenAI auto-caches at >1024 tokens — no injection needed."
    _CACHE_SYSTEM_PROMPT_NOOP_PROVIDERS: frozenset[str] = frozenset({"openai"})

    def _validate_prompt_caching_support(
        self,
        provider: Optional[str],
        messages: List[Dict[str, Any]],
        routing_context: Optional[Dict[str, Any]] = None,
        *,
        execution_path: str,
        cache_system_prompt: bool = False,
    ) -> None:
        """Fail fast when prompt caching is requested on an unsupported path.

        Caching is considered requested when any of these signals are present:
        - ``cache_system_prompt=True`` kwarg (E05-F05 agnostic interface)
        - ``routing_context["requires_prompt_caching"]`` is True (routing path)
        - Any message content block carries a ``cache_control`` key (E05-F01 passthrough)

        For providers in ``_CACHE_SYSTEM_PROMPT_NOOP_PROVIDERS`` (e.g. ``openai``),
        ``cache_system_prompt=True`` is a documented no-op: ``inject_cache_metadata``
        returns messages unchanged and no error is raised.  The capability flag
        ``prompt_caching`` in config controls the E05-F01 passthrough path
        (Anthropic-specific ``cache_control`` syntax) and is not consulted when the
        only caching signal is the agnostic ``cache_system_prompt`` kwarg for a
        known no-op provider.
        """
        if not cache_system_prompt and not self._is_prompt_caching_requested(
            messages, routing_context
        ):
            return

        if execution_path == "ask_vision":
            raise LLMServiceError(
                "Prompt caching is not supported on execution path 'ask_vision'."
            )

        normalized_provider = (
            self._provider_utils.normalize_provider(provider) if provider else None
        )

        # When cache_system_prompt=True is the only caching signal and the provider
        # is a known no-op (e.g. openai), injection is skipped by inject_cache_metadata
        # and no error should be raised.  The capability check is only needed for
        # the E05-F01 passthrough path (embedded cache_control blocks) or routing
        # context signals, both of which require Anthropic-specific syntax.
        if (
            cache_system_prompt
            and normalized_provider in self._CACHE_SYSTEM_PROMPT_NOOP_PROVIDERS
            and not self._is_prompt_caching_requested(messages, routing_context)
        ):
            return

        if (
            normalized_provider is None
            or self.routing_config is None
            or not self.routing_config.supports_prompt_caching(normalized_provider)
        ):
            provider_name = normalized_provider or "unknown"
            raise LLMServiceError(
                "Prompt caching is not supported for provider "
                f"'{provider_name}' on execution path '{execution_path}'."
            )

    def call_llm(
        self,
        messages: List[LLMMessage],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        routing_context: Optional[Dict[str, Any]] = None,
        cache_system_prompt: bool = False,
        **kwargs: Any,
    ) -> str:
        """
        Make an LLM call with standardized interface.

        When routing_context is provided, routing owns all provider and model selection.
        The provider and model parameters are ignored in that case -- use
        routing_context['provider_preference'] / routing_context['fallback_provider'] and
        routing_context['model_override'] instead. Warnings are logged if provider or model
        are passed alongside routing_context.

        Args:
            provider: Provider name ("openai", "anthropic", "google", etc.).
                      Ignored when routing_context is provided.
            messages: List of message dictionaries
            model: Optional model override. Ignored when routing_context is provided.
            temperature: Optional temperature override
            routing_context: Optional routing context for intelligent model selection.
                             When present, routing owns all provider/model decisions.
            cache_system_prompt: When True, inject provider-specific prompt-caching
                                 metadata into system messages (Anthropic only; no-op
                                 for other providers).
            **kwargs: Additional provider-specific parameters

        Returns:
            Response text string

        Raises:
            LLMServiceError: On various error conditions
        """
        return dispatch_plain_sync_call(
            (messages, provider, model, temperature, routing_context),
            cache_system_prompt,
            kwargs,
            (
                self._call_llm_with_telemetry
                if self._telemetry_service is not None
                else None
            ),
            self._call_llm_core,
        )

    async def call_llm_async(
        self,
        messages: List[LLMMessage],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        routing_context: Optional[Dict[str, Any]] = None,
        cache_system_prompt: bool = False,
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        attempt_lifecycle: Optional[LLMAttemptLifecycleProtocol] = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Make an async call, returning resolved identity, text, and usage.

        Routing selects provider/model when ``routing_context`` is set. Optional
        lifecycle hooks are scoped to this invocation.
        """
        kwargs["cache_system_prompt"] = cache_system_prompt
        kwargs["tools"] = tools
        configured_logger = (
            self._attempt_lifecycle
            if isinstance(self._attempt_lifecycle, LLMAttemptFileLogger)
            else None
        )
        host_lifecycle = (
            None if configured_logger is not None else self._attempt_lifecycle
        )
        lifecycle = compose_attempt_lifecycles(attempt_lifecycle, host_lifecycle)
        if attempt_lifecycle is not None and configured_logger is not None:
            lifecycle = compose_attempt_lifecycles(lifecycle, configured_logger)
        logger_token = _file_attempt_logger.set(
            configured_logger if attempt_lifecycle is None else None
        )
        try:
            return await run_governed_invocation(
                lifecycle,
                self._client_factory,
                lambda: self._dispatch_call_llm_async(
                    messages, provider, model, temperature, routing_context, **kwargs
                ),
            )
        finally:
            _file_attempt_logger.reset(logger_token)

    async def _dispatch_call_llm_async(
        self,
        messages: List[LLMMessage],
        provider: Optional[str],
        model: Optional[str],
        temperature: Optional[float],
        routing_context: Optional[Dict[str, Any]],
        **kwargs: Any,
    ) -> LLMResponse:
        """Dispatch to the telemetry or plain core path and unwrap a refusal.

        Extracted from ``call_llm_async`` (NFR-F-006). REQ-F-003 / NFR-F-003:
        the single outermost boundary that unwraps a primary-tier
        budget-guard refusal back to the guard's own exception (typed or
        not) -- covers both the telemetry-wrapped and plain dispatch paths,
        including a telemetry setup failure before dispatch. Once core
        dispatch begins, telemetry failures cannot trigger a second call.
        """
        try:
            if self._telemetry_service is not None:
                return await self._call_llm_async_with_telemetry(
                    messages, provider, model, temperature, routing_context, **kwargs
                )
            return await self._call_llm_async_core(
                messages, provider, model, temperature, routing_context, **kwargs
            )
        except (BudgetGuardRefusal, AttemptLifecycleRefusal) as refusal:
            raise refusal.original

    async def _call_llm_async_with_telemetry(
        self,
        messages: List[LLMMessage],
        provider: Optional[str],
        model: Optional[str],
        temperature: Optional[float],
        routing_context: Optional[Dict[str, Any]],
        **kwargs: Any,
    ) -> LLMResponse:
        """Call the async core with retry-safe telemetry isolation."""
        assert self._telemetry_service is not None

        async def call_core() -> LLMResponse:
            return await self._call_llm_async_core(
                messages, provider, model, temperature, routing_context, **kwargs
            )

        return await call_with_telemetry_async(
            self._telemetry_service,
            LLM_CALL_SPAN,
            self._build_llm_span_initial_attributes(provider, model),
            call_core,
            lambda span, result: self._capture_llm_content(span, messages, result.text),
            self._set_span_status_ok,
            self._record_llm_call_exception_safe,
            self._logger,
            (
                LLMServiceError,
                LLMProviderError,
                LLMConfigurationError,
                LLMDependencyError,
                BudgetGuardRefusal,
                AttemptLifecycleRefusal,
            ),
            call_core,
        )

    def _call_llm_with_telemetry(
        self,
        messages: List[LLMMessage],
        provider: Optional[str],
        model: Optional[str],
        temperature: Optional[float],
        routing_context: Optional[Dict[str, Any]],
        **kwargs: Any,
    ) -> str:
        """Call the sync core with retry-safe telemetry isolation."""
        assert self._telemetry_service is not None

        def call_core() -> str:
            return self._call_llm_core(
                messages, provider, model, temperature, routing_context, **kwargs
            )

        return call_with_telemetry(
            self._telemetry_service,
            LLM_CALL_SPAN,
            self._build_llm_span_initial_attributes(provider, model),
            call_core,
            lambda span, result: self._capture_llm_content(span, messages, result),
            self._set_span_status_ok,
            self._record_llm_call_exception_safe,
            self._logger,
            (
                LLMServiceError,
                LLMProviderError,
                LLMConfigurationError,
                LLMDependencyError,
            ),
            call_core,
        )

    def _call_llm_core(
        self,
        messages: List[LLMMessage],
        provider: Optional[str],
        model: Optional[str],
        temperature: Optional[float],
        routing_context: Optional[Dict[str, Any]],
        **kwargs: Any,
    ) -> str:
        """Execute the actual LLM call logic (routing or direct).

        This is the original ``call_llm()`` body, extracted so that the
        guard-and-dispatch pattern can wrap it with telemetry.
        """
        if routing_context is not None and self.routing_service:
            if model is not None:
                self._logger.warning(
                    "[LLMService] 'model' parameter is ignored when routing_context "
                    "is provided. Use routing_context['model_override'] to force a "
                    "specific model."
                )
            if provider is not None:
                self._logger.warning(
                    "[LLMService] 'provider' parameter is ignored when routing_context "
                    "is provided. Use routing_context['provider_preference'] to "
                    "influence provider selection or "
                    "routing_context['fallback_provider'] to set the fallback."
                )
            return self._call_llm_with_routing(
                messages,
                routing_context,
                temperature=temperature,
                **kwargs,
            )
        if not provider:
            raise LLMServiceError(
                "provider is required when routing_context is not provided."
            )
        return self._call_llm_direct(
            provider,
            messages,
            model,
            temperature,
            **kwargs,
        )

    async def _call_llm_async_core(
        self,
        messages: List[LLMMessage],
        provider: Optional[str],
        model: Optional[str],
        temperature: Optional[float],
        routing_context: Optional[Dict[str, Any]],
        **kwargs: Any,
    ) -> LLMResponse:
        """Single async seam shared by ``call_llm_async`` and the fan-out path.

        Returns a rich ``LLMResponse`` carrying the resolved provider identity
        and usage.  Both public entrypoints delegate here; there is exactly one
        async resilience stack. A ``BudgetGuardRefusal`` raised by the
        routing or direct branch (``_dispatch_async_core``) propagates through
        unchanged -- ``call_llm_async`` is the outermost boundary that unwraps
        it, so it survives the telemetry wrapper's own except-Exception nets
        too (REQ-F-003 / NFR-F-003).
        """
        response = await self._dispatch_async_core(
            messages, provider, model, temperature, routing_context, **kwargs
        )
        await self._observe_receipt(response)
        return response

    async def _dispatch_async_core(
        self,
        messages: List[LLMMessage],
        provider: Optional[str],
        model: Optional[str],
        temperature: Optional[float],
        routing_context: Optional[Dict[str, Any]],
        **kwargs: Any,
    ) -> LLMResponse:
        """Routing-vs-direct branch, split out of ``_call_llm_async_core`` so
        that method's own body stays under the 50-line limit once the
        budget-guard unwrap/observe wiring was added."""
        if routing_context is not None and self.routing_service:
            if model is not None:
                self._logger.warning(
                    "[LLMService] 'model' parameter is ignored when routing_context "
                    "is provided. Use routing_context['model_override'] to force a "
                    "specific model."
                )
            if provider is not None:
                self._logger.warning(
                    "[LLMService] 'provider' parameter is ignored when routing_context "
                    "is provided. Use routing_context['provider_preference'] to "
                    "influence provider selection or "
                    "routing_context['fallback_provider'] to set the fallback."
                )
            return await self._call_llm_async_with_routing(
                messages,
                routing_context,
                temperature=temperature,
                **kwargs,
            )
        if not provider:
            raise LLMServiceError(
                "provider is required when routing_context is not provided."
            )
        return await self._call_llm_async_direct(
            provider,
            messages,
            model,
            temperature,
            **kwargs,
        )

    async def _observe_receipt(self, response: LLMResponse) -> None:
        """Post-completion budget-guard observation (REQ-F-004), fails **open**.

        Deliberately asymmetric vs. ``_check_budget_before_dispatch``
        (NFR-F-003, Decision 5): the provider has already been paid for this
        call, so a buggy guard must not destroy an already-billed result.
        Any exception from ``observe_receipt`` is caught and logged at
        warning level -- a documented deviation from the uniform
        ``try/except Exception: pass`` telemetry pattern used elsewhere
        (see ``_set_current_span_attributes``), not an oversight.

        Single site: both the routing and direct branches of
        ``_call_llm_async_core`` converge here, so a call that recovers on a
        fallback tier produces exactly one observation, carrying the
        winning tier's receipt.
        """
        if self._budget_guard is None:
            return
        try:
            await self._budget_guard.observe_receipt(response)
        except Exception as e:
            # T-E05-F06-008 round-4 UAT: do not echo the host guard's raw
            # exception message into the application log -- it may carry
            # host business/budget data (tenant ids, remaining budget,
            # spend caps). Only the exception's class name is safe to log.
            self._logger.warning(
                f"Budget guard observe_receipt failed ({type(e).__name__}); "
                "result was not affected."
            )

    def _resolve_routed_call(
        self,
        messages: List[LLMMessage],
        routing_context: Dict[str, Any],
        kwargs: Dict[str, Any],
    ) -> Tuple[str, str, List[str]]:
        """Resolve a provider, model, and retry allowlist before dispatch."""
        if not self.routing_service:
            raise LLMServiceError("Routing requested but no routing service available")

        context = self._create_routing_context(routing_context, messages)
        available_providers = self._provider_utils.get_available_providers()
        if not available_providers:
            raise LLMServiceError("No providers configured")
        eligible_providers = filter_excluded_providers(
            available_providers, context.excluded_providers
        )
        if not eligible_providers:
            raise LLMConfigurationError(
                "No eligible providers remain after routing exclusions"
            )

        try:
            decision = self.routing_service.route_request(
                prompt=context.prompt,
                task_type=context.task_type,
                available_providers=available_providers,
                routing_context=context,
            )
        except (LLMServiceError, BudgetGuardRefusal, AttemptLifecycleRefusal):
            raise
        except Exception as error:
            provider, model = self._recover_routed_call(
                self.routing_service, context, eligible_providers, error
            )
            fallback_max_tokens = routing_context.get("max_tokens")
            if fallback_max_tokens is not None:
                kwargs.setdefault("max_tokens", fallback_max_tokens)
            return provider, model, eligible_providers

        self._logger.info(
            f"Routing decision: {decision.provider}:{decision.model} "
            f"(complexity: {decision.complexity}, "
            f"confidence: {decision.confidence:.2f})"
        )
        self._record_routing_attributes(decision)
        self._apply_routed_max_tokens(routing_context, decision.max_tokens, kwargs)
        decision_options = getattr(decision, "options", None)
        if isinstance(decision_options, Mapping) and decision_options:
            kwargs["options"] = copy.deepcopy(dict(decision_options))
        decision_fallbacks = getattr(decision, "fallback_candidates", None)
        if isinstance(decision_fallbacks, list) and decision_fallbacks:
            kwargs["fallback_candidates"] = copy.deepcopy(decision_fallbacks)
        return decision.provider, decision.model, eligible_providers

    def _recover_routed_call(
        self,
        router: LLMRoutingService,
        context: RoutingContext,
        eligible_providers: List[str],
        error: Exception,
    ) -> Tuple[str, str]:
        """Recover using the configured provider or the router's emergency decision."""
        self._logger.error(f"Routing failed: {error}")
        fallback = router.recover_route(eligible_providers, context, str(error))
        self._logger.warning(
            f"Falling back to {fallback.provider} due to routing failure"
        )
        self._record_fallback_metric("routing_fallback")
        return fallback.provider, fallback.model

    def _apply_routed_max_tokens(
        self,
        routing_context: Dict[str, Any],
        decision_max_tokens: Optional[int],
        kwargs: Dict[str, Any],
    ) -> None:
        """Apply the node, caller, activity, and provider token-limit precedence."""
        node_max_tokens = routing_context.get("max_tokens")
        if node_max_tokens is None:
            node_max_tokens = kwargs.pop("max_tokens", None)
        resolved = (
            node_max_tokens if node_max_tokens is not None else decision_max_tokens
        )

        if resolved == 0:
            self._logger.debug("max_tokens=0 resolved to no limit (provider default)")
            kwargs["max_tokens"] = 0  # The direct delegate strips the sentinel.
        elif resolved is not None:
            source = (
                "node context" if node_max_tokens is not None else "activity config"
            )
            self._logger.debug(f"max_tokens={resolved} (source: {source})")
            kwargs["max_tokens"] = resolved
            self._set_current_span_attributes({GEN_AI_REQUEST_MAX_TOKENS: resolved})

    def _call_llm_with_routing(
        self,
        messages: List[LLMMessage],
        routing_context: Dict[str, Any],
        temperature: Optional[float] = None,
        **kwargs: Any,
    ) -> str:
        """Resolve routing before invoking the selected provider."""
        provider, model, eligible_providers = self._resolve_routed_call(
            messages, routing_context, kwargs
        )
        return self._call_llm_direct(
            provider=provider,
            messages=messages,
            model=model,
            temperature=temperature,
            routing_context=routing_context,
            eligible_providers=eligible_providers,
            **kwargs,
        )

    def _call_llm_direct(
        self,
        provider: str,
        messages: List[LLMMessage],
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        routing_context: Optional[Dict[str, Any]] = None,
        *,
        eligible_providers: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> str:
        """
        Make a direct LLM call to a specific provider without routing.

        Uses ``_invoke_with_resilience`` for retry + circuit breaker, then
        falls back through tiered providers if routing config is available.

        Args:
            provider: Provider name ("openai", "anthropic", "google", etc.)
            messages: List of message dictionaries
            model: Optional model override
            temperature: Optional temperature override
            routing_context: Optional routing context forwarded from the routing
                             path so that ``requires_prompt_caching`` flags
                             carried there are honoured even when messages contain
                             no embedded ``cache_control`` blocks.
            **kwargs: Additional provider-specific parameters

        Returns:
            Response text string

        Raises:
            LLMServiceError: On various error conditions
        """
        config: Dict[str, Any] = {}
        original_messages = messages
        single_dispatch = isinstance(self._attempt_lifecycle, LLMAttemptFileLogger)
        options = kwargs.pop("options", None)
        fallback_candidates = kwargs.pop("fallback_candidates", None)
        try:
            # Extract cache_system_prompt before forwarding kwargs to the provider.
            # This must happen before validation so the flag triggers the support check.
            cache_system_prompt: bool = kwargs.pop("cache_system_prompt", False)

            # Normalize provider name
            provider = self._provider_utils.normalize_provider(provider)
            self._validate_prompt_caching_support(
                provider,
                messages,
                routing_context,
                execution_path="call_llm",
                cache_system_prompt=cache_system_prompt,
            )

            # Get provider configuration
            config = self._provider_utils.get_provider_config(provider)

            # Override model, temperature, max_tokens, and options if provided
            max_tokens = kwargs.pop("max_tokens", None)
            if model or temperature is not None or max_tokens is not None or options:
                config = config.copy()
                if model:
                    config["model"] = model
                if temperature is not None:
                    config["temperature"] = temperature
                if max_tokens == 0:
                    # 0 means "no limit" — suppress any provider-level default
                    config.pop("max_tokens", None)
                elif max_tokens is not None:
                    config["max_tokens"] = max_tokens
                if options:
                    config["options"] = copy.deepcopy(options)

            # Get or create LangChain client
            client = self._client_factory.get_or_create_client(
                provider, config, single_dispatch=single_dispatch
            )

            # Inject provider-specific cache metadata (E05-F05).
            # Placed after provider resolution and before LangChain conversion
            # so the correct resolved provider drives injection (Decision 2).
            messages = self._message_utils.inject_cache_metadata(
                messages, provider, cache_system_prompt
            )

            # Convert messages to LangChain format
            langchain_messages = self._message_utils.convert_messages_to_langchain(
                messages
            )

            # Make the call with resilience (retry + circuit breaker)
            current_model = config.get("model", "unknown")
            return self._invoke_with_resilience(
                client, langchain_messages, provider, current_model
            )

        except Exception as e:
            # Classify the error
            typed_error = classify_llm_error(e, provider)

            # Dependency and config errors should NOT trigger fallback
            if isinstance(typed_error, (LLMDependencyError, LLMConfigurationError)):
                raise typed_error

            # For provider errors, try fallback if services available
            if self.features_registry and self.routing_config:
                try:
                    current_model = model or config.get("model", "unknown")
                    fallback_kwargs = dict(kwargs)
                    if fallback_candidates:
                        fallback_kwargs["fallback_candidates"] = fallback_candidates
                    return self._fallback_handler.try_with_fallback(
                        provider,
                        current_model,
                        original_messages,
                        typed_error,
                        self._provider_utils.get_provider_config,
                        lambda fallback_provider, fallback_config: (
                            self._client_factory.get_or_create_client(
                                fallback_provider,
                                fallback_config,
                                single_dispatch=single_dispatch,
                            )
                        ),
                        self._message_utils.convert_messages_to_langchain,
                        eligible_providers=eligible_providers,
                        **fallback_kwargs,
                    )
                except LLMServiceError:
                    # Fallback exhausted, raise original typed error
                    pass

            raise typed_error

    async def _call_llm_async_with_routing(
        self,
        messages: List[LLMMessage],
        routing_context: Dict[str, Any],
        temperature: Optional[float] = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Resolve routing before invoking the selected provider asynchronously."""
        provider, model, eligible_providers = self._resolve_routed_call(
            messages, routing_context, kwargs
        )
        return await self._call_llm_async_direct(
            provider=provider,
            messages=messages,
            model=model,
            temperature=temperature,
            routing_context=routing_context,
            eligible_providers=eligible_providers,
            **kwargs,
        )

    def _resolve_config(
        self,
        provider: str,
        model: Optional[str],
        temperature: Optional[float],
        max_tokens: Optional[int],
        options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Resolve the provider config, applying model/temperature/max_tokens/options.

        Extracted from ``_call_llm_async_direct`` (NFR-F-006). Mirrors the
        equivalent override-merge step of the sync path (``_call_llm_direct``)
        for NFR-F-002 parity.
        """
        config = self._provider_utils.get_provider_config(provider)
        if model or temperature is not None or max_tokens is not None or options:
            config = config.copy()
            if model:
                config["model"] = model
            if temperature is not None:
                config["temperature"] = temperature
            if max_tokens == 0:
                config.pop("max_tokens", None)
            elif max_tokens is not None:
                config["max_tokens"] = max_tokens
            if options:
                config["options"] = copy.deepcopy(options)
        return config

    def _bind_tools_if_present(
        self,
        client: Any,
        tools: Optional[List[Dict[str, Any]]],
        provider: str,
        tool_choice: Any = None,
    ) -> Any:
        """Bind REQ-F-006 tool definitions to a call-local client instance.

        Returns a new bound client when ``tools`` is non-empty, otherwise
        ``client`` unchanged. The bound runnable (``RunnableBinding``) is
        deliberately call-local -- ``get_or_create_client`` returns a cached,
        shared instance, and writing the bound result back into it would leak
        one caller's tool schema into every subsequent call for that
        provider/model (AC-21, Decision 8 in Component Change 8).
        """
        if not tools:
            return client
        bind_tools_fn = getattr(client, "bind_tools", None)
        if not callable(bind_tools_fn):
            raise LLMServiceError(
                f"Provider '{provider}' does not support tool calling: "
                "resolved client exposes no bind_tools() method."
            )
        if tool_choice is not None:
            normalized = normalize_tool_choice(provider, tool_choice)
            return bind_tools_fn(tools, tool_choice=normalized)
        return bind_tools_fn(tools)

    async def _bind_and_invoke_direct(
        self,
        client: Any,
        messages: List[LLMMessage],
        provider: str,
        current_model: str,
        cache_system_prompt: bool,
        tools: Optional[List[Dict[str, Any]]],
        max_output_tokens: Optional[int],
        tool_choice: Any = None,
    ) -> LLMResponse:
        """Bind tools, inject cache metadata, convert, and invoke with resilience.

        Extracted from ``_call_llm_async_direct`` (NFR-F-006). Cache metadata
        injection sits after provider resolution and before LangChain
        conversion so it uses the resolved provider (E05-F05, Decision 2).
        ``max_output_tokens`` lets the primary tier's LLMBudgetCheck carry a
        real configured bound (REQ-F-003 Component Change 8) -- fallback
        tiers stay ``None``, see the ``__init__`` note.
        """
        client = self._bind_tools_if_present(
            client, tools, provider, tool_choice=tool_choice
        )
        messages = self._message_utils.inject_cache_metadata(
            messages, provider, cache_system_prompt
        )
        langchain_messages = self._message_utils.convert_messages_to_langchain(messages)
        return await self._invoke_with_resilience_async(
            client,
            langchain_messages,
            provider,
            current_model,
            max_output_tokens=max_output_tokens,
        )

    def _raise_for_tool_bound_failure(
        self, provider: str, current_model: str, typed_error: Exception
    ) -> NoReturn:
        """Suppress fallback for a failed tool-bound call (REQ-F-008 / Decision 9).

        A fallback tier is a different model that may not accept the same
        tool schema; returning prose from a fallback tier where the caller's
        loop expects a structured tool call is exactly the silent degradation
        Scenario 5 forbids, so tool-bound calls never fall back.
        """
        self._logger.warning(
            f"Tool-bound call to {provider}:{current_model} failed - "
            "fallback suppressed (tool-bound call, fallback suppressed)"
        )
        raise LLMResolvedCallError(
            provider, current_model, typed_error
        ) from typed_error

    async def _handle_direct_call_exception(
        self,
        e: Exception,
        provider: str,
        current_model: str,
        tools: Optional[List[Dict[str, Any]]],
        original_messages: List[LLMMessage],
        **kwargs: Any,
    ) -> LLMResponse:
        """Classify a direct-call failure and dispatch to the fallback ladder.

        Extracted from ``_call_llm_async_direct`` (NFR-F-006). Handles the
        REQ-F-008 tool-bound fallback suppression, non-retryable error
        classification, and delegation to ``_fallback_handler`` when routing
        is configured -- mirrors the exception handling previously inline in
        ``_call_llm_async_direct``'s ``except Exception`` branch verbatim.
        """
        typed_error = classify_llm_error(e, provider)

        if tools:
            self._raise_for_tool_bound_failure(provider, current_model, typed_error)

        if isinstance(typed_error, (LLMDependencyError, LLMConfigurationError)):
            raise LLMResolvedCallError(
                provider, current_model, typed_error
            ) from typed_error

        if self.features_registry and self.routing_config:
            return await self._dispatch_fallback_ladder(
                provider, current_model, original_messages, typed_error, **kwargs
            )

        raise LLMResolvedCallError(
            provider, current_model, typed_error
        ) from typed_error

    async def _get_async_client(self, provider: str, config: Dict[str, Any]) -> Any:
        return await get_async_client(self._client_factory, provider, config)

    async def _dispatch_fallback_ladder(
        self,
        provider: str,
        current_model: str,
        original_messages: List[LLMMessage],
        typed_error: Exception,
        **kwargs: Any,
    ) -> LLMResponse:
        """Delegate to the fallback handler and normalize its error wrapping.

        Extracted from ``_handle_direct_call_exception`` (NFR-F-006).
        """
        try:
            return await self._fallback_handler.try_with_fallback_async(
                provider,
                current_model,
                original_messages,
                typed_error,
                self._provider_utils.get_provider_config,
                self._get_async_client,
                self._message_utils.convert_messages_to_langchain,
                **kwargs,
            )
        except LLMResolvedCallError:
            # Fallback handler already wrapped the error with tier identity.
            raise
        except LLMServiceError as fallback_err:
            # Tier exhaustion without LLMResolvedCallError — wrap with
            # the original provider/model (the last known resolved identity).
            raise LLMResolvedCallError(
                provider, current_model, fallback_err
            ) from fallback_err

    async def _call_llm_async_direct(
        self,
        provider: str,
        messages: List[LLMMessage],
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        routing_context: Optional[Dict[str, Any]] = None,
        *,
        eligible_providers: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Async direct provider invocation with resilience and fallback parity."""
        current_model: str = "unknown"
        original_messages = messages
        # REQ-F-006: declared before try so except can safely check it even
        # if an exception precedes kwargs.pop("tools").
        tools: Optional[List[Dict[str, Any]]] = None
        options = kwargs.pop("options", None)
        fallback_candidates = kwargs.pop("fallback_candidates", None)
        try:
            cache_system_prompt: bool = kwargs.pop("cache_system_prompt", False)
            tools = kwargs.pop("tools", None)
            provider = self._provider_utils.normalize_provider(provider)
            self._validate_prompt_caching_support(
                provider,
                messages,
                routing_context,
                execution_path="call_llm_async",
                cache_system_prompt=cache_system_prompt,
            )
            max_tokens = kwargs.pop("max_tokens", None)
            config = self._resolve_config(
                provider, model, temperature, max_tokens, options=options
            )
            current_model = config.get("model", "unknown")
            client = await self._get_async_client(provider, config)
            return await self._bind_and_invoke_direct(
                client,
                messages,
                provider,
                current_model,
                cache_system_prompt,
                tools,
                config.get("max_tokens"),
                tool_choice=(config.get("options") or {}).get("tool_choice"),
            )
        except LLMResolvedCallError:
            raise  # Already wrapped by the fallback handler — tier identity intact.
        except (BudgetGuardRefusal, AttemptLifecycleRefusal):
            # REQ-F-003/NFR-F-003 policy decision, not a transient failure --
            # propagate unconditionally; call_llm_async unwraps at the top.
            raise
        except Exception as e:
            fallback_kwargs = dict(kwargs)
            if fallback_candidates:
                fallback_kwargs["fallback_candidates"] = fallback_candidates
            return await self._handle_direct_call_exception(
                e,
                provider,
                current_model,
                tools,
                original_messages,
                eligible_providers=eligible_providers,
                **fallback_kwargs,
            )

    def _invoke_with_resilience(
        self,
        client: Any,
        langchain_messages: List[Any],
        provider: str,
        model: str,
    ) -> str:
        """
        Invoke an LLM client with retry + circuit breaker protection.

        Args:
            client: LangChain chat model client.
            langchain_messages: Pre-converted LangChain message list.
            provider: Provider name (for circuit breaker keying).
            model: Model name (for circuit breaker keying).

        Returns:
            Response text string.

        Raises:
            LLMProviderError (or subclass): After retries exhausted or
                circuit open or non-retryable error.
        """
        retry_cfg = self._resilience_config.get("retry", {})
        self._record_circuit_breaker_state(provider, model)
        self._raise_if_circuit_open(provider, model)
        return self._retry_resilient_invocation(
            client, langchain_messages, provider, model, retry_cfg
        )

    def _raise_if_circuit_open(self, provider: str, model: str) -> None:
        """Raise the typed circuit-open error before a provider invocation."""
        if self._circuit_breaker.is_open(provider, model):
            raise LLMProviderError(
                f"Circuit breaker open for {provider}:{model} -- "
                f"skipping call (resets after {self._circuit_breaker.reset}s)"
            )

    @staticmethod
    def _provider_error_response_datetime(error: BaseException) -> Optional[datetime]:
        """Timestamp failures that prove the provider returned an HTTP response."""
        return provider_error_response_datetime(error)

    def _retry_resilient_invocation(
        self,
        client: Any,
        langchain_messages: List[Any],
        provider: str,
        model: str,
        retry_cfg: Dict[str, Any],
    ) -> str:
        """Retry one safe synchronous provider invocation when appropriate."""
        max_attempts = retry_cfg.get("max_attempts", 3)

        last_error: Optional[Exception] = None

        for attempt in range(1, max_attempts + 1):
            try:
                return self._complete_resilient_invocation(
                    client, langchain_messages, provider, model, attempt, max_attempts
                )

            except Exception as e:
                typed_error = classify_llm_error(e, provider)
                last_error = typed_error

                if not is_retryable(typed_error):
                    self._record_resilience_failure(typed_error, provider, model)
                    raise typed_error
                if attempt == max_attempts:
                    break
                self._wait_before_retry(
                    retry_cfg, attempt, max_attempts, provider, model, typed_error
                )

        self._record_resilience_failure(last_error, provider, model)
        raise last_error  # type: ignore[misc]

    def _complete_resilient_invocation(
        self,
        client: Any,
        langchain_messages: List[Any],
        provider: str,
        model: str,
        attempt: int,
        max_attempts: int,
    ) -> str:
        """Invoke once, normalize its text boundary, and record success telemetry."""
        self._logger.debug(f"LLM call to {provider}:{model} ({attempt}/{max_attempts})")
        start_time = time.monotonic()
        lifecycle = self._attempt_lifecycle
        logger = lifecycle if isinstance(lifecycle, LLMAttemptFileLogger) else None
        attempt_id = None
        if logger is not None:
            attempt_id = logger.before_attempt_sync(
                LLMAttemptDescription(
                    provider, model, "primary", attempt, None, None, None
                )
            )
        try:
            response = client.invoke(langchain_messages)
            response_datetime = datetime.now(timezone.utc)
        except BaseException as error:
            if attempt_id is not None and logger is not None:
                is_provider_exc = isinstance(error, Exception)
                logger.after_attempt_sync(
                    attempt_id,
                    LLMAttemptOutcome(
                        classification="provider_error",
                        error_type=type(error).__name__,
                        error_message=(
                            extract_provider_error_message(error)
                            if is_provider_exc
                            else None
                        ),
                        response_datetime=self._provider_error_response_datetime(error),
                        response_evidence=LLMResponseEvidence(
                            http_status=(
                                extract_provider_http_status(error)
                                if is_provider_exc
                                else None
                            )
                        ),
                    ),
                )
            raise
        duration = time.monotonic() - start_time
        try:
            result, _ = normalize_response_content(response)
        except BaseException as error:
            if attempt_id is not None and logger is not None:
                failure_usage: Optional[LLMUsage] = None
                try:
                    failure_usage = self._extract_llm_usage(response)
                except BaseException as usage_error:
                    self._logger.warning(
                        "Could not extract LLM attempt log usage (%s)",
                        type(usage_error).__name__,
                    )
                try:
                    failure_cost = self._calculate_attempt_log_cost(
                        failure_usage, provider, model
                    )
                except BaseException as cost_error:
                    self._logger.warning(
                        "Could not calculate LLM attempt log cost (%s)",
                        type(cost_error).__name__,
                    )
                    failure_cost = None
                logger.after_attempt_sync(
                    attempt_id,
                    LLMAttemptOutcome(
                        classification="receipt_error",
                        usage=failure_usage,
                        **self._attempt_log_cost_fields(failure_cost),
                        error_type=type(error).__name__,
                        response_datetime=response_datetime,
                    ),
                )
            raise
        usage: Optional[LLMUsage] = None
        cost = None
        if attempt_id is not None:
            try:
                usage = self._extract_llm_usage(response)
            except Exception as error:
                self._logger.warning(
                    "Could not extract LLM attempt log usage (%s)",
                    type(error).__name__,
                )
            cost = self._calculate_attempt_log_cost(usage, provider, model)
        if attempt_id is not None and logger is not None:
            logger.after_attempt_sync(
                attempt_id,
                LLMAttemptOutcome(
                    classification="text" if result else "empty",
                    usage=usage,
                    **self._attempt_log_cost_fields(cost),
                    provider_reported_cost=self._extract_provider_reported_cost(
                        response, provider
                    ),
                    response_datetime=response_datetime,
                ),
            )
        was_open = self._circuit_breaker.is_open(provider, model)
        self._circuit_breaker.record_success(provider, model)
        self._record_circuit_breaker_metric_on_close(was_open, provider, model)
        self._record_duration_metric(duration, provider, model)
        self._record_llm_response_attributes(response, provider, model)
        self._log_resilient_success(response, provider, result)
        return result

    def _calculate_attempt_log_cost(
        self,
        usage: Optional[LLMUsage],
        provider: str,
        model: str,
        *,
        input_includes_cache_tokens: bool = True,
    ) -> Optional[LLMCostBreakdown]:
        """Return configured-currency cost; diagnostics never fail provider calls."""
        if (
            input_includes_cache_tokens
            and usage is not None
            and provider.lower() == "anthropic"
            and (
                usage.cache_read_input_tokens is not None
                or usage.cache_creation_input_tokens is not None
            )
        ):
            cached_tokens = (usage.cache_read_input_tokens or 0) + (
                usage.cache_creation_input_tokens or 0
            )
            if usage.input_tokens is None or usage.input_tokens < cached_tokens:
                self._logger.warning(
                    "Skipping Anthropic LLM attempt cost with inconsistent cache usage"
                )
                return None
            usage = replace(usage, input_tokens=usage.input_tokens - cached_tokens)
        try:
            cost = self._cost_calculator.calculate(usage, provider, model)
        except Exception as error:
            self._logger.warning(
                "Could not calculate LLM attempt log cost (%s)",
                type(error).__name__,
            )
            return None
        if cost is None:
            return None
        return cost

    @staticmethod
    def _attempt_log_cost_fields(
        cost: Optional[LLMCostBreakdown],
    ) -> Dict[str, Any]:
        if cost is None:
            return {"cost_usd": None, "cost_amount": None, "cost_currency": None}
        currency = cost.currency.upper()
        return {
            "cost_usd": cost.total_cost if currency == "USD" else None,
            "cost_amount": cost.total_cost,
            "cost_currency": currency,
        }

    def _wait_before_retry(
        self,
        retry_cfg: Dict[str, Any],
        attempt: int,
        max_attempts: int,
        provider: str,
        model: str,
        error: Exception,
    ) -> None:
        """Log and apply the configured exponential-backoff delay."""
        delay = min(
            retry_cfg.get("backoff_base", 2.0) ** (attempt - 1),
            retry_cfg.get("backoff_max", 30.0),
        )
        if retry_cfg.get("jitter", True):
            delay *= 0.5 + random.random()
        self._logger.warning(
            f"Retryable error on {provider}:{model} (attempt {attempt}/{max_attempts}): "
            f"{error}. Retrying in {delay:.1f}s"
        )
        time.sleep(delay)

    def _record_resilience_failure(
        self, error: Optional[Exception], provider: str, model: str
    ) -> None:
        """Record one terminal resilience failure across existing telemetry sinks."""
        self._circuit_breaker.record_failure(provider, model)
        self._record_error_metric(error, provider, model)
        self._record_circuit_breaker_metric_on_open(provider, model)

    def _log_resilient_success(self, response: Any, provider: str, result: str) -> None:
        """Log safe success metadata without projecting provider content."""
        resp_meta = getattr(response, "response_metadata", None)
        req_id = (
            self._extract_provider_request_id(resp_meta, provider)
            if isinstance(resp_meta, dict)
            else None
        )
        self._logger.debug(
            f"LLM call successful, response length: {len(result)}"
            + (f", request_id: {req_id}" if req_id else "")
        )

    def _build_budget_check(
        self,
        langchain_messages: List[Any],
        provider: str,
        model: str,
        attempt_kind: str,
        max_output_tokens: Optional[int],
    ) -> LLMBudgetCheck:
        """Build the pre-dispatch payload for a registered budget guard.

        Carries only measured or configured values (REQ-F-003, REQ-F-009,
        Out of Scope 5) -- no fabricated token estimates.
        """
        rates = (
            governed_rates(self._cost_calculator, provider, model)
            if _attempt_lifecycle.get() is not None
            else self._cost_calculator.get_rates(provider, model)
        )
        max_possible_output_cost: Optional[Decimal] = None
        if (
            max_output_tokens is not None
            and rates is not None
            and rates.output_per_1m is not None
        ):
            max_possible_output_cost = (
                Decimal(max_output_tokens) / Decimal(1_000_000)
            ) * rates.output_per_1m
        return LLMBudgetCheck(
            resolved_provider=provider,
            resolved_model=model,
            rates=rates,
            catalog_version=self._cost_calculator.catalog_version,
            max_output_tokens=max_output_tokens,
            max_possible_output_cost=max_possible_output_cost,
            message_count=len(langchain_messages),
            input_chars=sum(
                len(str(getattr(m, "content", ""))) for m in langchain_messages
            ),
            attempt_kind=attempt_kind,
            attempt_lifecycle_active=_attempt_lifecycle.get() is not None,
        )

    async def _check_budget_before_dispatch(
        self,
        langchain_messages: List[Any],
        provider: str,
        model: str,
        attempt_kind: str,
        max_output_tokens: Optional[int],
    ) -> None:
        """Pre-dispatch budget-guard check (REQ-F-003), fails **closed**.

        No-op when no guard is registered. Any exception raised by
        ``check_before_dispatch`` -- typed or not -- must propagate to the
        caller unchanged and must never be reclassified (NFR-F-003,
        Decision 5).

        On **every** tier, wraps the exception in ``BudgetGuardRefusal`` (see
        that class's own docstring in ``_budget_guard_refusal.py`` for the
        full per-seam pass-through and outermost-unwrap rationale) and marks
        it two ways: ``mark_as_budget_guard_refusal`` (legacy best-effort
        setattr marker, kept as a defense-in-depth fallback) and
        ``mark_budget_guard_refusal_context`` (TD-042: task-scoped ContextVar
        identity marker, immune to any host exception's ``__setattr__``
        pathology -- see that function's docstring for why the fan-out path
        needs a marker in addition to the wrapper).
        """
        if self._budget_guard is None:
            return
        check = self._build_budget_check(
            langchain_messages, provider, model, attempt_kind, max_output_tokens
        )
        self._logger.debug(
            f"Budget guard pre-dispatch check: provider={provider} "
            f"model={model} attempt_kind={attempt_kind}"
        )
        try:
            await self._budget_guard.check_before_dispatch(check)
        except Exception as e:
            mark_as_budget_guard_refusal(e)
            mark_budget_guard_refusal_context(e)
            raise BudgetGuardRefusal(e) from e

    async def _invoke_with_resilience_async(
        self,
        client: Any,
        langchain_messages: List[Any],
        provider: str,
        model: str,
        *,
        attempt_kind: str = "primary",
        max_output_tokens: Optional[int] = None,
    ) -> LLMResponse:
        """Single async resilience seam: circuit breaker + budget check + retry.

        Returns ``LLMResponse`` carrying the resolved ``provider``, ``model``,
        response text, and normalized ``LLMUsage`` extracted from the raw response.
        This is the **only** async resilience stack — the fan-out path and the
        public ``call_llm_async`` both funnel through here. Every fallback tier
        also re-enters here (via the ``invoke_async_fn`` lambda in ``__init__``),
        which is what gives the budget guard per-tier coverage "for free"
        (Decision 3).

        The pre-dispatch budget check sits **before** the retry loop (extracted
        to ``_run_resilient_retry_loop``, NFR-F-006) so retries within a tier
        are never re-checked -- only a fresh tier re-enters this method and
        re-triggers the check.
        """
        self._record_circuit_breaker_state(provider, model)

        if self._circuit_breaker.is_open(provider, model):
            raise LLMProviderError(
                f"Circuit breaker open for {provider}:{model} -- "
                f"skipping call (resets after "
                f"{self._circuit_breaker.reset}s)"
            )

        # REQ-F-003: pre-dispatch budget check, once per tier, before this
        # tier's retry loop (so retries never re-check). Fails closed --
        # see _check_budget_before_dispatch.
        await self._check_budget_before_dispatch(
            langchain_messages, provider, model, attempt_kind, max_output_tokens
        )

        return await self._run_resilient_retry_loop(
            client,
            langchain_messages,
            provider,
            model,
            attempt_kind=attempt_kind,
            max_output_tokens=max_output_tokens,
        )

    @staticmethod
    def _coerce_attempt_timeout(value: Any) -> float:
        """Coerce a resolved ``retry.attempt_timeout`` config value to a finite float.

        Mirrors ``AppConfigService._coerce_sse_numeric``: accepts real int/float
        (bool excluded) and numeric strings, since
        ``ConfigService._resolve_env_vars`` resolves ``env:VAR_NAME`` config
        entries via ``os.environ.get()``, which always returns ``str``. Without
        this coercion, an operator setting ``attempt_timeout: env:LLM_TIMEOUT:30``
        would crash every LLM call with ``TypeError`` inside ``asyncio.timeout()``.
        """
        numeric_value: Optional[float] = None
        if isinstance(value, bool):
            numeric_value = None
        elif isinstance(value, (int, float)):
            numeric_value = float(value)
        elif isinstance(value, str):
            try:
                numeric_value = float(value)
            except ValueError:
                numeric_value = None

        if (
            numeric_value is None
            or not math.isfinite(numeric_value)
            or numeric_value <= 0
        ):
            raise LLMConfigurationError(
                "Invalid retry.attempt_timeout: expected a positive finite "
                f"number, got {type(value).__name__} ({value!r})."
            )
        return numeric_value

    def _resolve_retry_config(self) -> Tuple[int, float, float, bool, float]:
        """Resolve retry config knobs from ``self._resilience_config``.

        Extracted from ``_run_resilient_retry_loop`` (NFR-F-006). ``attempt_timeout``
        (TD-028) is the per-attempt idle-timeout budget in seconds -- each retry
        gets a fresh window rather than sharing one deadline across the whole loop.
        """
        retry_cfg = self._resilience_config.get("retry", {})
        return (
            retry_cfg.get("max_attempts", 3),
            retry_cfg.get("backoff_base", 2.0),
            retry_cfg.get("backoff_max", 30.0),
            retry_cfg.get("jitter", True),
            self._coerce_attempt_timeout(retry_cfg.get("attempt_timeout", 30.0)),
        )

    async def _run_resilient_retry_loop(
        self,
        client: Any,
        langchain_messages: List[Any],
        provider: str,
        model: str,
        *,
        attempt_kind: str = "primary",
        max_output_tokens: Optional[int] = None,
    ) -> LLMResponse:
        """Retry each admitted call, delegating failure handling and backoff."""
        max_attempts, backoff_base, backoff_max, jitter, attempt_timeout = (
            self._resolve_retry_config()
        )
        last_error: Optional[Exception] = None

        for attempt in range(1, max_attempts + 1):
            try:
                self._logger.debug(
                    f"LLM call to {provider}:{model} "
                    f"(attempt {attempt}/{max_attempts})"
                )
                return await self._attempt_llm_call_async(
                    client,
                    langchain_messages,
                    provider,
                    model,
                    attempt_timeout,
                    attempt_kind=attempt_kind,
                    retry_ordinal=attempt,
                    max_output_tokens=max_output_tokens,
                )
            except (BudgetGuardRefusal, AttemptLifecycleRefusal):
                raise
            except Exception as e:
                last_error = await self._handle_retry_attempt_failure(
                    e,
                    attempt,
                    max_attempts,
                    provider,
                    model,
                    backoff_base,
                    backoff_max,
                    jitter,
                )

        if last_error is None:
            raise LLMServiceError("Retry loop ended without a provider attempt.")
        self._raise_terminal_retry_failure(last_error, provider, model)

    async def _handle_retry_attempt_failure(
        self,
        e: Exception,
        attempt: int,
        max_attempts: int,
        provider: str,
        model: str,
        backoff_base: float,
        backoff_max: float,
        jitter: bool,
    ) -> Exception:
        """Classify one attempt's failure and either raise (non-retryable) or
        sleep for backoff and return the typed error to the caller.

        Extracted from ``_run_resilient_retry_loop`` (NFR-F-006). On the
        final attempt, no sleep occurs -- the loop ends naturally and the
        caller's final ``_raise_terminal_retry_failure`` call raises this
        returned error.
        """
        typed_error = classify_llm_error(e, provider)

        if not is_retryable(typed_error):
            self._raise_terminal_retry_failure(typed_error, provider, model)

        if attempt < max_attempts:
            await self._sleep_before_retry(
                attempt,
                max_attempts,
                typed_error,
                provider,
                model,
                backoff_base,
                backoff_max,
                jitter,
            )
        return typed_error

    async def _attempt_llm_call_async(
        self,
        client: Any,
        langchain_messages: List[Any],
        provider: str,
        model: str,
        attempt_timeout: float,
        *,
        attempt_kind: str = "primary",
        retry_ordinal: int = 1,
        max_output_tokens: Optional[int] = None,
    ) -> LLMResponse:
        """Admit after preparation, settle before any return, retry or fallback."""
        logger = _file_attempt_logger.get()
        if logger is not None and _attempt_lifecycle.get() is None:
            return await self._attempt_llm_call_async_with_file_logger(
                logger,
                client,
                langchain_messages,
                provider,
                model,
                attempt_timeout,
                attempt_kind=attempt_kind,
                retry_ordinal=retry_ordinal,
                max_output_tokens=max_output_tokens,
            )
        return await invoke_accounted_attempt(
            _attempt_lifecycle.get(),
            self._cost_calculator,
            provider,
            model,
            attempt_kind,
            retry_ordinal,
            max_output_tokens,
            lambda: self._invoke_provider_async(client, langchain_messages),
            attempt_timeout,
            lambda response: self._extract_provider_request_id(
                getattr(response, "response_metadata", {}) or {}, provider
            ),
            lambda raw, duration, accounting: self._build_success_llm_response(
                raw, provider, model, duration, accounting=accounting
            ),
        )

    async def _attempt_llm_call_async_with_file_logger(
        self,
        logger: LLMAttemptLifecycleProtocol,
        client: Any,
        langchain_messages: List[Any],
        provider: str,
        model: str,
        attempt_timeout: float,
        *,
        attempt_kind: str,
        retry_ordinal: int,
        max_output_tokens: Optional[int],
    ) -> LLMResponse:
        """Observe an ordinary async provider attempt without governed accounting."""
        description = LLMAttemptDescription(
            provider, model, attempt_kind, retry_ordinal, None, None, max_output_tokens
        )
        attempt_id = await logger.before_attempt(description)
        raw_response: list[Any] = []
        response_datetime: list[datetime] = []
        try:
            result = await self._invoke_file_logged_async_attempt(
                provider,
                model,
                attempt_kind,
                retry_ordinal,
                max_output_tokens,
                client,
                langchain_messages,
                attempt_timeout,
                raw_response,
                response_datetime,
            )
        except BaseException as error:
            await self._settle_file_logged_async_failure(
                logger,
                attempt_id,
                error,
                raw_response,
                response_datetime,
                provider,
                model,
            )
            raise
        await self._settle_file_logged_async_success(
            logger, attempt_id, result, raw_response, response_datetime, provider, model
        )
        return result

    async def _invoke_file_logged_async_attempt(
        self,
        provider: str,
        model: str,
        attempt_kind: str,
        retry_ordinal: int,
        max_output_tokens: Optional[int],
        client: Any,
        langchain_messages: List[Any],
        attempt_timeout: float,
        raw_response: List[Any],
        response_datetime: List[datetime],
    ) -> LLMResponse:
        async def invoke_provider() -> Any:
            response = await self._invoke_provider_async(client, langchain_messages)
            raw_response.append(response)
            response_datetime.append(datetime.now(timezone.utc))
            return response

        return await invoke_accounted_attempt(
            None,
            self._cost_calculator,
            provider,
            model,
            attempt_kind,
            retry_ordinal,
            max_output_tokens,
            invoke_provider,
            attempt_timeout,
            lambda response: self._extract_provider_request_id(
                getattr(response, "response_metadata", {}) or {}, provider
            ),
            lambda raw, duration, accounting: self._build_success_llm_response(
                raw, provider, model, duration, accounting=accounting
            ),
        )

    async def _settle_file_logged_async_failure(
        self,
        logger: LLMAttemptLifecycleProtocol,
        attempt_id: str,
        error: BaseException,
        raw_response: List[Any],
        response_datetime: List[datetime],
        provider: str,
        model: str,
    ) -> None:
        usage: Optional[LLMUsage] = None
        if raw_response:
            try:
                usage = self._extract_llm_usage(raw_response[0])
            except Exception as usage_error:
                self._logger.warning(
                    "Could not extract LLM attempt log usage (%s)",
                    type(usage_error).__name__,
                )
        classification = (
            "cancelled"
            if isinstance(error, asyncio.CancelledError)
            else "receipt_error" if raw_response else "provider_error"
        )
        cost = self._calculate_attempt_log_cost(usage, provider, model)
        is_provider_exc = (
            classification == "provider_error" and isinstance(error, Exception)
        )
        await logger.after_attempt(
            attempt_id,
            LLMAttemptOutcome(
                classification=classification,
                usage=usage,
                **self._attempt_log_cost_fields(cost),
                error_type=type(error).__name__,
                error_message=(
                    extract_provider_error_message(error) if is_provider_exc else None
                ),
                response_datetime=(
                    response_datetime[0]
                    if response_datetime
                    else self._provider_error_response_datetime(error)
                ),
                response_evidence=LLMResponseEvidence(
                    http_status=(
                        extract_provider_http_status(error) if is_provider_exc else None
                    )
                ),
            ),
        )

    async def _settle_file_logged_async_success(
        self,
        logger: LLMAttemptLifecycleProtocol,
        attempt_id: str,
        result: LLMResponse,
        raw_response: List[Any],
        response_datetime: List[datetime],
        provider: str,
        model: str,
    ) -> None:
        cost = self._calculate_attempt_log_cost(result.usage, provider, model)
        reported_cost = (
            self._extract_provider_reported_cost(raw_response[0], provider)
            if raw_response
            else None
        )
        await logger.after_attempt(
            attempt_id,
            LLMAttemptOutcome(
                classification=result.text_status,
                usage=result.usage,
                **self._attempt_log_cost_fields(cost),
                provider_reported_cost=reported_cost,
                response_datetime=response_datetime[0] if response_datetime else None,
            ),
        )

    def _build_success_llm_response(
        self,
        response: Any,
        provider: str,
        model: str,
        duration: float,
        accounting: Optional[
            Tuple[Optional[LLMUsage], Optional[LLMCostBreakdown]]
        ] = None,
    ) -> LLMResponse:
        """Record a successful raw response and construct its safe receipt."""
        text, text_status = normalize_response_content(response)
        was_open = self._circuit_breaker.is_open(provider, model)
        self._circuit_breaker.record_success(provider, model)
        self._record_circuit_breaker_metric_on_close(was_open, provider, model)
        self._record_duration_metric(duration, provider, model)
        self._record_llm_response_attributes(response, provider, model)
        resp_meta = getattr(response, "response_metadata", None)
        req_id = (
            self._extract_provider_request_id(resp_meta, provider)
            if isinstance(resp_meta, dict)
            else None
        )
        finish_reason = self._extract_finish_reason(response)
        usage = (
            accounting[0]
            if accounting is not None
            else self._extract_llm_usage(response)
        )
        self._observe_successful_receipt(
            response, text, text_status, provider, model, req_id, finish_reason, usage
        )
        cost = (
            accounting[1]
            if accounting is not None
            else self._cost_calculator.calculate(usage, provider, model)
        )
        self._record_cost_span_attribute(cost)
        return LLMResponse(
            text=text,
            resolved_provider=provider,
            resolved_model=model,
            usage=usage,
            finish_reason=finish_reason,
            cost=cost,
            tool_calls=extract_tool_calls(response),
            text_status=text_status,
            provider_metadata=extract_provider_metadata(response),
        )

    def _observe_successful_receipt(self, *receipt: Any) -> None:
        observe_successful_receipt(
            self._logger,
            self._log_non_text_response_diagnostic,
            *receipt,
        )

    def _log_non_text_response_diagnostic(
        self,
        response: Any,
        *,
        provider: str,
        model: str,
        request_id: Optional[str],
        finish_reason: Optional[str],
        usage_present: bool,
    ) -> None:
        """Log content-free evidence for a successful non-text receipt.

        CC-005 requires observation before selecting a recovery policy.  The
        provider content itself may include reasoning, tool arguments, or
        other sensitive data, so this diagnostic records only the ordered
        block-type labels and metadata already available at the receipt seam.
        """
        content = getattr(response, "content", None)
        blocks = content if isinstance(content, list) else [content]
        block_types = [
            (
                block_type
                if isinstance(block, Mapping)
                and isinstance((block_type := block.get("type")), str)
                and block_type in _SAFE_NON_TEXT_BLOCK_TYPES
                else "unknown"
            )
            for block in blocks
        ]
        self._logger.debug(
            "LLM non-text response diagnostic: %s",
            {
                "provider": provider,
                "model": model,
                "request_id": request_id,
                "finish_reason": finish_reason,
                "usage_present": usage_present,
                "block_count": len(blocks),
                "block_types": block_types,
            },
        )

    def _raise_terminal_retry_failure(
        self, error: Exception, provider: str, model: str
    ) -> NoReturn:
        """Record circuit-breaker/error-metric state for a terminal retry-loop
        failure, then raise it.

        Extracted from ``_invoke_with_resilience_async``'s retry loop
        (NFR-F-006) -- shared by the non-retryable-error exit and the
        retries-exhausted exit, which previously duplicated these three
        calls verbatim.
        """
        self._circuit_breaker.record_failure(provider, model)
        self._record_error_metric(error, provider, model)
        self._record_circuit_breaker_metric_on_open(provider, model)
        raise error

    async def _sleep_before_retry(
        self,
        attempt: int,
        max_attempts: int,
        typed_error: Exception,
        provider: str,
        model: str,
        backoff_base: float,
        backoff_max: float,
        jitter: bool,
    ) -> None:
        """Compute the backoff delay, log it, and sleep before the next retry.

        Extracted from ``_invoke_with_resilience_async``'s retry loop
        (NFR-F-006).
        """
        delay = min(backoff_base ** (attempt - 1), backoff_max)
        if jitter:
            delay = delay * (0.5 + random.random())

        self._logger.warning(
            f"Retryable error on {provider}:{model} "
            f"(attempt {attempt}/{max_attempts}): {typed_error}. "
            f"Retrying in {delay:.1f}s"
        )
        await asyncio.sleep(delay)

    async def _invoke_with_resilience_stream_async(
        self,
        messages: List[Any],
        params: Dict[str, Any],
        provider: str,
        model: str,
        streaming_client: Any,
        credentials: Optional[Dict[str, Any]],
    ) -> AsyncGenerator["LLMStreamChunk", None]:
        """Streaming resilience generator: retry loop + circuit breaker + first-chunk cut point.

        Mirrors ``_invoke_with_resilience_async`` (:1263) but is an **async generator**
        that yields ``LLMStreamChunk`` instances.  Key design decisions:

        - ``first_chunk_delivered`` is **per-attempt** (reset on each retry) so that a
          transient pre-first-chunk failure is correctly identified as retryable even if a
          previous attempt had already delivered a chunk.
        - Errors **before** the first chunk → retryable: retry loop + circuit-breaker
          failure + ``_record_circuit_breaker_metric_on_open`` on non-retryable or
          exhaustion.
        - Errors **after** the first chunk → terminal: ``record_failure`` + re-raise;
          ``_record_circuit_breaker_metric_on_open`` is NOT called because the CB already
          captures the failure via ``record_failure`` and post-first-chunk errors must not
          influence fallback eligibility (REQ-F-004, REQ-F-005).
        - Clean completion → ``record_success`` + ``_record_circuit_breaker_metric_on_close``.

        Args:
            messages: Normalized ``LLMMessage`` dicts (not LangChain objects).
            params: Resolved call parameters (model, max_tokens, temperature, …).
            provider: Canonical provider key used for circuit-breaker keying.
            model: Model name used for circuit-breaker keying.
            streaming_client: Pre-constructed streaming-aware client (from F02 factory).
            credentials: Provider credentials dict forwarded to the seam.

        Yields:
            ``LLMStreamChunk`` objects from the provider seam.

        Raises:
            ``LLMProviderError``: When the circuit breaker is open (before any chunk).
            Provider-specific errors: Re-raised after circuit-breaker recording.
        """
        # Record circuit-breaker state on current span (mirrors :1277)
        self._record_circuit_breaker_state(provider, model)

        if self._circuit_breaker.is_open(provider, model):
            raise LLMProviderError(
                f"Circuit breaker open for {provider}:{model} -- "
                f"skipping call (resets after "
                f"{self._circuit_breaker.reset}s)"
            )

        # TD-028: per-attempt idle-timeout budget (seconds) -- bounds only the
        # wait for the *next* chunk, never the time the caller spends
        # consuming a yielded chunk (see the manual __anext__ loop below).
        max_attempts, backoff_base, backoff_max, jitter, attempt_timeout = (
            self._resolve_retry_config()
        )

        last_error: Optional[Exception] = None

        for attempt in range(1, max_attempts + 1):
            # first_chunk_delivered is per-attempt — reset at the top of each retry
            first_chunk_delivered = False
            configured_lifecycle = getattr(self, "_attempt_lifecycle", None)
            governed_lifecycle = _attempt_lifecycle.get()
            attempt_logger: Optional[LLMAttemptFileLogger] = (
                configured_lifecycle
                if isinstance(configured_lifecycle, LLMAttemptFileLogger)
                and governed_lifecycle is None
                else None
            )
            governed_attempt: Optional[GovernedStreamAttempt] = None
            if governed_lifecycle is not None:
                # Admission sits outside the retry try: a refusal ends the
                # call, and nothing has been sent.
                governed_attempt = await GovernedStreamAttempt.admit(
                    governed_lifecycle,
                    self._cost_calculator,
                    provider,
                    model,
                    "primary",
                    attempt,
                    params.get("max_tokens"),
                )
                tracker = open_attempts.get()
                if tracker is not None:
                    tracker.add(governed_attempt)
            attempt_id = None
            if attempt_logger is not None:
                attempt_id = await attempt_logger.before_attempt(
                    LLMAttemptDescription(
                        provider,
                        model,
                        "primary",
                        attempt,
                        None,
                        None,
                        params.get("max_tokens"),
                    )
                )
            stream_usage: Optional[LLMUsage] = None
            has_text = False
            final_chunk_delivered = False
            response_datetime: Optional[datetime] = None
            try:
                self._logger.debug(
                    f"LLM streaming call to {provider}:{model} "
                    f"(attempt {attempt}/{max_attempts})"
                )
                stream_iter = stream_provider(
                    provider,
                    messages,
                    params,
                    client=streaming_client,
                    credentials=credentials,
                ).__aiter__()
                if governed_attempt is not None:
                    governed_attempt.own_source(stream_iter)
                while True:
                    # Each `__anext__()` gets its own fresh timeout window --
                    # NOT wrapped around `yield`, so time the caller spends
                    # processing a delivered chunk never counts against the
                    # provider's idle budget.
                    try:
                        async with asyncio.timeout(attempt_timeout):
                            chunk = await stream_iter.__anext__()
                    except StopAsyncIteration:
                        break
                    except TimeoutError as e:
                        raise LLMTimeoutError(
                            f"LLM streaming call to {provider}:{model} timed out "
                            f"after {attempt_timeout}s waiting for the next chunk "
                            "(idle timeout)"
                        ) from e

                    if (
                        governed_attempt is not None
                        and chunk.is_final
                        and chunk.stream_complete is False
                    ):
                        # The terminal chunk has not reached the caller, so a
                        # cut-short stream can still retry if no text did.
                        governed_attempt.observe(chunk)
                        raise LLMProviderError(
                            "provider stream ended before its end-of-message marker"
                        )
                    # Cut point: once the first chunk is yielded, errors are terminal
                    first_chunk_delivered = True
                    if chunk.text_delta:
                        has_text = True
                    if chunk.is_final:
                        stream_usage = chunk.usage
                        final_chunk_delivered = True
                        response_datetime = datetime.now(timezone.utc)
                    if governed_attempt is not None:
                        governed_attempt.observe(chunk)
                        if chunk.is_final:
                            # Settled before the caller can see the end.
                            await self._settle_governed_stream_success(governed_attempt)
                    yield chunk

                if governed_attempt is not None:
                    await self._settle_governed_stream_success(governed_attempt)
                # Clean completion
                if attempt_id is not None and attempt_logger is not None:
                    cost = self._calculate_attempt_log_cost(
                        stream_usage,
                        provider,
                        model,
                        input_includes_cache_tokens=False,
                    )
                    await attempt_logger.after_attempt(
                        attempt_id,
                        LLMAttemptOutcome(
                            classification="text" if has_text else "empty",
                            usage=stream_usage,
                            **self._attempt_log_cost_fields(cost),
                            response_datetime=response_datetime
                            or datetime.now(timezone.utc),
                        ),
                    )
                was_open = self._circuit_breaker.is_open(provider, model)
                self._circuit_breaker.record_success(provider, model)
                self._record_circuit_breaker_metric_on_close(was_open, provider, model)
                return

            except BaseException as e:
                if isinstance(e, AttemptLifecycleRefusal):
                    raise
                if governed_attempt is not None:
                    settled_failure = await governed_attempt.settle(e)
                    if isinstance(settled_failure, Exception):
                        e = settled_failure
                if attempt_id is not None and attempt_logger is not None:
                    if final_chunk_delivered:
                        cost = self._calculate_attempt_log_cost(
                            stream_usage,
                            provider,
                            model,
                            input_includes_cache_tokens=False,
                        )
                        await attempt_logger.after_attempt(
                            attempt_id,
                            LLMAttemptOutcome(
                                classification="text" if has_text else "empty",
                                usage=stream_usage,
                                **self._attempt_log_cost_fields(cost),
                                response_datetime=response_datetime,
                            ),
                        )
                    else:
                        is_provider_exc = isinstance(e, Exception)
                        await attempt_logger.after_attempt(
                            attempt_id,
                            LLMAttemptOutcome(
                                classification=(
                                    "cancelled"
                                    if not is_provider_exc
                                    else "provider_error"
                                ),
                                error_type=type(e).__name__,
                                error_message=(
                                    extract_provider_error_message(e)
                                    if is_provider_exc
                                    else None
                                ),
                                response_datetime=(
                                    datetime.now(timezone.utc)
                                    if first_chunk_delivered
                                    else self._provider_error_response_datetime(e)
                                ),
                                response_evidence=LLMResponseEvidence(
                                    http_status=(
                                        extract_provider_http_status(e)
                                        if is_provider_exc
                                        else None
                                    )
                                ),
                            ),
                        )
                if not isinstance(e, Exception):
                    raise
                if first_chunk_delivered:
                    # Post-first-chunk error: terminal, no retry, no fallback.
                    # CB still records the failure (REQ-F-005); no _on_open metric
                    # (the failure is already accounted for, post-first-chunk path
                    # must not trigger fallback eligibility tracking).
                    self._circuit_breaker.record_failure(provider, model)
                    self._record_error_metric(e, provider, model)
                    if governed_attempt is not None:
                        raise e
                    raise

                # Pre-first-chunk error: classify and decide retry vs immediate fail
                typed_error = classify_llm_error(e, provider)
                last_error = typed_error

                if not is_retryable(typed_error):
                    # Non-retryable: fail immediately (mirrors :1335–1339)
                    self._circuit_breaker.record_failure(provider, model)
                    self._record_error_metric(typed_error, provider, model)
                    self._record_circuit_breaker_metric_on_open(provider, model)
                    raise typed_error

                if attempt == max_attempts:
                    break

                delay = min(backoff_base ** (attempt - 1), backoff_max)
                if jitter:
                    delay = delay * (0.5 + random.random())

                self._logger.warning(
                    f"Retryable streaming error on {provider}:{model} "
                    f"(attempt {attempt}/{max_attempts}): {typed_error}. "
                    f"Retrying in {delay:.1f}s"
                )
                await asyncio.sleep(delay)

        # All retries exhausted (mirrors :1355–1358)
        self._circuit_breaker.record_failure(provider, model)
        self._record_error_metric(last_error, provider, model)
        self._record_circuit_breaker_metric_on_open(provider, model)
        raise last_error  # type: ignore[misc]

    @staticmethod
    async def _settle_governed_stream_success(attempt: GovernedStreamAttempt) -> None:
        """Settle a finished stream; a finalizer failure is the attempt's failure."""
        failure = await attempt.settle(None)
        if failure is not None:
            raise failure

    async def _invoke_provider_async(
        self, client: Any, langchain_messages: List[Any]
    ) -> Any:
        """Invoke the provider client with native async or worker-thread fallback."""
        return await invoke_provider_async(
            client,
            langchain_messages,
            self._client_factory,
            governed=_attempt_lifecycle.get() is not None,
        )

    # ------------------------------------------------------------------
    # Routing telemetry helpers (error-isolated, silent no-op when disabled)
    # ------------------------------------------------------------------

    def _record_routing_attributes(self, decision: Any) -> None:
        """Record routing decision attributes on the current LLM span."""
        if self._telemetry_service is None:
            return
        try:
            attributes: Dict[str, Any] = {
                ROUTING_COMPLEXITY: str(decision.complexity),
                ROUTING_CONFIDENCE: decision.confidence,
                ROUTING_PROVIDER: decision.provider,
                ROUTING_MODEL: decision.model,
                ROUTING_CACHE_HIT: decision.cache_hit,
                GEN_AI_SYSTEM: decision.provider,
                GEN_AI_REQUEST_MODEL: decision.model,
            }
            if decision.fallback_used:
                attributes[ROUTING_FALLBACK_TIER] = "fallback"
            self._set_current_span_attributes(attributes)

            if decision.cache_hit and self._metric_cache_hit is not None:
                try:
                    self._metric_cache_hit.add(1)
                except Exception:
                    pass
        except Exception:
            pass

    def _record_circuit_breaker_state(self, provider: str, model: str) -> None:
        """Record circuit breaker state on the current span."""
        if self._telemetry_service is None:
            return
        try:
            state = (
                "open" if self._circuit_breaker.is_open(provider, model) else "closed"
            )
            self._set_current_span_attributes({ROUTING_CIRCUIT_BREAKER_STATE: state})
        except Exception:
            pass

    def _create_routing_context(
        self, routing_context: Dict[str, Any], messages: List[LLMMessage]
    ) -> RoutingContext:
        """
        Convert routing context dictionary to RoutingContext object.

        Args:
            routing_context: Dictionary containing routing parameters
            messages: List of messages for context analysis

        Returns:
            RoutingContext object
        """
        # Extract prompt for complexity analysis
        prompt = self._message_utils.extract_prompt_from_messages(messages)

        return RoutingContext(
            task_type=routing_context.get("task_type", "general"),
            routing_enabled=routing_context.get("routing_enabled", True),
            activity=routing_context.get("activity"),
            complexity_override=routing_context.get("complexity_override"),
            auto_detect_complexity=routing_context.get("auto_detect_complexity", True),
            provider_preference=routing_context.get("provider_preference", []),
            excluded_providers=routing_context.get("excluded_providers", []),
            model_override=routing_context.get("model_override"),
            max_cost_tier=routing_context.get("max_cost_tier"),
            prompt=prompt,
            input_context=routing_context.get("input_context", {}),
            memory_size=len(messages) - 1 if messages else 0,
            input_field_count=routing_context.get("input_field_count", 1),
            cost_optimization=routing_context.get("cost_optimization", True),
            prefer_speed=routing_context.get("prefer_speed", False),
            prefer_quality=routing_context.get("prefer_quality", False),
            fallback_provider=routing_context.get("fallback_provider"),
            fallback_model=routing_context.get("fallback_model"),
            retry_with_lower_complexity=routing_context.get(
                "retry_with_lower_complexity", True
            ),
            max_tokens=routing_context.get("max_tokens"),
            requires_prompt_caching=(
                routing_context.get("requires_prompt_caching", False)
                or LLMMessageService.has_prompt_caching(messages)
            ),
            requires_vision=routing_context.get("requires_vision", False),
        )

    def clear_cache(self) -> None:
        """Clear the client cache."""
        self._client_factory.clear_cache()
        self._logger.debug("[LLMService] Client cache cleared")

    async def shutdown(self) -> None:
        """Release governed client resources through the owning factory."""
        await self._client_factory.shutdown()

    def retire(self) -> None:
        """Reject new calls while already-admitted governed calls finish."""
        self._client_factory.retire()

    def assert_runtime_owner_loop(self) -> None:
        """Validate lifespan loop affinity when governed clients already own one."""
        self._client_factory.assert_owner_loop()

    def prepare_shutdown(self) -> None:
        """Reserve idle runtime shutdown before its container is detached."""
        self._client_factory.prepare_shutdown()

    def prepare_sync_shutdown(self) -> bool:
        """Reserve synchronous shutdown when no governed owner is active."""
        return self._client_factory.prepare_sync_shutdown()

    def get_routing_stats(self) -> Dict[str, Any]:
        """
        Get routing service statistics if available.

        Returns:
            Dictionary containing routing statistics, circuit breaker state,
            or empty dict if no routing service.
        """
        stats: Dict[str, Any] = {}
        if self.routing_service:
            stats.update(self.routing_service.get_routing_stats())

        # Append circuit breaker state
        cb = self._circuit_breaker
        stats["circuit_breaker"] = {
            "open_circuits": list(cb.opened_at.keys()),
            "failure_counts": dict(cb.failures),
        }
        return stats

    def is_routing_enabled(self) -> bool:
        """
        Check if routing is enabled for this service.

        Returns:
            True if routing service is available
        """
        return self._routing_enabled

    # ------------------------------------------------------------------
    # Vision / multimodal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_image(
        image: Union[str, bytes], image_type: str = "image/png"
    ) -> Tuple[bytes, str]:
        """Resolve an image input to (bytes, mime_type).

        Args:
            image: File path (str) or raw image bytes.
            image_type: MIME type to use when *image* is bytes.

        Returns:
            Tuple of (image_bytes, mime_type).

        Raises:
            LLMServiceError: If the file path does not exist or cannot be read.

        Note:
            In distributed or containerized environments the service may not
            share the caller's filesystem.  Prefer passing *image* as ``bytes``
            and let the caller handle file I/O.
        """
        if isinstance(image, bytes):
            return image, image_type

        # Treat as a file path — open directly (EAFP) instead of pre-checking
        mime, _ = mimetypes.guess_type(image)
        if mime is None:
            mime = image_type  # fall back to caller-provided default

        try:
            with open(image, "rb") as fh:
                return fh.read(), mime
        except FileNotFoundError:
            raise LLMServiceError(f"Image file not found: {image}")
        except OSError as exc:
            raise LLMServiceError(f"Cannot read image file: {image}") from exc

    def ask_vision(
        self,
        prompt: str,
        image: Union[str, bytes],
        image_type: str = "image/png",
        provider: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        routing_context: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> str:
        """Ask the LLM a question about an image.

        Convenience wrapper around ``call_llm()`` that constructs the
        multimodal messages list expected by LangChain chat models.

        This method is **synchronous**, consistent with the rest of
        ``LLMService`` (``ask()``, ``call_llm()``, etc.).  Converting to
        async would require migrating the entire call chain; see the
        WormwoodGM spec PR (#143) for discussion.

        Args:
            prompt: Text prompt describing what to analyze.
            image: Image as a file path (str) or raw bytes.  In distributed
                or containerized environments, prefer passing ``bytes`` — the
                service may not share the caller's filesystem.
            image_type: MIME type when *image* is bytes (default ``image/png``).
            provider: Optional provider name (defaults to ``'anthropic'``).
            model: Optional model override.
            temperature: Optional temperature override.
            routing_context: Optional routing context for intelligent routing.
            **kwargs: Additional provider-specific parameters.

        Returns:
            LLM response as string.  Per-call token usage (input/output
            counts) is recorded on the active OpenTelemetry span as
            ``gen_ai.usage.input_tokens`` and ``gen_ai.usage.output_tokens``
            and emitted as OTel counter metrics — use your telemetry backend
            for cost tracking rather than the return value.
        """
        # Extract cache_system_prompt early so the validation fires before any
        # image decoding or client creation (TC-015 contract: error before image
        # resolution). This must be popped from kwargs before forwarding.
        cache_system_prompt: bool = kwargs.pop("cache_system_prompt", False)

        # Validate BEFORE image resolution so the error fires as early as possible.
        self._validate_prompt_caching_support(
            provider,
            [],
            routing_context,
            execution_path="ask_vision",
            cache_system_prompt=cache_system_prompt,
        )

        image_bytes, mime = self._resolve_image(image, image_type)
        b64 = base64.b64encode(image_bytes).decode("ascii")

        messages: List[Dict[str, Any]] = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        ]

        if routing_context is not None:
            routing_context = dict(routing_context)  # copy to avoid mutation
            routing_context["requires_vision"] = True

        # Default provider when routing is not active (mirrors ask() behavior)
        if provider is None and routing_context is None:
            provider = "anthropic"

        return self.call_llm(
            messages=messages,
            provider=provider,
            model=model,
            temperature=temperature,
            routing_context=routing_context,
            **kwargs,
        )

    async def ask_vision_async(
        self,
        prompt: str,
        image: Union[str, bytes],
        image_type: str = "image/png",
        provider: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        routing_context: Optional[Dict[str, Any]] = None,
        cache_prompt: bool = False,
        **kwargs: Any,
    ) -> LLMResponse:
        """Async vision call returning a rich ``LLMResponse``.

        Async counterpart of :meth:`ask_vision`. Constructs the multimodal
        messages list and routes through :meth:`call_llm_async`, so it inherits
        intelligent routing, tiered provider fallback, resilience (retry +
        circuit breaker), and prompt caching — and returns the full
        ``LLMResponse`` (``.text``, ``.resolved_provider``, ``.resolved_model``,
        ``.usage``, ``.finish_reason``) rather than a bare string. Callers that
        need per-call token usage or truncation detection should use this method
        instead of the string-returning :meth:`ask_vision`.

        Prompt caching: vision messages are a single user turn (image + text),
        so the agnostic ``cache_system_prompt`` (which only marks *system*
        messages) does not apply. Instead, ``cache_prompt=True`` attaches an
        Anthropic ``cache_control`` block to the prompt text block (manual
        passthrough) and sets ``routing_context["requires_prompt_caching"]`` so
        routing selects a cache-capable provider (and excludes providers whose
        ``routing.provider_capabilities.<p>.prompt_caching`` is false). For long,
        static extraction/OCR prompts this caches the prompt's input tokens
        across calls — a substantial cost saving. The capability gate is enforced
        downstream against the *resolved* provider, so no pre-validation here.

        Args:
            prompt: Text prompt describing what to analyze.
            image: Image as a file path (str) or raw bytes. Prefer ``bytes`` in
                distributed/containerized environments.
            image_type: MIME type when *image* is bytes (default ``image/png``).
            provider: Optional provider name (defaults to ``'anthropic'`` only
                when routing is not active).
            model: Optional model override (ignored when routing_context is set).
            temperature: Optional temperature override.
            routing_context: Optional routing context for intelligent routing.
                ``requires_vision=True`` is injected automatically; when
                ``cache_prompt`` is set, ``requires_prompt_caching=True`` is too.
            cache_prompt: When True, mark the prompt text block with
                ``cache_control`` and request cache-aware routing.
            **kwargs: Additional provider-specific parameters (e.g. ``max_tokens``).

        Returns:
            ``LLMResponse`` from the provider that actually handled the request.
        """
        image_bytes, mime = self._resolve_image(image, image_type)
        b64 = base64.b64encode(image_bytes).decode("ascii")

        text_block: Dict[str, Any] = {"type": "text", "text": prompt}
        if cache_prompt:
            text_block["cache_control"] = {"type": "ephemeral"}

        messages: List[Dict[str, Any]] = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    },
                    text_block,
                ],
            }
        ]

        # Inject vision/caching routing signals on a copy (never mutate caller's).
        if routing_context is not None or cache_prompt:
            routing_context = dict(routing_context or {})
            routing_context["requires_vision"] = True
            if cache_prompt:
                routing_context["requires_prompt_caching"] = True

        # Default provider only when routing is not active (mirrors ask_vision).
        if provider is None and routing_context is None:
            provider = "anthropic"

        return await self.call_llm_async(
            messages=messages,
            provider=provider,
            model=model,
            temperature=temperature,
            routing_context=routing_context,
            **kwargs,
        )

    def ask(self, prompt: str, provider: Optional[str] = None, **kwargs: Any) -> str:
        """
        Ask the LLM a single plain-string question.

        Convenience wrapper around call_llm() for simple single-turn prompts
        that don't require constructing a messages list.

        Args:
            prompt: The prompt text to send
            provider: Optional provider name (defaults to 'anthropic')
            **kwargs: Additional LLM parameters (e.g. temperature, model)

        Returns:
            Response text string
        """
        provider = provider or "anthropic"
        messages = [{"role": "user", "content": prompt}]
        return self.call_llm(provider=provider, messages=messages, **kwargs)

    async def ask_async(
        self, prompt: str, provider: Optional[str] = None, **kwargs: Any
    ) -> str:
        """Async convenience wrapper mirroring ``ask()`` behavior."""
        provider = provider or "anthropic"
        messages = [{"role": "user", "content": prompt}]
        response = await self.call_llm_async(
            provider=provider, messages=messages, **kwargs
        )
        return response.text

    async def call_llm_many_async(
        self,
        requests: List[LLMRequest],
        max_concurrency: int,
    ) -> List[LLMFanoutResult]:
        """
        Submit many LLM call specs and receive one terminal result per spec.

        Validates the submission before any provider execution:
        - ``requests`` must not be empty.
        - ``request_id`` values must be unique within one submission.
        - ``max_concurrency`` must be an integer >= 1.

        Once execution starts, item failures are captured as ``LLMFanoutResult``
        records with ``status="failed"`` rather than aborting the submission.
        The returned list preserves the same positional order as ``requests``.
        """
        self._validate_fan_out_submission(requests, max_concurrency)

        semaphore = asyncio.Semaphore(max_concurrency)
        tasks = [
            asyncio.ensure_future(self._execute_fan_out_item(spec, semaphore))
            for spec in requests
        ]
        results = await asyncio.gather(*tasks, return_exceptions=False)
        return list(results)

    def _validate_fan_out_submission(
        self,
        requests: List[LLMRequest],
        max_concurrency: int,
    ) -> None:
        """Validate a fan-out submission before any provider execution begins."""
        if not requests:
            raise LLMServiceError(
                "requests must not be empty — at least one LLMRequest is required."
            )
        # Reject bool explicitly: isinstance(True, int) is True in Python.
        if (
            isinstance(max_concurrency, bool)
            or not isinstance(max_concurrency, int)
            or max_concurrency < 1
        ):
            raise LLMServiceError(
                f"max_concurrency must be an integer >= 1, got {max_concurrency!r}."
            )
        seen_ids: set[str] = set()
        for spec in requests:
            if not isinstance(spec.request_id, str) or not spec.request_id:
                raise LLMServiceError(
                    f"request_id must be a non-empty string, got {spec.request_id!r}."
                )
            if spec.request_id in seen_ids:
                raise LLMServiceError(
                    f"Duplicate request_id detected: {spec.request_id!r}. "
                    "Each request_id must be unique within one submission."
                )
            seen_ids.add(spec.request_id)
            if spec.request_options:
                collision = _RESERVED_KEYS & spec.request_options.keys()
                if collision:
                    raise LLMServiceError(
                        f"request_id={spec.request_id!r}: request_options contains reserved "
                        f"keys that collide with call_llm_async parameters: {collision}"
                    )

    async def _execute_fan_out_item(
        self,
        spec: LLMRequest,
        semaphore: asyncio.Semaphore,
    ) -> LLMFanoutResult:
        """Execute one fan-out item through the public ``call_llm_async`` path.

        Calls ``call_llm_async`` directly so that routing, retry, jitter,
        circuit-breaker, fallback, telemetry, and cache-aware behavior are all
        inherited from the single async resilience stack (spec Decision 3).
        Deliberately keeps ``call_llm_async`` as the seam (tests patch it
        directly; see ``test_llm_service_fanout.py``'s "Seam convention"
        module docstring) rather than a lower-level entrypoint -- TD-042's
        budget-refusal fix does not need a new seam, see the
        ``except Exception`` branch below.
        Builds ``LLMFanoutResult`` from the returned ``LLMResponse`` so that
        ``provider``, ``model``, and ``usage`` reflect the resolved values, not
        the requested spec values. Failure-branch construction is delegated to
        ``_fan_out_result_from_budget_refusal`` / ``_fan_out_result_from_resolved_error``
        / ``_fan_out_result_from_exception`` (NFR-F-006) -- see those methods'
        docstrings for the per-branch classification rationale.
        """
        async with semaphore:
            kwargs = dict(spec.request_options)
            try:
                llm_response = await self.call_llm_async(
                    messages=spec.messages,
                    provider=spec.provider,
                    model=spec.model,
                    temperature=spec.temperature,
                    routing_context=spec.routing_context,
                    cache_system_prompt=spec.cache_system_prompt,
                    **kwargs,
                )
                return LLMFanoutResult(
                    request_id=spec.request_id,
                    status="succeeded",
                    resolved_provider=llm_response.resolved_provider,
                    resolved_model=llm_response.resolved_model,
                    text=llm_response.text,
                    text_status=llm_response.text_status,
                    usage=llm_response.usage,
                )
            except LLMResolvedCallError as exc:
                return self._fan_out_result_from_resolved_error(spec, exc)
            except Exception as exc:
                # TD-042: `call_llm_async` already unwrapped a
                # `BudgetGuardRefusal` back to `exc` (its `.original`) before
                # we ever see it here, per REQ-F-003/NFR-F-003 -- so this
                # branch cannot `except BudgetGuardRefusal` directly. Instead,
                # `consume_budget_guard_refusal_context(exc)` does an
                # identity check against a task-scoped ContextVar set at the
                # exact moment `_check_budget_before_dispatch` raised `exc`
                # (`_budget_guard_refusal.py`), one task per fan-out item
                # (`asyncio.ensure_future` per spec in
                # `call_llm_many_async`), so concurrent siblings never see
                # each other's marks. Type-safe by identity, immune to any
                # `__setattr__` pathology on `exc` (unlike the legacy
                # setattr/getattr marker, kept only as a defense-in-depth
                # fallback -- see `_classify_fan_out_exception`).
                if consume_budget_guard_refusal_context(exc):
                    return self._fan_out_result_from_budget_refusal(spec, exc)
                return self._fan_out_result_from_exception(spec, exc)

    def _fan_out_result_from_budget_refusal(
        self, spec: LLMRequest, original: Exception
    ) -> LLMFanoutResult:
        """Build a failed ``LLMFanoutResult`` for a budget-guard refusal
        recognized via ``consume_budget_guard_refusal_context`` (TD-042) --
        a task-scoped ContextVar identity check, not the legacy best-effort
        setattr/getattr marker.

        Sets ``is_budget_refusal=True`` directly -- type-safe (identity
        comparison against the exact exception object the guard raised) and
        immune to the setattr marker's silent-failure mode for host guard
        exceptions with a pathological ``__setattr__``. Emits the same field
        values ``_fan_out_result_from_exception`` would have produced for
        this exception via the marker path (same ``error_type``/``message``/
        ``retryable``/``resolved_provider``/``resolved_model``), so this
        branch is purely additive robustness, not a behavior change for the
        common case.
        """
        return LLMFanoutResult(
            request_id=spec.request_id,
            status="failed",
            resolved_provider=spec.provider,
            resolved_model=spec.model,
            text=None,
            usage=None,
            error=LLMExecutionError(
                error_type=type(original).__name__,
                message=_sanitize_error_message(original),
                # NFR-F-003: a guard refusal must never be reclassified as a
                # transient provider failure -- forced False unconditionally,
                # mirroring _classify_fan_out_exception's marker-path rationale.
                retryable=False,
                is_budget_refusal=True,
            ),
        )

    def _fan_out_result_from_resolved_error(
        self, spec: LLMRequest, exc: LLMResolvedCallError
    ) -> LLMFanoutResult:
        """Build a failed ``LLMFanoutResult`` after routing/fallback resolved
        a concrete provider/model -- preserves that identity in the result.

        No ``is_budget_guard_refusal`` check here -- see
        ``_classify_fan_out_exception``'s docstring for why a budget refusal
        cannot surface as ``LLMResolvedCallError``.
        """
        return LLMFanoutResult(
            request_id=spec.request_id,
            status="failed",
            resolved_provider=exc.resolved_provider,
            resolved_model=exc.resolved_model,
            text=None,
            usage=None,
            error=LLMExecutionError(
                error_type=type(exc.cause).__name__,
                message=_sanitize_error_message(exc.cause),
                retryable=is_retryable(exc.cause),
            ),
        )

    def _fan_out_result_from_exception(
        self, spec: LLMRequest, exc: Exception
    ) -> LLMFanoutResult:
        """Build a failed ``LLMFanoutResult`` for a failure that occurred
        before any provider/model was resolved (validation error, routing
        service unavailable, or a budget-guard refusal -- REQ-F-003 covers
        fan-out, "once per item"; NOT out of scope). Echoes spec values --
        may be ``None``, never fabricated. See ``_classify_fan_out_exception``'s
        docstring for the retryable / is_budget_refusal rationale.
        """
        retryable, is_budget_refusal = self._classify_fan_out_exception(exc)
        return LLMFanoutResult(
            request_id=spec.request_id,
            status="failed",
            resolved_provider=spec.provider,
            resolved_model=spec.model,
            text=None,
            usage=None,
            error=LLMExecutionError(
                error_type=type(exc).__name__,
                message=_sanitize_error_message(exc),
                retryable=retryable,
                is_budget_refusal=is_budget_refusal,
            ),
        )

    def _classify_fan_out_exception(
        self, exc: Exception
    ) -> Tuple[bool, Optional[bool]]:
        """Classify a fan-out item's generic-``Exception`` failure.

        Returns ``(retryable, is_budget_refusal)`` for
        ``_execute_fan_out_item``'s ``except Exception`` branch only -- the
        sibling ``except LLMResolvedCallError`` branch never calls this: a
        budget-guard refusal cannot surface as ``LLMResolvedCallError``
        (T-E05-F06-008 round-4 UAT investigation; verified by tracing the
        direct and fallback-ladder paths as they exist at this rework, not
        assumed) -- ``_check_budget_before_dispatch`` always wraps the
        guard's exception in ``BudgetGuardRefusal`` before it goes anywhere,
        and ``BudgetGuardRefusal`` is not an ``LLMServiceError`` subclass, so
        it is never caught by the except-Exception / except-LLMServiceError
        nets in ``_call_llm_async_direct``, ``_try_fallback_tier``
        (fallback_ladder.py), or ``_dispatch_fallback_ladder`` that would
        otherwise wrap a failure as ``LLMResolvedCallError``.

        TD-042 rework: ``exc`` here has already been unwrapped back to
        ``.original`` by ``call_llm_async`` (REQ-F-003 -- it unwraps for
        every caller, ``_execute_fan_out_item`` included), so this method is
        never reached with a still-wrapped ``BudgetGuardRefusal``; catching
        that type here would therefore be dead code. Instead,
        ``_execute_fan_out_item`` checks
        ``consume_budget_guard_refusal_context(exc)`` *before* calling this
        method at all -- a task-scoped ``ContextVar`` identity check against
        the exact exception object ``_check_budget_before_dispatch`` raised,
        immune to any ``__setattr__`` pathology on ``exc`` -- and short-
        circuits to ``_fan_out_result_from_budget_refusal`` when it matches,
        never reaching this method's ``is_budget_guard_refusal(exc)`` marker
        check for that item. This method's marker check is retained only as
        a **defense-in-depth fallback** (D-2, TD-042 research report) for
        any other call path that reaches ``_classify_fan_out_exception``
        with a marker-stamped exception the ContextVar check didn't already
        catch. If this stack ever changes such that a guard exception could
        be wrapped as ``LLMResolvedCallError``, this paragraph is the first
        place to revisit.

        ``error_type`` intentionally stays ``type(exc).__name__`` unchanged
        even for a refusal -- every other fan-out failure path treats it as
        an exact, unmodified discriminator of the underlying exception class
        (see ``_raise_fallback_exhausted``'s docstring and
        ``test_tc_ac8_07``), so this method never rewrites it. Instead:
        ``retryable`` is forced ``False`` for a marked guard refusal rather
        than left to whatever ``is_retryable(exc)`` returns for the host's
        chosen exception type (NFR-F-003's "must never be reclassified as a
        transient provider failure", T-E05-F06-008 round-4 UAT finding;
        dispatch is already prevented by ``_check_budget_before_dispatch``
        regardless of this flag). ``is_budget_refusal`` is the additive
        discriminator (round-5, UAT Finding 1): ``True`` for a marked
        refusal, ``None`` otherwise -- lets a caller recognize a refusal
        deterministically without relying on ``error_type``.
        """
        if is_budget_guard_refusal(exc):
            return False, True
        return is_retryable(exc), None

    # ------------------------------------------------------------------
    # Batch lifecycle methods (E05-F04 registry-based dispatch)
    # ------------------------------------------------------------------

    # Terminal statuses where cancel is not permitted.
    _TERMINAL_STATUSES = {
        LLMBatchStatus.ENDED,
        LLMBatchStatus.EXPIRED,
        LLMBatchStatus.FAILED,
        LLMBatchStatus.CANCELED,
        LLMBatchStatus.CANCELING,
    }

    def _get_adapter(self, provider: str) -> Any:
        """Return the registered adapter for ``provider`` or raise.

        Provider aliases (e.g. "gemini" → "google", "claude" → "anthropic",
        "gpt" → "openai") are normalized via the same
        ``_provider_utils.normalize_provider`` function used by every other
        LLMService path (N5 / AC-2 / AC-3 contract parity).

        Raises:
            LLMBatchUnsupportedProviderError: When no adapter is registered for
                the requested provider.  The error message names the registered
                providers so callers can discover what is available.
        """
        provider = self._provider_utils.normalize_provider(provider)
        adapter = self._batch_adapters.get(provider)
        if adapter is None:
            registered = list(self._batch_adapters.keys())
            self._logger.error(
                "llm_batch.unsupported_provider provider=%s registered=%s",
                provider,
                registered,
            )
            raise LLMBatchUnsupportedProviderError(
                f"Provider {provider!r} is not registered for batch execution. "
                f"Registered providers: {registered}."
            )
        return adapter

    # Pattern that a valid agentmap_batch_id must satisfy (no path separators).
    _AGENTMAP_BATCH_ID_RE = re.compile(r"^amatch_[a-f0-9]{32}$")

    def _validate_batch_submit_request(
        self, request: LLMBatchSubmitRequest
    ) -> List[Dict[str, Any]]:
        """
        Validate a batch submit request and build the per-spec resolved param
        dicts.  Returns the resolved params list (index-aligned with
        ``request.requests``) so ``submit_batch`` can pass it straight to the
        adapter without re-computing.

        Validation order:
        1. Non-empty requests
        2. Per-spec provider not set (batch-level only — REQ-F-008)
        3. Unique request_ids
        4. Centralized parameter resolution (D-8) — covers all conflict/
           incompatible/max_tokens==0 checks via ``resolve_request_params``
        5. Batch-level max_tokens != 0 (envelope guard)
        6. Registered provider check (raises LLMBatchUnsupportedProviderError)

        Raises:
            LLMServiceError: For validation failures (empty specs, duplicate
                ids, per-spec provider, batch-incompatible params, max_tokens==0,
                conflicting parameter values).
            LLMBatchParamConflictError: When the same logical parameter is set
                on two surfaces with different values (AC-8 / D-8).
            LLMBatchUnsupportedProviderError: For unregistered providers.
        """
        from agentmap.services.llm._param_resolution import build_resolved_params_list

        reject_batch_lifecycle_options(request)

        if not request.requests:
            raise LLMServiceError(
                "requests must not be empty — at least one LLMRequest is required "
                "for batch submission."
            )

        if not isinstance(request.model, str) or not request.model:
            raise LLMServiceError(
                f"model must be a non-empty string, got {request.model!r}."
            )

        # REQ-F-008: provider is batch-level only; reject per-spec provider settings.
        for spec in request.requests:
            if spec.provider is not None and spec.provider != "":
                raise LLMServiceError(
                    f"request_id={spec.request_id!r}: LLMRequest.provider must not be set "
                    "when LLMBatchSubmitRequest.provider is specified. Provider is a "
                    "batch-level concern only (one batch = one adapter)."
                )

        seen_ids: set[str] = set()
        for spec in request.requests:
            if not isinstance(spec.request_id, str) or not spec.request_id:
                raise LLMServiceError(
                    f"request_id must be a non-empty string, got {spec.request_id!r}."
                )
            if spec.request_id in seen_ids:
                raise LLMServiceError(
                    f"Duplicate request_id detected: {spec.request_id!r}. "
                    "Each request_id must be unique within one batch submission."
                )
            seen_ids.add(spec.request_id)

        # D-8: centralized parameter resolution — raises LLMBatchParamConflictError
        # or LLMServiceError for any conflict, incompatible param, or max_tokens==0.
        resolved = build_resolved_params_list(request)

        # Envelope-level max_tokens guard (catches request.max_tokens == 0 before
        # resolution would see it as S3; belt-and-suspenders).
        if request.max_tokens == 0:
            raise LLMServiceError(
                "max_tokens=0 is not supported in batch submissions. "
                "Cache pre-warm (max_tokens=0) is incompatible with batch mode."
            )

        # REQ-F-002: registry-based provider check (raises LLMBatchUnsupportedProviderError).
        self._get_adapter(request.provider)

        return resolved

    def submit_batch(self, request: LLMBatchSubmitRequest) -> LLMBatchHandle:
        """
        Submit a provider-native batch and return a serializable handle.

        Validation order: non-empty specs → unique request_ids → batch-incompatible
        params → registered provider check → max_tokens != 0 → adapter call →
        build handle → persist → return.

        Raises:
            LLMServiceError: For validation failures.
            LLMBatchUnsupportedProviderError: For unsupported providers.
        """
        # _validate_batch_submit_request returns the per-spec resolved param dicts
        # (D-8: centralized resolver, no adapter merging).
        resolved_params = self._validate_batch_submit_request(request)

        # N5: normalize provider alias to canonical key (same function used by
        # sync/async direct paths) so the handle stores the canonical provider name
        # and downstream lookups (poll/fetch/cancel) succeed without re-normalizing.
        canonical_provider = self._provider_utils.normalize_provider(request.provider)
        adapter = self._get_adapter(canonical_provider)
        self._logger.info(
            "llm_batch.submit provider=%s specs=%d",
            canonical_provider,
            len(request.requests),
        )
        provider_batch_id, request_id_map, expires_at = adapter.submit(
            specs=request.requests,
            resolved_params=resolved_params,
        )

        agentmap_batch_id = "amatch_" + uuid4().hex
        handle = LLMBatchHandle(
            agentmap_batch_id=agentmap_batch_id,
            provider_batch_id=provider_batch_id,
            status=LLMBatchStatus.SUBMITTED,
            provider=canonical_provider,
            model=request.model,
            request_id_map=request_id_map,
            expires_at=expires_at,
            # TD-001/F-MED-5: populate the spec-declared created_at field so
            # downstream lifecycle tracking/audit tooling can rely on it.
            created_at=datetime.now(timezone.utc).isoformat(),
        )

        if self._batch_repo is not None:
            self._batch_repo.save(handle)
            self._logger.info(
                "llm_batch.handle_saved agentmap_batch_id=%s path=%s",
                agentmap_batch_id,
                getattr(self._batch_repo, "_batch_dir", "<unknown>"),
            )

        self._record_batch_submit_metric(
            provider=canonical_provider,
            status=handle.status.value,
        )
        self._logger.info(
            "llm_batch.submitted agentmap_batch_id=%s provider_batch_id=%s spec_count=%d",
            agentmap_batch_id,
            provider_batch_id,
            len(request.requests),
        )
        return handle

    def restore_batch(self, handle_data: Dict[str, Any]) -> LLMBatchHandle:
        """
        Restore a batch handle from a serialized dict.

        Validates that the dict contains the required ``provider_batch_id``
        field before constructing the handle.

        Raises:
            LLMServiceError: If ``provider_batch_id`` is absent.
        """
        if (
            "provider_batch_id" not in handle_data
            or not handle_data["provider_batch_id"]
        ):
            raise LLMServiceError(
                "Cannot restore batch handle: 'provider_batch_id' is missing or "
                "empty in the provided handle dict."
            )

        # Validate agentmap_batch_id format (F-HIGH-2): prevent path traversal.
        # The id must match ^amatch_[a-f0-9]{32}$ — no slashes, dots, or other
        # path components that could escape the batch directory.
        agentmap_batch_id = handle_data.get("agentmap_batch_id", "")
        if not self._AGENTMAP_BATCH_ID_RE.match(agentmap_batch_id):
            raise LLMServiceError(
                f"Cannot restore batch handle: agentmap_batch_id "
                f"{agentmap_batch_id!r} is invalid. Expected format: "
                "amatch_<32 hex chars> (e.g. amatch_0a1b...c2d3)."
            )

        try:
            return LLMBatchHandle.from_dict(handle_data)
        except KeyError as exc:
            raise LLMServiceError(
                f"Cannot restore batch handle: missing required field {exc}. "
                "See LLMBatchHandle.to_dict()/from_dict() in "
                "agentmap.models.llm_batch for the expected schema."
            ) from exc
        except ValueError as exc:
            raise LLMServiceError(
                f"Cannot restore batch handle: invalid field value ({exc}). "
                "See LLMBatchHandle.to_dict()/from_dict() in "
                "agentmap.models.llm_batch for the expected schema."
            ) from exc

    def poll_batch(self, handle: LLMBatchHandle) -> LLMBatchHandle:
        """
        Poll the provider for current batch status and return an updated handle.

        Dispatches through the provider→adapter registry.  Adapters return an
        already-normalized ``LLMBatchStatus``; the service performs zero enum
        mapping (REQ-F-003).

        Raises:
            LLMBatchExpiredError: If the handle is already in EXPIRED status.
            LLMBatchUnsupportedProviderError: If handle.provider is not registered.
        """
        if handle.status == LLMBatchStatus.EXPIRED:
            self._logger.warning(
                "llm_batch.expired_operation handle_id=%s", handle.agentmap_batch_id
            )
            raise LLMBatchExpiredError(
                f"Batch {handle.agentmap_batch_id!r} has expired. "
                "Results are no longer available."
            )

        adapter = self._get_adapter(handle.provider)
        self._logger.info(
            "llm_batch.poll provider=%s status=%s",
            handle.provider,
            handle.status.value,
        )
        poll_result = adapter.poll(handle.provider_batch_id)

        updated = LLMBatchHandle(
            agentmap_batch_id=handle.agentmap_batch_id,
            provider_batch_id=handle.provider_batch_id,
            status=poll_result.status,
            provider=handle.provider,
            model=handle.model,
            request_id_map=handle.request_id_map,
            results_url=poll_result.results_url or handle.results_url,
            result_ref=poll_result.result_ref or handle.result_ref,
            expires_at=poll_result.expires_at or handle.expires_at,
            ended_at=poll_result.ended_at,
            request_counts=poll_result.request_counts,
            created_at=handle.created_at,
        )

        if self._batch_repo is not None:
            self._batch_repo.save(updated)

        self._record_batch_poll_metric(
            provider=handle.provider,
            status=updated.status.value,
        )
        self._logger.info(
            "llm_batch.polled agentmap_batch_id=%s status=%s processing=%s succeeded=%s",
            handle.agentmap_batch_id,
            updated.status.value,
            updated.request_counts.processing if updated.request_counts else None,
            updated.request_counts.succeeded if updated.request_counts else None,
        )
        return updated

    def cancel_batch(self, handle: LLMBatchHandle) -> LLMBatchHandle:
        """
        Request cancellation of an active batch.

        Raises:
            LLMBatchCancelNotSupportedError: If the provider does not support
                cancel (REQ-F-009e — distinct message from terminal-state case).
            LLMBatchCancelNotSupportedError: If the handle is already in a
                terminal status (distinct message from provider-not-supported).
        """
        adapter = self._get_adapter(handle.provider)

        # F5 / REQ-F-009e: check terminal state FIRST so a terminal batch on any
        # provider (including one where supports_cancel=False) gets the more
        # accurate "terminal state" message rather than "provider does not support
        # cancel".  The two conditions are distinct and the batch state is the
        # more specific diagnosis when both would apply.
        if handle.status in self._TERMINAL_STATUSES:
            self._logger.warning(
                "llm_batch.cancel_rejected agentmap_batch_id=%s status=%s",
                handle.agentmap_batch_id,
                handle.status.value,
            )
            raise LLMBatchCancelNotSupportedError(
                f"Cannot cancel batch {handle.agentmap_batch_id!r}: "
                f"current status is {handle.status.value!r} (terminal state)."
            )

        # REQ-F-009e: provider capability check (after terminal check so terminal
        # state is always the more specific diagnosis).
        if not getattr(adapter, "supports_cancel", True):
            self._logger.warning(
                "llm_batch.cancel_not_supported provider=%s handle_id=%s",
                handle.provider,
                handle.agentmap_batch_id,
            )
            raise LLMBatchCancelNotSupportedError(
                f"Provider {handle.provider!r} does not support cancel. "
                f"Cannot cancel batch {handle.agentmap_batch_id!r}."
            )

        self._logger.info(
            "llm_batch.cancel_requested agentmap_batch_id=%s",
            handle.agentmap_batch_id,
        )
        self._record_batch_cancel_metric(
            provider=handle.provider,
            status=handle.status.value,
        )
        adapter.cancel(handle.provider_batch_id)
        return self.poll_batch(handle)

    def fetch_batch_results(self, handle: LLMBatchHandle) -> List[LLMBatchResult]:
        """
        Retrieve completed batch results keyed by caller ``request_id``.

        Delegates to the adapter which yields ``LLMBatchResult`` items
        with ``request_id`` already restored from the request_id_map.

        Raises:
            LLMBatchExpiredError: If the handle is in EXPIRED status.
            LLMBatchNotReadyError: If the handle status is not ``"ended"``.
        """
        if handle.status == LLMBatchStatus.EXPIRED:
            self._logger.warning(
                "llm_batch.expired_operation handle_id=%s", handle.agentmap_batch_id
            )
            raise LLMBatchExpiredError(
                f"Batch {handle.agentmap_batch_id!r} has expired. "
                "Results are no longer available."
            )

        if handle.status != LLMBatchStatus.ENDED:
            raise LLMBatchNotReadyError(
                f"Batch {handle.agentmap_batch_id!r} is not yet ready for result "
                f"retrieval (current status: {handle.status.value!r}). "
                "Poll until status == 'ended' before fetching results."
            )

        # Adapter-aware fetch readiness (spec §1.3 / D-7).
        # The universal results_url guard is intentionally removed here:
        #   - Anthropic: fetches by provider_batch_id (results_url is advisory)
        #   - OpenAI: requires result_ref (output_file_id), not results_url
        #   - Gemini inline: requires neither — re-retrieves the job object
        # Each adapter is authoritative over its own readiness check.
        adapter = self._get_adapter(handle.provider)
        records = list(
            adapter.fetch_results(
                handle.provider_batch_id,
                handle.request_id_map,
                result_ref=handle.result_ref,
            )
        )

        self._logger.info(
            "llm_batch.results_fetched agentmap_batch_id=%s item_count=%d",
            handle.agentmap_batch_id,
            len(records),
        )
        self._record_batch_results_fetched_metric(
            provider=handle.provider,
            status=handle.status.value,
        )
        return records

    def delete_batch(self, handle: LLMBatchHandle) -> bool:
        """
        Delete the persisted handle file for ``handle`` (TD-001, spec §1.5).

        A no-op returning ``False`` when no batch repository is configured
        (matching the ``self._batch_repo is not None`` guard used by
        ``submit_batch``/``poll_batch``). Idempotent — deleting an
        already-absent handle returns ``False`` rather than raising.
        """
        if self._batch_repo is None:
            return False

        deleted = self._batch_repo.delete(handle.agentmap_batch_id)
        self._logger.info(
            "llm_batch.handle_deleted agentmap_batch_id=%s deleted=%s",
            handle.agentmap_batch_id,
            deleted,
        )
        return deleted

    # ------------------------------------------------------------------
    # Async surfaces (REQ-F-006) — wrap sync methods via asyncio.to_thread
    # ------------------------------------------------------------------

    async def asubmit_batch(self, request: "LLMBatchSubmitRequest") -> "LLMBatchHandle":
        """Async wrapper for :meth:`submit_batch` (runs off event-loop thread)."""
        return await asyncio.to_thread(self.submit_batch, request)

    async def apoll_batch(self, handle: "LLMBatchHandle") -> "LLMBatchHandle":
        """Async wrapper for :meth:`poll_batch` (runs off event-loop thread)."""
        return await asyncio.to_thread(self.poll_batch, handle)

    async def acancel_batch(self, handle: "LLMBatchHandle") -> "LLMBatchHandle":
        """Async wrapper for :meth:`cancel_batch` (runs off event-loop thread)."""
        return await asyncio.to_thread(self.cancel_batch, handle)

    async def afetch_batch_results(
        self, handle: "LLMBatchHandle"
    ) -> "List[LLMBatchResult]":
        """Async wrapper for :meth:`fetch_batch_results` (runs off event-loop thread)."""
        return await asyncio.to_thread(self.fetch_batch_results, handle)

    async def adelete_batch(self, handle: "LLMBatchHandle") -> bool:
        """Async wrapper for :meth:`delete_batch` (runs off event-loop thread)."""
        return await asyncio.to_thread(self.delete_batch, handle)

    async def wait_for_batch(
        self,
        handle: "LLMBatchHandle",
        *,
        poll_interval: float = 5.0,
        timeout: "Optional[float]" = None,
    ) -> "LLMBatchHandle":
        """Poll until the batch reaches a terminal status or timeout expires.

        Uses capped exponential backoff between polls.  Raises
        ``LLMBatchExpiredError`` immediately when the handle is already EXPIRED
        (no polling needed).  Raises ``TimeoutError`` when ``timeout`` seconds
        elapse without reaching a terminal status.

        Args:
            handle: The batch handle to watch.
            poll_interval: Initial poll interval in seconds (default 5).
            timeout: Maximum total wait in seconds.  ``None`` (default) means
                wait indefinitely — the call returns only when a terminal status
                is reached or an exception is raised by the adapter.

        Raises:
            LLMBatchExpiredError: If the handle status is EXPIRED before polling.
            TimeoutError: If timeout is set and elapses without reaching a
                terminal status.
        """
        if handle.status == LLMBatchStatus.EXPIRED:
            self._logger.warning(
                "llm_batch.expired_operation handle_id=%s", handle.agentmap_batch_id
            )
            raise LLMBatchExpiredError(
                f"Batch {handle.agentmap_batch_id!r} has already expired."
            )

        import time

        _TERMINAL = {
            LLMBatchStatus.ENDED,
            LLMBatchStatus.FAILED,
            LLMBatchStatus.EXPIRED,
            LLMBatchStatus.CANCELED,
        }
        # F6: timeout=None means "no deadline" — wait indefinitely.
        deadline = None if timeout is None else time.monotonic() + timeout
        interval = poll_interval

        current = handle
        while current.status not in _TERMINAL:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._logger.warning(
                        "llm_batch.wait_timeout handle_id=%s timeout_s=%s",
                        handle.agentmap_batch_id,
                        timeout,
                    )
                    raise TimeoutError(
                        f"wait_for_batch timed out after {timeout}s for batch "
                        f"{handle.agentmap_batch_id!r} "
                        f"(last status: {current.status.value!r})."
                    )
                await asyncio.sleep(min(interval, remaining))
            else:
                await asyncio.sleep(interval)
            current = await self.apoll_batch(current)
            # Capped exponential backoff (max 60 s).
            interval = min(interval * 2, 60.0)

        return current

    def submit_and_wait(
        self,
        request: "LLMBatchSubmitRequest",
        *,
        poll_interval: float = 5.0,
        timeout: "Optional[float]" = None,
    ) -> "LLMBatchHandle":
        """Submit a batch and synchronously wait until it reaches a terminal status.

        Convenience wrapper combining :meth:`submit_batch` and
        :meth:`wait_for_batch`. Sync-context only.

        Raises:
            TimeoutError: If timeout elapses before the batch terminates.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise LLMServiceError(
                "submit_and_wait cannot run inside an active event loop; "
                "use asubmit_batch() + await wait_for_batch() from async contexts."
            )
        handle = self.submit_batch(request)
        return asyncio.run(
            self.wait_for_batch(handle, poll_interval=poll_interval, timeout=timeout)
        )

    def batch_capabilities(self, provider: str) -> Dict[str, Any]:
        """Return capability information for a registered provider.

        Reads the adapter's ``provider_name`` and ``supports_cancel`` attributes
        plus static per-provider metadata.

        Returns a dict whose keys match the ``LLMServiceProtocol`` contract:
        ``supports_cancel`` (bool), ``provider_name`` (str), ``supported`` (bool),
        ``completion_window`` (str), ``partial_fetch`` (bool).

        Raises:
            LLMBatchUnsupportedProviderError: If the provider is not registered.
        """
        adapter = self._get_adapter(provider)
        return {
            "supported": True,
            "supports_cancel": bool(getattr(adapter, "supports_cancel", False)),
            "provider_name": getattr(adapter, "provider_name", provider),
            "completion_window": "24h",
            "partial_fetch": False,
        }

    @staticmethod
    def results_by_request_id(
        records: "List[LLMBatchResult]",
    ) -> "Dict[str, LLMBatchResult]":
        """Index a list of result records by their ``request_id``.

        Args:
            records: Records returned by :meth:`fetch_batch_results`.

        Returns:
            Dict mapping ``request_id`` → ``LLMBatchResult``.
        """
        return {
            record.request_id: record
            for record in records
            if record.request_id is not None and record.request_id != ""
        }

    @staticmethod
    def reconcile_batch_results(
        submitted_request_ids: "List[str]",
        records: "List[LLMBatchResult]",
    ) -> "Dict[str, Optional[LLMBatchResult]]":
        """Report reconciliation between submitted request_ids and returned records.

        Identifies request_ids that have no returned record (missing from results).
        This satisfies REQ-F-009c: a caller can detect silent data loss where a
        spec was submitted but the provider returned no result for it.

        Args:
            submitted_request_ids: The list of request_ids submitted in the batch.
            records: Records returned by :meth:`fetch_batch_results`.

        Returns:
            Dict mapping every submitted ``request_id`` to its
            ``LLMBatchResult`` if one was returned, or ``None`` if the
            request_id has no corresponding record in ``records``.  A ``None``
            value signals a missing result that the caller should investigate.
        """
        by_id = {record.request_id: record for record in records}
        return {
            request_id: by_id.get(request_id) for request_id in submitted_request_ids
        }

    @staticmethod
    def _extract_llm_usage(response: Any) -> Optional[LLMUsage]:
        """Extract a normalized ``LLMUsage`` from an LLM provider response.

        Returns ``None`` when no usage metadata is available or when
        ``usage_metadata`` is present but all fields fail coercion.  Per-field
        coercion failures return ``None`` for that field (not for the whole
        ``LLMUsage``) so that a malformed token count never converts a successful
        provider response into a failed ``LLMFanoutResult``.

        Two-path extraction for ``cache_read_input_tokens`` (REQ-F-004):
          1. Flat key: ``usage_metadata.cache_read_input_tokens`` (Anthropic-style).
          2. Nested fallback: ``usage_metadata.input_token_details.cache_read``
             (OpenAI-style, where the LangChain adapter exposes cached token
             counts under the ``input_token_details`` object).

        Precedence rule: the flat ``cache_read_input_tokens`` value is used when
        it is non-None; the nested ``input_token_details.cache_read`` value is
        used only when the flat key is absent or None. This matches the
        Anthropic-first convention already established for other cache fields.
        """
        usage_metadata = getattr(response, "usage_metadata", None)
        if usage_metadata is None:
            return None

        def _to_int(val: Any) -> Optional[int]:
            if val is None:
                return None
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        def _get(key: str) -> Optional[int]:
            if isinstance(usage_metadata, dict):
                return _to_int(usage_metadata.get(key))
            return _to_int(getattr(usage_metadata, key, None))

        # Flat key first (Anthropic-style); fall back to OpenAI nested path.
        flat_cache_read = _get("cache_read_input_tokens")
        if flat_cache_read is None:
            # OpenAI: usage_metadata["input_token_details"]["cache_read"]
            # LangChain normalizes AIMessage.usage_metadata as a dict (UsageMetadata
            # TypedDict); the nested sub-dict uses key "cache_read" (InputTokenDetails
            # TypedDict), not an object attribute "cached_tokens".
            if isinstance(usage_metadata, dict):
                details = usage_metadata.get("input_token_details")
            else:
                details = getattr(usage_metadata, "input_token_details", None)

            if isinstance(details, dict):
                nested_cached = details.get("cache_read")
            else:
                nested_cached = getattr(details, "cache_read", None)
            cache_read_input_tokens = _to_int(nested_cached)
        else:
            cache_read_input_tokens = flat_cache_read

        return LLMUsage(
            input_tokens=_get("input_tokens"),
            output_tokens=_get("output_tokens"),
            cache_creation_input_tokens=_get("cache_creation_input_tokens"),
            cache_read_input_tokens=cache_read_input_tokens,
        )

    @staticmethod
    def _extract_finish_reason(response: Any) -> Optional[str]:
        """Extract the provider's normalized stop/finish reason, if any.

        Reads ``response.response_metadata`` and returns the first of
        ``stop_reason`` (Anthropic) or ``finish_reason`` (OpenAI Chat
        Completions / Google) that is present. For OpenAI Responses API
        replies, maps ``status == "incomplete"`` to
        ``incomplete_details.reason`` (or ``"incomplete"``), and maps
        ``"failed"`` / ``"cancelled"`` similarly while leaving ``"completed"``
        as normal (``None``).
        """
        resp_meta = getattr(response, "response_metadata", None)
        if not isinstance(resp_meta, dict):
            return None
        value = resp_meta.get("stop_reason")
        if value is None:
            value = resp_meta.get("finish_reason")
        if value is not None:
            return str(value)
        status = resp_meta.get("status")
        if status in {"incomplete", "failed", "cancelled"}:
            details = resp_meta.get("incomplete_details")
            reason = details.get("reason") if isinstance(details, Mapping) else None
            return str(reason) if reason else str(status)
        return None

    def get_available_providers(self) -> List[str]:
        """
        Public method to get available providers.

        Returns:
            List of available provider names
        """
        return self._provider_utils.get_available_providers()

    # ------------------------------------------------------------------
    # Telemetry helpers (error-isolated, silent no-op when disabled)
    # ------------------------------------------------------------------

    def _set_span_status_ok(self, span: Any) -> None:
        """Set span status to OK using a function-level OTEL import.

        Guards: short-circuits if span is None.
        Error isolation: catches all exceptions (including ImportError).
        """
        if span is None:
            return
        try:
            from opentelemetry.trace import StatusCode

            span.set_status(StatusCode.OK)
        except Exception:
            pass

    def _set_current_span_attributes(self, attributes: Dict[str, Any]) -> None:
        """Set attributes on the current recording span (silent no-op on failure).

        Encapsulates the function-level OTEL import + span access pattern
        (ADR-E02F03-002). Guards: short-circuits if _telemetry_service is None.
        """
        if self._telemetry_service is None:
            return
        try:
            import opentelemetry.trace as trace_api

            current_span = trace_api.get_current_span()
            if current_span and current_span.is_recording():
                self._telemetry_service.set_span_attributes(current_span, attributes)
        except Exception:
            pass

    def _record_cost_span_attribute(self, cost: Optional[LLMCostBreakdown]) -> None:
        """Record the cost span attribute (REQ-F-010), error-isolated.

        No-op when ``cost`` is ``None`` -- absence is meaningful (unpriced
        call), never a fabricated zero. Reuses ``_set_current_span_attributes``,
        which already short-circuits when telemetry is disabled and swallows
        any telemetry-side failure so a spend-incurring call is never failed
        by an observability defect.
        """
        if cost is None:
            return
        self._set_current_span_attributes({GEN_AI_USAGE_COST: float(cost.total_cost)})

    def _record_span_exception_safe(self, span: Any, exception: Exception) -> None:
        """Record exception on span safely. No-op on failure.

        TD-030: credential-shaped substrings (api keys, bearer tokens) in
        *exception*'s message are scrubbed by
        ``OTELTelemetryService.record_exception()`` before anything reaches
        the span -- that is the single centralized redaction point shared
        by all three telemetry wrappers (sync, async, streaming) that call
        this method. Callers do not need to pre-sanitize *exception*.
        """
        if span is None or self._telemetry_service is None:
            return
        try:
            self._telemetry_service.record_exception(span, exception)
        except Exception:
            pass

    def _build_llm_span_initial_attributes(
        self, provider: Optional[str], model: Optional[str]
    ) -> Dict[str, Any]:
        """Build the initial ``gen_ai.*`` span attributes for an LLM call span.

        TD-043: extracted from the sync/async/streaming telemetry wrappers,
        which all built this same 1-2 key dict from the caller-supplied
        (pre-routing) provider/model before opening the span. Absent values
        are omitted rather than written as ``None``/empty string.
        """
        initial_attributes: Dict[str, Any] = {}
        if provider:
            initial_attributes[GEN_AI_SYSTEM] = self._provider_utils.normalize_provider(
                provider
            )
        if model:
            initial_attributes[GEN_AI_REQUEST_MODEL] = model
        return initial_attributes

    def _record_llm_call_exception_safe(self, span: Any, exception: Exception) -> None:
        """Record an LLM-call exception on *span*, substituting a safe marker
        for budget-guard refusals.

        TD-043: extracted from the sync/async/streaming telemetry wrappers'
        identical ``except Exception as e`` handling. Preserves TD-030's
        credential-redaction fix exactly: a ``BudgetGuardRefusal`` still
        carries the host guard's raw exception via ``__cause__`` at this
        point, so it is replaced with ``telemetry_safe_marker(e)`` (a
        class-name-only marker) before being handed to
        ``_record_span_exception_safe`` -- span telemetry must never export
        host budget/business data. Non-refusal exceptions are recorded as-is.
        This does not read or mutate the TD-042 ContextVar; it only branches
        on ``isinstance(e, BudgetGuardRefusal)``, identical to the pre-TD-043
        inline checks.
        """
        if isinstance(exception, AttemptLifecycleRefusal):
            self._record_span_exception_safe(span, Exception(str(exception)))
        elif isinstance(exception, BudgetGuardRefusal):
            self._record_span_exception_safe(span, telemetry_safe_marker(exception))
        else:
            self._record_span_exception_safe(span, exception)

    @staticmethod
    def _extract_token_counts(response: Any) -> Tuple[Optional[int], Optional[int]]:
        """Extract (input_tokens, output_tokens) from an LLM response.

        Returns (None, None) when token data is unavailable.
        """
        usage_metadata = getattr(response, "usage_metadata", None)
        if usage_metadata is None:
            return None, None
        if isinstance(usage_metadata, dict):
            return (
                usage_metadata.get("input_tokens"),
                usage_metadata.get("output_tokens"),
            )
        return (
            getattr(usage_metadata, "input_tokens", None),
            getattr(usage_metadata, "output_tokens", None),
        )

    @staticmethod
    def _extract_provider_request_id(
        response_metadata: Dict[str, Any], provider: str
    ) -> Optional[str]:
        """Extract the provider-specific request ID from response metadata.

        Each LLM provider returns request IDs in different locations:
        - Anthropic: response_metadata["id"] (e.g. "msg_01XFDUDYJgAACzvnptvVoYEL")
        - OpenAI: response_metadata["headers"]["x-request-id"]
        - Google: response_metadata["request_id"] (when available)

        Returns None when the ID is not found.
        """
        if not response_metadata:
            return None

        if provider == "anthropic":
            # Anthropic puts message ID directly in metadata
            return _metadata_string(response_metadata, "id")

        if provider in {"openai", "openrouter"}:
            # OpenAI / OpenRouter put request ID in response headers; fall back to
            # response_metadata["id"] (e.g. "resp_..." or "gen-...") when absent.
            headers = response_metadata.get("headers", {})
            if isinstance(headers, Mapping):
                request_id = _metadata_string(headers, "x-request-id")
                if request_id:
                    return request_id
            return _metadata_string(response_metadata, "id")

        if provider == "google":
            return _metadata_string(response_metadata, "request_id")

        # Generic fallback: try common keys
        for key in ("id", "request_id", "x-request-id"):
            value = _metadata_string(response_metadata, key)
            if value:
                return value

        return None

    @staticmethod
    def _extract_provider_reported_cost(
        response: Any, provider: str
    ) -> Optional[Decimal]:
        """Extract provider-reported cost from response metadata (OpenRouter)."""
        if provider != "openrouter":
            return None
        resp_meta = getattr(response, "response_metadata", None)
        if not isinstance(resp_meta, Mapping):
            return None
        token_usage = resp_meta.get("token_usage")
        if not isinstance(token_usage, Mapping):
            return None
        return parse_non_negative_decimal(token_usage.get("cost"))

    def _record_llm_response_attributes(
        self, response: Any, provider: str, model: str = "unknown"
    ) -> None:
        """Extract and record token counts and response model from LLM response.

        Also records token count metrics when instruments are available.
        Guards: short-circuits if telemetry_service is None.
        Error isolation: catches all exceptions silently.
        """
        if self._telemetry_service is None:
            return
        try:
            input_tokens, output_tokens = self._extract_token_counts(response)

            attributes: Dict[str, Any] = {}
            if input_tokens is not None:
                attributes[GEN_AI_USAGE_INPUT_TOKENS] = int(input_tokens)
            if output_tokens is not None:
                attributes[GEN_AI_USAGE_OUTPUT_TOKENS] = int(output_tokens)

            response_metadata = getattr(response, "response_metadata", None)
            if response_metadata and isinstance(response_metadata, dict):
                response_model = response_metadata.get(
                    "model_name"
                ) or response_metadata.get("model")
                if response_model:
                    attributes[GEN_AI_RESPONSE_MODEL] = response_model

                request_id = self._extract_provider_request_id(
                    response_metadata, provider
                )
                if request_id:
                    attributes[GEN_AI_PROVIDER_REQUEST_ID] = request_id

                fingerprint = response_metadata.get("system_fingerprint")
                if fingerprint:
                    attributes[GEN_AI_SYSTEM_FINGERPRINT] = fingerprint

            if attributes:
                self._set_current_span_attributes(attributes)

            self._record_token_metrics(input_tokens, output_tokens, provider, model)
        except Exception:
            pass

    def _capture_llm_content(
        self,
        span: Any,
        messages: List[LLMMessage],
        result: str,
    ) -> None:
        """Optionally capture prompt/response content on the span.

        Flags ``_capture_llm_prompts`` and ``_capture_llm_responses``
        default to False (privacy-safe).  Content is truncated to 4096
        characters.

        Guards: short-circuits if telemetry_service is None.
        Error isolation: catches all exceptions silently.
        """
        if self._telemetry_service is None:
            return
        try:
            if getattr(self, "_capture_llm_prompts", False) and messages:
                prompt_text = self._message_utils.extract_prompt_from_messages(messages)
                value = prompt_text[:4096]
                self._telemetry_service.set_span_attributes(
                    span, {GEN_AI_PROMPT_CONTENT: value}
                )
            if getattr(self, "_capture_llm_responses", False) and result:
                value = str(result)[:4096]
                self._telemetry_service.set_span_attributes(
                    span, {GEN_AI_RESPONSE_CONTENT: value}
                )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Metrics recording helpers (error-isolated, silent no-op when disabled)
    # ------------------------------------------------------------------

    def _record_duration_metric(
        self, duration: float, provider: str, model: str
    ) -> None:
        """Record LLM call duration on the histogram instrument.

        Guards: short-circuits if telemetry_service is None.
        Error isolation: catches all exceptions silently.
        """
        if self._telemetry_service is None or self._metric_duration is None:
            return
        try:
            self._metric_duration.record(
                duration,
                {METRIC_DIM_PROVIDER: provider, METRIC_DIM_MODEL: model},
            )
        except Exception:
            pass

    def _record_token_metrics(
        self,
        input_tokens: Any,
        output_tokens: Any,
        provider: str,
        model: str,
    ) -> None:
        """Record token count metrics when available.

        Guards: short-circuits if telemetry_service is None.
        Error isolation: catches all exceptions silently.
        """
        if self._telemetry_service is None:
            return
        try:
            dims = {METRIC_DIM_PROVIDER: provider, METRIC_DIM_MODEL: model}
            if input_tokens is not None and self._metric_tokens_input is not None:
                self._metric_tokens_input.add(int(input_tokens), dims)
            if output_tokens is not None and self._metric_tokens_output is not None:
                self._metric_tokens_output.add(int(output_tokens), dims)
        except Exception:
            pass

    def _record_error_metric(self, error: Any, provider: str, model: str) -> None:
        """Record LLM error on the error counter.

        The error_type dimension is derived from the classified exception
        class name.

        Guards: short-circuits if telemetry_service is None.
        Error isolation: catches all exceptions silently.
        """
        if self._telemetry_service is None or self._metric_errors is None:
            return
        try:
            error_type = type(error).__name__
            self._metric_errors.add(
                1,
                {
                    METRIC_DIM_PROVIDER: provider,
                    METRIC_DIM_MODEL: model,
                    METRIC_DIM_ERROR_TYPE: error_type,
                },
            )
        except Exception:
            pass

    def _record_batch_metric(self, metric: Any, provider: str, status: str) -> None:
        """Record a batch lifecycle counter with provider/status dimensions."""
        if self._telemetry_service is None or metric is None:
            return
        try:
            metric.add(
                1,
                {
                    METRIC_DIM_PROVIDER: provider,
                    METRIC_DIM_BATCH_STATUS: status,
                },
            )
        except Exception:
            pass

    def _record_batch_submit_metric(self, provider: str, status: str) -> None:
        """Record one batch submit event."""
        self._record_batch_metric(self._metric_batch_submitted, provider, status)

    def _record_batch_poll_metric(self, provider: str, status: str) -> None:
        """Record one batch poll event."""
        self._record_batch_metric(self._metric_batch_poll, provider, status)

    def _record_batch_results_fetched_metric(self, provider: str, status: str) -> None:
        """Record one batch result-fetch event."""
        self._record_batch_metric(self._metric_batch_results_fetched, provider, status)

    def _record_batch_cancel_metric(self, provider: str, status: str) -> None:
        """Record one batch cancel request event."""
        self._record_batch_metric(self._metric_batch_cancel, provider, status)

    def _record_fallback_metric(self, tier: str) -> None:
        """Record a fallback activation on the fallback counter.

        Guards: short-circuits if telemetry_service is None.
        Error isolation: catches all exceptions silently.
        """
        if self._telemetry_service is None or self._metric_fallback is None:
            return
        try:
            self._metric_fallback.add(1, {METRIC_DIM_TIER: tier})
        except Exception:
            pass

    def _record_circuit_breaker_metric_on_open(self, provider: str, model: str) -> None:
        """Increment circuit breaker gauge when a circuit opens.

        Checks whether the circuit is now open after a failure was recorded.
        Guards: short-circuits if telemetry_service is None.
        Error isolation: catches all exceptions silently.
        """
        if self._telemetry_service is None or self._metric_circuit_breaker is None:
            return
        try:
            if self._circuit_breaker.is_open(provider, model):
                self._metric_circuit_breaker.add(1)
        except Exception:
            pass

    def _record_circuit_breaker_metric_on_close(
        self, was_open: bool, provider: str, model: str
    ) -> None:
        """Decrement circuit breaker gauge when a circuit closes.

        Called after record_success(); checks the transition from open
        to closed state.

        Guards: short-circuits if telemetry_service is None.
        Error isolation: catches all exceptions silently.
        """
        if self._telemetry_service is None or self._metric_circuit_breaker is None:
            return
        try:
            if was_open and not self._circuit_breaker.is_open(provider, model):
                self._metric_circuit_breaker.add(-1)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # E06-F03: Streaming entry point skeleton
    # Five sibling methods mirroring the non-streaming async chain.
    # Non-streaming methods are byte-untouched (REQ-NF-001, SC-2c).
    # ------------------------------------------------------------------

    async def call_llm_stream_async(
        self,
        messages: List[LLMMessage],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        routing_context: Optional[Dict[str, Any]] = None,
        cache_system_prompt: bool = False,
        *,
        attempt_lifecycle: Optional[LLMAttemptLifecycleProtocol] = None,
        **kwargs: Any,
    ) -> AsyncIterator[LLMStreamChunk]:
        """Stream text and a terminal result with invocation-scoped logging.

        With ``attempt_lifecycle``, every physical attempt is admitted before
        its request is sent and settled exactly once, however the stream ends
        (see ``GovernedStreamAttempt``). Unwrap budget and lifecycle refusals
        here so internal marker types do not escape to stream callers.
        """
        args = (
            messages,
            provider,
            model,
            temperature,
            routing_context,
            cache_system_prompt,
            kwargs,
        )
        configured = getattr(self, "_attempt_lifecycle", None)
        logger = configured if isinstance(configured, LLMAttemptFileLogger) else None
        host = None if logger is not None else configured
        lifecycle = compose_attempt_lifecycles(attempt_lifecycle, host)
        if attempt_lifecycle is not None and logger is not None:
            lifecycle = compose_attempt_lifecycles(lifecycle, logger)
        if lifecycle is not None:
            governed = self._governed_stream(lifecycle, args)
            try:
                async for chunk in governed:
                    yield chunk
            finally:
                await governed.aclose()
            return
        logger_token = _file_attempt_logger.set(logger)
        try:
            async for chunk in self._isolated_stream(args):
                yield chunk
        finally:
            _file_attempt_logger.reset(logger_token)

    async def _governed_stream(
        self,
        lifecycle: Optional[LLMAttemptLifecycleProtocol],
        args: Tuple[Any, ...],
    ) -> AsyncGenerator[LLMStreamChunk, None]:
        """Hold the invocation lease and settle before it is released."""
        lease = self._client_factory.begin_governed_invocation()
        governed = self._isolated_stream(args, lifecycle, lease)
        try:
            async for chunk in governed:
                yield chunk
        finally:
            try:
                await governed.aclose()
            finally:
                lease.release()

    def _isolated_stream(
        self,
        args: Tuple[Any, ...],
        lifecycle: Optional[LLMAttemptLifecycleProtocol] = None,
        lease: Any = None,
    ) -> Any:
        (
            messages,
            provider,
            model,
            temperature,
            routing_context,
            cache_system_prompt,
            kwargs,
        ) = args
        return isolated_llm_stream(
            lambda: create_llm_stream_async(
                (messages, provider, model, temperature, routing_context),
                cache_system_prompt,
                kwargs,
                self._call_llm_stream_async_with_telemetry,
                self._call_llm_stream_async_core,
                self._telemetry_service is not None,
            ),
            lifecycle,
            lease,
        )

    async def _close_async_stream_preserving_primary(
        self, stream: Any, primary_error: Optional[BaseException]
    ) -> None:
        await close_async_stream_preserving_primary(stream, primary_error)

    def _get_stream_fallback_client(self, provider: str, config: Dict[str, Any]) -> Any:
        """Match SDK retries to the logger's per-attempt accounting mode."""
        if isinstance(getattr(self, "_attempt_lifecycle", None), LLMAttemptFileLogger):
            return self._client_factory.get_or_create_client(
                provider, config, single_dispatch=True
            )
        return self._client_factory.get_or_create_client(provider, config)

    async def _call_llm_stream_async_with_telemetry(
        self,
        messages: List[LLMMessage],
        provider: Optional[str],
        model: Optional[str],
        temperature: Optional[float],
        routing_context: Optional[Dict[str, Any]],
        **kwargs: Any,
    ) -> AsyncGenerator[LLMStreamChunk, None]:
        """Streaming telemetry wrapper — explicit span management (REQ-F-010).

        Opens the span via ``__enter__``/``try-finally __exit__`` (NOT a ``with``
        block) so the span survives across all ``yield`` suspension points and is
        guaranteed to close on completion, error, or ``GeneratorExit`` (caller
        abandonment / asyncio cancellation).

        Records TTFT once on the first delivered chunk, total duration on clean
        completion (REQ-F-009). Captures content once at completion (REQ-NF-002, C9).

        This is the sibling of ``_call_llm_async_with_telemetry`` (:461).

        NFR-F-006 waiver (TD-043, permanent): >50 lines by design -- yield-safe
        manual span lifecycle (REQ-F-010) + routing-resolved attribute capture
        on the final chunk. Rationale/precedent: TD-043.research-report.md
        Decision 2.
        """
        assert self._telemetry_service is not None

        initial_attributes = self._build_llm_span_initial_attributes(provider, model)

        # Explicit span open — must NOT use `with` so the span survives yields.
        span_cm = self._telemetry_service.start_span(
            LLM_CALL_SPAN, attributes=initial_attributes
        )
        span = span_cm.__enter__()

        t0 = time.monotonic()
        ttft_duration: Optional[float] = None
        # Under routing, ``provider``/``model`` are None at call time; the resolved
        # identity only appears on the terminal chunk. Capture it there so the TTFT
        # and duration metrics carry the real provider/model dimensions, not "".
        resolved_provider = provider
        resolved_model = model
        accumulated_text: List[str] = []
        primary_error: Optional[BaseException] = None

        try:
            async for chunk in self._call_llm_stream_async_core(
                messages, provider, model, temperature, routing_context, **kwargs
            ):
                if ttft_duration is None:
                    ttft_duration = time.monotonic() - t0
                if chunk.is_final:
                    resolved_provider = chunk.resolved_provider or resolved_provider
                    resolved_model = chunk.resolved_model or resolved_model
                if chunk.text_delta:
                    accumulated_text.append(chunk.text_delta)
                yield chunk

            # Clean completion — capture content once, record TTFT + total duration
            # against the resolved provider/model identity.
            self._capture_llm_content(span, messages, "".join(accumulated_text))
            self._set_span_status_ok(span)
            if ttft_duration is not None:
                self._record_ttft_metric(
                    ttft_duration, resolved_provider or "", resolved_model or ""
                )
            self._record_duration_metric(
                time.monotonic() - t0, resolved_provider or "", resolved_model or ""
            )
        except BaseException as error:
            # T-E05-F06-008 round-4 UAT: same fix as the non-streaming
            # telemetry wrapper -- a BudgetGuardRefusal reaching here (from a
            # fallback tier's pre-first-chunk materialization, see
            # call_llm_stream_async's docstring) still carries the host
            # guard's raw exception via __cause__; substitute a class-name
            # -only marker so span telemetry never exports host budget data.
            # See _record_llm_call_exception_safe (TD-043).
            primary_error = error
            if isinstance(error, Exception):
                self._record_llm_call_exception_safe(span, error)
            raise
        finally:
            close_span_preserving_primary(
                span_cm,
                primary_error,
                operation="LLM stream telemetry span close",
            )

    async def _call_llm_stream_async_core(
        self,
        messages: List[LLMMessage],
        provider: Optional[str],
        model: Optional[str],
        temperature: Optional[float],
        routing_context: Optional[Dict[str, Any]],
        **kwargs: Any,
    ) -> AsyncGenerator[LLMStreamChunk, None]:
        """Routing dispatch for the streaming path (REQ-F-002).

        Mirrors ``_call_llm_async_core`` (:638): routes through the streaming
        routing variant when a routing_context and routing service are present;
        raises ``LLMServiceError`` when no provider and no routing_context.
        """
        if routing_context is not None and self.routing_service:
            if model is not None:
                self._logger.warning(
                    "[LLMService] 'model' parameter is ignored when routing_context "
                    "is provided. Use routing_context['model_override'] to force a "
                    "specific model."
                )
            if provider is not None:
                self._logger.warning(
                    "[LLMService] 'provider' parameter is ignored when routing_context "
                    "is provided. Use routing_context['provider_preference'] to "
                    "influence provider selection or "
                    "routing_context['fallback_provider'] to set the fallback."
                )
            async for chunk in self._call_llm_stream_async_with_routing(
                messages,
                routing_context,
                temperature=temperature,
                **kwargs,
            ):
                yield chunk
            return
        if not provider:
            raise LLMServiceError(
                "provider is required when routing_context is not provided."
            )
        async for chunk in self._call_llm_stream_async_direct(
            provider,
            messages,
            model,
            temperature,
            **kwargs,
        ):
            yield chunk

    async def _call_llm_stream_async_with_routing(
        self,
        messages: List[LLMMessage],
        routing_context: Dict[str, Any],
        temperature: Optional[float] = None,
        **kwargs: Any,
    ) -> AsyncGenerator[LLMStreamChunk, None]:
        """Resolve routing before streaming from the selected provider."""
        provider, model, eligible_providers = self._resolve_routed_call(
            messages, routing_context, kwargs
        )
        async for chunk in self._call_llm_stream_async_direct(
            provider=provider,
            messages=messages,
            model=model,
            temperature=temperature,
            routing_context=routing_context,
            eligible_providers=eligible_providers,
            **kwargs,
        ):
            yield chunk

    def _validate_streaming_support(
        self,
        provider: str,
        messages: List[Dict[str, Any]],
        routing_context: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        """Service-boundary unsupported-mode gate for streaming requests.

        Rejects three classes of bad requests **before any chunk is delivered**,
        mirroring the placement of ``_validate_prompt_caching_support`` at :1058:

        1. **Gemini token streaming**: ``provider == "google"`` — not implemented
           in this epic (E06 Open Question 3 / out-of-scope item 4); callers should
           use ``call_llm_async`` instead.
        2. **Batch-incompatible streaming param**: ``"stream"`` present in ``kwargs``
           (per ``_BATCH_INCOMPATIBLE_PARAMS`` in ``_param_resolution.py:115``) —
           consistent with the existing batch rejection ("Batch submissions do not
           support streaming").
        3. **Unverified prompt-caching**: delegates to
           ``_validate_prompt_caching_support`` with
           ``execution_path="call_llm_stream_async"`` so the proven caching gate
           applies before first chunk.

        Args:
            provider: Already-normalized provider string (called after
                ``normalize_provider``; must equal ``"google"`` for Gemini guard).
            messages: Message list forwarded to ``_validate_prompt_caching_support``.
            routing_context: Optional routing context forwarded to the caching
                validator so routing-level ``requires_prompt_caching`` flags are
                honoured.
            **kwargs: Caller kwargs forwarded from ``call_llm_stream_async``; must
                include ``cache_system_prompt`` when supplied by the caller.

        Raises:
            LLMServiceError: On any of the three rejection conditions above.

        REQ-F-007; Constraint C4; Scenarios 7 & 10.
        """
        # 1. Gemini / Google token streaming — not supported in this epic.
        if provider == "google":
            raise LLMServiceError(
                "Token streaming is not supported for provider 'google' "
                "(E06 Open Question 3 / out-of-scope item 4). "
                "Use call_llm_async instead."
            )

        # 2. Batch-incompatible streaming param: 'stream' in kwargs.
        if "stream" in kwargs:
            raise LLMServiceError(
                "Streaming entry point received batch-incompatible parameter 'stream'. "
                "Batch submissions do not support streaming."
            )

        # 3. Unverified prompt-caching — reuse the existing caching gate.
        cache_system_prompt: bool = kwargs.get("cache_system_prompt", False)
        self._validate_prompt_caching_support(
            provider=provider,
            messages=messages,
            routing_context=routing_context,
            execution_path="call_llm_stream_async",
            cache_system_prompt=cache_system_prompt,
        )

    async def _call_llm_stream_async_direct(
        self,
        provider: str,
        messages: List[LLMMessage],
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        routing_context: Optional[Dict[str, Any]] = None,
        *,
        eligible_providers: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> AsyncGenerator[LLMStreamChunk, None]:
        """Direct streaming provider invocation with resilience and fallback.

        Mirrors ``_call_llm_async_direct`` (:1048) but is an async generator that
        yields ``LLMStreamChunk`` instances from ``_invoke_with_resilience_stream_async``.

        Key differences from the non-streaming sibling:
        - Obtains a streaming-aware client via ``get_or_create_client(..., streaming=True)``.
        - Passes normalized ``LLMMessage`` dicts directly to ``stream_provider`` —
          no LangChain conversion (research-report §2.1; AC-13).
        - Pre-first-chunk fallback: on error before any chunk is delivered with
          fallback eligible, calls ``try_with_fallback_async`` and materializes
          its ``LLMResponse`` into a single synthetic terminal ``LLMStreamChunk``
          (AC-18; REQ-F-006).
        - ``_extract_llm_usage`` / ``_extract_finish_reason`` are NOT called —
          the seam already normalizes these into the terminal chunk (AC-2).

        Signature is **provider-first** to mirror the call site in
        ``_call_llm_stream_async_core`` (positional: provider, messages, model,
        temperature, **kwargs), matching how ``_call_llm_async_core`` (:678) calls
        ``_call_llm_async_direct``.

        ``cache_system_prompt`` travels in ``**kwargs`` and is popped here (mirrors
        ``_call_llm_async_direct`` :1073) so its caller-supplied value reaches
        ``_validate_streaming_support`` correctly (AC-11 cache-rejection gate must
        not silently see False).
        """
        original_messages = messages

        # Pop cache_system_prompt, options, and fallback_candidates BEFORE
        # forwarding kwargs to the provider/validator.
        # Mirrors _call_llm_async_direct :1073.
        cache_system_prompt: bool = kwargs.pop("cache_system_prompt", False)
        options = kwargs.pop("options", None)
        fallback_candidates = kwargs.pop("fallback_candidates", None)

        # Normalize provider then apply the unsupported-mode gate (T-E06-F03-003).
        # Gate fires AFTER normalize_provider and BEFORE get_or_create_client /
        # _invoke_with_resilience_stream_async (mirrors _validate_prompt_caching_support
        # placement at :1058 in _call_llm_async_direct).
        provider = self._provider_utils.normalize_provider(provider)
        self._validate_streaming_support(
            provider,
            messages,
            routing_context,
            cache_system_prompt=cache_system_prompt,
            **kwargs,
        )

        config = self._provider_utils.get_provider_config(provider)

        max_tokens = kwargs.pop("max_tokens", None)
        if model or temperature is not None or max_tokens is not None or options:
            config = config.copy()
            if model:
                config["model"] = model
            if temperature is not None:
                config["temperature"] = temperature
            if max_tokens == 0:
                config.pop("max_tokens", None)
            elif max_tokens is not None:
                config["max_tokens"] = max_tokens
            if options:
                config["options"] = copy.deepcopy(options)

        current_model = config.get("model", "unknown")

        # Build the params dict: everything from config except api_key and
        # internal options (translated for native seams below; credentials are
        # forwarded separately — REQ-NF-004, AC-13).
        params: Dict[str, Any] = {
            k: v for k, v in config.items() if k not in ("api_key", "options")
        }
        if options:
            params.update(build_native_stream_params(provider, options))

        # Obtain the F02 streaming-aware client (AC-12).
        governed = _attempt_lifecycle.get() is not None
        if governed or isinstance(
            getattr(self, "_attempt_lifecycle", None), LLMAttemptFileLogger
        ):
            streaming_client = self._client_factory.get_or_create_client(
                provider, config, streaming=True, single_dispatch=True
            )
        else:
            streaming_client = self._client_factory.get_or_create_client(
                provider, config, streaming=True
            )

        # Extract credentials from config for the seam (REQ-NF-004).
        api_key = config.get("api_key")
        credentials: Optional[Dict[str, Any]] = (
            {"api_key": api_key} if api_key else None
        )

        # Inject cache metadata after provider resolution, before streaming
        # invocation (mirrors _bind_and_invoke_direct:1279-1281 for non-streaming
        # parity -- TD-038: validation approves cache_system_prompt but the
        # streaming path never applied it).
        messages = self._message_utils.inject_cache_metadata(
            messages, provider, cache_system_prompt
        )

        # Track whether any chunk has been delivered to the caller.
        # Only pre-first-chunk errors are eligible for fallback (REQ-F-006).
        first_chunk_delivered = False

        try:
            async for chunk in self._invoke_with_resilience_stream_async(
                messages,
                params,
                provider,
                current_model,
                streaming_client,
                credentials,
            ):
                first_chunk_delivered = True
                yield chunk

        except AttemptLifecycleRefusal:
            # Host policy, not a provider failure: no fallback, no second attempt.
            raise
        except Exception as e:
            if first_chunk_delivered:
                # Post-first-chunk error: terminal, no retry, no fallback (REQ-F-004).
                raise

            # TD-029: dependency/config short-circuit, parity with the
            # non-streaming sibling's ``_handle_direct_call_exception``
            # (:1329). ``_invoke_with_resilience_stream_async`` already
            # classifies pre-first-chunk errors via ``classify_llm_error``
            # before re-raising, so ``e`` here is already typed. A missing
            # optional dependency or invalid config is not a transient
            # provider failure -- retrying via the fallback ladder just
            # churns through tiers that will fail identically. Fail fast
            # with the same ``LLMResolvedCallError`` wrapping the
            # non-streaming path uses.
            if isinstance(e, (LLMDependencyError, LLMConfigurationError)):
                raise LLMResolvedCallError(provider, current_model, e) from e

            # Pre-first-chunk error: check fallback eligibility (mirrors :1124).
            if self.features_registry and self.routing_config:
                configured_logger = getattr(self, "_attempt_lifecycle", None)
                logger_token = _file_attempt_logger.set(
                    configured_logger
                    if isinstance(configured_logger, LLMAttemptFileLogger)
                    else _file_attempt_logger.get()
                )
                try:
                    fallback_kwargs = dict(kwargs)
                    if fallback_candidates:
                        fallback_kwargs["fallback_candidates"] = fallback_candidates
                    resp = await self._fallback_handler.try_with_fallback_async(
                        provider,
                        current_model,
                        original_messages,
                        e,
                        self._provider_utils.get_provider_config,
                        (
                            self._get_async_client
                            if governed
                            else self._get_stream_fallback_client
                        ),
                        self._message_utils.convert_messages_to_langchain,
                        eligible_providers=eligible_providers,
                        **fallback_kwargs,
                    )
                finally:
                    _file_attempt_logger.reset(logger_token)
                # Materialize the fallback LLMResponse. The non-streaming fallback
                # returns a COMPLETE response, so deliver its text as a non-final
                # chunk (the streaming text contract — non-final chunks carry
                # ``text_delta``) before the terminal chunk that carries the
                # fallback's identity/usage. (CR-fix to AC-18: the fallback's answer
                # text must not be dropped for direct call_llm_stream_async callers.)
                if resp.text:
                    yield LLMStreamChunk(
                        text_delta=resp.text,
                        chunk_index=0,
                        is_final=False,
                    )
                yield LLMStreamChunk(
                    text_delta="",
                    chunk_index=1 if resp.text else 0,
                    is_final=True,
                    usage=resp.usage,
                    finish_reason=resp.finish_reason,
                    resolved_provider=resp.resolved_provider,
                    resolved_model=resp.resolved_model,
                )
                return

            raise

    def _record_ttft_metric(self, ttft: float, provider: str, model: str) -> None:
        """Record LLM streaming time-to-first-token on the TTFT histogram.

        Mirrors ``_record_duration_metric`` (:2705). No-op when ``_metric_ttft``
        or ``_telemetry_service`` is None. Error-isolated (never raises).

        REQ-F-008, REQ-F-009.
        """
        if self._telemetry_service is None or self._metric_ttft is None:
            return
        try:
            self._metric_ttft.record(
                ttft,
                {METRIC_DIM_PROVIDER: provider, METRIC_DIM_MODEL: model},
            )
        except Exception:
            pass
