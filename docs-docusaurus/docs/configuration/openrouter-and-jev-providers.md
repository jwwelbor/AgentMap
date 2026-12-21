# OpenRouter and Jev (TypeSafe "System One") Providers

Implementation note for the `openrouter` LLM provider and the governed `JevClassificationService` (`typesafe` / `cloudflare` backends). All automated tests run offline against `httpx.MockTransport` with zero live calls.

## 1. OpenRouter (`openrouter`)

### Official Documentation Relied On

- Quickstart & base URL: <https://openrouter.ai/docs/quickstart>
- API overview & Chat Completions wire format: <https://openrouter.ai/docs/api-reference/overview>
- Usage accounting (`usage.cost`, `prompt_tokens_details.cached_tokens`): <https://openrouter.ai/docs/use-cases/usage-accounting>
- App attribution headers (`HTTP-Referer`, `X-Title`): <https://openrouter.ai/docs/app-attribution>

### Configuration & Behavior

- **Credential:** `OPENROUTER_API_KEY` (or `llm.openrouter.api_key`).
- **Endpoint:** `https://openrouter.ai/api/v1` (Chat Completions path `/chat/completions`), overridable via `llm.openrouter.base_url`.
- **Optional headers:** `llm.openrouter.http_referer` (`HTTP-Referer`) and `llm.openrouter.app_title` (`X-Title`), plus optional `llm.openrouter.default_headers`.
- **Models & routing:** Any OpenRouter `vendor/model` id (for example `qwen/qwen3-32b`) can be configured in `routing.activities` or called directly with `provider="openrouter"`.
- **Pricing & call log:**
  - Ledger cost (`LLMResponse.cost`, `LLMAttemptOutcome.cost_usd` / `cost_amount`) is computed strictly from explicit per-model entries under `llm.pricing.models.openrouter.<vendor/model>`. Unconfigured models return `None` (no silent zero).
  - When OpenRouter returns `usage.cost`, it is recorded on `LLMAttemptOutcome.provider_reported_cost` and written as `"provider_reported_cost"` in the JSONL call log (`LLMAttemptFileLogger`) without altering the ledger cost.
- **Request IDs, tools, errors:** Reuses the OpenAI Chat Completions client and governed accounting path (`langchain-openai` + `ObservedAsyncTransport`). Request ID reads `headers["x-request-id"]` when present and falls back to `response_metadata["id"]` (`gen-...`). Tool calling and 4xx/5xx provider error evidence with secret redaction follow OpenAI Chat Completions.
- **Fail-closed activity routing:** When a configured activity names an unavailable provider (for example `openrouter` without `OPENROUTER_API_KEY`), `LLMRoutingService` logs a warning naming both the activity and provider. If no candidate in the activity's plan is available, routing raises `LLMConfigurationError` instead of falling back to `routing_matrix`.

### Confirmed vs. Assumed (OpenRouter)

- **Confirmed from docs:** `https://openrouter.ai/api/v1/chat/completions`, `Authorization: Bearer <OPENROUTER_API_KEY>`, optional `HTTP-Referer` / `X-Title`, OpenAI-compatible Chat Completions request/response schema, `id: "gen-..."`, automatic `usage` accounting including `usage.cost` and `prompt_tokens_details.cached_tokens`, and OpenAI-style tool calls.
- **To verify on first live call:** Whether specific upstream models behind OpenRouter always populate `prompt_tokens_details.cached_tokens` as inclusive of `prompt_tokens` (OpenRouter follows the OpenAI convention; AgentMap subtracts `cache_read_input_tokens` from `input_tokens` for pricing as with OpenAI).

---

## 2. Jev (TypeSafe "System One") Classification Service

Jev is a structured classification service (not a chat provider). It is exposed via `ApplicationContainer.jev_classification_service()` and via protocol injection (`JevCapableAgent.configure_jev_classification_service`) for graph nodes.

### Official Documentation Relied On

- Direct TypeSafe System One API (`POST https://api.typesafe.ai/v1/systemone`): <https://docs.typesafe.ai/>
- Cloudflare Workers AI (`typesafe/jev`): <https://developers.cloudflare.com/workers-ai/models/jev/>

### Configuration & Behavior

- **Direct TypeSafe (`backend="typesafe"`):**
  - Env var: `TYPESAFE_API_KEY` (or `llm.jev.api_key`).
  - Endpoint: `POST https://api.typesafe.ai/v1/systemone` (overridable via `llm.jev.base_url`).
  - Default model: `jev-latest` (sent in JSON body as `"model"`).
- **Cloudflare Workers AI (`backend="cloudflare"`):**
  - Env vars: `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID` (or `llm.jev.cloudflare_api_token` / `llm.jev.cloudflare_account_id`).
  - Endpoint: `POST https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/typesafe/jev` (or `{model}` when overridden).
  - Request body omits top-level `"model"` (encoded in the URL path).
- **Fail-closed backend resolution:** If `backend` is specified (kwarg or `llm.jev.backend`), missing credentials raise `LLMConfigurationError` with no fallback. If `backend` is omitted, credentials for exactly one backend auto-select it; zero backends or ambiguous dual-backend credentials raise `LLMConfigurationError`.
- **Governance:** Every `classify_async(...)` call runs through `LLMAttemptLifecycleProtocol` (`LLMAttemptFileLogger` and any caller ledger), prices strictly from `llm.pricing.models.<backend>.<model>` (no silent zero), captures pre-parse `LLMResponseEvidence`, redacts credentials on errors, and refuses any response whose `choice` or probability keys fall outside `allowed_answers`.

### Confirmed vs. Assumed (Jev)

- **Confirmed from docs:**
  - Direct TypeSafe endpoint `POST https://api.typesafe.ai/v1/systemone` with `Authorization: Bearer <TYPESAFE_API_KEY>`, request fields `model`, `state`, and `questions.<key>` (`type: "choice"`, `instructions`, `criteria`), and response fields `answers.<key>.choice`, `probabilities`, `confidence`, and `usage.{input_tokens, output_tokens}`.
  - Cloudflare Workers AI endpoint `POST https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/typesafe/jev` with `Authorization: Bearer <CLOUDFLARE_API_TOKEN>` and the same `state` / `questions` payload.
- **Assumed / to verify on first live call:**
  - Cloudflare Workers AI response envelope wrapping: the client unwraps `{"result": {...}, "success": true}` and defensively unwraps a second nested `result.result` if present; verify the exact nesting and whether Cloudflare always returns `usage.{input_tokens, output_tokens}` on live calls.
  - Vercel AI Gateway path was not implemented because a dedicated Jev classification wire schema on Vercel AI Gateway was not confirmed in official docs.
