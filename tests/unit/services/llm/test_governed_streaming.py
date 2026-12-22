"""Governed streaming: every physical attempt is admitted, then settled once.

Fake providers only. Each test names the guarantee it protects.
"""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import AsyncMock, Mock

import pytest

from agentmap.exceptions import (
    AttemptLifecycleRefusal,
    LLMConfigurationError,
    LLMProviderError,
)
from agentmap.models.llm_attempt import LLMAttemptDescription, LLMAttemptOutcome
from agentmap.models.llm_execution import LLMResponse, LLMStreamChunk, LLMUsage
from agentmap.services.llm.attempt_lifecycle import attempt_lifecycle
from agentmap.services.llm.cost_calculator import LLMCostCalculator
from agentmap.services.llm.invocation_lease import governed_use_lease
from agentmap.services.llm_service import LLMService

PRICING = {
    "catalog_version": "t1",
    "currency": "USD",
    "models": {
        "anthropic": {
            "m": {
                "input_per_1m": "3",
                "output_per_1m": "15",
                "cache_write_per_1m": "3.75",
                "cache_read_per_1m": "0.3",
            }
        }
    },
}
MESSAGES = [{"role": "user", "content": "hi"}]


class HostRefusal(Exception):
    pass


class Flaky(LLMProviderError):
    """A retryable provider failure."""


class Host:
    """A host lifecycle recording admission and settlement in order."""

    def __init__(self, events: List[Any]) -> None:
        self.events = events
        self.descriptions: List[LLMAttemptDescription] = []
        self.outcomes: List[LLMAttemptOutcome] = []
        self.refuse_before: Optional[Exception] = None
        self.refuse_after: Optional[Exception] = None

    async def before_attempt(self, description: LLMAttemptDescription) -> str:
        self.events.append("before")
        if self.refuse_before is not None:
            raise self.refuse_before
        self.descriptions.append(description)
        return f"attempt-{len(self.descriptions)}"

    async def after_attempt(self, attempt_id: str, outcome: LLMAttemptOutcome) -> None:
        self.events.append(("after", attempt_id))
        self.outcomes.append(outcome)
        if self.refuse_after is not None:
            raise self.refuse_after


class Lease:
    def __init__(self) -> None:
        self.released = 0

    def release(self) -> None:
        self.released += 1


def text(delta: str, index: int = 0) -> LLMStreamChunk:
    return LLMStreamChunk(text_delta=delta, chunk_index=index, is_final=False)


def final(usage: Optional[LLMUsage], request_id: Optional[str] = "msg_1"):
    return LLMStreamChunk(
        text_delta="",
        chunk_index=9,
        is_final=True,
        usage=usage,
        finish_reason="end_turn",
        resolved_provider="anthropic",
        resolved_model="m",
        provider_request_id=request_id,
    )


USAGE = LLMUsage(
    input_tokens=1000,
    output_tokens=500,
    cache_creation_input_tokens=200,
    cache_read_input_tokens=4000,
)


@pytest.fixture
def harness(monkeypatch):
    events: List[Any] = []
    host = Host(events)
    lease = Lease()
    service = LLMService.__new__(LLMService)
    service._attempt_lifecycle = None
    service._telemetry_service = None
    service._logger = Mock()
    service._circuit_breaker = Mock()
    service._circuit_breaker.is_open.return_value = False
    for name in (
        "_record_circuit_breaker_state",
        "_record_circuit_breaker_metric_on_close",
        "_record_circuit_breaker_metric_on_open",
        "_record_error_metric",
    ):
        setattr(service, name, Mock())
    service._resolve_retry_config = Mock(return_value=(3, 0, 0, False, 5))
    service._cost_calculator = LLMCostCalculator(
        PRICING, SimpleNamespace(get_class_logger=lambda _: Mock())
    )
    service._provider_utils = SimpleNamespace(
        normalize_provider=lambda p: p,
        get_provider_config=lambda _p: {"model": "m", "api_key": "k"},
    )
    service._message_utils = Mock()
    service._message_utils.inject_cache_metadata.side_effect = lambda m, *_: m
    service.features_registry = None
    service.routing_config = None
    service._fallback_handler = Mock()
    service._client_factory = Mock()
    service._client_factory.begin_governed_invocation.return_value = lease
    service._client_factory.get_or_create_client.side_effect = lambda *a, **k: (
        events.append("client") or Mock()
    )
    calls: List[dict] = []
    script: List[Any] = []

    async def stream_provider(*_args, **_kwargs):
        events.append("send")
        calls.append(
            {
                "lifecycle": attempt_lifecycle.get(),
                "lease": governed_use_lease.get(),
            }
        )
        step = script[len(calls) - 1] if len(calls) <= len(script) else script[-1]
        for item in step:
            if isinstance(item, BaseException):
                raise item
            if item == "hang":
                await asyncio.Event().wait()
            yield item

    monkeypatch.setattr(
        "agentmap.services.llm_service.stream_provider", stream_provider
    )
    monkeypatch.setattr(
        "agentmap.services.llm_service.is_retryable",
        lambda error: isinstance(error, Flaky),
    )
    return SimpleNamespace(
        service=service,
        host=host,
        lease=lease,
        events=events,
        calls=calls,
        script=script,
    )


