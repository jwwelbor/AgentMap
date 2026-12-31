"""Pure configuration, routing, input, and post-processing helpers for LLMAgent."""

import os
from typing import Any, Dict, List, Optional, Tuple

_API_KEY_ENV_VARS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google": "GOOGLE_API_KEY",
}


def resolve_api_key_env_var(provider: str) -> str:
    """Return environment variable name holding the API key for provider."""
    return _API_KEY_ENV_VARS.get(provider, f"{provider.upper()}_API_KEY")


def resolve_provider_config(
    context: Dict[str, Any], routing_enabled: bool
) -> Tuple[str, Optional[str], float, Optional[str]]:
    """Compute (provider_name, model, temperature, api_key) for LLMAgent."""
    if routing_enabled:
        return "auto", None, context.get("temperature", 0.7), None
    provider_name = context.get("provider", "anthropic")
    model = context.get("model")
    temperature = float(context.get("temperature", 0.7))
    env_var = resolve_api_key_env_var(provider_name)
    api_key = context.get("api_key") or os.environ.get(env_var, "")
    return provider_name, model, temperature, api_key


def build_user_input_text(
    inputs: Dict[str, Any], input_fields: List[str], memory_key: str
) -> str:
    """Build user input string from non-memory input fields."""
    relevant = [
        field for field in input_fields if field != memory_key and inputs.get(field)
    ]
    if len(relevant) == 1:
        return str(inputs.get(relevant[0]))
    if len(relevant) > 1:
        return "\n".join(f"{field}: {inputs.get(field)}" for field in relevant)
    return ""


def build_routing_context(
    context: Dict[str, Any],
    inputs: Dict[str, Any],
    input_fields: List[str],
    memory_key: str,
    max_tokens: Optional[Any],
) -> Dict[str, Any]:
    """Build the routing context payload for LLMAgent routing mode."""
    parts = [
        str(inputs.get(field))
        for field in input_fields
        if field != memory_key and inputs.get(field)
    ]
    non_memory_count = len([f for f in input_fields if f != memory_key])
    excluded = context.get("excluded_providers", context.get("exclude_providers", []))
    return {
        "routing_enabled": True,
        "task_type": context.get("task_type", "general"),
        "complexity_override": context.get("complexity_override"),
        "auto_detect_complexity": context.get("auto_detect_complexity", True),
        "provider_preference": context.get("provider_preference", []),
        "excluded_providers": excluded,
        "fallback_provider": context.get("fallback_provider"),
        "fallback_model": context.get("fallback_model"),
        "max_cost_tier": context.get("max_cost_tier"),
        "retry_with_lower_complexity": context.get("retry_with_lower_complexity", True),
        "activity": context.get("activity"),
        "router_profile": context.get("router_profile"),
        "input_context": {
            "user_input": " ".join(parts) if parts else "",
            "input_field_count": non_memory_count,
            "memory_size": len(inputs.get(memory_key, [])),
            **context.get("input_context", {}),
        },
        "max_tokens": max_tokens,
    }


def extract_post_process_output(
    state: Any, output: Any, memory_key: str, output_field: Optional[str]
) -> Tuple[Any, Any]:
    """Shape LLMAgent memory outputs into LangGraph 1.x state_updates."""
    if not isinstance(output, dict) or memory_key not in output:
        return state, output
    memory = output.pop(memory_key, None)
    if memory is None:
        return state, output
    if output_field and output_field in output:
        output_value = output[output_field]
    elif "output" in output:
        output_value = output["output"]
    else:
        output_value = output
    state_updates: Dict[Optional[str], Any] = {
        output_field: output_value,
        memory_key: memory,
    }
    if "llm_response_status" in output:
        state_updates["llm_response_status"] = output["llm_response_status"]
    return state, {"state_updates": state_updates}


def build_legacy_call_params(
    provider_name: str,
    messages: list[Any],
    model: Optional[str],
    temperature: float,
    max_tokens: Optional[Any],
) -> Dict[str, Any]:
    """Build keyword arguments for legacy call_llm / call_llm_async invocations."""
    params: Dict[str, Any] = {
        "provider": provider_name,
        "messages": messages,
        "model": model,
        "temperature": temperature,
    }
    if max_tokens is not None:
        params["max_tokens"] = max_tokens
    return params
