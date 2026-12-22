"""Physical-attempt accounting for one streamed provider attempt.

A streamed attempt is admitted before any request is sent and settled exactly
once, whichever way it ends. Settlement reuses the non-streamed finalizer, so
classification, cost and host-failure handling match ``call_llm_async``.
"""

import asyncio
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, List, Optional

from agentmap.exceptions import AttemptLifecycleRefusal
from agentmap.models.llm_attempt import LLMAttemptDescription, LLMResponseEvidence
from agentmap.models.llm_cost import LLMCostBreakdown
from agentmap.models.llm_execution import LLMResponse, LLMStreamChunk, LLMUsage
from agentmap.services.llm.attempt_lifecycle import (
    AttemptAccumulator,
    begin_attempt,
    collect_evidence,
    finalize_attempt,
    provider_error_response_datetime,
)
from agentmap.services.llm.cost_calculator import LLMCostCalculator
from agentmap.services.llm.governed_accounting import governed_cost, governed_rates
from agentmap.services.llm.response_observer import (
    MAX_CAPTURED_RESPONSE_BYTES,
    ResponseCollector,
)
from agentmap.services.protocols.service_protocols import LLMAttemptLifecycleProtocol

_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


class StreamClosedByCaller(asyncio.CancelledError):
    """Settlement marker: the consumer closed the stream before it ended."""