def stream(h, **kwargs):
    kwargs.setdefault("attempt_lifecycle", h.host)
    return h.service.call_llm_stream_async(
        MESSAGES, provider="anthropic", model="m", **kwargs
    )


async def drain(h, **kwargs):
    return [chunk async for chunk in stream(h, **kwargs)]


@pytest.mark.asyncio
async def test_refused_admission_sends_nothing_and_raises_the_host_error__g1(harness):
    h = harness
    h.script.append([text("x"), final(USAGE)])
    h.host.refuse_before = HostRefusal("over cap")
    h.service.features_registry = Mock()
    h.service.routing_config = Mock()

    with pytest.raises(HostRefusal) as caught:
        await drain(h)

    assert str(caught.value) == "over cap"
    assert h.calls == [] and "send" not in h.events
    assert h.host.outcomes == []
    h.service._fallback_handler.try_with_fallback_async.assert_not_called()
    assert h.lease.released == 1


@pytest.mark.asyncio
async def test_admission_finishes_before_the_request_is_sent__g1(harness):
    h = harness
    h.script.append([text("x"), final(USAGE)])
    await drain(h)
    assert h.events.index("before") < h.events.index("send")


@pytest.mark.asyncio
async def test_success_reports_the_full_evidence_once__g2(harness):
    h = harness
    h.script.append([text("Hel"), text("lo", 1), final(USAGE)])

    chunks = await drain(h)

    assert [c.text_delta for c in chunks] == ["Hel", "lo", ""]
    (outcome,) = h.host.outcomes
    assert [e for e in h.events if isinstance(e, tuple)] == [("after", "attempt-1")]
    assert outcome.classification == "text"
    assert outcome.usage == USAGE
    # 1000*3 + 500*15 + 200*3.75 + 4000*0.3 per million tokens.
    assert outcome.cost_usd == Decimal("0.012450")
    assert outcome.provider_request_id == "msg_1"
    assert outcome.error_type is None
    assert outcome.response_datetime is not None
    evidence = outcome.response_evidence
    assert (evidence.status, evidence.body) == ("available", b"Hello")
    (description,) = h.host.descriptions
    assert (description.resolved_provider, description.resolved_model) == (
        "anthropic",
        "m",
    )
    assert description.rates is not None and description.catalog_version == "t1"


@pytest.mark.asyncio
async def test_settlement_precedes_the_terminal_chunk__g5(harness):
    h = harness
    h.script.append([text("a"), final(USAGE)])
    seen = []
    async for chunk in stream(h):
        seen.append((chunk.is_final, len(h.host.outcomes)))
    assert seen == [(False, 0), (True, 1)]


@pytest.mark.asyncio
async def test_error_before_first_chunk_is_settled_with_unknown_cost__g3(harness):
    h = harness
    h.script.append([LLMProviderError("bad request")])

    with pytest.raises(LLMProviderError):
        await drain(h)

    (outcome,) = h.host.outcomes
    assert outcome.classification == "provider_error"
    assert outcome.cost_usd is None and outcome.usage is None
    assert outcome.response_evidence.status == "unavailable"
    assert h.lease.released == 1


@pytest.mark.asyncio
async def test_error_mid_stream_settles_partial_text_without_retry__g3_g4(harness):
    h = harness
    h.script.append([text("par"), text("tial", 1), LLMProviderError("dropped")])
    h.service.features_registry = Mock()
    h.service.routing_config = Mock()
    got = []

    with pytest.raises(LLMProviderError) as caught:
        async for chunk in stream(h):
            got.append(chunk.text_delta)

    assert str(caught.value) == "governed physical provider attempt failed"
    assert got == ["par", "tial"]
    assert len(h.calls) == 1, "no retry after the caller saw text"
    h.service._fallback_handler.try_with_fallback_async.assert_not_called()
    (outcome,) = h.host.outcomes
    assert outcome.classification == "provider_error"
    assert outcome.cost_usd is None, "unknown, never zero"
    assert outcome.response_evidence.status == "partial"
    assert outcome.response_evidence.body == b"partial"


