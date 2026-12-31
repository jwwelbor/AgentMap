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

    Resolves Jinja2 references once via ``resolve_prompt_info`` when available so
    missing partials, syntax errors, and confinement checks fail at init without
    double I/O or caching raw invalid templates. Leaves unresolved prompts intact
    when ``prompt_manager_service`` is ``None`` to support post-construction
    ``PromptCapableAgent.configure_prompt_service()`` injection.
    """
    if not prompt:
        return ""
    if prompt_manager_service is None:
        return prompt
    if is_jinja_reference(prompt) and hasattr(
        prompt_manager_service, "resolve_prompt_info"
    ):
        resolved: str = str(prompt_manager_service.resolve_prompt_info(prompt).content)
    else:
        resolved = str(prompt_manager_service.resolve_prompt(prompt))
    if resolved != prompt:
        log_debug(f"Resolved prompt reference '{prompt}' to {len(resolved)} characters")
    return resolved


def render_agent_system_prompt(
    prompt: str,
    resolved_prompt: str,
    inputs: Dict[str, Any],
    prompt_manager_service: Optional[Any],
) -> str:
    """Render .j2 / *.j2.yaml system prompts with runtime inputs; keep raw text otherwise."""
    if not prompt or not is_jinja_reference(prompt):
        return resolved_prompt
    if prompt_manager_service is None or not hasattr(
        prompt_manager_service, "format_prompt"
    ):
        raise PromptFormatError(
            f"Jinja2 prompt reference '{prompt}' requires PromptManagerService"
        )
    return str(prompt_manager_service.format_prompt(prompt, inputs))