class GovernedStreamAttempt:
    """Admit one streamed attempt and settle it exactly once."""

    def __init__(
        self,
        lifecycle: LLMAttemptLifecycleProtocol,
        calculator: LLMCostCalculator,
        description: LLMAttemptDescription,
        attempt_id: str,
    ) -> None:
        self._lifecycle = lifecycle
        self._calculator = calculator
        self._description = description
        self._attempt_id = attempt_id
        self._text: List[str] = []
        self._text_bytes = 0
        self._truncated = False
        self._usage: Optional[LLMUsage] = None
        self._finish_reason: Optional[str] = None
        self._request_id: Optional[str] = None
        self._response_datetime: Optional[datetime] = None
        self._settled = False
        self._sources: List[Any] = []

    @classmethod
    async def admit(
        cls,
        lifecycle: LLMAttemptLifecycleProtocol,
        calculator: LLMCostCalculator,
        provider: str,
        model: str,
        attempt_kind: str,
        retry_ordinal: int,
        max_output_tokens: Optional[int],
    ) -> "GovernedStreamAttempt":
        """Run ``before_attempt`` to completion; a refusal sends nothing."""
        description = LLMAttemptDescription(
            provider,
            model,
            attempt_kind,
            retry_ordinal,
            governed_rates(calculator, provider, model),
            calculator.catalog_version,
            max_output_tokens,
        )
        attempt_id = await begin_attempt(lifecycle, description)
        return cls(lifecycle, calculator, description, attempt_id)

    @property
    def settled(self) -> bool:
        return self._settled

    def own_source(self, source: Any) -> None:
        """Register the provider stream this attempt must not leave open."""
        self._sources.append(source)

    async def close_sources(self) -> None:
        """Close the provider stream, dropping its connection; never raises."""
        for source in self._sources:
            with suppress(Exception):
                await source.aclose()

    def observe(self, chunk: LLMStreamChunk) -> None:
        """Retain what the caller is about to see; never raises."""
        if self._response_datetime is None or chunk.is_final:
            self._response_datetime = datetime.now(timezone.utc)
        if chunk.text_delta and not self._truncated:
            size = len(chunk.text_delta.encode("utf-8"))
            if self._text_bytes + size > MAX_CAPTURED_RESPONSE_BYTES:
                self._truncated = True
            else:
                self._text.append(chunk.text_delta)
                self._text_bytes += size
        if chunk.is_final:
            # Usage from a stream cut short covers only part of the attempt;
            # pricing it would understate the charge, so cost stays unknown.
            self._usage = None if chunk.stream_complete is False else chunk.usage
            self._finish_reason = chunk.finish_reason
            self._request_id = chunk.provider_request_id

    def _evidence(self, complete: bool) -> LLMResponseEvidence:
        if not self._text and not complete and not self._truncated:
            return LLMResponseEvidence()
        body = "".join(self._text).encode("utf-8")
        if self._truncated:
            return LLMResponseEvidence(
                status="partial",
                body=body,
                media_type="text/plain",
                unavailable_reason="capture_size_limit",
            )
        if complete:
            return LLMResponseEvidence(
                status="available",
                body=body,
                media_type="text/plain",
                unavailable_reason=None,
            )
        return LLMResponseEvidence(
            status="partial",
            body=body,
            media_type="text/plain",
            unavailable_reason="interrupted_read",
        )

    def _cost(self, usage: Optional[LLMUsage]) -> Optional[LLMCostBreakdown]:
        """Price only usage that arrived; unknown usage stays unknown."""
        if usage is None:
            return None
        values = {
            name: getattr(usage, name)
            for name in _USAGE_FIELDS
            if getattr(usage, name) is not None
        }
        return governed_cost(
            self._calculator,
            usage,
            values,
            self._description.resolved_provider,
            self._description.resolved_model,
        )

    async def settle(self, failure: Optional[BaseException]) -> Optional[BaseException]:
        """Complete the attempt once; return the failure the caller should act on.

        ``None`` means the attempt succeeded. A host refusal propagates. The
        attempt counts as settled before ``after_attempt`` runs, so a failed
        settlement is never repeated by a retry or by stream cleanup.
        """
        if self._settled:
            return failure
        self._settled = True
        marker = StreamClosedByCaller() if isinstance(failure, GeneratorExit) else None
        effective = marker if marker is not None else failure
        collector = ResponseCollector()
        collector.record(self._evidence(complete=failure is None))
        accumulator = AttemptAccumulator()
        response_datetime = self._response_datetime
        if response_datetime is None and failure is not None:
            response_datetime = provider_error_response_datetime(failure)
        accumulator.outcome = replace(
            accumulator.outcome, response_datetime=response_datetime
        )

        def read_evidence(_: Any, state: AttemptAccumulator) -> Optional[BaseException]:
            def calculate(usage: Optional[LLMUsage]) -> Optional[LLMCostBreakdown]:
                state.cost = self._cost(usage)
                return state.cost

            state.outcome, error = collect_evidence(
                None,
                lambda _: self._usage,
                calculate,
                lambda _: self._request_id,
                outcome=state.outcome,
            )
            return error

        def build_response(_: Any, __: float) -> LLMResponse:
            text = "".join(self._text)
            return LLMResponse(
                text=text,
                resolved_provider=self._description.resolved_provider,
                resolved_model=self._description.resolved_model,
                usage=self._usage,
                finish_reason=self._finish_reason,
                cost=accumulator.cost,
                text_status="text" if text else "empty",
            )

        try:
            await finalize_attempt(
                self._lifecycle,
                self._attempt_id,
                self._description,
                collector,
                accumulator,
                None,
                0.0,
                effective,
                read_evidence,
                build_response,
            )
        except AttemptLifecycleRefusal:
            raise
        except BaseException as settled_failure:
            return failure if settled_failure is marker else settled_failure
        return None


class OpenAttempts:
    """Attempts of one stream that may still be unsettled when it is closed.

    Closing a stream does not reliably unwind every nested generator in order,
    so the stream's owner settles whatever is still open. ``settle`` is
    idempotent, so an attempt the generators already settled is left alone.
    """

    def __init__(self) -> None:
        self._attempts: List[GovernedStreamAttempt] = []

    def add(self, attempt: GovernedStreamAttempt) -> None:
        self._attempts.append(attempt)

    async def settle_open(self, failure: Optional[BaseException]) -> None:
        for attempt in self._attempts:
            try:
                await attempt.close_sources()
            finally:
                if not attempt.settled:
                    await attempt.settle(
                        GeneratorExit()
                        if isinstance(failure, GeneratorExit)
                        else failure
                    )


open_attempts: ContextVar[Optional[OpenAttempts]] = ContextVar(
    "agentmap_open_stream_attempts", default=None
)