@pytest.mark.asyncio
async def test_early_close_settles_once_with_partial_text__g3(harness):
    h = harness
    h.script.append([text("one"), text("two", 1), final(USAGE)])
    generator = stream(h)
    first = await anext(generator)
    assert first.text_delta == "one"

    await generator.aclose()

    (outcome,) = h.host.outcomes
    assert outcome.classification == "cancelled"
    assert outcome.cost_usd is None
    assert outcome.response_evidence.body == b"one"
    assert outcome.response_evidence.status == "partial"
    assert h.lease.released == 1


@pytest.mark.asyncio
async def test_closing_after_the_terminal_chunk_does_not_settle_twice__g3(harness):
    h = harness
    h.script.append([text("a"), final(USAGE)])
    generator = stream(h)
    await anext(generator)
    terminal = await anext(generator)
    assert terminal.is_final

    await generator.aclose()

    (outcome,) = h.host.outcomes
    assert outcome.classification == "text" and outcome.cost_usd is not None


@pytest.mark.asyncio
async def test_task_cancellation_settles_the_attempt__g3(harness):
    h = harness
    h.script.append([text("so far"), "hang"])
    started = asyncio.Event()

    async def consume():
        async for chunk in stream(h):
            started.set()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    (outcome,) = h.host.outcomes
    assert outcome.classification == "cancelled"
    assert outcome.cost_usd is None
    assert outcome.response_evidence.body == b"so far"
    assert h.lease.released == 1


@pytest.mark.asyncio
async def test_missing_final_usage_reports_unknown_cost__g3(harness):
    h = harness
    h.script.append([text("t"), final(None, request_id=None)])

    await drain(h)

    (outcome,) = h.host.outcomes
    assert outcome.usage is None and outcome.cost_usd is None
    assert outcome.classification == "text"


@pytest.mark.asyncio
async def test_retry_before_first_chunk_admits_and_settles_each_attempt__g4(harness):
    h = harness
    h.script.append([Flaky("flaky")])
    h.script.append([text("ok"), final(USAGE)])

    chunks = await drain(h)

    assert chunks[0].text_delta == "ok"
    assert [d.retry_ordinal for d in h.host.descriptions] == [1, 2]
    assert [o.classification for o in h.host.outcomes] == ["provider_error", "text"]
    sequence = [e if isinstance(e, str) else e[0] for e in h.events]
    assert sequence.count("before") == 2 and sequence.count("after") == 2
    first_send = sequence.index("send")
    assert sequence[first_send - 1] == "before"
    assert sequence[first_send + 1] == "after"


@pytest.mark.asyncio
async def test_fallback_after_prechunk_failure_uses_the_governed_client__g4(harness):
    h = harness
    h.script.append([LLMProviderError("down")])
    service = h.service
    service.features_registry = Mock()
    service.routing_config = Mock()
    service._fallback_handler.try_with_fallback_async = AsyncMock(
        return_value=LLMResponse(
            text="fb",
            resolved_provider="openai",
            resolved_model="f",
            text_status="text",
        )
    )
    # The governed fallback tier is admitted by the ordinary governed call.
    service._get_async_client = Mock()

    chunks = await drain(h)

    args = service._fallback_handler.try_with_fallback_async.call_args.args
    assert args[5] == service._get_async_client
    assert [c.text_delta for c in chunks][0] == "fb"


@pytest.mark.asyncio
async def test_host_refusal_on_settlement_is_not_retried__g5(harness):
    h = harness
    h.script.append([text("a"), final(USAGE)])
    h.host.refuse_after = HostRefusal("ledger unavailable")
    got = []

    with pytest.raises(HostRefusal):
        async for chunk in stream(h):
            got.append(chunk)

    assert [c.is_final for c in got] == [False], "terminal chunk withheld"
    assert len(h.calls) == 1 and len(h.host.outcomes) == 1
    h.service._circuit_breaker.record_failure.assert_not_called()
    assert h.lease.released == 1


@pytest.mark.asyncio
async def test_host_refusal_on_settlement_after_provider_error_wins__g5(harness):
    h = harness
    h.script.append([LLMProviderError("bad request")])
    h.host.refuse_after = HostRefusal("ledger unavailable")

    with pytest.raises(HostRefusal):
        await drain(h)

    assert len(h.host.outcomes) == 1


