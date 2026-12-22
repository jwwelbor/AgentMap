"""Data-only models for Jev (TypeSafe System One) classification calls."""

from dataclasses import dataclass, field
from typing import Dict, Optional, Sequence, Union

from agentmap.models.llm_cost import LLMCostBreakdown
from agentmap.models.llm_execution import LLMUsage

AllowedAnswers = Union[Sequence[str], Dict[str, str]]


@dataclass(frozen=True)
class JevQuestion:
    """One typed question primitive evaluated against shared state."""

    question_type: str
    instructions: str
    criteria: Optional[AllowedAnswers] = None


@dataclass(frozen=True)
class JevAnswer:
    """Validated answer returned for one Jev question primitive."""

    question_type: str
    choice: Optional[str] = None
    probabilities: Dict[str, float] = field(default_factory=dict)
    confidence: Optional[float] = None
    noul: Optional[float] = None


@dataclass(frozen=True)
class JevEvaluationResult:
    """Typed multi-question outcome returned by a single Jev System One call."""

    answers: Dict[str, JevAnswer]
    usage: Optional[LLMUsage]
    cost: Optional[LLMCostBreakdown]
    latency_ms: float
    resolved_provider: str
    resolved_model: str
    provider_request_id: Optional[str] = None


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
