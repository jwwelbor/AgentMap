"""
Configuration validation for LLM routing system.

This module provides validation functions for routing configuration,
including the routing matrix, task types, and provider settings.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List

from agentmap.services.llm.provider_names import canonicalize_provider
from agentmap.services.llm.provider_options import validate_provider_options
from agentmap.services.routing.types import get_valid_complexity_levels

if TYPE_CHECKING:
    from agentmap.services.config.app_config_service import AppConfigService
    from agentmap.services.logging_service import TraceLogger


def validate_routing_config(
    routing_matrix: Dict[str, Any],
    task_types: Dict[str, Any],
    complexity_analysis: Dict[str, Any],
    provider_capabilities: Any = None,
) -> List[str]:
    """
    Validate the complete routing configuration.

    Args:
        routing_matrix: The loaded routing matrix
        task_types: Dictionary of task type configurations
        complexity_analysis: Complexity analysis configuration

    Returns:
        List of validation error messages (empty if valid)
    """
    errors = []

    # Validate routing matrix
    if not routing_matrix:
        errors.append("Routing matrix is empty")
    else:
        valid_complexities = set(get_valid_complexity_levels())

        for provider, complexity_map in routing_matrix.items():
            if not isinstance(complexity_map, dict):
                errors.append(
                    f"Invalid routing matrix for provider '{provider}': must be a dictionary"
                )
                continue

            # Check that all complexity levels are covered
            for complexity in valid_complexities:
                if complexity not in complexity_map:
                    errors.append(
                        f"Provider '{provider}' missing model for complexity '{complexity}'"
                    )

            # Check for invalid complexity levels
            for complexity in complexity_map.keys():
                if complexity not in valid_complexities:
                    errors.append(
                        f"Provider '{provider}' has invalid complexity level '{complexity}'"
                    )

    # Validate task types
    for task_name, task_config in task_types.items():
        # Check provider preferences reference valid providers
        provider_preference = task_config.get("provider_preference", [])
        for provider in provider_preference:
            if canonicalize_provider(provider) not in routing_matrix:
                errors.append(
                    f"Task type '{task_name}' references unknown provider '{provider}'"
                )

    # Validate complexity analysis configuration
    if complexity_analysis:
        thresholds = complexity_analysis.get("prompt_length_thresholds", {})
        if thresholds:
            required_thresholds = ["low", "medium", "high"]
            for threshold in required_thresholds:
                if threshold not in thresholds:
                    errors.append(f"Missing prompt length threshold for '{threshold}'")

    if provider_capabilities is None:
        provider_capabilities = {}
    elif not isinstance(provider_capabilities, dict):
        errors.append("provider_capabilities must be a dictionary")
        return errors

    for provider, capability_config in provider_capabilities.items():
        provider_name = canonicalize_provider(provider)
        if provider_name not in routing_matrix:
            errors.append(
                f"provider_capabilities references unknown provider '{provider}'"
            )
            continue

        if not isinstance(capability_config, dict):
            errors.append(f"provider_capabilities.{provider}: must be a dictionary")
            continue

        if "prompt_caching" in capability_config and not isinstance(
            capability_config["prompt_caching"], bool
        ):
            errors.append(
                "provider_capabilities." f"{provider}.prompt_caching must be a boolean"
            )

    return errors


def _validate_max_tokens_value(value: Any, location: str, errors: List[str]) -> None:
    """Validate a single max_tokens value."""
    if value is None:
        return
    if not isinstance(value, int) or isinstance(value, bool):
        errors.append(
            f"{location}: max_tokens must be a non-negative integer or null, "
            f"got {type(value).__name__}: {value}"
        )
    elif value < 0:
        errors.append(f"{location}: max_tokens must be non-negative, got {value}")


def validate_activities_config(
    activities: Dict[str, Any],
) -> List[str]:
    """
    Validate activities routing configuration, including max_tokens values.

    Args:
        activities: Activities configuration dictionary

    Returns:
        List of validation error messages (empty if valid)
    """
    errors: List[str] = []
    if not activities or not isinstance(activities, dict):
        return errors

    valid_tiers = set(get_valid_complexity_levels()) | {"any"}

    for activity_name, tier_map in activities.items():
        if not isinstance(tier_map, dict):
            errors.append(
                f"Activity '{activity_name}': must be a dictionary of complexity tiers"
            )
            continue

        for tier_key, plan in tier_map.items():
            if tier_key not in valid_tiers:
                errors.append(
                    f"Activity '{activity_name}': invalid complexity tier '{tier_key}'"
                )
                continue

            if not isinstance(plan, dict):
                continue

            location = f"Activity '{activity_name}'.{tier_key}"

            # Validate tier-level max_tokens
            _validate_max_tokens_value(plan.get("max_tokens"), location, errors)

            # Validate primary candidate max_tokens and options
            primary = plan.get("primary")
            if isinstance(primary, dict):
                _validate_max_tokens_value(
                    primary.get("max_tokens"), f"{location}.primary", errors
                )
                if "options" in primary:
                    errors.extend(
                        validate_provider_options(
                            primary.get("provider"),
                            primary.get("options"),
                            f"{location}.primary",
                        )
                    )

            # Validate fallback candidates max_tokens and options
            for i, fallback in enumerate(plan.get("fallbacks", [])):
                if isinstance(fallback, dict):
                    _validate_max_tokens_value(
                        fallback.get("max_tokens"),
                        f"{location}.fallbacks[{i}]",
                        errors,
                    )
                    if "options" in fallback:
                        errors.extend(
                            validate_provider_options(
                                fallback.get("provider"),
                                fallback.get("options"),
                                f"{location}.fallbacks[{i}]",
                            )
                        )

    return errors


def validate_provider_routing(
    routing_matrix: Dict[str, Any],
    app_config_service: AppConfigService,
    logger: TraceLogger,
) -> List[str]:
    """
    Validate provider routing matrix configuration.

    Args:
        routing_matrix: The loaded routing matrix
        app_config_service: Application configuration service
        logger: Logger instance

    Returns:
        List of validation error messages
    """
    errors = []

    try:
        # Get all providers from routing matrix
        available_providers = list(routing_matrix.keys())

        # Get provider configurations
        llm_config = app_config_service.get_section("llm", {})
        providers_config = llm_config.get("providers", {})
        providers_by_identity = {}
        for provider, config in providers_config.items():
            provider_key = canonicalize_provider(provider)
            if (
                provider_key not in providers_by_identity
                or provider.lower() == provider_key
            ):
                providers_by_identity[provider_key] = config

        # Validate each provider in routing matrix has configuration
        for provider in available_providers:
            if provider not in providers_by_identity:
                errors.append(
                    f"Provider '{provider}' in routing matrix but missing from LLM configuration"
                )
            else:
                provider_config = providers_by_identity[provider]
                if not provider_config.get("api_key"):
                    errors.append(
                        f"Provider '{provider}' missing API key configuration"
                    )

        # Check for configured providers not in routing matrix
        for provider in providers_config:
            if canonicalize_provider(provider) not in available_providers:
                errors.append(
                    f"Provider '{provider}' configured but not in routing matrix"
                )

    except Exception as e:
        errors.append(f"Provider routing validation failed: {str(e)}")

    return errors
