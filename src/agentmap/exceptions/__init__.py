"""
Common exceptions for the AgentMap module.
"""

from agentmap.exceptions.agent_exceptions import (
    AgentError,
    AgentInitializationError,
    AgentNotFoundError,
)
from agentmap.exceptions.base_exceptions import ConfigurationException
from agentmap.exceptions.graph_exceptions import (
    BundleLoadError,
    GraphBuildingError,
    InvalidEdgeDefinitionError,
)
from agentmap.exceptions.messaaging_exceptions import (
    MessagingConnectionError,
    MessagingOperationError,
    MessagingServiceError,
    MessagingServiceUnavailableError,
)
from agentmap.exceptions.runtime_exceptions import (
    AgentMapError,
    AgentMapNotInitialized,
    GraphNotFound,
    InvalidInputs,
)
from agentmap.exceptions.service_exceptions import (
    AttemptLifecycleRefusal,
    FunctionResolutionException,
    LLMBudgetExceededError,
    LLMConfigurationError,
    LLMDependencyError,
    LLMLifecycleCleanupError,
    LLMProviderError,
    LLMRateLimitError,
    LLMResolvedCallError,
    LLMServiceError,
    LLMTimeoutError,
    PromptFormatError,
    PromptNotFoundError,
    PromptResolutionError,
    PromptVersionError,
    ResponseCaptureFailure,
)
from agentmap.exceptions.storage_exceptions import (
    CollectionNotFoundError,
    DocumentNotFoundError,
    StorageAuthenticationError,
    StorageConfigurationError,
    StorageConnectionError,
    StorageError,
    StorageNotFoundError,
    StorageOperationError,
    StoragePermissionError,
    StorageProviderError,
    StorageServiceConfigurationError,
    StorageServiceError,
    StorageServiceNotAvailableError,
    StorageValidationError,
)
from agentmap.exceptions.validation_exceptions import ValidationException

# Re-export at module level
__all__ = [
    "AgentError",
    "AgentNotFoundError",
    "AgentInitializationError",
    "BundleLoadError",
    "CollectionNotFoundError",
    "ConfigurationException",
    "DocumentNotFoundError",
    "FunctionResolutionException",
    "AttemptLifecycleRefusal",
    "GraphBuildingError",
    "MessagingConnectionError",
    "MessagingOperationError",
    "MessagingServiceError",
    "MessagingServiceUnavailableError",
    "InvalidEdgeDefinitionError",
    "LLMServiceError",
    "LLMProviderError",
    "LLMConfigurationError",
    "LLMDependencyError",
    "LLMLifecycleCleanupError",
    "ResponseCaptureFailure",
    "LLMTimeoutError",
    "LLMRateLimitError",
    "LLMResolvedCallError",
    "LLMBudgetExceededError",
    "PromptResolutionError",
    "PromptNotFoundError",
    "PromptFormatError",
    "PromptVersionError",
    "StorageAuthenticationError",
    "StorageConnectionError",
    "StorageConfigurationError",
    "StorageError",
    "StorageNotFoundError",
    "StorageOperationError",
    "StoragePermissionError",
    "StorageProviderError",
    "StorageServiceConfigurationError",
    "StorageServiceError",
    "StorageServiceNotAvailableError",
    "StorageValidationError",
    "ValidationException",  # for backwards compatibility and consistency
    # Runtime API exceptions
    "AgentMapError",
    "AgentMapNotInitialized",
    "GraphNotFound",
    "InvalidInputs",
]
