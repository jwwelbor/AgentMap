"""Governed Anthropic streaming with the real SDK and LangChain wrapper.

A local HTTP server plays recorded-style server-sent events; nothing leaves the
machine. These tests cover what fake providers cannot: the request body the
real client builds and how real transport failures reach settlement.
"""

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import Mock

import pytest
import pytest_asyncio

from agentmap.exceptions import LLMProviderError
from agentmap.models.llm_attempt import LLMAttemptOutcome
from agentmap.services.llm.cost_calculator import LLMCostCalculator
from tests.fresh_suite.unit.services.test_llm_resilience import _make_service

pytest.importorskip("anthropic")
pytest.importorskip("langchain_anthropic")

MODEL = "test-model"
PRICING = {
    "catalog_version": "t1",
    "currency": "USD",
    "models": {
        "anthropic": {
            MODEL: {
                "input_per_1m": "3",
                "output_per_1m": "15",
                "cache_write_per_1m": "3.75",
                "cache_read_per_1m": "0.3",
            }
        }
    },
}
MESSAGES = [
    {"role": "system", "content": "You are terse."},
    {"role": "user", "content": "hi"},
]


def sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def message_events(
    texts=("Hel", "lo"), cache_read=4000, stop=True, request_text_only=True
) -> List[bytes]:
    usage = {
        "input_tokens": 1000,
        "cache_creation_input_tokens": 200,
        "cache_read_input_tokens": cache_read,
        "output_tokens": 1,
    }
    events = [
        sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_local",
                    "type": "message",
                    "role": "assistant",
                    "model": MODEL,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            },
        ),
        sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
    ]
    for piece in texts:
        events.append(
            sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": piece},
                },
            )
        )
    events.append(sse("content_block_stop", {"type": "content_block_stop", "index": 0}))
    events.append(
        sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 500},
            },
        )
    )
    if stop:
        events.append(sse("message_stop", {"type": "message_stop"}))
    return events


def json_message(text="Hello") -> bytes:
    return json.dumps(
        {
            "id": "msg_local",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {
                "input_tokens": 1000,
                "cache_creation_input_tokens": 200,
                "cache_read_input_tokens": 4000,
                "output_tokens": 500,
            },
        }
    ).encode()


class LocalAnthropic:
    """A loopback server that answers each request from a script."""

    def __init__(self) -> None:
        self.script: List[Any] = []
        self.bodies: List[dict] = []
        self.paths: List[str] = []
        self.closed_by_client = asyncio.Event()
        self._server: Optional[asyncio.AbstractServer] = None
        self._writers: List[Any] = []

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        await self._server.wait_closed()

    async def _serve(self, reader, writer) -> None:
        self._writers.append(writer)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode().split("\r\n")
                headers = {
                    k.lower(): v
                    for k, v in (l.split(": ", 1) for l in lines[1:] if ": " in l)
                }
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                self.paths.append(lines[0].split(" ")[1])
                self.bodies.append(json.loads(body))
                step = self.script[min(len(self.bodies), len(self.script)) - 1]
                if not await self._respond(step, reader, writer):
                    return
        except (asyncio.IncompleteReadError, ConnectionError):
            return
        finally:
            writer.close()

    async def _respond(self, step, reader, writer) -> bool:
        kind = step[0]
        if kind == "json":
            payload = step[1]
            writer.write(
                b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                b"request-id: req_local\r\ncontent-length: "
                + str(len(payload)).encode()
                + b"\r\n\r\n"
                + payload
            )
            await writer.drain()
            return True
        if kind == "status":
            payload = json.dumps(
                {"type": "error", "error": {"type": "api_error", "message": "boom"}}
            ).encode()
            writer.write(
                f"HTTP/1.1 {step[1]} X\r\ncontent-type: application/json\r\n"
                f"content-length: {len(payload)}\r\nconnection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
            return False
        events, ending = step[1], step[2]
        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"request-id: req_local\r\ntransfer-encoding: chunked\r\n\r\n"
        )
        for event in events:
            writer.write(f"{len(event):x}\r\n".encode() + event + b"\r\n")
            await writer.drain()
        if ending == "end":
            writer.write(b"0\r\n\r\n")
            await writer.drain()
            return True
        if ending == "hold":
            await reader.read()
            self.closed_by_client.set()
            return False
        writer.transport.abort()
        return False


class Host:
    def __init__(self) -> None:
        self.descriptions: List[Any] = []
        self.outcomes: List[LLMAttemptOutcome] = []

    async def before_attempt(self, description) -> str:
        self.descriptions.append(description)
        return str(len(self.descriptions))

    async def after_attempt(self, attempt_id, outcome) -> None:
        self.outcomes.append(outcome)


@pytest_asyncio.fixture
async def world(monkeypatch):
    server = LocalAnthropic()
    url = await server.start()
    monkeypatch.setenv("ANTHROPIC_API_URL", url)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    service = _make_service()
    service.routing_config = Mock(supports_prompt_caching=Mock(return_value=True))
    service._resilience_config["retry"].update(backoff_base=0, backoff_max=0)
    service._cost_calculator = LLMCostCalculator(
        PRICING, SimpleNamespace(get_class_logger=lambda _: Mock())
    )
    yield SimpleNamespace(server=server, service=service, host=Host())
    await server.stop()


