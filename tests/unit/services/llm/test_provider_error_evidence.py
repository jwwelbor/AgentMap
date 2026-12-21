"""Offline tests for provider HTTP status, error_message, redaction, and cause chaining.

No network or provider calls are made; real SDK exceptions are constructed
in memory and driven through LLMService with fake clients.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import anthropic
import httpx
import openai
import pytest
from google.genai import errors as google_errors

from agentmap.exceptions import LLMResolvedCallError, LLMServiceError
from agentmap.models.llm_attempt import LLMAttemptDescription, LLMAttemptOutcome
from agentmap.models.llm_execution import LLMStreamChunk, LLMUsage
from agentmap.services.llm_attempt_file_logger import LLMAttemptFileLogger
from agentmap.services.llm_service import LLMService
from tests.utils.mock_service_factory import MockServiceFactory


def _build_openai_bad_request(
    message: str = "Unsupported parameter: temperature is not supported",
    param: str | None = "temperature",
) -> openai.BadRequestError:
    req = httpx.Request(
        "POST",
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": "Bearer secret-header-token-do-not-leak"},
        content=b'{"secret_request_body":"never-log-this"}',
    )
    err_body: dict[str, Any] = {
        "message": message,
        "type": "invalid_request_error",
        "code": "unsupported_value",
    }
    if param is not None:
        err_body["param"] = param
    resp = httpx.Response(400, json={"error": err_body}, request=req)
    return openai.BadRequestError(
        message=f"Error code: 400 - {{'error': {err_body!r}}}",
        response=resp,
        body=err_body,
    )


def _build_anthropic_bad_request(
    message: str = "thinking.budget_tokens: must be >= 1024",
) -> anthropic.BadRequestError:
    req = httpx.Request(
        "POST",
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": "sk-ant-header-do-not-leak"},
        content=b'{"secret_request_body":"never-log-this"}',
    )
    body = {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": message},
    }
    resp = httpx.Response(400, json=body, request=req)
    return anthropic.BadRequestError(
        message=f"Error code: 400 - {body!r}",
        response=resp,
        body=body,
    )


def _build_google_client_error(
    message: str = "Invalid value at thinking_budget",
) -> google_errors.ClientError:
    return google_errors.ClientError(
        400,
        {
            "error": {
                "code": 400,
                "message": message,
                "status": "INVALID_ARGUMENT",
            }
        },
    )


def _build_openai_timeout() -> openai.APITimeoutError:
    req = httpx.Request(
        "POST",
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": "Bearer secret-header-token-do-not-leak"},
    )
    return openai.APITimeoutError(request=req)


class RecordingAttemptFileLogger(LLMAttemptFileLogger):
    """Real LLMAttemptFileLogger that also records in-memory outcomes."""

    def __init__(self, directory: Path, logging_service: Any) -> None:
        super().__init__(directory, logging_service)
        self.outcomes: list[LLMAttemptOutcome] = []

    def after_attempt_sync(self, attempt_id: str, outcome: LLMAttemptOutcome) -> None:
        self.outcomes.append(outcome)
        super().after_attempt_sync(attempt_id, outcome)


def _make_service(
    tmp_path: Path,
    provider: str,
    model: str,
    fake_client: Any,
    *,
    logger: RecordingAttemptFileLogger | None = None,
) -> tuple[LLMService, RecordingAttemptFileLogger]:
    logging_service = MockServiceFactory.create_mock_logging_service()
    attempt_logger = logger or RecordingAttemptFileLogger(tmp_path, logging_service)

    app_config = Mock()
    app_config.get_llm_resilience_config.return_value = {
        "retry": {
            "max_attempts": 1,
            "backoff_base": 1.0,
            "backoff_max": 1.0,
            "jitter": False,
        },
        "circuit_breaker": {"failure_threshold": 5, "reset_timeout": 60},
    }
    app_config.get_llm_pricing_config.return_value = {}
    app_config.get_provider_config.return_value = {
        "api_key": "test-key",
        "model": model,
        "temperature": 0.7,
    }

    models_config = Mock()
    models_config.get_default_model.return_value = model

    service = LLMService(
        configuration=app_config,
        logging_service=logging_service,
        routing_service=None,  # type: ignore[arg-type]
        llm_models_config_service=models_config,
        features_registry_service=None,
        routing_config_service=None,
        attempt_lifecycle=attempt_logger,
    )
    service._provider_utils.get_provider_config = Mock(
        return_value={"api_key": "test-key", "model": model, "temperature": 0.7}
    )
    service._client_factory.get_or_create_client = Mock(return_value=fake_client)
    return service, attempt_logger


def _walk_causes(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__
    return chain


def _read_records(tmp_path: Path) -> list[dict[str, Any]]:
    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1
    return [json.loads(line) for line in files[0].read_text().splitlines()]


# ---------------------------------------------------------------------------
# 1. All four real SDK errors through async LLMService (in-memory + file log)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,model,build_error,expected_status,expected_type,expected_msg,expected_log_msg",
    [
        (
            "openai",
            "gpt-5-mini",
            _build_openai_bad_request,
            400,
            "BadRequestError",
            "Unsupported parameter: temperature is not supported (param: temperature)",
            "Provider attempt failed (BadRequestError, 400): "
            "Unsupported parameter: temperature is not supported (param: temperature)",
        ),
        (
            "anthropic",
            "claude-sonnet-4-6",
            _build_anthropic_bad_request,
            400,
            "BadRequestError",
            "thinking.budget_tokens: must be >= 1024",
            "Provider attempt failed (BadRequestError, 400): "
            "thinking.budget_tokens: must be >= 1024",
        ),
        (
            "google",
            "gemini-2.5-flash",
            _build_google_client_error,
            400,
            "ClientError",
            "Invalid value at thinking_budget",
            "Provider attempt failed (ClientError, 400): "
            "Invalid value at thinking_budget",
        ),
        (
            "openai",
            "gpt-5-mini",
            _build_openai_timeout,
            None,
            "APITimeoutError",
            "Request timed out.",
            "Provider attempt failed (APITimeoutError): Request timed out.",
        ),
    ],
)
async def test_async_failed_attempt_records_status_message_and_cause(
    tmp_path: Path,
    provider: str,
    model: str,
    build_error: Any,
    expected_status: int | None,
    expected_type: str,
    expected_msg: str,
    expected_log_msg: str,
):
    sdk_error = build_error()
    fake_client = Mock()
    fake_client.ainvoke = AsyncMock(side_effect=sdk_error)
    service, logger = _make_service(tmp_path, provider, model, fake_client)

    with pytest.raises(LLMResolvedCallError) as exc_info:
        await service.call_llm_async(
            messages=[{"role": "user", "content": "hi"}],
            provider=provider,
            model=model,
        )

    # Original SDK exception remains reachable via __cause__
    assert sdk_error in _walk_causes(exc_info.value)

    # In-memory outcome
    assert len(logger.outcomes) == 1
    outcome = logger.outcomes[0]
    assert outcome.response_evidence.http_status == expected_status
    assert outcome.error_type == expected_type
    assert outcome.error_message == expected_msg

    # File log record
    records = _read_records(tmp_path)
    assert len(records) == 1
    record = records[0]
    assert record["was_success"] is False
    assert record["http_status"] == expected_status
    assert record["error_message"] == expected_log_msg
    assert "secret-header-token-do-not-leak" not in json.dumps(record)
    assert "never-log-this" not in json.dumps(record)


# ---------------------------------------------------------------------------
# 2. Sync and streaming paths carry status, error_message, and __cause__
# ---------------------------------------------------------------------------


def test_sync_failed_attempt_records_status_message_and_cause(tmp_path: Path):
    sdk_error = _build_openai_bad_request(
        message="Invalid reasoning_effort", param="reasoning_effort"
    )
    fake_client = Mock()
    fake_client.invoke = Mock(side_effect=sdk_error)
    service, logger = _make_service(tmp_path, "openai", "gpt-5-mini", fake_client)

    with pytest.raises(LLMServiceError) as exc_info:
        service.call_llm(
            messages=[{"role": "user", "content": "hi"}],
            provider="openai",
            model="gpt-5-mini",
        )

    assert sdk_error in _walk_causes(exc_info.value)

    assert len(logger.outcomes) == 1
    outcome = logger.outcomes[0]
    assert outcome.response_evidence.http_status == 400
    assert outcome.error_type == "BadRequestError"
    assert outcome.error_message == "Invalid reasoning_effort (param: reasoning_effort)"

    record = _read_records(tmp_path)[0]
    assert record["http_status"] == 400
    assert record["error_message"] == (
        "Provider attempt failed (BadRequestError, 400): "
        "Invalid reasoning_effort (param: reasoning_effort)"
    )


@pytest.mark.asyncio
async def test_stream_failed_attempt_records_status_message_and_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    sdk_error = _build_anthropic_bad_request("invalid thinking config")
    fake_client = Mock()
    service, logger = _make_service(
        tmp_path, "anthropic", "claude-sonnet-4-6", fake_client
    )

    async def fail_stream(*_args: Any, **_kwargs: Any):
        raise sdk_error
        yield  # pragma: no cover

    monkeypatch.setattr("agentmap.services.llm_service.stream_provider", fail_stream)

    with pytest.raises(LLMServiceError) as exc_info:
        async for _ in service.call_llm_stream_async(
            messages=[{"role": "user", "content": "hi"}],
            provider="anthropic",
            model="claude-sonnet-4-6",
        ):
            pass

    assert sdk_error in _walk_causes(exc_info.value)

    assert len(logger.outcomes) == 1
    outcome = logger.outcomes[0]
    assert outcome.response_evidence.http_status == 400
    assert outcome.error_type == "BadRequestError"
    assert outcome.error_message == "invalid thinking config"

    record = _read_records(tmp_path)[0]
    assert record["http_status"] == 400
    assert (
        record["error_message"]
        == "Provider attempt failed (BadRequestError, 400): invalid thinking config"
    )


# ---------------------------------------------------------------------------
# 3. Wrapped exceptions (__cause__ / __context__) and ServerError / response.status_code
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wrapped_sdk_exception_extracts_status_and_message_across_cause(
    tmp_path: Path,
):
    inner = google_errors.ServerError(
        503,
        {
            "error": {
                "code": 503,
                "message": "The model is overloaded",
                "status": "UNAVAILABLE",
            }
        },
    )
    wrapper = RuntimeError("LangChain wrapper failure")
    wrapper.__cause__ = inner

    fake_client = Mock()
    fake_client.ainvoke = AsyncMock(side_effect=wrapper)
    service, logger = _make_service(
        tmp_path, "google", "gemini-2.5-flash", fake_client
    )

    with pytest.raises(LLMResolvedCallError) as exc_info:
        await service.call_llm_async(
            messages=[{"role": "user", "content": "hi"}],
            provider="google",
            model="gemini-2.5-flash",
        )

    assert inner in _walk_causes(exc_info.value)
    assert logger.outcomes[0].response_evidence.http_status == 503
    assert logger.outcomes[0].error_message == "The model is overloaded"

    record = _read_records(tmp_path)[0]
    assert record["http_status"] == 503
    assert (
        record["error_message"]
        == "Provider attempt failed (RuntimeError, 503): The model is overloaded"
    )


@pytest.mark.asyncio
async def test_response_status_code_fallback_on_custom_exception(tmp_path: Path):
    class CustomTransportError(Exception):
        def __init__(self, msg: str, response: Any) -> None:
            super().__init__(msg)
            self.response = response

    resp = httpx.Response(
        422, request=httpx.Request("POST", "https://api.example.com/v1")
    )
    err = CustomTransportError("Unprocessable entity", resp)
    fake_client = Mock()
    fake_client.ainvoke = AsyncMock(side_effect=err)
    service, logger = _make_service(tmp_path, "openai", "gpt-5-mini", fake_client)

    with pytest.raises(LLMResolvedCallError) as exc_info:
        await service.call_llm_async(
            messages=[{"role": "user", "content": "hi"}],
            provider="openai",
            model="gpt-5-mini",
        )

    assert err in _walk_causes(exc_info.value)
    assert logger.outcomes[0].response_evidence.http_status == 422
    assert logger.outcomes[0].error_message == "Unprocessable entity"
    record = _read_records(tmp_path)[0]
    assert record["http_status"] == 422
    assert (
        record["error_message"]
        == "Provider attempt failed (CustomTransportError, 422): Unprocessable entity"
    )


# ---------------------------------------------------------------------------
# 4. Secret redaction and 500-char truncation in memory and file log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_secret_redaction_in_outcome_and_file_log(tmp_path: Path):
    raw_msg = (
        "Rejected keys sk-proj-abc123, sk-ant-api03-secret99, AIzaXYZ, "
        "Bearer eyJsecret.token.here and "
        "https://api.example.com/v1?api_key=querysecret1&key=querysecret2&ok=1"
    )
    sdk_error = _build_openai_bad_request(message=raw_msg, param=None)
    fake_client = Mock()
    fake_client.ainvoke = AsyncMock(side_effect=sdk_error)
    service, logger = _make_service(tmp_path, "openai", "gpt-5-mini", fake_client)

    with pytest.raises(LLMResolvedCallError):
        await service.call_llm_async(
            messages=[{"role": "user", "content": "hi"}],
            provider="openai",
            model="gpt-5-mini",
        )

    outcome_msg = logger.outcomes[0].error_message
    record = _read_records(tmp_path)[0]
    file_text = next(tmp_path.glob("*.jsonl")).read_text()

    assert outcome_msg is not None
    for secret in (
        "sk-proj-abc123",
        "sk-ant-api03-secret99",
        "AIzaXYZ",
        "eyJsecret.token.here",
        "querysecret1",
        "querysecret2",
    ):
        assert secret not in outcome_msg
        assert secret not in record["error_message"]
        assert secret not in file_text

    assert "[REDACTED]" in outcome_msg
    assert "ok=1" in outcome_msg
    assert record["http_status"] == 400
    assert record["error_message"] == (
        f"Provider attempt failed (BadRequestError, 400): {outcome_msg}"
    )


@pytest.mark.asyncio
async def test_long_provider_message_is_cut_to_500_chars(tmp_path: Path):
    long_msg = ("x" * 490) + " sk-proj-abc123 " + ("y" * 200)
    sdk_error = _build_anthropic_bad_request(message=long_msg)
    fake_client = Mock()
    fake_client.ainvoke = AsyncMock(side_effect=sdk_error)
    service, logger = _make_service(
        tmp_path, "anthropic", "claude-sonnet-4-6", fake_client
    )

    with pytest.raises(LLMResolvedCallError):
        await service.call_llm_async(
            messages=[{"role": "user", "content": "hi"}],
            provider="anthropic",
            model="claude-sonnet-4-6",
        )

    outcome_msg = logger.outcomes[0].error_message
    assert outcome_msg is not None
    assert len(outcome_msg) <= 500
    assert "sk-proj-abc123" not in outcome_msg


# ---------------------------------------------------------------------------
# 5. Counterfactual: successful attempts produce identical records to before
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_successful_attempt_produces_identical_record_to_before(tmp_path: Path):
    fake_client = Mock()
    fake_client.ainvoke = AsyncMock(
        return_value=SimpleNamespace(
            content="hello",
            usage_metadata={"input_tokens": 11, "output_tokens": 5},
            response_metadata={},
        )
    )
    service, logger = _make_service(tmp_path, "openai", "gpt-5-mini", fake_client)

    resp = await service.call_llm_async(
        messages=[{"role": "user", "content": "hi"}],
        provider="openai",
        model="gpt-5-mini",
    )

    assert resp.text == "hello"
    assert len(logger.outcomes) == 1
    assert logger.outcomes[0].error_message is None
    assert logger.outcomes[0].response_evidence.http_status is None

    record = _read_records(tmp_path)[0]
    assert set(record.keys()) == {
        "request_datetime",
        "response_datetime",
        "provider",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "cost_amount",
        "cost_currency",
        "was_success",
        "error_message",
    }
    assert record["provider"] == "openai"
    assert record["input_tokens"] == 11
    assert record["output_tokens"] == 5
    assert record["was_success"] is True
    assert record["error_message"] is None
    assert "http_status" not in record

    # Direct logger counterfactual with default LLMAttemptOutcome
    direct_dir = tmp_path / "direct"
    direct_logger = LLMAttemptFileLogger(direct_dir, Mock())
    aid = await direct_logger.before_attempt(
        LLMAttemptDescription("openai", "gpt-5-mini", "primary", 1, None, None, None)
    )
    await direct_logger.after_attempt(
        aid,
        LLMAttemptOutcome(
            classification="text",
            usage=LLMUsage(input_tokens=1, output_tokens=2),
        ),
    )
    direct_record = _read_records(direct_dir)[0]
    assert set(direct_record.keys()) == set(record.keys())
    assert direct_record["was_success"] is True
    assert direct_record["error_message"] is None


@pytest.mark.asyncio
async def test_stream_successful_attempt_keeps_record_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake_client = Mock()
    service, _ = _make_service(tmp_path, "openai", "gpt-5-mini", fake_client)

    async def ok_stream(*_args: Any, **_kwargs: Any):
        yield LLMStreamChunk(text_delta="hi", chunk_index=0, is_final=False)
        yield LLMStreamChunk(
            text_delta="",
            chunk_index=1,
            is_final=True,
            usage=LLMUsage(input_tokens=3, output_tokens=1),
            finish_reason="stop",
            resolved_provider="openai",
            resolved_model="gpt-5-mini",
            stream_complete=True,
        )

    monkeypatch.setattr("agentmap.services.llm_service.stream_provider", ok_stream)

    chunks = [
        c
        async for c in service.call_llm_stream_async(
            messages=[{"role": "user", "content": "hi"}],
            provider="openai",
            model="gpt-5-mini",
        )
    ]
    assert [c.text_delta for c in chunks] == ["hi", ""]
    record = _read_records(tmp_path)[0]
    assert record["was_success"] is True
    assert record["error_message"] is None
    assert "http_status" not in record
