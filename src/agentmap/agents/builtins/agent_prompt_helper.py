"""Shared prompt resolution and Jinja2 system-prompt rendering helpers for agents."""

from typing import Any, Callable, Dict, Optional

from agentmap.exceptions.service_exceptions import PromptFormatError
from agentmap.services.prompt_resolution_helpers import is_jinja_reference


def resolve_agent_prompt(
    prompt: str,
    prompt_manager_service: Optional[Any],
    log_debug: Callable[[str], None],
) -> str:
    """Resolve an agent prompt via PromptManagerService, failing loud on .j2 issues.

    Validates Jinja2 partial/syntax/confinement metadata at initialization when
    the injected service provides ``resolve_prompt_info``.
    """
    if not prompt:
        return ""
    if prompt_manager_service is not None:
        resolved: str = str(prompt_manager_service.resolve_prompt(prompt))
        if is_jinja_reference(prompt) and hasattr(
            prompt_manager_service, "resolve_prompt_info"
        ):
            prompt_manager_service.resolve_prompt_info(prompt)
        if resolved != prompt:
            log_debug(
                f"Resolved prompt reference '{prompt}' to {len(resolved)} characters"
            )
        return resolved
    if is_jinja_reference(prompt):
        raise PromptFormatError(
            f"Jinja2 prompt reference '{prompt}' requires PromptManagerService"
        )
    return prompt


def render_agent_system_prompt(
    prompt: str,
    resolved_prompt: str,
    inputs: Dict[str, Any],
    prompt_manager_service: Optional[Any],
) -> str:
    """Render .j2 / *.j2.yaml system prompts with runtime inputs; keep raw text otherwise."""
    if (
        prompt
        and is_jinja_reference(prompt)
        and prompt_manager_service is not None
        and hasattr(prompt_manager_service, "format_prompt")
    ):
        return str(prompt_manager_service.format_prompt(prompt, inputs))
    return resolved_prompt
