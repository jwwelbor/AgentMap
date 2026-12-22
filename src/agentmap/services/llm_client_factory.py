"""
LLM Client Factory for creating and caching LangChain clients.

Handles the creation of provider-specific LangChain clients (OpenAI, Anthropic, Google)
with proper dependency management and client caching.
"""

import importlib
from collections.abc import Mapping
from threading import RLock
from typing import Any, Callable, Dict

from agentmap.exceptions import LLMConfigurationError, LLMDependencyError
from agentmap.services.llm.client_lifecycle import GovernedClientLifecycleMixin
from agentmap.services.llm.observed_clients import (
    ObservedResources,
    governed_google_kwargs,
    governed_openai_kwargs,
    observed_anthropic_client,
)
from agentmap.services.llm.provider_options import build_provider_option_kwargs
from agentmap.services.logging_service import LoggingService

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


class LLMClientFactory(GovernedClientLifecycleMixin):
    """Factory for creating and caching LangChain LLM clients."""

    def __init__(self, logging_service: LoggingService):
        """
        Initialize the client factory.

        Args:
            logging_service: Service for logging
        """
        self._clients = {}  # Cache for LangChain clients
        self._cache_lock = RLock()
        self._initialize_governed_lifecycle()
        self._logger = logging_service.get_class_logger("agentmap.llm.factory")

    @staticmethod
    def _validate_streaming_flag(streaming: Any) -> bool:
        """Reject non-bool ``streaming`` values (TD-024).

        ``streaming`` selects the cache-key suffix AND (via truthiness) the
        provider construction branch.  A non-bool value that is also
        string-truthy — e.g. the literal string ``"False"`` — renders
        identically to ``streaming=False`` in the cache key (``f"..._{streaming}"``
        stringifies both to ``"...False"``) while taking the truthy
        construction branch, aliasing a streaming-aware client and a
        non-streaming client under the same cache key. Reject explicitly
        rather than silently misbehaving.

        ``bool`` is a subclass of ``int`` but ``isinstance(streaming, bool)``
        still correctly excludes plain ``int``/``str``/``None`` values.
        """
        if not isinstance(streaming, bool):
            raise TypeError(
                "streaming must be a bool, got "
                f"{type(streaming).__name__}: {streaming!r}"
            )
        return streaming

    def get_or_create_client(
        self,
        provider: str,
        config: Dict[str, Any],
        streaming: bool = False,
        *,
        governed: bool = False,
        single_dispatch: bool = False,
    ) -> Any:
        """Cache separate ordinary, streaming, and governed clients."""
        streaming = self._validate_streaming_flag(streaming)
        if not isinstance(governed, bool):
            raise TypeError("governed must be a bool")
        if not isinstance(single_dispatch, bool):
            raise TypeError("single_dispatch must be a bool")
        if governed and streaming:
            raise LLMConfigurationError(
                "Governed response observation supports only non-streaming calls"
            )
        if governed:
            raise LLMConfigurationError(
                "Governed clients require awaited async construction"
            )

        return self._get_or_create_ordinary(
            provider, config, streaming, single_dispatch=single_dispatch
        )

    def _create_langchain_client(
        self,
        provider: str,
        config: Dict[str, Any],
        streaming: bool = False,
        *,
        governed: bool = False,
        single_dispatch: bool = False,
        owner: ObservedResources | None = None,
    ) -> Any:
        """Build the selected wrapper without mutating any cached client.

        Governed calls use verified modern wrappers with SDK retries disabled.
        Streaming and ungoverned calls retain their existing wrapper defaults.
        """
        streaming = self._validate_streaming_flag(streaming)
        if not isinstance(governed, bool):
            raise TypeError("governed must be a bool")

        api_key = config.get("api_key")
        if not api_key:
            raise LLMConfigurationError(f"No API key found for provider: {provider}")

        model = config.get("model")
        temperature = config.get("temperature", 0.7)
        max_tokens = config.get("max_tokens")
        options = config.get("options")

        try:
            builder = self._client_builder(provider)
            builder_kwargs = self._extra_builder_kwargs(
                provider, config, governed, single_dispatch, owner, options
            )
            return builder(
                api_key, model, temperature, max_tokens, streaming, **builder_kwargs
            )

        except ImportError as e:
            raise LLMDependencyError(
                f"Missing dependencies for {provider}. "
                f"Install with: pip install agentmap[{provider}]"
            ) from e

    @staticmethod
    def _extra_builder_kwargs(
        provider: str,
        config: Dict[str, Any],
        governed: bool,
        single_dispatch: bool,
        owner: ObservedResources | None,
        options: Any,
    ) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {}
        if governed:
            kwargs.update(governed=True, owner=owner)
        elif single_dispatch:
            kwargs["single_dispatch"] = True
        if options:
            kwargs["options"] = options
        if provider == "openrouter":
            kwargs["base_url"] = config.get("base_url") or OPENROUTER_BASE_URL
            headers = LLMClientFactory._openrouter_headers(config)
            if headers:
                kwargs["default_headers"] = headers
        return kwargs

    @staticmethod
    def _openrouter_headers(config: Dict[str, Any]) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        raw = config.get("default_headers")
        if isinstance(raw, Mapping):
            headers.update({str(k): str(v) for k, v in raw.items() if v})
        if config.get("http_referer"):
            headers["HTTP-Referer"] = str(config["http_referer"])
        if config.get("app_title"):
            headers["X-Title"] = str(config["app_title"])
        return headers

    def _client_builder(self, provider: str) -> Callable[..., Any]:
        """Select the supported provider constructor."""
        builders: Dict[str, Callable[..., Any]] = {
            "openai": self._create_openai_client,
            "openrouter": self._create_openrouter_client,
            "anthropic": self._create_anthropic_client,
            "google": self._create_google_client,
        }
        try:
            return builders[provider]
        except KeyError as error:
            raise LLMConfigurationError(f"Unsupported provider: {provider}") from error

    def _load_openai_client_class(self, governed: bool) -> Any:
        try:
            from langchain_openai import ChatOpenAI

            return ChatOpenAI
        except ImportError:
            if governed:
                raise LLMDependencyError(
                    "Governed calls require the verified langchain-openai wrapper"
                )
            try:
                client_class = getattr(
                    importlib.import_module("langchain.chat_models"), "ChatOpenAI"
                )
                self._logger.warning(
                    "Using deprecated LangChain import. Consider upgrading to langchain-openai."
                )
                return client_class
            except (ImportError, AttributeError):
                raise LLMDependencyError(
                    "OpenAI dependencies not found. Install with: pip install langchain-openai"
                )

    def _create_openai_client(
        self,
        api_key: str,
        model: str,
        temperature: float,
        max_tokens: int | None = None,
        streaming: bool = False,
        *,
        governed: bool = False,
        single_dispatch: bool = False,
        owner: ObservedResources | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> Any:
        """Build OpenAI client with optional single-dispatch controls."""
        client_class = self._load_openai_client_class(governed)
        kwargs: Dict[str, Any] = {
            "model_name": model,
            "temperature": temperature,
            "openai_api_key": api_key,
        }
        if governed:
            kwargs.update(governed_openai_kwargs(owner))
        elif single_dispatch:
            kwargs["max_retries"] = 0
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if streaming:
            kwargs["stream_options"] = {"include_usage": True}
        if options:
            kwargs.update(build_provider_option_kwargs("openai", options))
        return client_class(**kwargs)

    def _create_openrouter_client(
        self,
        api_key: str,
        model: str,
        temperature: float,
        max_tokens: int | None = None,
        streaming: bool = False,
        *,
        governed: bool = False,
        single_dispatch: bool = False,
        owner: ObservedResources | None = None,
        options: Mapping[str, Any] | None = None,
        base_url: str = OPENROUTER_BASE_URL,
        default_headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Build OpenRouter client reusing OpenAI's Chat Completions wrapper."""
        client_class = self._load_openai_client_class(governed)
        kwargs: Dict[str, Any] = {
            "model_name": model,
            "temperature": temperature,
            "openai_api_key": api_key,
            "openai_api_base": base_url or OPENROUTER_BASE_URL,
        }
        if default_headers:
            kwargs["default_headers"] = dict(default_headers)
        if governed:
            kwargs.update(governed_openai_kwargs(owner))
        elif single_dispatch:
            kwargs["max_retries"] = 0
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if streaming:
            kwargs["stream_options"] = {"include_usage": True}
        if options:
            kwargs.update(build_provider_option_kwargs("openrouter", options))
        return client_class(**kwargs)

    def _load_anthropic_client_class(self) -> Any:
        try:
            from langchain_anthropic import ChatAnthropic

            return ChatAnthropic
        except ImportError:
            try:
                client_class = getattr(
                    importlib.import_module("langchain_community.chat_models"),
                    "ChatAnthropic",
                )
                self._logger.warning(
                    "Using community LangChain import. Consider upgrading to langchain-anthropic."
                )
                return client_class
            except (ImportError, AttributeError):
                try:
                    client_class = getattr(
                        importlib.import_module("langchain.chat_models"),
                        "ChatAnthropic",
                    )
                    self._logger.warning(
                        "Using legacy LangChain import. Please upgrade your dependencies."
                    )
                    return client_class
                except (ImportError, AttributeError):
                    raise LLMDependencyError(
                        "Anthropic dependencies not found. Install with: pip install langchain-anthropic"
                    )

    def _create_anthropic_client(
        self,
        api_key: str,
        model: str,
        temperature: float,
        max_tokens: int | None = None,
        streaming: bool = False,
        *,
        governed: bool = False,
        single_dispatch: bool = False,
        owner: ObservedResources | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> Any:
        """Build Anthropic client, with streaming usage or governed observation."""
        kwargs: Dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "anthropic_api_key": api_key,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if streaming:
            kwargs["stream_usage"] = True
        if single_dispatch:
            kwargs["max_retries"] = 0
        if options:
            kwargs.update(build_provider_option_kwargs("anthropic", options))
        if governed:
            return observed_anthropic_client(kwargs, owner)

        client_class = self._load_anthropic_client_class()
        return client_class(**kwargs)

    def _load_google_client_class(self, governed: bool) -> Any:
        try:
            from langchain_google_genai import ChatGoogleGenerativeAI

            return ChatGoogleGenerativeAI
        except ImportError:
            if governed:
                raise LLMDependencyError(
                    "Governed calls require the verified langchain-google-genai wrapper"
                )
            try:
                client_class = getattr(
                    importlib.import_module("langchain_community.chat_models"),
                    "ChatGoogleGenerativeAI",
                )
                self._logger.warning(
                    "Using community LangChain import. Consider upgrading to langchain-google-genai."
                )
                return client_class
            except (ImportError, AttributeError):
                raise LLMDependencyError(
                    "Google dependencies not found. Install with: pip install langchain-google-genai"
                )

    def _create_google_client(
        self,
        api_key: str,
        model: str,
        temperature: float,
        max_tokens: int | None = None,
        streaming: bool = False,
        *,
        governed: bool = False,
        single_dispatch: bool = False,
        owner: ObservedResources | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> Any:
        """Build Google client with optional single-dispatch controls."""
        client_class = self._load_google_client_class(governed)
        kwargs: Dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "google_api_key": api_key,
        }
        if governed:
            kwargs.update(governed_google_kwargs(owner))
        if max_tokens is not None:
            kwargs["max_output_tokens"] = max_tokens
        if single_dispatch:
            # google-genai counts max_retries as total attempts.
            kwargs["max_retries"] = 1
        if options:
            kwargs.update(build_provider_option_kwargs("google", options))
        return client_class(**kwargs)

    def clear_cache(self) -> None:
        """Clear the client cache."""
        self._clear_ordinary_cache()
        self._logger.debug("Client cache cleared")
