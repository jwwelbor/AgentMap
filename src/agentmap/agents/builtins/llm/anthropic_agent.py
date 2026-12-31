"""
Anthropic Claude LLM agent implementation.

Backward compatibility wrapper for the unified LLMAgent.
"""

import logging
from typing import Any, Dict, Optional

from agentmap.agents.builtins.llm.llm_agent import LLMAgent
from agentmap.services.execution_tracking_service import ExecutionTrackingService
from agentmap.services.state_adapter_service import StateAdapterService


class AnthropicAgent(LLMAgent):
    """
    Anthropic Claude agent - backward compatibility wrapper.

    This class maintains backward compatibility with existing CSV configurations
    while leveraging the unified LLMAgent implementation.
    """

    def __init__(
        self,
        name: str,
        prompt: str,
        context: Optional[Dict[str, Any]] = None,
        # Infrastructure services only
        logger: Optional[logging.Logger] = None,
        execution_tracking_service: Optional[ExecutionTrackingService] = None,
        state_adapter_service: Optional[StateAdapterService] = None,
        prompt_manager_service: Optional[Any] = None,
    ):
        """Initialize the Anthropic agent with new protocol-based pattern."""
        # Ensure anthropic provider is set for legacy mode
        if context is None:
            context = {}

        # Force provider to anthropic for backward compatibility
        context["provider"] = "anthropic"

        # Initialize unified LLMAgent with new constructor pattern
        super().__init__(
            name=name,
            prompt=prompt,
            context=context,
            logger=logger,
            execution_tracking_service=execution_tracking_service,
            state_adapter_service=state_adapter_service,
            prompt_manager_service=prompt_manager_service,
        )
