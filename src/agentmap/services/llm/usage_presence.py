"""Provider presence adapters and the shared governed accounting validator."""

import json
import math
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional, Tuple

from agentmap.models.llm_attempt import LLMResponseEvidence
from agentmap.models.llm_cost import LLMModelRates
from agentmap.models.llm_execution import LLMUsage

_FIELDS: Dict[str, Tuple[str, Dict[str, str]]] = {
    "anthropic": (
        "usage",
        {
            "input_tokens": "input_tokens",
            "output_tokens": "output_tokens",
            "cache_creation_input_tokens": "cache_creation_input_tokens",
            "cache_read_input_tokens": "cache_read_input_tokens",
        },
    ),
    "openai": (
        "usage",
        {
            "input_tokens": "prompt_tokens",
            "output_tokens": "completion_tokens",
        },
    ),
    "openrouter": (
        "usage",
        {
            "input_tokens": "prompt_tokens",
            "output_tokens": "completion_tokens",
        },
    ),
    "google": (
        "usageMetadata",
        {
            "input_tokens": "promptTokenCount",
            "output_tokens": "candidatesTokenCount",
            "cache_read_input_tokens": "cachedContentTokenCount",
        },
    ),
}
_OPENAI_RESPONSES_FIELDS: Dict[str, str] = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
}
_RATE_NAMES = {
    "input_tokens": "input_per_1m",
    "output_tokens": "output_per_1m",
    "cache_creation_input_tokens": "cache_write_per_1m",
    "cache_read_input_tokens": "cache_read_per_1m",
}
_CONTAINER_UNAVAILABLE = "_container_unavailable"


def _unique_object(pairs: list[tuple[str, Any]]) -> Dict[str, Any]:
    decoded: Dict[str, Any] = {}
    for key, value in pairs:
        if key in decoded:
            raise ValueError("provider evidence contains a duplicate JSON key")
        decoded[key] = value
    return decoded


