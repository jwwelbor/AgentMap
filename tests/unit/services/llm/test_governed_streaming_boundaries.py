"""Governed streaming through the real service wiring and fallback ladder."""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from agentmap.exceptions import LLMProviderError
from tests.fresh_suite.unit.services.llm.test_attempt_lifecycle import (
    AccountingRefusal,
    Ledger,
    observed_response,
    raw_response,
    service_with_client,
)
from tests.fresh_suite.unit.services.llm.test_attempt_lifecycle_boundaries import (
    fallback_service,
)


async def _stream_with_lifecycle(svc, ledger):
    return [
        chunk
        async for chunk in svc.call_llm_stream_async(
            [{"role": "user", "content": "synthetic"}],
            provider="openai",
            model="test-model",
            max_tokens=77,
            attempt_lifecycle=ledger,
        )
    ]


def _failing_stream_provider(calls):
    async def stream_provider(*_args, **_kwargs):
        calls.append(1)
        raise LLMProviderError("primary stream failed")
        yield  # pragma: no cover - makes this an async generator

    return stream_provider


@pytest.mark.asyncio
async def test_streaming_refused_admission_sends_nothing__b102():
    svc = service_with_client(Mock())
    calls = []
    with patch(
        "agentmap.services.llm_service.stream_provider", _failing_stream_provider(calls)
    ):
        with pytest.raises(AccountingRefusal, match="cap reached"):
            await _stream_with_lifecycle(svc, Ledger("0"))
    assert calls == []


@pytest.mark.asyncio
async def test_streaming_fallback_tier_is_admitted_separately__b102():
    client = Mock(
        ainvoke=AsyncMock(side_effect=lambda _: observed_response(raw_response()))
    )
    svc = fallback_service(client)
    calls = []

    class TolerantLedger(Ledger):
        async def before_attempt(self, description):
            identity = str(len(self.rows) + 1)
            self.rows[identity] = None
            self.descriptions.append(description)
            self.events.append(("begin", identity))
            return identity

    ledger = TolerantLedger("10")
    with patch(
        "agentmap.services.llm_service.stream_provider", _failing_stream_provider(calls)
    ):
        chunks = await _stream_with_lifecycle(svc, ledger)

    assert "".join(c.text_delta for c in chunks) == "ok"
    assert calls == [1] and client.ainvoke.await_count == 1
    assert [e[0] for e in ledger.events] == ["begin", "settle", "begin", "settle"]
    assert ledger.rows["1"].classification == "provider_error"


@pytest.mark.asyncio
async def test_streaming_fallback_tier_can_be_refused_by_the_host__b102():
    client = Mock(ainvoke=AsyncMock())
    svc = fallback_service(client)
    ledger = Ledger("10")
    calls = []
    with patch(
        "agentmap.services.llm_service.stream_provider", _failing_stream_provider(calls)
    ):
        with pytest.raises(AccountingRefusal, match="unresolved charge"):
            await _stream_with_lifecycle(svc, ledger)
    client.ainvoke.assert_not_awaited()
    assert len(ledger.rows) == 1
