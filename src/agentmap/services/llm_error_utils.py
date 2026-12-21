"""
LLM error classification utilities.

Shared by llm_service.py and llm_fallback_handler.py to classify provider
errors into typed exceptions and determine retryability.
"""

import re
from collections.abc import Iterator, Mapping
from typing import Optional

from agentmap.exceptions.service_exceptions import (
    LLMConfigurationError,
    LLMDependencyError,
    LLMProviderError,
    LLMRateLimitError,
    LLMServiceError,
    LLMTimeoutError,
)

MAX_PROVIDER_ERROR_MESSAGE_LENGTH = 500

# Shared redaction patterns for provider error messages:
# - sk-... and sk-ant-... API keys
# - AIza... Google API keys
# - Bearer <token> auth values
# - api_key=<val> / key=<val> query parameter values
_SECRET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk-(?:ant-)?[A-Za-z0-9_-]+|AIza[A-Za-z0-9_-]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(Bearer)\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]+")
_QUERY_KEY_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(api_key|key)=(?!\[REDACTED\])([^&\s'\"\)\],;}]+)"
)

# Provider-key-prefixed shapes only -- unambiguously credential-shaped
# regardless of call site (no bare-opaque-token catch-all, which false-
# positives on ordinary UUIDs/hashes/thread-ids). Public name: shared by
# generic call sites (e.g. OTELTelemetryService.record_exception(), which
# scrubs spans app-wide, not just LLM ones) that must not redact non-
# credential opaque tokens. See TD-030.
CREDENTIAL_PREFIXED_RE = re.compile(r"""(?x)
    (?:sk-[a-zA-Z0-9]{20,})           |  # OpenAI-style
    (?:key-[a-zA-Z0-9]{20,})          |  # Generic key-prefixed
    (?:AIza[a-zA-Z0-9_-]{30,})        |  # Google-style
    (?:ant-api[a-zA-Z0-9_-]{20,})        # Anthropic-style
    """)

# Matches common API key patterns (sk-..., key-..., AIza..., etc.) plus a
# bare long-opaque-token catch-all. LLM-domain-specific: only safe where the
# message is already known to originate from an LLM provider call (e.g.
# _sanitize_error_message() below), since the catch-all also matches
# ordinary UUIDs/hashes/thread-ids that are not credentials.
_SENSITIVE_RE = re.compile(
    CREDENTIAL_PREFIXED_RE.pattern + r"""|
    (?:[a-zA-Z0-9_-]{32,})               # Long opaque tokens
    """,
    re.VERBOSE,
)


def redact_provider_error_message(
    message: str, *, max_length: Optional[int] = MAX_PROVIDER_ERROR_MESSAGE_LENGTH
) -> str:
    """Redact API keys, bearer tokens, and query keys, then cut to ``max_length``."""
    redacted = _SECRET_TOKEN_RE.sub("[REDACTED]", message)
    redacted = _BEARER_TOKEN_RE.sub(r"\1 [REDACTED]", redacted)
    redacted = _QUERY_KEY_RE.sub(r"\1=[REDACTED]", redacted)
    redacted = redacted.strip()
    if max_length is not None and len(redacted) > max_length:
        redacted = redacted[:max_length]
    return redacted


def _iter_exception_chain(error: BaseException) -> Iterator[BaseException]:
    """Walk ``error``, its ``__cause__``, and ``__context__`` without cycles."""
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        for linked in (current.__cause__, current.__context__):
            if linked is not None and id(linked) not in seen:
                pending.append(linked)


def _is_google_genai_http_error(error: BaseException) -> bool:
    cls = type(error)
    return cls.__module__.startswith("google.genai") and cls.__name__ in {
        "ClientError",
        "ServerError",
        "APIError",
    }


def extract_provider_http_status(error: BaseException) -> Optional[int]:
    """Extract an HTTP status code from a provider exception or its cause chain."""
    for exc in _iter_exception_chain(error):
        status_code = getattr(exc, "status_code", None)
        if type(status_code) is int:
            return status_code
        if _is_google_genai_http_error(exc):
            code = getattr(exc, "code", None)
            if type(code) is int:
                return code
        response = getattr(exc, "response", None)
        resp_status = getattr(response, "status_code", None)
        if type(resp_status) is int:
            return resp_status
    return None


def _extract_body_message(exc: BaseException) -> Optional[str]:
    """Extract ``error.message`` (and ``param`` when present) from an SDK ``.body``."""
    body = getattr(exc, "body", None)
    if not isinstance(body, Mapping):
        return None
    nested = body.get("error")
    err_obj: Mapping[object, object] = nested if isinstance(nested, Mapping) else body
    msg = err_obj.get("message")
    if not isinstance(msg, str) or not msg.strip():
        return None
    param = err_obj.get("param")
    if not isinstance(param, str) or not param.strip():
        raw_param = getattr(exc, "param", None)
        param = raw_param if isinstance(raw_param, str) and raw_param.strip() else None
    text = msg.strip()
    if param:
        return f"{text} (param: {param.strip()})"
    return text


def extract_provider_error_message(error: BaseException) -> Optional[str]:
    """Extract, redact, and truncate the provider's error message from ``error``."""
    chain = list(_iter_exception_chain(error))
    raw: Optional[str] = None
    for exc in chain:
        raw = _extract_body_message(exc)
        if raw:
            break
    if not raw:
        for exc in chain:
            sdk_msg = getattr(exc, "message", None)
            if isinstance(sdk_msg, str) and sdk_msg.strip():
                raw = sdk_msg
                break
    if not raw:
        raw = str(error)
    redacted = redact_provider_error_message(raw)
    return redacted or None


def _sanitize_error_message(error: BaseException) -> str:
    """Return the error message with potential API keys redacted."""
    raw = redact_provider_error_message(str(error), max_length=None)
    return _SENSITIVE_RE.sub("[REDACTED]", raw)


def _with_cause(classified: LLMServiceError, error: Exception) -> LLMServiceError:
    """Attach the original provider exception as ``__cause__`` for host inspection."""
    classified.__cause__ = error
    return classified


def classify_llm_error(
    error: Exception, provider: str = "unknown"
) -> "LLMServiceError":
    """
    Classify a raw provider exception into a typed AgentMap exception.

    Args:
        error: The original exception from an LLM provider call.
        provider: Provider name for context in error messages.

    Returns:
        A typed LLM exception (subclass of LLMServiceError).
    """
    msg = str(error).lower()

    # Already one of ours — pass through without re-wrapping.
    if isinstance(error, LLMServiceError):
        return error

    safe_msg = _sanitize_error_message(error)

    # Dependency / import errors — not retryable
    if isinstance(error, ImportError) or any(
        kw in msg for kw in ("no module named", "dependencies", "install")
    ):
        return _with_cause(
            LLMDependencyError(f"Missing dependencies for {provider}: {safe_msg}"),
            error,
        )

    # Authentication / config errors — not retryable
    if any(
        kw in msg
        for kw in (
            "api_key",
            "api key",
            "authentication",
            "unauthorized",
            "invalid api",
            "permission denied",
            "forbidden",
        )
    ):
        return _with_cause(
            LLMConfigurationError(
                f"Authentication failed for {provider}: {safe_msg}"
            ),
            error,
        )

    # Model / config errors — not retryable
    if any(kw in msg for kw in ("model not found", "invalid model", "model_not_found")):
        return _with_cause(
            LLMConfigurationError(
                f"Model configuration error for {provider}: {safe_msg}"
            ),
            error,
        )

    # Rate limit — retryable
    if any(
        kw in msg
        for kw in ("rate limit", "rate_limit", "429", "too many requests", "quota")
    ):
        return _with_cause(
            LLMRateLimitError(f"Rate limited by {provider}: {safe_msg}"),
            error,
        )

    # Timeout / connection — retryable
    if any(
        kw in msg
        for kw in (
            "timeout",
            "timed out",
            "connection error",
            "connection reset",
            "connection refused",
            "connect timeout",
            "read timeout",
            "server disconnected",
            "502",
            "503",
            "504",
        )
    ):
        return _with_cause(
            LLMTimeoutError(f"Timeout/connection error for {provider}: {safe_msg}"),
            error,
        )

    # Server errors — retryable
    if any(kw in msg for kw in ("500", "internal server error", "server error")):
        return _with_cause(
            LLMTimeoutError(f"Server error for {provider}: {safe_msg}"),
            error,
        )

    # Default: generic provider error (not retryable)
    return _with_cause(
        LLMProviderError(f"Provider {provider} error: {safe_msg}"),
        error,
    )


def is_retryable(error: BaseException) -> bool:
    """
    Determine whether an already-classified error is worth retrying.

    This function assumes the error has already been classified by
    ``classify_llm_error`` and relies solely on exception type.

    Args:
        error: The (classified) exception to check.

    Returns:
        True if the error is transient and retrying may succeed.
    """
    return isinstance(error, (LLMTimeoutError, LLMRateLimitError))
