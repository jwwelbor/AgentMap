"""Per-provider request options registry, validation, and client kwarg mapping.

Single source of truth for the ``options`` mapping allowed on routing activity
targets (``routing.activities.<name>.<tier>.primary`` and ``fallbacks[*]``).

Every option key listed below is taken directly from the installed LangChain
wrapper class or underlying provider SDK:

- ``anthropic`` (``langchain-anthropic==0.3.21``, ``anthropic==0.75.0``):
  - Direct ``ChatAnthropic`` fields (``langchain_anthropic/chat_models.py``):
    ``top_k`` (L1373), ``top_p`` (L1376), ``stop_sequences`` (L1386),
    ``betas`` (L1421), ``thinking`` (L1438), ``context_management`` (L1449).
  - Forwarded via ``ChatAnthropic.model_kwargs``
    (``langchain_anthropic/chat_models.py`` L1428, unpacked into payload at L1609):
    ``service_tier`` (``anthropic/resources/messages/messages.py`` L97),
    ``extra_body`` (``anthropic/resources/messages/messages.py`` L111),
    ``output_config`` (``anthropic/resources/beta/messages/messages.py`` L108,
    ``anthropic/types/beta/beta_output_config_param.py`` L12; sent via
    ``model_kwargs["extra_body"]["output_config"]`` so it works on both
    ``messages.create`` and ``beta.messages.create``).

- ``openai`` (``langchain-openai==1.1.14``, ``openai==2.32.0``):
  - Direct ``ChatOpenAI`` fields (``langchain_openai/chat_models/base.py``,
    forwarded in ``_default_params`` at L1115-L1140):
    ``presence_penalty`` (L689), ``frequency_penalty`` (L692), ``seed`` (L695),
    ``logprobs`` (L698), ``top_logprobs`` (L701), ``logit_bias`` (L708),
    ``top_p`` (L717), ``reasoning_effort`` (L723), ``reasoning`` (L733),
    ``verbosity`` (L748), ``stop`` (L792), ``extra_body`` (L795),
    ``disabled_params`` (L819), ``context_management`` (L836),
    ``include`` (L841), ``service_tier`` (L855), ``store`` (L863),
    ``truncation`` (L871), ``use_responses_api`` (L913).

- ``google`` (``langchain-google-genai==4.0.0``, ``google-genai==1.55.0``):
  - Direct ``ChatGoogleGenerativeAI`` fields
    (``langchain_google_genai/chat_models.py`` and ``_common.py``):
    ``top_p`` (``_common.py`` L321), ``top_k`` (``_common.py`` L329),
    ``response_modalities`` (``_common.py`` L361),
    ``media_resolution`` (``_common.py`` L366),
    ``image_config`` (``_common.py`` L385),
    ``thinking_budget`` (``_common.py`` L406),
    ``include_thoughts`` (``_common.py`` L421),
    ``safety_settings`` (``_common.py`` L434),
    ``stop`` (``chat_models.py`` L2102),
    ``response_mime_type`` (``chat_models.py`` L2105),
    ``response_schema`` (``chat_models.py`` L2123),
    ``thinking_level`` (``chat_models.py`` L2147),
    ``cached_content`` (``chat_models.py`` L2165).
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any

from agentmap.exceptions import LLMConfigurationError
from agentmap.services.llm.provider_names import canonicalize_provider

_ANTHROPIC_DIRECT_OPTIONS: frozenset[str] = frozenset(
    {
        "thinking",
        "top_k",
        "top_p",
        "stop_sequences",
        "betas",
        "context_management",
    }
)
_ANTHROPIC_MODEL_KWARG_OPTIONS: frozenset[str] = frozenset(
    {
        "service_tier",
        "extra_body",
        "output_config",
    }
)

_UNIVERSAL_BIND_OPTIONS: frozenset[str] = frozenset({"tool_choice"})

_OPENAI_OPTIONS: frozenset[str] = frozenset(
    {
        "presence_penalty",
        "frequency_penalty",
        "seed",
        "logprobs",
        "top_logprobs",
        "logit_bias",
        "top_p",
        "reasoning_effort",
        "reasoning",
        "verbosity",
        "stop",
        "extra_body",
        "disabled_params",
        "context_management",
        "include",
        "service_tier",
        "store",
        "truncation",
        "use_responses_api",
    }
)

KNOWN_PROVIDER_OPTIONS: Mapping[str, frozenset[str]] = {
    "anthropic": (
        _ANTHROPIC_DIRECT_OPTIONS
        | _ANTHROPIC_MODEL_KWARG_OPTIONS
        | _UNIVERSAL_BIND_OPTIONS
    ),
    "openai": _OPENAI_OPTIONS | _UNIVERSAL_BIND_OPTIONS,
    "openrouter": _OPENAI_OPTIONS | _UNIVERSAL_BIND_OPTIONS,
    "google": frozenset(
        {
            "top_p",
            "top_k",
            "response_modalities",
            "media_resolution",
            "image_config",
            "thinking_budget",
            "include_thoughts",
            "safety_settings",
            "stop",
            "response_mime_type",
            "response_schema",
            "thinking_level",
            "cached_content",
        }
    )
    | _UNIVERSAL_BIND_OPTIONS,
}


def normalize_tool_choice(provider: str, tool_choice: Any) -> Any:
    """Normalize a universal ``tool_choice`` value for ``provider``'s ``bind_tools``.

    Universal string aliases:
    - ``"required"`` / ``"any"`` -> ``"any"`` for Anthropic and Google,
      ``"required"`` for OpenAI / OpenRouter.
    - ``"auto"`` / ``"none"`` -> preserved lowercase across providers.
    - Any other string (specific tool name) or provider-native mapping is
      passed through unchanged.
    """
    if tool_choice is None:
        return None
    if not isinstance(tool_choice, str):
        return copy.deepcopy(tool_choice)
    canonical = canonicalize_provider(provider)
    lowered = tool_choice.strip().lower()
    if lowered in ("required", "any"):
        return "any" if canonical in ("anthropic", "google") else "required"
    if lowered in ("auto", "none"):
        return lowered
    return tool_choice


def validate_provider_options(
    provider: str | None, options: Any, location: str
) -> list[str]:
    """Validate an ``options`` mapping against the known keys for ``provider``."""
    if options is None:
        return []
    if not isinstance(options, Mapping):
        return [
            f"{location}: options must be a mapping, got {type(options).__name__}"
        ]
    if not options:
        return []
    if not isinstance(provider, str) or not provider.strip():
        return [f"{location}: options require a valid provider"]

    canonical = canonicalize_provider(provider)
    known = KNOWN_PROVIDER_OPTIONS.get(canonical)
    if known is None:
        return [
            f"{location}: options are not supported for unknown provider '{provider}'"
        ]

    errors: list[str] = []
    known_list = ", ".join(sorted(known))
    for key, value in options.items():
        if not isinstance(key, str) or key not in known:
            errors.append(
                f"{location}: unknown option '{key}' for provider '{provider}' "
                f"(known options: {known_list})"
            )
        elif (
            canonical == "anthropic"
            and key == "extra_body"
            and value is not None
            and not isinstance(value, Mapping)
        ):
            errors.append(
                f"{location}: option 'extra_body' for provider '{provider}' "
                f"must be a mapping, got {type(value).__name__}"
            )
    return errors


def _build_anthropic_option_kwargs(options: Mapping[str, Any]) -> dict[str, Any]:
    """Translate validated Anthropic options into ``ChatAnthropic`` kwargs."""
    kwargs: dict[str, Any] = {}
    model_kwargs: dict[str, Any] = {}
    extra_body: dict[str, Any] = {}

    for key, value in options.items():
        if key in _ANTHROPIC_DIRECT_OPTIONS:
            kwargs[key] = copy.deepcopy(value)
        elif key == "service_tier":
            model_kwargs["service_tier"] = copy.deepcopy(value)
        elif key == "extra_body" and value is not None:
            extra_body.update(copy.deepcopy(dict(value)))
        elif key == "output_config" and value is not None:
            extra_body["output_config"] = copy.deepcopy(value)

    if extra_body:
        model_kwargs["extra_body"] = extra_body
    if model_kwargs:
        kwargs["model_kwargs"] = model_kwargs
    return kwargs


def build_provider_option_kwargs(
    provider: str, options: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Translate validated options into LangChain chat model constructor kwargs."""
    if not options:
        return {}
    errors = validate_provider_options(provider, options, f"Provider '{provider}'")
    if errors:
        raise LLMConfigurationError("; ".join(errors))

    canonical = canonicalize_provider(provider)
    if canonical == "anthropic":
        return _build_anthropic_option_kwargs(options)
    return {
        key: copy.deepcopy(value)
        for key, value in options.items()
        if key not in _UNIVERSAL_BIND_OPTIONS
    }


def build_native_stream_params(
    provider: str, options: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Translate validated options into native streaming SDK call parameters."""
    if not options:
        return {}
    option_kwargs = build_provider_option_kwargs(provider, options)
    canonical = canonicalize_provider(provider)
    if canonical == "anthropic" and "model_kwargs" in option_kwargs:
        model_kwargs = option_kwargs.pop("model_kwargs")
        option_kwargs.update(model_kwargs)
    return option_kwargs


def options_cache_key_suffix(options: Mapping[str, Any] | None) -> str:
    """Return a deterministic cache-key suffix for ``options``, or ``''`` if empty."""
    if not options:
        return ""
    serialized = json.dumps(
        options, sort_keys=True, separators=(",", ":"), default=repr
    )
    return f"_options_{serialized}"
