"""Governed classification client for Jev (TypeSafe "System One").

Supports the two officially documented HTTP access paths:
- Direct TypeSafe API: ``POST https://api.typesafe.ai/v1/systemone``
  (credential: ``TYPESAFE_API_KEY``)
- Cloudflare Workers AI:
  ``POST https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/typesafe/jev``
  (credentials: ``CLOUDFLARE_API_TOKEN`` and ``CLOUDFLARE_ACCOUNT_ID``)

Jev is a structured classification service (not a chat provider). Every call
runs through AgentMap's attempt lifecycle, pricing config (no silent zero),
call log, pre-parse HTTP response evidence capture, and fail-closed credential
and answer validation.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, Optional, Tuple, Union

import httpx

from agentmap.exceptions import (
    LLMConfigurationError,
    LLMProviderError,
    LLMTimeoutError,
)
from agentmap.models.jev_classification import (
    JevAnswer,
    JevClassificationResult,
    JevEvaluationResult,
    JevQuestion,
)
from agentmap.models.llm_attempt import (
    LLMAttemptDescription,
    LLMAttemptOutcome,
    LLMResponseEvidence,
)
from agentmap.models.llm_cost import LLMCostBreakdown
from agentmap.models.llm_execution import LLMUsage
from agentmap.services.config import AppConfigService
from agentmap.services.llm.attempt_lifecycle import (
    begin_attempt,
    compose_attempt_lifecycles,
    finish_attempt,
)
from agentmap.services.llm.cost_calculator import LLMCostCalculator
from agentmap.services.llm_error_utils import redact_provider_error_message
from agentmap.services.logging_service import LoggingService
from agentmap.services.protocols.service_protocols import LLMAttemptLifecycleProtocol

TYPESAFE_DEFAULT_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
TYPESAFE_DEFAULT_MODEL = "jev-latest"
CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4"
CLOUDFLARE_DEFAULT_MODEL = "typesafe/jev"
DEFAULT_TIMEOUT_SECONDS = 30.0
_QUESTION_KEY = "classification"
_SUPPORTED_BACKENDS = frozenset({"typesafe", "cloudflare"})


@dataclass(frozen=True)
class _ResolvedEndpoint:
    backend: str
    url: str
    model: str
    token: str
    include_model_in_body: bool


def _normalize_criteria(
    allowed_answers: Union[Sequence[str], Mapping[str, str]],
) -> Dict[str, str]:
    """Validate and convert allowed answers into a Jev choice criteria map."""
    if isinstance(allowed_answers, (str, bytes)):
        raise ValueError("allowed_answers must be a sequence or mapping of options")
    if isinstance(allowed_answers, Mapping):
        if not allowed_answers:
            raise ValueError("allowed_answers must not be empty")
        criteria: Dict[str, str] = {}
        for option, description in allowed_answers.items():
            key = str(option).strip()
            if not key:
                raise ValueError("allowed_answers option keys must be non-empty")
            desc = str(description).strip() or key
            criteria[key] = desc
        return criteria

    if not isinstance(allowed_answers, Sequence) or not allowed_answers:
        raise ValueError("allowed_answers must be a non-empty sequence or mapping")
    criteria = {}
    for option in allowed_answers:
        key = str(option).strip()
        if not key:
            raise ValueError("allowed_answers entries must be non-empty")
        criteria[key] = key
    return criteria


def _scrub_secret(message: str, secret: str) -> str:
    """Remove the active API credential before standard error redaction."""
    cleaned = message.replace(secret, "[REDACTED]") if secret else message
    return redact_provider_error_message(cleaned)


def _extract_error_detail(raw_bytes: bytes, status_code: int, secret: str) -> str:
    """Extract a concise, redacted diagnostic from an HTTP error payload."""
    detail = ""
    try:
        payload = json.loads(raw_bytes)
    except (ValueError, TypeError):
        detail = raw_bytes.decode("utf-8", errors="replace").strip()
    else:
        if isinstance(payload, Mapping):
            err = payload.get("error")
            if isinstance(err, Mapping) and err.get("message"):
                detail = str(err["message"])
            elif isinstance(err, str) and err:
                detail = err
            elif isinstance(payload.get("errors"), list) and payload["errors"]:
                first = payload["errors"][0]
                if isinstance(first, Mapping) and first.get("message"):
                    detail = str(first["message"])
                else:
                    detail = str(first)
            elif payload.get("message"):
                detail = str(payload["message"])
            elif payload.get("detail"):
                detail = str(payload["detail"])
    if not detail:
        detail = f"HTTP {status_code}"
    return _scrub_secret(detail, secret)


def _extract_request_id(
    headers: Mapping[str, str], payload: Mapping[str, Any]
) -> Optional[str]:
    for key in ("x-request-id", "cf-ray", "x-typesafe-request-id"):
        value = headers.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raw_id = payload.get("id") or payload.get("request_id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()
    return None


def _parse_int_field(source: Mapping[str, Any], *keys: str) -> Optional[int]:
    for key in keys:
        value = source.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


def _extract_usage(payload: Mapping[str, Any]) -> Optional[LLMUsage]:
    raw_usage = payload.get("usage")
    if not isinstance(raw_usage, Mapping):
        return None
    input_tokens = _parse_int_field(raw_usage, "input_tokens", "prompt_tokens")
    output_tokens = _parse_int_field(raw_usage, "output_tokens", "completion_tokens")
    if input_tokens is None and output_tokens is None:
        return None
    return LLMUsage(input_tokens=input_tokens, output_tokens=output_tokens)


def _unwrap_payload(
    backend: str, body: Any, secret: str
) -> Tuple[Mapping[str, Any], Optional[str]]:
    """Unwrap provider response envelope and detect Cloudflare failure envelopes."""
    if not isinstance(body, Mapping):
        return {}, "Provider returned non-object JSON payload"

    if backend == "cloudflare":
        if body.get("success") is False:
            errors = body.get("errors")
            detail = (
                str(errors[0]) if isinstance(errors, list) and errors else "failure"
            )
            return {}, _scrub_secret(detail, secret)
        inner = body.get("result")
        if not isinstance(inner, Mapping):
            return {}, "Cloudflare response missing 'result' object"
        # Defensive unwrap if Cloudflare nests a second result envelope.
        if "answers" not in inner and isinstance(inner.get("result"), Mapping):
            inner = inner["result"]
        return inner, None

    return body, None


def _parse_single_answer(
    question_key: str,
    entry: Any,
    spec: Tuple[str, Optional[Dict[str, str]]],
) -> JevAnswer:
    """Parse and strictly validate one typed question answer."""
    qtype, allowed_answers = spec
    if not isinstance(entry, Mapping):
        raise LLMProviderError(
            f"Jev response missing answer object for question '{question_key}'"
        )

    if qtype == "noul":
        raw_noul = entry.get("noul")
        if isinstance(raw_noul, bool) or not isinstance(raw_noul, (int, float)):
            raise LLMProviderError(
                f"Jev returned non-numeric noul probability for question '{question_key}'"
            )
        noul = float(raw_noul)
        if not math.isfinite(noul) or noul < 0.0 or noul > 1.0:
            raise LLMProviderError(
                f"Jev returned out-of-range noul probability {noul!r} "
                f"for question '{question_key}'"
            )
        return JevAnswer(question_type="noul", noul=noul)

    assert allowed_answers is not None
    raw_choice = entry.get("choice")
    if not isinstance(raw_choice, str) or raw_choice not in allowed_answers:
        raise LLMProviderError(
            f"Jev returned disallowed answer {raw_choice!r}; "
            f"allowed={sorted(allowed_answers)}"
        )

    raw_probs = entry.get("probabilities")
    if not isinstance(raw_probs, Mapping) or not raw_probs:
        raise LLMProviderError("Jev response missing 'probabilities' mapping")

    probabilities: Dict[str, float] = {}
    for option, raw_prob in raw_probs.items():
        if option not in allowed_answers:
            raise LLMProviderError(
                f"Jev returned probability for disallowed answer {option!r}"
            )
        if isinstance(raw_prob, bool) or not isinstance(raw_prob, (int, float)):
            raise LLMProviderError(
                f"Jev returned non-numeric probability for answer {option!r}"
            )
        prob = float(raw_prob)
        if not math.isfinite(prob) or prob < 0.0 or prob > 1.0:
            raise LLMProviderError(
                f"Jev returned out-of-range probability {prob!r} for answer {option!r}"
            )
        probabilities[str(option)] = prob

    raw_conf = entry.get("confidence")
    confidence: Optional[float] = None
    if raw_conf is not None and not isinstance(raw_conf, bool):
        if isinstance(raw_conf, (int, float)) and math.isfinite(float(raw_conf)):
            confidence = float(raw_conf)

    return JevAnswer(
        question_type="choice",
        choice=raw_choice,
        probabilities=probabilities,
        confidence=confidence,
    )


def _normalize_questions(
    questions: Mapping[str, JevQuestion],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[str, Optional[Dict[str, str]]]]]:
    """Validate and serialize typed Jev question primitives."""
    if not isinstance(questions, Mapping) or not questions:
        raise ValueError("questions must be a non-empty mapping of JevQuestion")
    wire_questions: Dict[str, Dict[str, Any]] = {}
    specs: Dict[str, Tuple[str, Optional[Dict[str, str]]]] = {}
    for raw_key, q in questions.items():
        key = str(raw_key).strip()
        if not key:
            raise ValueError("question keys must be non-empty")
        if not isinstance(q, JevQuestion):
            raise ValueError(f"question '{key}' must be a JevQuestion instance")
        if not isinstance(q.instructions, str) or not q.instructions.strip():
            raise ValueError(f"question '{key}' instructions must be non-empty")
        qtype = str(q.question_type).strip().lower()
        if qtype == "choice":
            if q.criteria is None:
                raise ValueError(f"choice question '{key}' requires criteria")
            criteria = _normalize_criteria(q.criteria)
            wire_questions[key] = {
                "type": "choice",
                "instructions": q.instructions,
                "criteria": criteria,
            }
            specs[key] = ("choice", criteria)
        elif qtype == "noul":
            wire_questions[key] = {
                "type": "noul",
                "instructions": q.instructions,
            }
            specs[key] = ("noul", None)
        else:
            raise ValueError(
                f"Unsupported Jev question_type {q.question_type!r} for '{key}'; "
                "expected 'choice' or 'noul'"
            )
    return wire_questions, specs


def _parse_answers(
    payload: Mapping[str, Any],
    specs: Mapping[str, Tuple[str, Optional[Dict[str, str]]]],
) -> Dict[str, JevAnswer]:
    """Parse and strictly validate every requested question answer."""
    answers = payload.get("answers")
    if not isinstance(answers, Mapping):
        raise LLMProviderError("Jev response missing 'answers' object")
    parsed: Dict[str, JevAnswer] = {}
    for key, spec in specs.items():
        if key not in answers:
            raise LLMProviderError(f"Jev response missing answer for question '{key}'")
        parsed[key] = _parse_single_answer(key, answers[key], spec)
    return parsed


class JevClassificationService:
    """Governed classification service backed by TypeSafe Jev ("System One")."""

    def __init__(
        self,
        app_config_service: AppConfigService,
        logging_service: LoggingService,
        attempt_lifecycle: Optional[LLMAttemptLifecycleProtocol] = None,
        http_transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._config = app_config_service
        self._logger = logging_service.get_class_logger(self)
        self._attempt_lifecycle = attempt_lifecycle
        self._http_transport = http_transport
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._cost_calculator = LLMCostCalculator(
            app_config_service.get_llm_pricing_config(), logging_service
        )

    async def _get_or_create_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        client = self._client
        owner_loop = self._client_loop
        if client is not None and (
            client.is_closed or owner_loop is not loop or owner_loop.is_closed()
        ):
            if owner_loop is loop and not client.is_closed:
                await client.aclose()
            self._client = None
            self._client_loop = None
            client = None
        if client is None:
            client = httpx.AsyncClient(transport=self._http_transport)
            self._client = client
            self._client_loop = loop
        return client

    async def aclose(self) -> None:
        """Close the pooled HTTP client when still bound to the active loop."""
        client = self._client
        owner_loop = self._client_loop
        self._client = None
        self._client_loop = None
        if client is None or client.is_closed:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if owner_loop is running:
            await client.aclose()

    def _get_jev_config(self) -> Dict[str, Any]:
        raw = self._config.get_llm_config("jev")
        return dict(raw) if isinstance(raw, Mapping) else {}

    def _resolve_endpoint(
        self, backend: Optional[str], model: Optional[str]
    ) -> _ResolvedEndpoint:
        cfg = self._get_jev_config()
        requested = (backend or cfg.get("backend") or "").strip().lower()

        ts_key = str(
            cfg.get("api_key") or os.environ.get("TYPESAFE_API_KEY") or ""
        ).strip()
        cf_token = str(
            cfg.get("cloudflare_api_token")
            or os.environ.get("CLOUDFLARE_API_TOKEN")
            or ""
        ).strip()
        cf_account = str(
            cfg.get("cloudflare_account_id")
            or os.environ.get("CLOUDFLARE_ACCOUNT_ID")
            or ""
        ).strip()

        if requested:
            if requested not in _SUPPORTED_BACKENDS:
                raise LLMConfigurationError(
                    f"Unsupported Jev backend '{requested}'; "
                    f"expected one of {sorted(_SUPPORTED_BACKENDS)}"
                )
            chosen_backend = requested
        else:
            has_ts = bool(ts_key)
            has_cf = bool(cf_token and cf_account)
            if has_ts and has_cf:
                raise LLMConfigurationError(
                    "Both TYPESAFE_API_KEY and Cloudflare Workers AI credentials are "
                    "configured; specify Jev backend ('typesafe' or 'cloudflare') explicitly"
                )
            if has_ts:
                chosen_backend = "typesafe"
            elif has_cf:
                chosen_backend = "cloudflare"
            else:
                raise LLMConfigurationError(
                    "Jev credentials not configured: set TYPESAFE_API_KEY for direct "
                    "TypeSafe access, or CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID "
                    "for Cloudflare Workers AI"
                )

        if chosen_backend == "typesafe":
            if not ts_key:
                raise LLMConfigurationError(
                    "TYPESAFE_API_KEY is required for Jev backend 'typesafe'"
                )
            resolved_model = str(model or cfg.get("model") or TYPESAFE_DEFAULT_MODEL)
            endpoint_url = str(cfg.get("base_url") or TYPESAFE_DEFAULT_ENDPOINT)
            return _ResolvedEndpoint(
                backend="typesafe",
                url=endpoint_url,
                model=resolved_model,
                token=ts_key,
                include_model_in_body=True,
            )

        missing = []
        if not cf_token:
            missing.append("CLOUDFLARE_API_TOKEN")
        if not cf_account:
            missing.append("CLOUDFLARE_ACCOUNT_ID")
        if missing:
            raise LLMConfigurationError(
                f"{', '.join(missing)} required for Jev backend 'cloudflare'"
            )
        resolved_model = str(model or cfg.get("model") or CLOUDFLARE_DEFAULT_MODEL)
        base = str(cfg.get("base_url") or CLOUDFLARE_API_BASE).rstrip("/")
        endpoint_url = f"{base}/accounts/{cf_account}/ai/run/{resolved_model}"
        return _ResolvedEndpoint(
            backend="cloudflare",
            url=endpoint_url,
            model=resolved_model,
            token=cf_token,
            include_model_in_body=False,
        )

    async def evaluate_async(
        self,
        questions: Mapping[str, JevQuestion],
        context: Any,
        *,
        model: Optional[str] = None,
        backend: Optional[str] = None,
        attempt_lifecycle: Optional[LLMAttemptLifecycleProtocol] = None,
        timeout: Optional[float] = None,
    ) -> JevEvaluationResult:
        """Evaluate one or more typed Jev questions against shared ``context``."""
        wire_questions, specs = _normalize_questions(questions)
        endpoint = self._resolve_endpoint(backend, model)

        cfg = self._get_jev_config()
        resolved_timeout = float(
            timeout
            if timeout is not None
            else cfg.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        )

        lifecycle = compose_attempt_lifecycles(
            self._attempt_lifecycle, attempt_lifecycle
        )
        rates = self._cost_calculator.get_rates(endpoint.backend, endpoint.model)
        description = LLMAttemptDescription(
            resolved_provider=endpoint.backend,
            resolved_model=endpoint.model,
            attempt_kind="classification",
            retry_ordinal=1,
            rates=rates,
            catalog_version=self._cost_calculator.catalog_version,
            max_output_tokens=None,
        )
        attempt_id: Optional[str] = None
        if lifecycle is not None:
            attempt_id = await begin_attempt(lifecycle, description)

        body: Dict[str, Any] = {
            "state": context,
            "questions": wire_questions,
        }
        if endpoint.include_model_in_body:
            body["model"] = endpoint.model

        headers = {
            "Authorization": f"Bearer {endpoint.token}",
            "Content-Type": "application/json",
        }

        start = time.monotonic()
        evidence = LLMResponseEvidence()
        response_dt: Optional[datetime] = None
        usage: Optional[LLMUsage] = None
        cost: Optional[LLMCostBreakdown] = None
        request_id: Optional[str] = None

        try:
            client = await self._get_or_create_client()
            http_response = await client.post(
                endpoint.url, json=body, headers=headers, timeout=resolved_timeout
            )
            latency_ms = (time.monotonic() - start) * 1000.0
            response_dt = datetime.now(timezone.utc)
            raw_bytes = http_response.content
            evidence = LLMResponseEvidence(
                status="available",
                http_status=http_response.status_code,
                body=raw_bytes,
                media_type=http_response.headers.get("content-type"),
                unavailable_reason=None,
            )

            if http_response.status_code >= 400:
                detail = _extract_error_detail(
                    raw_bytes, http_response.status_code, endpoint.token
                )
                raise LLMProviderError(
                    f"Jev {endpoint.backend} HTTP {http_response.status_code}: {detail}"
                )

            try:
                parsed_json = json.loads(raw_bytes)
            except (ValueError, TypeError) as error:
                raise LLMProviderError(
                    f"Jev {endpoint.backend} returned invalid JSON"
                ) from error

            payload, envelope_error = _unwrap_payload(
                endpoint.backend, parsed_json, endpoint.token
            )
            if envelope_error is not None:
                raise LLMProviderError(
                    f"Jev {endpoint.backend} error: {envelope_error}"
                )

            request_id = _extract_request_id(http_response.headers, payload)
            usage = _extract_usage(payload)
            answers = _parse_answers(payload, specs)
            cost = self._cost_calculator.calculate(
                usage, endpoint.backend, endpoint.model
            )

        except asyncio.CancelledError as error:
            redacted = _scrub_secret(str(error) or "request cancelled", endpoint.token)
            await asyncio.shield(
                self._settle_failure(
                    lifecycle,
                    attempt_id,
                    classification="cancelled",
                    error_type=type(error).__name__,
                    error_message=redacted,
                    evidence=evidence,
                    response_datetime=response_dt,
                    usage=usage,
                )
            )
            raise
        except httpx.TimeoutException as error:
            redacted = _scrub_secret(str(error) or "request timed out", endpoint.token)
            timeout_error = LLMTimeoutError(
                f"Jev {endpoint.backend}:{endpoint.model} timed out after "
                f"{resolved_timeout}s"
            )
            await self._settle_failure(
                lifecycle,
                attempt_id,
                classification="timeout",
                error_type=type(timeout_error).__name__,
                error_message=redacted,
                evidence=evidence,
                response_datetime=response_dt,
            )
            raise timeout_error from error
        except httpx.HTTPError as error:
            redacted = _scrub_secret(str(error) or type(error).__name__, endpoint.token)
            provider_error = LLMProviderError(
                f"Jev {endpoint.backend} transport error: {redacted}"
            )
            await self._settle_failure(
                lifecycle,
                attempt_id,
                classification="provider_error",
                error_type=type(provider_error).__name__,
                error_message=redacted,
                evidence=evidence,
                response_datetime=response_dt,
            )
            raise provider_error from error
        except LLMProviderError as error:
            redacted = _scrub_secret(str(error), endpoint.token)
            await self._settle_failure(
                lifecycle,
                attempt_id,
                classification="provider_error",
                error_type=type(error).__name__,
                error_message=redacted,
                evidence=evidence,
                response_datetime=response_dt,
                usage=usage,
            )
            raise

        cost_usd: Optional[Decimal] = None
        cost_amount: Optional[Decimal] = None
        cost_currency: Optional[str] = None
        if cost is not None:
            cost_amount = cost.total_cost
            cost_currency = cost.currency.upper()
            if cost_currency == "USD":
                cost_usd = cost.total_cost

        if lifecycle is not None and attempt_id is not None:
            await finish_attempt(
                lifecycle,
                attempt_id,
                LLMAttemptOutcome(
                    classification="non_text",
                    usage=usage,
                    cost_usd=cost_usd,
                    cost_amount=cost_amount,
                    cost_currency=cost_currency,
                    provider_request_id=request_id,
                    response_datetime=response_dt,
                    response_evidence=evidence,
                ),
            )

        return JevEvaluationResult(
            answers=answers,
            usage=usage,
            cost=cost,
            latency_ms=latency_ms,
            resolved_provider=endpoint.backend,
            resolved_model=endpoint.model,
            provider_request_id=request_id,
        )

    async def classify_async(
        self,
        question: str,
        allowed_answers: Union[Sequence[str], Mapping[str, str]],
        context: Any,
        *,
        model: Optional[str] = None,
        backend: Optional[str] = None,
        attempt_lifecycle: Optional[LLMAttemptLifecycleProtocol] = None,
        timeout: Optional[float] = None,
    ) -> JevClassificationResult:
        """Classify ``context`` against ``question`` and fixed ``allowed_answers``."""
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question must be a non-empty string")
        criteria = _normalize_criteria(allowed_answers)
        result = await self.evaluate_async(
            {
                _QUESTION_KEY: JevQuestion(
                    question_type="choice",
                    instructions=question,
                    criteria=criteria,
                )
            },
            context,
            model=model,
            backend=backend,
            attempt_lifecycle=attempt_lifecycle,
            timeout=timeout,
        )
        ans = result.answers[_QUESTION_KEY]
        assert ans.choice is not None
        return JevClassificationResult(
            chosen_answer=ans.choice,
            probabilities=ans.probabilities,
            confidence=ans.confidence,
            usage=result.usage,
            cost=result.cost,
            latency_ms=result.latency_ms,
            resolved_provider=result.resolved_provider,
            resolved_model=result.resolved_model,
            provider_request_id=result.provider_request_id,
        )

    async def _settle_failure(
        self,
        lifecycle: Optional[LLMAttemptLifecycleProtocol],
        attempt_id: Optional[str],
        *,
        classification: str,
        error_type: str,
        error_message: str,
        evidence: LLMResponseEvidence,
        response_datetime: Optional[datetime],
        usage: Optional[LLMUsage] = None,
    ) -> None:
        if lifecycle is None or attempt_id is None:
            return
        await finish_attempt(
            lifecycle,
            attempt_id,
            LLMAttemptOutcome(
                classification=classification,
                usage=usage,
                error_type=error_type,
                error_message=error_message,
                response_datetime=response_datetime,
                response_evidence=evidence,
            ),
        )