@pytest.mark.asyncio
async def test_host_refusal_on_settlement_during_early_close_is_raised__g5(harness):
    h = harness
    h.script.append([text("a"), text("b", 1), final(USAGE)])
    generator = stream(h)
    await anext(generator)
    h.host.refuse_after = HostRefusal("ledger unavailable")

    with pytest.raises(HostRefusal):
        await generator.aclose()

    assert len(h.host.outcomes) == 1


@pytest.mark.asyncio
async def test_invocation_context_exists_only_inside_stream_steps__g6(harness):
    h = harness
    h.script.append([text("a"), text("b", 1), final(USAGE)])
    in_gaps = []
    async for _ in stream(h):
        in_gaps.append((attempt_lifecycle.get(), governed_use_lease.get()))

    assert in_gaps == [(None, None)] * 3
    assert h.calls[0]["lifecycle"] is h.host
    assert h.calls[0]["lease"] is h.lease
    assert (attempt_lifecycle.get(), governed_use_lease.get()) == (None, None)


@pytest.mark.asyncio
async def test_ungoverned_stream_is_unchanged__g6(harness):
    h = harness
    h.script.append([text("a"), final(USAGE)])

    chunks = [
        c
        async for c in h.service.call_llm_stream_async(
            MESSAGES, provider="anthropic", model="m"
        )
    ]

    assert len(chunks) == 2
    assert h.calls == [{"lifecycle": None, "lease": None}]
    assert h.host.events == h.events and "before" not in h.events
    h.service._client_factory.begin_governed_invocation.assert_not_called()
    kwargs = h.service._client_factory.get_or_create_client.call_args.kwargs
    assert "single_dispatch" not in kwargs


@pytest.mark.asyncio
async def test_governed_stream_acquires_a_single_dispatch_client__g1(harness):
    h = harness
    h.script.append([text("a"), final(USAGE)])
    await drain(h)
    kwargs = h.service._client_factory.get_or_create_client.call_args.kwargs
    assert kwargs == {"streaming": True, "single_dispatch": True}


@pytest.mark.asyncio
async def test_prompt_caching_is_applied_to_a_governed_stream__g7(harness):
    h = harness
    h.script.append([text("a"), final(USAGE)])
    h.service.routing_config = Mock(supports_prompt_caching=Mock(return_value=True))
    await drain(h, cache_system_prompt=True)
    args = h.service._message_utils.inject_cache_metadata.call_args.args
    assert args[1:] == ("anthropic", True)


@pytest.mark.asyncio
async def test_lifecycle_is_not_passed_to_the_provider_as_an_option__g6(harness):
    h = harness
    h.script.append([text("a"), final(USAGE)])
    seen = {}
    original = h.service._call_llm_stream_async_core

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return original(*args, **kwargs)

    h.service._call_llm_stream_async_core = spy
    await drain(h)
    assert "attempt_lifecycle" not in seen


@pytest.mark.asyncio
async def test_missing_rate_refuses_before_sending__g1(harness):
    h = harness
    h.service._cost_calculator = Mock()
    h.service._cost_calculator.get_rates.side_effect = LLMConfigurationError("bad")
    h.script.append([text("a"), final(USAGE)])

    with pytest.raises(LLMConfigurationError):
        await drain(h)

    assert h.calls == [] and h.host.outcomes == []


def test_refusal_wrapper_is_unwrapped_for_callers__g1():
    original = HostRefusal("x")
    assert AttemptLifecycleRefusal(original).original is original


class _Events:
    def __init__(self, events):
        self.events = events

    async def __aenter__(self):
        async def run():
            for event in self.events:
                yield event

        return run()

    async def __aexit__(self, *_):
        return False


@pytest.mark.asyncio
async def test_anthropic_seam_reports_the_message_id_as_request_id__g2():
    from agentmap.services.llm.stream_seam import AnthropicStreamSeam

    events = [
        SimpleNamespace(
            type="message_start",
            message=SimpleNamespace(
                id="msg_abc",
                usage=SimpleNamespace(
                    input_tokens=3,
                    cache_creation_input_tokens=0,
                    cache_read_input_tokens=7,
                ),
            ),
        ),
        SimpleNamespace(
            type="message_delta",
            usage=SimpleNamespace(output_tokens=2),
            delta=SimpleNamespace(stop_reason="end_turn"),
        ),
    ]
    client = SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **_: _Events(events))
    )

    chunks = [
        c async for c in AnthropicStreamSeam().stream([], {"model": "m"}, client=client)
    ]

    assert chunks[-1].provider_request_id == "msg_abc"
    assert chunks[-1].usage.cache_read_input_tokens == 7