def _decode_payload(evidence: object) -> Optional[Dict[str, Any]]:
    """Decode the top-level JSON object from response evidence, if valid."""
    if not isinstance(evidence, LLMResponseEvidence) or evidence.body is None:
        return None
    try:
        payload = json.loads(evidence.body, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _is_openai_responses(payload: Dict[str, Any], source: Dict[str, Any]) -> bool:
    """Detect an OpenAI Responses API payload vs Chat Completions."""
    return (
        payload.get("object") == "response"
        or "input_tokens" in source
        or "output_tokens" in source
        or "input_tokens_details" in source
    )


def _extract_openai_cache_read(
    source: Dict[str, Any], details_key: str, values: Dict[str, Any]
) -> None:
    if details_key not in source:
        return
    details = source[details_key]
    if isinstance(details, dict):
        if "cached_tokens" in details:
            values["cache_read_input_tokens"] = details["cached_tokens"]
    else:
        values["cache_read_input_tokens"] = None


def _provider_measurements(
    provider: str,
    payload: Dict[str, Any],
    source: Dict[str, Any],
    fields: Dict[str, str],
) -> Dict[str, Any]:
    """Copy present provider fields without validating or defaulting counts."""
    is_openai_like = provider in {"openai", "openrouter"}
    details_key = "prompt_tokens_details"
    if is_openai_like and _is_openai_responses(payload, source):
        fields = _OPENAI_RESPONSES_FIELDS
        details_key = "input_tokens_details"
    values = {target: source[key] for target, key in fields.items() if key in source}
    if is_openai_like:
        _extract_openai_cache_read(source, details_key, values)
    if provider == "google" and "thoughtsTokenCount" in source:
        values["output_tokens"] = (
            values.get("output_tokens"),
            source["thoughtsTokenCount"],
        )
    return values


def _is_http_error(evidence: LLMResponseEvidence) -> bool:
    return evidence.http_status is not None and evidence.http_status >= 400


def provider_usage_presence(
    provider: str, evidence: LLMResponseEvidence
) -> Optional[Dict[str, Any]]:
    """Copy present fields only; absence must survive SDK defaulting."""
    if (
        not isinstance(evidence, LLMResponseEvidence)
        or evidence.status != "available"
        or provider not in _FIELDS
    ):
        return None
    container, fields = _FIELDS[provider]
    payload = _decode_payload(evidence)
    source = payload.get(container) if payload is not None else None
    if not isinstance(source, dict):
        return None if _is_http_error(evidence) else {_CONTAINER_UNAVAILABLE: True}
    assert payload is not None
    values = _provider_measurements(provider, payload, source, fields)
    if not values and _is_http_error(evidence):
        return None
    return values


def _measurement(value: Any) -> Optional[int]:
    if isinstance(value, tuple):
        components = [_measurement(part) for part in value]
        if any(part is None for part in components):
            return None
        return sum(part for part in components if part is not None)
    return value if type(value) is int and value >= 0 else None


def _negative_measurement(value: Any) -> bool:
    if isinstance(value, tuple):
        return any(_negative_measurement(part) for part in value)
    if type(value) is float and not math.isfinite(value):
        return False
    return type(value) in (int, float) and value < 0


def validate_usage_presence(values: Mapping[str, Any]) -> LLMUsage:
    """Validate measurements without depending on a rate catalog or pricing."""
    if not isinstance(values, Mapping):
        raise TypeError("usage measurements must be a mapping")
    return LLMUsage(**{field: _measurement(values.get(field)) for field in _RATE_NAMES})


def capture_measurements(
    provider: str,
    evidence: LLMResponseEvidence,
) -> Tuple[Optional[LLMUsage], Optional[Dict[str, Any]]]:
    values = provider_usage_presence(provider, evidence)
    if values is not None:
        return validate_usage_presence(values), values
    return None, None


def _required_buckets_are_priceable(
    usage: LLMUsage, values: Mapping[str, Any], rates: LLMModelRates
) -> bool:
    """Unavailable required measurements contribute zero only at a zero rate."""
    for field, rate_name in _RATE_NAMES.items():
        required = (
            field in {"input_tokens", "output_tokens"}
            or field in values
            or values.get(_CONTAINER_UNAVAILABLE, False)
        )
        if (
            required
            and getattr(usage, field) is None
            and getattr(rates, rate_name) != Decimal(0)
        ):
            return False
    return True


def _inclusive_cache_pricing_usage(
    usage: LLMUsage, values: Mapping[str, Any], provider: str
) -> Optional[LLMUsage]:
    """Subtract inclusive cache tokens in a pricing copy of the measurements."""
    if (
        provider not in {"openai", "openrouter", "google"}
        or "cache_read_input_tokens" not in values
    ):
        return usage
    cached, total = usage.cache_read_input_tokens, usage.input_tokens
    if cached is None or total is None or cached > total:
        return None
    return replace(usage, input_tokens=total - cached)


def pricing_usage(
    usage: Optional[LLMUsage],
    values: Optional[Mapping[str, Any]],
    provider: str,
    rates: Optional[LLMModelRates],
) -> Optional[LLMUsage]:
    """Determine priceability only after measurements have been published."""
    if usage is None or values is None or not isinstance(values, Mapping):
        return None
    if rates is None:
        return None
    if any(_negative_measurement(value) for value in values.values()):
        return None
    if not _required_buckets_are_priceable(usage, values, rates):
        return None
    return _inclusive_cache_pricing_usage(usage, values, provider)


def parse_non_negative_decimal(raw: Any) -> Optional[Decimal]:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    return value if value.is_finite() and value >= 0 else None


def extract_provider_reported_cost(
    provider: str, evidence: LLMResponseEvidence
) -> Optional[Decimal]:
    """Return provider-reported cost from response evidence when present."""
    if provider != "openrouter" or not isinstance(evidence, LLMResponseEvidence):
        return None
    payload = _decode_payload(evidence)
    usage = payload.get("usage") if isinstance(payload, Mapping) else None
    if not isinstance(usage, Mapping):
        return None
    return parse_non_negative_decimal(usage.get("cost"))
