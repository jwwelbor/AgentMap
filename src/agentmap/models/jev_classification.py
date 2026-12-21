"""Data-only models for Jev (TypeSafe System One) classification calls."""

from dataclasses import dataclass
from typing import Dict, Optional

from agentmap.models.llm_cost import LLMCostBreakdown
from agentmap.models.llm_execution import LLMUsage


@dataclass(frozen=True)
class JevClassificationResult:
    """Typed classification outcome returned by a Jev System One call."""

    chosen_answer: str
    probabilities: Dict[str, float]
    confidence: Optional[float]
    usage: Optional[LLMUsage]
    cost: Optional[LLMCostBreakdown]
    latency_ms: float
    resolved_provider: str
    resolved_model: str
    provider_request_id: Optional[str] = None
