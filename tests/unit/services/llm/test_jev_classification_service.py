"""Offline tests for Jev (TypeSafe System One) classification service.

All HTTP calls run against ``httpx.MockTransport`` with zero network I/O.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from agentmap.di import ApplicationContainer
from agentmap.exceptions import LLMConfigurationError, LLMProviderError
from agentmap.models.llm_execution import LLMUsage
from agentmap.services.agent.agent_service_injection_service import (
    AgentServiceInjectionService,
)
from agentmap.services.llm.jev_classification_service import (
    CLOUDFLARE_DEFAULT_MODEL,
    TYPESAFE_DEFAULT_ENDPOINT,
    TYPESAFE_DEFAULT_MODEL,
    JevClassificationService,
)
from agentmap.services.llm_attempt_file_logger import LLMAttemptFileLogger
from agentmap.services.protocols import (
    JevCapableAgent,
    JevClassificationServiceProtocol,
)
from tests.fresh_suite.unit.services.llm.test_attempt_lifecycle import Ledger
from tests.utils.mock_service_factory import MockServiceFactory

PRICING = {
    "models": {
        "typesafe": {
            TYPESAFE_DEFAULT_MODEL: {
                "input_per_1m": "0.50",
                "output_per_1m": "1.00",
            }
        },
        "cloudflare": {
            CLOUDFLARE_DEFAULT_MODEL: {
                "input_per_1m": "0.20",
                "output_per_1m": "0.40",
            }
        },
    }
}


def _make_service(
    handler: Any,
    *,
    jev_config: dict[str, Any] | None = None,
    pricing: dict[str, Any] = PRICING,
    log_dir: Path | None = None,
) -> tuple[JevClassificationService, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    logging_service = MockServiceFactory.create_mock_logging_service()
    app_config = Mock()
    app_config.get_llm_config.side_effect = lambda provider: (
        dict(jev_config or {}) if provider == "jev" else {}
    )
    app_config.get_llm_pricing_config.return_value = pricing

    file_logger = (
        LLMAttemptFileLogger(log_dir, logging_service) if log_dir is not None else None
    )
    service = JevClassificationService(
        app_config_service=app_config,
        logging_service=logging_service,
        attempt_lifecycle=file_logger,
        http_transport=httpx.MockTransport(recording_handler),
    )
    return service, requests


def _read_call_log(log_dir: Path) -> list[dict[str, Any]]:
    files = sorted(log_dir.glob("llm-calls-*.jsonl"))
    assert len(files) == 1
    return [
        json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()
    ]


@pytest.mark.asyncio
async def test_jev_direct_typesafe_classification_success_with_pricing_and_call_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-secret-key")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "answers": {
                    "classification": {
                        "type": "choice",
                        "choice": "combat",
                        "probabilities": {
                            "combat": 0.91,
                            "social": 0.06,
                            "exploration": 0.03,
                        },
                        "confidence": 0.91,
                    }
                },
                "usage": {"input_tokens": 1000, "output_tokens": 200},
            },
            headers={"x-request-id": "ts-req-101"},
        )

    service, requests = _make_service(handler, log_dir=tmp_path)
    ledger = Ledger()

    result = await service.classify_async(
        question="Which game mode fits the player's action?",
        allowed_answers=["combat", "social", "exploration"],
        context="I draw my blade and lunge at the watch captain.",
        attempt_lifecycle=ledger,
    )

    assert len(requests) == 1
    req = requests[0]
    assert str(req.url) == TYPESAFE_DEFAULT_ENDPOINT
    assert req.headers["authorization"] == "Bearer ts-test-secret-key"
    sent = json.loads(req.content)
    assert sent["model"] == TYPESAFE_DEFAULT_MODEL
    assert sent["state"] == "I draw my blade and lunge at the watch captain."
    assert sent["questions"]["classification"]["type"] == "choice"
    assert sent["questions"]["classification"]["criteria"] == {
        "combat": "combat",
        "social": "social",
        "exploration": "exploration",
    }

    assert result.chosen_answer == "combat"
    assert result.probabilities == {
        "combat": 0.91,
        "social": 0.06,
        "exploration": 0.03,
    }
    assert result.confidence == pytest.approx(0.91)
    assert result.usage == LLMUsage(input_tokens=1000, output_tokens=200)
    # (1000 * 0.50 + 200 * 1.00) / 1e6 = 0.000700 USD
    expected_cost = Decimal("0.000700")
    assert result.cost is not None
    assert result.cost.total_cost == expected_cost
    assert result.latency_ms >= 0.0
    assert result.resolved_provider == "typesafe"
    assert result.resolved_model == TYPESAFE_DEFAULT_MODEL
    assert result.provider_request_id == "ts-req-101"

    assert len(ledger.rows) == 1
    outcome = ledger.rows["1"]
    assert outcome.classification == "non_text"
    assert outcome.cost_usd == expected_cost
    assert outcome.provider_request_id == "ts-req-101"
    assert outcome.response_evidence.http_status == 200

    records = _read_call_log(tmp_path)
    assert len(records) == 1
    assert records[0]["provider"] == "typesafe"
    assert records[0]["was_success"] is True
    assert records[0]["input_tokens"] == 1000
    assert records[0]["output_tokens"] == 200
    assert Decimal(records[0]["cost_usd"]) == expected_cost


@pytest.mark.asyncio
@pytest.mark.parametrize("nested_result", [False, True])
async def test_jev_cloudflare_workers_ai_classification_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, nested_result: bool
):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-test-secret-token")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-123456")

    inner = {
        "answers": {
            "classification": {
                "type": "choice",
                "choice": "yes",
                "probabilities": {"yes": 0.85, "no": 0.15},
                "confidence": 0.85,
            }
        },
        "usage": {"input_tokens": 500, "output_tokens": 50},
    }
    envelope = (
        {"result": {"result": inner}, "success": True, "errors": [], "messages": []}
        if nested_result
        else {"result": inner, "success": True, "errors": [], "messages": []}
    )

    service, requests = _make_service(
        lambda _req: httpx.Response(200, json=envelope, headers={"cf-ray": "ray-77"}),
        log_dir=tmp_path,
    )
    ledger = Ledger()

    result = await service.classify_async(
        question="Did the player attempt a stealth check?",
        allowed_answers={
            "yes": "The player tried to hide or move quietly.",
            "no": "The player acted openly.",
        },
        context="I slip behind the crates before the guard turns around.",
        attempt_lifecycle=ledger,
    )

    assert len(requests) == 1
    req = requests[0]
    assert (
        str(req.url)
        == "https://api.cloudflare.com/client/v4/accounts/acct-123456/ai/run/typesafe/jev"
    )
    assert req.headers["authorization"] == "Bearer cf-test-secret-token"
    sent = json.loads(req.content)
    assert "model" not in sent
    assert sent["questions"]["classification"]["criteria"]["yes"].startswith(
        "The player"
    )

    assert result.chosen_answer == "yes"
    assert result.probabilities == {"yes": 0.85, "no": 0.15}
    assert result.resolved_provider == "cloudflare"
    assert result.resolved_model == CLOUDFLARE_DEFAULT_MODEL
    assert result.provider_request_id == "ray-77"
    # (500 * 0.20 + 50 * 0.40) / 1e6 = 0.000120 USD
    expected_cost = Decimal("0.000120")
    assert result.cost is not None
    assert result.cost.total_cost == expected_cost
    assert ledger.rows["1"].cost_usd == expected_cost


@pytest.mark.asyncio
async def test_jev_unpriced_model_returns_none_cost_no_silent_zero(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-secret-key")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)

    service, _ = _make_service(
        lambda _req: httpx.Response(
            200,
            json={
                "answers": {
                    "classification": {
                        "choice": "low",
                        "probabilities": {"low": 0.9, "high": 0.1},
                    }
                },
                "usage": {"input_tokens": 100, "output_tokens": 10},
            },
        ),
        pricing={"models": {}},
    )

    result = await service.classify_async(
        question="Threat level?",
        allowed_answers=["low", "high"],
        context="A sleepy cat sits on the wall.",
    )
    assert result.cost is None


@pytest.mark.asyncio
async def test_jev_refuses_answer_outside_allowed_list_and_records_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-secret-key")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)

    service, _ = _make_service(
        lambda _req: httpx.Response(
            200,
            json={
                "answers": {
                    "classification": {
                        "choice": "invented_choice",
                        "probabilities": {"invented_choice": 0.95, "yes": 0.05},
                    }
                },
                "usage": {"input_tokens": 80, "output_tokens": 5},
            },
        ),
        log_dir=tmp_path,
    )
    ledger = Ledger()

    with pytest.raises(LLMProviderError, match="disallowed answer"):
        await service.classify_async(
            question="Is the door locked?",
            allowed_answers=["yes", "no"],
            context="The oak door stands ajar.",
            attempt_lifecycle=ledger,
        )

    assert len(ledger.rows) == 1
    outcome = ledger.rows["1"]
    assert outcome.classification == "provider_error"
    assert outcome.response_evidence.http_status == 200
    assert outcome.response_evidence.body is not None
    assert b"invented_choice" in outcome.response_evidence.body

    records = _read_call_log(tmp_path)
    assert len(records) == 1
    assert records[0]["was_success"] is False
    assert "disallowed answer" in (records[0]["error_message"] or "")


@pytest.mark.asyncio
async def test_jev_4xx_keeps_evidence_and_redacts_api_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    secret = "ts-live-secret-99887766"
    monkeypatch.setenv("TYPESAFE_API_KEY", secret)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)

    service, _ = _make_service(
        lambda _req: httpx.Response(
            429,
            json={"error": {"message": f"Rate limit exceeded for token {secret}"}},
        ),
        log_dir=tmp_path,
    )
    ledger = Ledger()

    with pytest.raises(LLMProviderError, match="429") as exc_info:
        await service.classify_async(
            question="Intent?",
            allowed_answers=["attack", "parley"],
            context="I raise my hands.",
            attempt_lifecycle=ledger,
        )
    assert secret not in str(exc_info.value)

    outcome = ledger.rows["1"]
    assert outcome.classification == "provider_error"
    assert outcome.response_evidence.http_status == 429
    assert outcome.response_evidence.status == "available"
    assert outcome.usage is None
    assert secret not in (outcome.error_message or "")

    records = _read_call_log(tmp_path)
    assert len(records) == 1
    assert records[0]["was_success"] is False
    assert records[0]["http_status"] == 429
    assert secret not in (records[0]["error_message"] or "")


@pytest.mark.asyncio
async def test_jev_missing_keys_fail_loudly_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)

    service, requests = _make_service(lambda _req: httpx.Response(200, json={}))

    # 1. No credentials at all
    with pytest.raises(LLMConfigurationError, match="TYPESAFE_API_KEY"):
        await service.classify_async(
            question="Check?",
            allowed_answers=["a", "b"],
            context="ctx",
        )
    assert requests == []

    # 2. Explicit backend="typesafe" must not silently fall back to Cloudflare
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "cf-account")
    with pytest.raises(LLMConfigurationError, match="TYPESAFE_API_KEY"):
        await service.classify_async(
            question="Check?",
            allowed_answers=["a", "b"],
            context="ctx",
            backend="typesafe",
        )
    assert requests == []

    # 3. Both backends configured without explicit choice must fail closed
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-token")
    with pytest.raises(LLMConfigurationError, match="explicitly"):
        await service.classify_async(
            question="Check?",
            allowed_answers=["a", "b"],
            context="ctx",
        )
    assert requests == []


def test_jev_exposed_via_di_container_and_agent_injection():
    container = ApplicationContainer()
    svc = container.jev_classification_service()
    assert isinstance(svc, JevClassificationService)
    assert isinstance(svc, JevClassificationServiceProtocol)
    assert container.jev_classification_service() is svc

    class _ClassifierNode:
        name = "scene_classifier"

        def __init__(self) -> None:
            self.jev_service: JevClassificationServiceProtocol | None = None

        def configure_jev_classification_service(
            self, jev_classification_service: JevClassificationServiceProtocol
        ) -> None:
            self.jev_service = jev_classification_service

    node = _ClassifierNode()
    assert isinstance(node, JevCapableAgent)

    logging_service = MockServiceFactory.create_mock_logging_service()
    injector = AgentServiceInjectionService(
        llm_service=Mock(),
        storage_service_manager=Mock(),
        logging_service=logging_service,
        jev_classification_service=svc,
    )
    configured = injector.configure_core_services(node, required_services={"jev"})
    assert configured == 1
    assert node.jev_service is svc


@pytest.mark.asyncio
async def test_jev_evaluate_async_multi_question_choice_and_noul(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from agentmap.models.jev_classification import JevQuestion

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-secret-key")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)

    service, requests = _make_service(
        lambda _req: httpx.Response(
            200,
            json={
                "model": "jev-latest",
                "answers": {
                    "route": {
                        "type": "choice",
                        "choice": "combat",
                        "probabilities": {
                            "simple": 0.1,
                            "combat": 0.85,
                            "complex": 0.05,
                        },
                        "confidence": 0.82,
                    },
                    "needs_rule": {
                        "type": "noul",
                        "noul": 0.94,
                    },
                },
                "usage": {"input_tokens": 1000, "output_tokens": 0},
            },
            headers={"x-request-id": "ts-multi-1"},
        ),
        log_dir=tmp_path,
    )

    res = await service.evaluate_async(
        {
            "route": JevQuestion(
                question_type="choice",
                instructions="Which route?",
                criteria={"simple": "simple", "combat": "combat", "complex": "complex"},
            ),
            "needs_rule": JevQuestion(
                question_type="noul",
                instructions="Does this require a roll?",
            ),
        },
        context={"player_action": "strike the goblin"},
    )

    assert len(requests) == 1
    sent = json.loads(requests[0].content)
    assert set(sent["questions"]) == {"route", "needs_rule"}
    assert sent["questions"]["needs_rule"]["type"] == "noul"
    assert res.answers["route"].choice == "combat"
    assert res.answers["route"].probabilities["combat"] == pytest.approx(0.85)
    assert res.answers["needs_rule"].noul == pytest.approx(0.94)
    assert res.provider_request_id == "ts-multi-1"
    assert res.cost is not None
    assert res.cost.total_cost == Decimal("0.000500")


@pytest.mark.asyncio
async def test_jev_evaluate_async_refuses_bad_noul_and_missing_answer(
    monkeypatch: pytest.MonkeyPatch,
):
    from agentmap.models.jev_classification import JevQuestion

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-secret-key")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)

    svc_range, _ = _make_service(
        lambda _req: httpx.Response(
            200,
            json={
                "answers": {"needs_rule": {"type": "noul", "noul": 1.25}},
                "usage": {"input_tokens": 100, "output_tokens": 0},
            },
        )
    )
    with pytest.raises(LLMProviderError, match="out-of-range noul"):
        await svc_range.evaluate_async(
            {"needs_rule": JevQuestion(question_type="noul", instructions="Roll?")},
            context="ctx",
        )

    svc_missing, _ = _make_service(
        lambda _req: httpx.Response(
            200,
            json={
                "answers": {},
                "usage": {"input_tokens": 100, "output_tokens": 0},
            },
        )
    )
    with pytest.raises(
        LLMProviderError, match="missing answer for question 'needs_rule'"
    ):
        await svc_missing.evaluate_async(
            {"needs_rule": JevQuestion(question_type="noul", instructions="Roll?")},
            context="ctx",
        )


@pytest.mark.asyncio
async def test_jev_evaluate_async_settles_cancelled_under_outer_wait_for(
    monkeypatch: pytest.MonkeyPatch,
):
    import asyncio

    from agentmap.models.jev_classification import JevQuestion

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-secret-key")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)

    transport_entered = asyncio.Event()

    class _HangingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            transport_entered.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    logging_service = MockServiceFactory.create_mock_logging_service()
    app_config = Mock()
    app_config.get_llm_config.side_effect = lambda provider: (
        {} if provider == "jev" else {}
    )
    app_config.get_llm_pricing_config.return_value = PRICING

    service = JevClassificationService(
        app_config_service=app_config,
        logging_service=logging_service,
        http_transport=_HangingTransport(),
    )
    ledger = Ledger()

    task = asyncio.create_task(
        service.evaluate_async(
            {
                "route": JevQuestion(
                    question_type="choice",
                    instructions="Which route?",
                    criteria={"combat": "combat", "fallback": "fallback"},
                )
            },
            context="charge the goblin",
            attempt_lifecycle=ledger,
        )
    )
    await transport_entered.wait()

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(task, timeout=0.05)

    assert len(ledger.rows) == 1
    pending = [k for k, v in ledger.rows.items() if v is None]
    assert pending == []
    outcome = ledger.rows["1"]
    assert outcome.classification == "cancelled"
    assert outcome.error_type == "CancelledError"
    assert outcome.cost_usd is None
    assert "ts-test-secret-key" not in (outcome.error_message or "")


def test_jev_reuses_pooled_client_and_handles_timeout_and_new_loops(
    monkeypatch: pytest.MonkeyPatch,
):
    import asyncio

    from agentmap.models.jev_classification import JevQuestion

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-secret-key")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)

    created_clients: list[Any] = []
    seen_timeouts: list[Any] = []

    class _FakeAsyncClient:
        def __init__(self, *, transport: Any = None) -> None:
            self.transport = transport
            self.is_closed = False
            self.closed_count = 0
            created_clients.append(self)

        async def post(
            self, url: str, *, json: Any, headers: Any, timeout: Any = None
        ) -> httpx.Response:
            seen_timeouts.append(timeout)
            return httpx.Response(
                200,
                json={
                    "model": "jev-latest",
                    "answers": {
                        "route": {
                            "type": "choice",
                            "choice": "combat",
                            "probabilities": {"combat": 0.9, "fallback": 0.1},
                            "confidence": 0.9,
                        }
                    },
                    "usage": {"input_tokens": 10, "output_tokens": 1},
                },
            )

        async def aclose(self) -> None:
            self.is_closed = True
            self.closed_count += 1

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    service, _ = _make_service(lambda _r: httpx.Response(200))
    q = {
        "route": JevQuestion(
            question_type="choice",
            instructions="Pick route",
            criteria={"combat": "c", "fallback": "f"},
        )
    }

    async def _run_two() -> None:
        await service.evaluate_async(q, context="a", timeout=1.5)
        await service.evaluate_async(q, context="b", timeout=3.25)
        assert len(created_clients) == 1

    asyncio.run(_run_two())
    assert seen_timeouts == [1.5, 3.25]

    async def _run_on_second_loop() -> None:
        await service.evaluate_async(q, context="c", timeout=2.0)
        assert len(created_clients) == 2
        await service.aclose()
        assert created_clients[1].is_closed is True

    asyncio.run(_run_on_second_loop())