def stream(world, cache=False):
    return world.service.call_llm_stream_async(
        MESSAGES,
        provider="anthropic",
        model=MODEL,
        cache_system_prompt=cache,
        attempt_lifecycle=world.host,
    )


async def drain(world, **kw):
    return [chunk async for chunk in stream(world, **kw)]


@pytest.mark.asyncio
async def test_streamed_request_body_matches_the_non_streamed_call(world):
    world.server.script = [("json", json_message()), ("sse", message_events(), "end")]
    await world.service.call_llm_async(
        MESSAGES,
        provider="anthropic",
        model=MODEL,
        cache_system_prompt=True,
        attempt_lifecycle=Host(),
    )
    await drain(world, cache=True)

    plain, streamed = world.server.bodies
    assert streamed.pop("stream") is True
    assert "stream" not in plain
    assert streamed == plain
    assert plain["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert all(m["role"] != "system" for m in plain["messages"])
    assert not {k for k, v in streamed.items() if v is None}
    assert "stream_usage" not in streamed and "max_retries" not in streamed


@pytest.mark.asyncio
async def test_normal_reply_reports_cached_tokens_and_cost(world):
    world.server.script = [("sse", message_events(), "end")]

    chunks = await drain(world)

    assert "".join(c.text_delta for c in chunks) == "Hello"
    (outcome,) = world.host.outcomes
    assert outcome.classification == "text"
    assert outcome.usage.cache_read_input_tokens == 4000
    assert outcome.usage.cache_creation_input_tokens == 200
    # 1000*3 + 500*15 + 200*3.75 + 4000*0.3 per million
    assert outcome.cost_usd == Decimal("0.012450")
    assert outcome.provider_request_id == "req_local"
    assert outcome.response_evidence.status == "available"
    assert len(world.server.bodies) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 529])
async def test_error_status_before_text_sends_one_request_per_admitted_attempt(
    world, status
):
    world.server.script = [("status", status)]

    with pytest.raises(Exception):
        await drain(world)

    assert len(world.server.bodies) == len(world.host.descriptions) >= 1
    assert len(world.host.outcomes) == len(world.host.descriptions)
    assert {o.classification for o in world.host.outcomes} == {"provider_error"}
    assert all(o.cost_usd is None for o in world.host.outcomes)


@pytest.mark.asyncio
async def test_error_event_mid_stream_settles_partial_text_without_retry(world):
    events = message_events(texts=("par", "tial"))[:4] + [
        sse(
            "error",
            {"type": "error", "error": {"type": "overloaded_error", "message": "x"}},
        )
    ]
    world.server.script = [("sse", events, "end")]
    seen = []

    with pytest.raises(Exception):
        async for chunk in stream(world):
            seen.append(chunk.text_delta)

    assert seen == ["par", "tial"][: len(seen)] and seen
    assert len(world.server.bodies) == 1 == len(world.host.outcomes)
    (outcome,) = world.host.outcomes
    assert outcome.classification == "provider_error"
    assert outcome.cost_usd is None
    assert outcome.response_evidence.status == "partial"
    assert outcome.response_evidence.body.decode() == "".join(seen)


@pytest.mark.asyncio
async def test_dropped_connection_mid_stream_settles_partial_text_without_retry(world):
    world.server.script = [("sse", message_events(texts=("par",))[:3], "drop")]
    seen = []

    with pytest.raises(Exception):
        async for chunk in stream(world):
            seen.append(chunk.text_delta)

    assert seen == ["par"]
    assert len(world.server.bodies) == 1 == len(world.host.outcomes)
    (outcome,) = world.host.outcomes
    assert outcome.cost_usd is None
    assert outcome.response_evidence.status == "partial"


@pytest.mark.asyncio
async def test_stream_without_message_stop_is_not_a_success_when_governed(world):
    world.server.script = [("sse", message_events(stop=False), "end")]
    seen = []

    with pytest.raises(LLMProviderError):
        async for chunk in stream(world):
            seen.append(chunk)

    assert all(not c.is_final for c in seen)
    (outcome,) = world.host.outcomes
    assert outcome.classification == "provider_error"
    assert outcome.cost_usd is None, "input-only usage must never be priced alone"
    assert outcome.response_evidence.status == "partial"
    assert len(world.server.bodies) == 1


@pytest.mark.asyncio
async def test_stream_without_message_stop_still_ends_normally_when_ungoverned(world):
    world.server.script = [("sse", message_events(stop=False), "end")]

    chunks = [
        c
        async for c in world.service.call_llm_stream_async(
            MESSAGES, provider="anthropic", model=MODEL
        )
    ]

    assert chunks[-1].is_final and chunks[-1].stream_complete is False
    assert "".join(c.text_delta for c in chunks) == "Hello"


@pytest.mark.asyncio
async def test_caller_closing_early_settles_cancelled_and_drops_the_connection(world):
    world.server.script = [("sse", message_events(texts=("a", "b"))[:3], "hold")]
    chunks = stream(world)

    first = await anext(chunks)
    await chunks.aclose()

    assert first.text_delta == "a"
    await asyncio.wait_for(world.server.closed_by_client.wait(), 5)
    (outcome,) = world.host.outcomes
    assert outcome.classification == "cancelled"
    assert outcome.cost_usd is None
    assert outcome.response_evidence.body == b"a"
    assert len(world.server.bodies) == 1