@pytest.mark.asyncio
async def test_openai_seam_reports_cached_prompt_tokens__g2():
    from agentmap.services.llm.stream_seam import OpenAIStreamSeam

    async def create(**_):
        async def run():
            yield SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(
                    prompt_tokens=100,
                    completion_tokens=5,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=64),
                ),
            )

        return run()

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )

    chunks = [
        c async for c in OpenAIStreamSeam().stream([], {"model": "m"}, client=client)
    ]

    assert chunks[-1].usage == LLMUsage(
        input_tokens=100, output_tokens=5, cache_read_input_tokens=64
    )


@pytest.mark.asyncio
async def test_unavailable_cost_accounting_is_settled_then_refused__g2(harness):
    h = harness
    h.script.append([text("a"), final(USAGE)])
    h.service._cost_calculator.calculate = Mock(side_effect=RuntimeError("boom"))

    with pytest.raises(LLMConfigurationError, match="accounting unavailable"):
        await drain(h)

    (outcome,) = h.host.outcomes
    assert outcome.classification == "receipt_error" and outcome.cost_usd is None


@pytest.mark.asyncio
async def test_a_failure_returned_by_success_settlement_is_raised__g5():
    failure = LLMProviderError("late")
    attempt = SimpleNamespace(settle=AsyncMock(return_value=failure))

    with pytest.raises(LLMProviderError) as caught:
        await LLMService._settle_governed_stream_success(attempt)

    assert caught.value is failure


@pytest.mark.asyncio
async def test_refusal_while_closing_an_isolated_stream_reaches_the_closer__g5(
    harness,
):
    from agentmap.services.llm.stream_lifecycle import isolated_llm_stream

    h = harness
    h.script.append([text("a"), text("b", 1), final(USAGE)])
    isolated = isolated_llm_stream(
        lambda: h.service._invoke_with_resilience_stream_async(
            MESSAGES, {}, "anthropic", "m", Mock(), None
        ),
        h.host,
        h.lease,
    )
    await anext(isolated)
    h.host.refuse_after = HostRefusal("ledger unavailable")

    with pytest.raises(HostRefusal):
        await isolated.aclose()

    assert len(h.host.outcomes) == 1


@pytest.mark.asyncio
async def test_a_lifecycle_given_when_the_service_was_built_governs_streams__g6(
    harness,
):
    h = harness
    h.service._attempt_lifecycle = h.host
    h.script.append([text("x"), final(USAGE)])

    chunks = [
        c
        async for c in h.service.call_llm_stream_async(
            MESSAGES, provider="anthropic", model="m"
        )
    ]

    assert chunks[-1].is_final
    assert h.events.index("before") < h.events.index("send")
    assert len(h.host.outcomes) == 1 and h.lease.released == 1


@pytest.mark.asyncio
async def test_a_chunk_cut_short_prices_nothing_and_is_withheld__g3(harness):
    h = harness
    cut = final(LLMUsage(input_tokens=1000))
    cut.stream_complete = False
    h.script.append([text("par"), cut])

    got = []
    with pytest.raises(LLMProviderError):
        async for chunk in stream(h):
            got.append(chunk)

    assert [c.is_final for c in got] == [False]
    (outcome,) = h.host.outcomes
    assert outcome.cost_usd is None and outcome.usage is None
    assert outcome.response_evidence.status == "partial"


@pytest.mark.asyncio
async def test_a_cut_short_stream_with_no_text_may_retry__g4(harness, monkeypatch):
    h = harness
    cut = final(LLMUsage(input_tokens=1000))
    cut.stream_complete = False
    h.script.extend([[cut], [text("ok"), final(USAGE)]])
    monkeypatch.setattr(
        "agentmap.services.llm_service.is_retryable",
        lambda error: isinstance(error, LLMProviderError),
    )

    chunks = await drain(h)

    assert "".join(c.text_delta for c in chunks) == "ok"
    assert [d.retry_ordinal for d in h.host.descriptions] == [1, 2]


@pytest.mark.asyncio
async def test_a_wrapper_without_the_needed_members_is_reported_clearly():
    from agentmap.exceptions import LLMDependencyError
    from agentmap.services.llm.stream_seam import AnthropicStreamSeam

    class Wrapper:
        pass

    with pytest.raises(LLMDependencyError, match="_get_request_payload"):
        async for _ in AnthropicStreamSeam().stream(
            MESSAGES, {"model": "m"}, client=Wrapper()
        ):
            pass
