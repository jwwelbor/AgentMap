"""
Modernized LLM Agent with protocol-based dependency injection.
"""

import logging
from typing import Any, Dict, Optional, Tuple

from agentmap.agents.base_agent import BaseAgent
from agentmap.agents.builtins.agent_prompt_helper import (
    render_agent_system_prompt,
    resolve_agent_prompt,
)
from agentmap.agents.builtins.llm.llm_agent_helpers import (
    build_legacy_call_params,
    build_routing_context,
    build_user_input_text,
    extract_post_process_output,
    resolve_api_key_env_var,
    resolve_provider_config,
)
from agentmap.agents.builtins.llm.memory import (
    add_assistant_message,
    add_system_message,
    add_user_message,
    get_memory,
    truncate_memory,
)
from agentmap.services.execution_tracking_service import ExecutionTrackingService
from agentmap.services.protocols import (
    LLMCapableAgent,
    LLMServiceProtocol,
    PromptCapableAgent,
)
from agentmap.services.state_adapter_service import StateAdapterService


class LLMAgent(BaseAgent, LLMCapableAgent, PromptCapableAgent):
    """Modernized LLM agent with protocol-based DI and routing/legacy modes."""

    def __init__(
        self,
        name: str,
        prompt: str,
        context: Optional[Dict[str, Any]] = None,
        logger: Optional[logging.Logger] = None,
        execution_tracking_service: Optional[ExecutionTrackingService] = None,
        state_adapter_service: Optional[StateAdapterService] = None,
        prompt_manager_service: Optional[Any] = None,
    ):
        """Initialize LLM agent with infrastructure dependencies."""
        super().__init__(
            name=name,
            prompt=prompt,
            context=context,
            logger=logger,
            execution_tracking_service=execution_tracking_service,
            state_adapter_service=state_adapter_service,
        )
        self._prompt_manager_service = prompt_manager_service
        raw_routing = self.context.get("routing_enabled", False)
        self.routing_enabled: bool = (
            raw_routing if isinstance(raw_routing, bool) else False
        )
        (
            self.provider_name,
            self.model,
            self.temperature,
            self.api_key,
        ) = resolve_provider_config(self.context, self.routing_enabled)
        self.memory_key = self.context.get("memory_key", "memory")
        self.max_memory_messages = self.context.get("max_memory_messages", None)
        self.max_tokens = self.context.get("max_tokens")
        if self.memory_key and self.memory_key not in self.input_fields:
            self.input_fields.append(self.memory_key)
        self.resolved_prompt = self._resolve_prompt(prompt)

    @property
    def prompt_manager_service(self) -> Optional[Any]:
        """Get prompt manager service (optional for LLMAgent)."""
        return self._prompt_manager_service

    @property
    def provider(self) -> str:
        """Get provider name for backward compatibility."""
        return self.provider_name

    def configure_llm_service(self, llm_service: LLMServiceProtocol) -> None:
        """Configure LLM service for this agent."""
        self._llm_service = llm_service
        self.log_debug("LLM service configured")

    def configure_prompt_service(self, prompt_service: Any) -> None:
        """Configure prompt manager service post-construction if absent."""
        if prompt_service and not self.prompt_manager_service:
            self._prompt_manager_service = prompt_service
            self.resolved_prompt = self._resolve_prompt(self.prompt)
            self.log_debug("Prompt service configured post-construction")

    def _get_api_key_env_var(self, provider: Optional[str] = None) -> str:
        """Get the environment variable name for the API key."""
        return resolve_api_key_env_var(provider or self.provider_name)

    def _resolve_prompt(self, prompt: str) -> str:
        """Resolve prompt using PromptManagerService if available."""
        return resolve_agent_prompt(prompt, self.prompt_manager_service, self.log_debug)

    def is_routing_enabled(self) -> bool:
        """Check if routing is enabled for this agent."""
        return self.routing_enabled

    def get_effective_provider(self) -> str:
        """Get the effective provider name ('routing' when routing is enabled)."""
        return "routing" if self.routing_enabled else self.provider_name

    def _prepare_routing_context(
        self, inputs: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Prepare routing context based on agent configuration and inputs."""
        if not self.routing_enabled:
            return None
        return build_routing_context(
            self.context, inputs, self.input_fields, self.memory_key, self.max_tokens
        )

    def _pre_process(
        self, state: Any, inputs: Dict[str, Any]
    ) -> Tuple[Any, Dict[str, Any]]:
        """Pre-process hook; memory initialization is handled in process()."""
        return state, inputs

    def _prepare_messages(self, inputs: Dict[str, Any]) -> list[Any]:
        """Append user input if present and return the active memory message list."""
        user_input = self._build_user_input(inputs)
        if not user_input:
            self.log_warning("No input found in inputs")
        else:
            self.log_info(f"Processing LLM request with input: {user_input}")
            add_user_message(inputs, user_input, self.memory_key)
        return get_memory(inputs, self.memory_key)

    def _handle_process_error(self, exc: Exception) -> Dict[str, Any]:
        """Log and convert runtime LLM errors to the standard agent error dict."""
        provider_name = self.provider_name if not self.routing_enabled else "routing"
        self.log_error(f"Error in {provider_name} processing: {exc}")
        return {"error": str(exc), "last_action_success": False}

    def process(self, inputs: Dict[str, Any]) -> Any:
        """Process inputs with LLM, supporting both routing and legacy modes."""
        llm_service = self.llm_service
        self._initialize_memory_if_needed(inputs)
        try:
            messages = self._prepare_messages(inputs)
            result = self._call_llm_sync(llm_service, messages, inputs)
            add_assistant_message(inputs, result, self.memory_key)
            if self.max_memory_messages:
                truncate_memory(inputs, self.max_memory_messages, self.memory_key)
            self.log_info("LLM processing completed successfully")
            return {"output": result, self.memory_key: inputs.get(self.memory_key, [])}
        except Exception as e:
            return self._handle_process_error(e)

    def _call_llm_sync(
        self,
        llm_service: LLMServiceProtocol,
        messages: list[Any],
        inputs: Dict[str, Any],
    ) -> Any:
        """Call the LLM service synchronously through routing or legacy mode."""
        routing_context = self._prepare_routing_context(inputs)
        if routing_context:
            self.log_debug(
                f"Using routing mode for task_type: {routing_context.get('task_type')}"
            )
            return llm_service.call_llm(
                provider="auto", messages=messages, routing_context=routing_context
            )
        self.log_debug(f"Using legacy mode with provider: {self.provider_name}")
        params = build_legacy_call_params(
            self.provider_name, messages, self.model, self.temperature, self.max_tokens
        )
        return llm_service.call_llm(**params)

    def _build_user_input(self, inputs: Dict[str, Any]) -> str:
        """Build the user input string from relevant input fields."""
        return build_user_input_text(inputs, self.input_fields, self.memory_key)

    def _initialize_memory_if_needed(self, inputs: Dict[str, Any]) -> None:
        """Render system prompt before initializing memory so failures don't poison inputs."""
        if self.memory_key not in inputs:
            system_prompt = render_agent_system_prompt(
                self.prompt, self.resolved_prompt, inputs, self.prompt_manager_service
            )
            inputs[self.memory_key] = []
            if system_prompt:
                add_system_message(inputs, system_prompt, self.memory_key)

    async def process_async(self, inputs: Dict[str, Any]) -> Any:
        """Async processing path reusing sync prompt, memory, and shaping logic."""
        llm_service = self.llm_service
        self._initialize_memory_if_needed(inputs)
        try:
            messages = self._prepare_messages(inputs)
            response = await self._call_llm_async(llm_service, messages, inputs)
            return self._build_async_success_output(inputs, response)
        except Exception as e:
            return self._handle_process_error(e)

    async def _call_llm_async(
        self,
        llm_service: LLMServiceProtocol,
        messages: list[Any],
        inputs: Dict[str, Any],
    ) -> Any:
        """Call the LLM service asynchronously through routing or legacy mode."""
        routing_context = self._prepare_routing_context(inputs)
        if routing_context:
            self.log_debug(
                f"Using routing mode for task_type: {routing_context.get('task_type')}"
            )
            return await llm_service.call_llm_async(
                messages=messages, provider="auto", routing_context=routing_context
            )
        self.log_debug(f"Using legacy mode with provider: {self.provider_name}")
        params = build_legacy_call_params(
            self.provider_name, messages, self.model, self.temperature, self.max_tokens
        )
        return await llm_service.call_llm_async(**params)

    def _build_async_success_output(
        self, inputs: Dict[str, Any], response: Any
    ) -> Dict[str, Any]:
        """Store a safe response projection and return the agent result."""
        result = response.text
        add_assistant_message(inputs, result, self.memory_key)
        if self.max_memory_messages:
            truncate_memory(inputs, self.max_memory_messages, self.memory_key)
        self.log_info("LLM processing completed successfully")
        return {
            "output": result,
            "llm_response_status": response.text_status,
            self.memory_key: inputs.get(self.memory_key, []),
        }

    def _post_process(
        self, state: Any, inputs: Dict[str, Any], output: Any
    ) -> Tuple[Any, Any]:
        """Ensure memory is placed in LangGraph 1.x state_updates."""
        return extract_post_process_output(
            state, output, self.memory_key, self.output_field
        )

    def _get_child_service_info(self) -> Dict[str, Any]:
        """Provide LLMAgent-specific service information."""
        return {
            "services": {
                "prompt_manager_available": self._prompt_manager_service is not None,
            },
            "protocols": {"implements_prompt_capable": True},
            "llm_configuration": {
                "routing_enabled": self.routing_enabled,
                "provider_name": self.provider_name,
                "model": self.model,
                "temperature": self.temperature,
                "memory_key": self.memory_key,
                "max_memory_messages": self.max_memory_messages,
                "prompt_resolved": (
                    self.resolved_prompt != self.prompt
                    if hasattr(self, "resolved_prompt")
                    else False
                ),
            },
        }
