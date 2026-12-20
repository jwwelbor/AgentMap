---
title: LLM Configuration
sidebar_position: 3
description: Configure LLM providers, resilience (retry and circuit breaker), and the routing matrix in agentmap_config.yaml.
keywords: [LLM configuration, providers, retry, circuit breaker, resilience, routing matrix]
---

# LLM Configuration

All LLM settings live under the `llm:` and `routing:` sections of `agentmap_config.yaml`. Run `agentmap init-config` to generate a template with all options.

---

## Provider Setup

Configure one or more LLM providers. Each provider needs an API key and a default model:

```yaml
llm:
  anthropic:
    api_key: "${ANTHROPIC_API_KEY}"
    model: "claude-sonnet-4-6"
    temperature: 0.7
    max_tokens: 4096

  openai:
    api_key: "${OPENAI_API_KEY}"
    model: "gpt-4.1-mini"
    temperature: 0.7

  google:
    api_key: "${GOOGLE_API_KEY}"
    model: "gemini-2.5-flash"
    temperature: 0.5
```

- `api_key` — use `${ENV_VAR}` syntax to reference environment variables (recommended) or set directly
- `model` — default model used when no override is specified in `call_llm()`, CSV context, or matrix configuration
- `temperature` — default creativity (0.0 = deterministic, 1.0 = creative)
- `max_tokens` — (optional) maximum number of tokens in the LLM response. Set to `null` or omit to use the provider's built-in default. Set to `0` to explicitly mean "no limit" (uses the provider's maximum). Anthropic defaults to 4096 if not set
- Only providers with a valid API key are available at runtime. Check with `llm_service.get_available_providers()`

Note: Store API keys in environment variables, never in the config file. See [Environment Variables](./environment-variables) for setup instructions.

---

## Resilience

Every LLM call is automatically protected by retry with exponential backoff and a circuit breaker. Configure under `llm.resilience`:

```yaml
llm:
  # ... provider config above ...

  resilience:
    retry:
      max_attempts: 3          # retries per provider:model call
      backoff_base: 2.0        # exponential backoff: 1s, 2s, 4s...
      backoff_max: 30.0        # cap on backoff delay (seconds)
      jitter: true             # randomize delay to avoid thundering herd
    circuit_breaker:
      failure_threshold: 5     # failures before circuit opens for a provider:model
      reset_timeout: 60        # seconds before half-open (allows one retry)
```

### How retries work

When a transient error occurs (rate limit, timeout, server error), the call is retried up to `max_attempts` times. Each retry waits longer than the last (exponential backoff). Non-transient errors — bad API key, invalid model, missing package — fail immediately without retrying.

| Error type | Example | Retried? |
|---|---|---|
| Rate limit (429) | Too many requests, quota exceeded | Yes |
| Timeout / connection | Server unreachable, connection reset, 502/503/504 | Yes |
| Authentication | Invalid API key, permission denied | No |
| Configuration | Model not found, invalid model | No |
| Missing dependency | `anthropic` package not installed | No |

### How the circuit breaker works

The circuit breaker tracks failures per provider:model pair (e.g., `anthropic:claude-sonnet-4-6`):

1. **Closed** (normal) — calls go through normally
2. **Open** — after `failure_threshold` consecutive failures, the circuit opens. Subsequent calls fail immediately without contacting the provider, returning a `LLMProviderError`
3. **Half-open** — after `reset_timeout` seconds, one call is allowed through. If it succeeds, the circuit closes. If it fails, the circuit re-opens

This prevents wasting time and quota on a provider that is down.

### Tuning tips

- **High-throughput applications**: Lower `failure_threshold` (e.g., 3) to open the circuit faster and reduce wasted calls
- **Latency-sensitive applications**: Lower `max_attempts` (e.g., 2) and `backoff_max` (e.g., 10) to fail faster
- **Cost-sensitive applications**: Keep defaults — retries help avoid unnecessary fallback to more expensive providers
- **Disable retries**: Set `max_attempts: 1` (not recommended for production)

---

## Pricing

Opt-in price catalog used to compute a deterministic cost receipt (`LLMResponse.cost`) on every async call. Configure under `llm.pricing`:

```yaml
llm:
  # ... provider config above ...

  pricing:
    catalog_version: "2026-01-01"   # travels with every computed receipt for later re-verification
    currency: "USD"
    models:
      anthropic:
        claude-sonnet-4-6:
          input_per_1m: 3.00
          output_per_1m: 15.00
          cache_write_per_1m: 3.75
          cache_read_per_1m: 0.30
      openai:
        gpt-4.1-mini:
          input_per_1m: 0.40
          output_per_1m: 1.60
```

- `catalog_version` — free-form string recorded on every computed `LLMCostBreakdown.catalog_version`, so a receipt can be traced back to the price list that produced it. `None` when the `pricing` block is absent.
- `currency` — applies to the whole catalog; defaults to `"USD"` when omitted.
- `models.<provider>.<model>` — provider and model keys are matched case-insensitively against the resolved provider/model on the call, exact match only (no prefix or fuzzy matching).
- Rate keys, all optional: `input_per_1m`, `output_per_1m`, `cache_write_per_1m`, `cache_read_per_1m` — price in the catalog `currency` per 1,000,000 tokens.
- Rate values are parsed with `Decimal(str(value))`, never as binary `float` — write plain numeric YAML literals (e.g. `3.00`), not quoted strings.

### When `cost` is `None`

`LLMResponse.cost` is `None` — never a partial total — whenever:

- No `llm.pricing` block is configured at all
- The catalog has no entry for the resolved provider/model pair
- A usage bucket (input, output, cache-write, cache-read) reports a positive token count but its rate key is missing from that catalog entry

A bucket with zero or absent usage does not require a configured rate.

### Not a spend cap

`llm.pricing` (and the `cost` it produces) is purely descriptive — it reports what a completed call cost, after the fact. It does not block, refuse, or throttle a call. `routing_context["max_cost_tier"]` is also not a spend cap: it caps which routing *complexity tier* a call may use, and is entirely unrelated to `llm.pricing`. To actually enforce a budget before a call is dispatched, register a budget guard — see [LLM Service Reference: Budget Guard](../reference/services/llm-service#budget-guard).

---

## Routing Matrix

The routing matrix maps each provider and complexity level to a specific model. It is used by the routing system and the tiered fallback strategy:

```yaml
routing:
  enabled: true

  routing_matrix:
    anthropic:
      low: "claude-haiku-4-5-20251001"
      medium: "claude-sonnet-4-6"
      high: "claude-sonnet-4-6"
      critical: "claude-opus-4-6"

    openai:
      low: "gpt-4o-mini"
      medium: "gpt-4.1-mini"
      high: "gpt-4.1"
      critical: "o3"

    google:
      low: "gemini-2.5-flash-lite"
      medium: "gemini-2.5-flash"
      high: "gemini-2.5-pro"
      critical: "gemini-2.5-pro"
```

The matrix serves two purposes:
1. **Routing**: When using `routing_context` in `call_llm()`, the router picks the model matching the detected complexity
2. **Fallback**: When a call fails, the fallback system uses the matrix to find a lower-complexity model to try

### Optional provider capability metadata

Prompt caching is provider-gated and realtime-only in this feature slice. Declare support under `routing.provider_capabilities`:

```yaml
routing:
  provider_capabilities:
    anthropic:
      prompt_caching: true
    openai:
      prompt_caching: false
    google:
      prompt_caching: false
```

- Omit `provider_capabilities` entirely if you do not need prompt caching
- `prompt_caching: true` means the provider may be selected for cache-aware realtime text requests
- `prompt_caching: false` means direct cache-mode requests fail before provider invocation, and routed cache-mode requests exclude that provider
- Supported on realtime text calls — `call_llm()`, `call_llm_async()`, `ask()`, `ask_async()` — and on vision via `ask_vision_async(cache_prompt=True)`
- The synchronous `ask_vision()` does not request prompt caching; on failover the cache marker is stripped before non-primary tiers, so a non-caching fallback provider is never rejected for it

**Note:** `cache_system_prompt=True` (the provider-agnostic caching parameter) uses the `prompt_caching` capability check for most providers, with one exception: OpenAI is always a no-op (automatic server-side caching) and is never rejected regardless of the `prompt_caching` setting. For all other providers, `prompt_caching: false` rejects both `cache_system_prompt=True` and manual `cache_control` passthrough before provider invocation. There is one capability flag for both styles — you do not need separate configuration for each, except that OpenAI requires no configuration to use `cache_system_prompt=True`.

### Fallback behavior

When a call fails after all retries are exhausted, the fallback system tries these tiers in order:

| Tier | Strategy | Example |
|---|---|---|
| 1 | Same provider, `low` complexity model from the matrix | `anthropic:claude-opus-4-6` → `anthropic:claude-haiku-4-5` |
| 2 | Configured fallback provider (`routing.fallback.default_provider`) | Switch to `openai:gpt-4o-mini` |
| 3 | Emergency — first available provider not yet tried | Try `google:gemini-2.5-flash-lite` |
| 4 | All fallbacks exhausted — raises `LLMServiceError` | — |

Configure the default fallback provider:

```yaml
routing:
  fallback:
    default_provider: "anthropic"
    default_model: "claude-haiku-4-5-20251001"
    retry_with_lower_complexity: true
```

Note: Configuration errors (bad API key) and dependency errors (missing package) skip fallback entirely — only transient provider errors trigger fallback.

---

## Task Types

AgentMap offers two approaches to control which LLM model handles a request. **Task types** provide soft guidance — they influence provider preference and help detect complexity from prompt keywords, but the final model is looked up from the routing matrix. **Activities** provide hard control — they pin exact provider:model pairs per complexity tier, bypassing the matrix entirely.

Most users need only one approach. Use task types when you want the system to pick the best model for you. Use activities when you need deterministic model selection.

Task types influence which provider is preferred and how prompt complexity is detected. Define them under `routing.task_types`:

```yaml
routing:
  task_types:
    general:
      description: "General purpose tasks and queries"
      provider_preference: ["anthropic", "openai", "google"]
      default_complexity: "medium"
      complexity_keywords:
        low: ["simple", "basic", "quick", "summarize"]
        medium: ["analyze", "process", "standard", "explain"]
        high: ["complex", "detailed", "comprehensive", "advanced"]
        critical: ["urgent", "critical", "important", "emergency"]

    code_generation:
      description: "Writing, refactoring, or debugging code"
      provider_preference: ["anthropic", "openai"]
      default_complexity: "high"
      complexity_keywords:
        low: ["comment", "format", "simple function"]
        medium: ["implement", "refactor", "debug"]
        high: ["architecture", "system design", "complex algorithm"]
        critical: ["security critical", "performance critical", "production"]

    customer_support:
      description: "Customer service, support tickets, FAQs"
      provider_preference: ["anthropic", "openai"]
      default_complexity: "low"
      complexity_keywords:
        low: ["faq", "simple question", "basic support"]
        medium: ["troubleshooting", "detailed question"]
        high: ["complex issue", "escalation", "technical"]
        critical: ["urgent", "vip customer", "critical issue"]
```

| Field | Purpose |
|---|---|
| `description` | Human-readable label (optional) |
| `provider_preference` | Ordered list of preferred providers for this task type |
| `default_complexity` | Complexity tier used when auto-detection finds no signal |
| `complexity_keywords` | Keywords in the prompt that bump the complexity tier up or down |

At runtime:

- Set `task_type` in the routing context (CSV context or `call_llm()` call)
- The routing system scans the prompt for `complexity_keywords` to determine the complexity tier
- If no keywords match, `default_complexity` is used
- The `provider_preference` list determines which provider is tried first
- The final model is looked up from the `routing_matrix` using the chosen provider + complexity tier

```python
# In a host application
response = llm_service.call_llm(
    messages=[{"role": "user", "content": "Debug this null pointer exception"}],
    routing_context={"task_type": "code_generation"},
)
# → detects "debug" keyword → medium complexity
# → prefers anthropic → picks claude-sonnet-4-6 from routing_matrix
```

Cache-aware routed example:

```python
response = llm_service.call_llm(
    messages=[
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "Long reusable context",
                    "cache_control": {"type": "ephemeral"},
                },
                {"type": "text", "text": "Summarize this change."},
            ],
        }
    ],
    routing_context={
        "task_type": "general",
        "requires_prompt_caching": True,
    },
)
```

```csv
# In a CSV workflow
workflow,node,description,type,next_node,error_node,input_fields,output_field,prompt,context
Support,Respond,Handle ticket,llm,Done,Error,ticket,reply,You are a support agent,"{""routing_context"": {""task_type"": ""customer_support""}}"
```

Note: You can define your own task types — just add entries under `routing.task_types` with the same structure.

---

## Activities

Activities provide explicit control over exactly which provider and model are used for each complexity tier. Unlike task types (which influence the routing matrix lookup), activities bypass the matrix entirely and pin specific provider:model pairs.

```yaml
routing:
  activities:
    code_generation:
      low:
        max_tokens: 2048
        primary:
          provider: "anthropic"
          model: "claude-haiku-4-5-20251001"
        fallbacks:
          - provider: "openai"
            model: "gpt-4o-mini"
      medium:
        max_tokens: 4096
        primary:
          provider: "anthropic"
          model: "claude-sonnet-4-6"
        fallbacks:
          - provider: "openai"
            model: "gpt-4.1-mini"
      high:
        max_tokens: 8192
        primary:
          provider: "anthropic"
          model: "claude-sonnet-4-6"
        fallbacks:
          - provider: "openai"
            model: "gpt-4.1"
      critical:
        max_tokens: 0  # no limit
        primary:
          provider: "openai"
          model: "o3"
        fallbacks:
          - provider: "anthropic"
            model: "claude-opus-4-6"

    customer_support:
      any:
        primary:
          provider: "anthropic"
          model: "claude-haiku-4-5-20251001"
        fallbacks:
          - provider: "openai"
            model: "gpt-4o-mini"
```

- Each activity maps complexity tiers to explicit primary + fallback provider:model pairs
- Use `any` instead of individual tiers when you want the same model regardless of complexity
- `fallbacks` is optional — if the primary fails, these are tried in order
- `max_tokens` can be set at the tier level to apply to all candidates, or on individual candidates to override the tier value. Set to `0` for "no limit"
- `options` is an optional per-target mapping of provider-specific request options placed next to `provider` and `model` on `primary` or any `fallbacks` entry. Options apply only to calls using that target, participate in client caching, carry through to streaming and governed streaming, and are validated when configuration loads
- Activities take priority over task types. When both `activity` and `task_type` are set, `activity` is evaluated first

### Per-target provider options

Add `options` to `primary` or any `fallbacks` target to pass provider-specific request settings (such as Anthropic extended thinking and output effort, OpenAI reasoning effort, or Google thinking budget/level):

```yaml
routing:
  activities:
    gm_simple:
      any:
        primary:
          provider: "anthropic"
          model: "claude-haiku-4-5-20251001"
          options:
            thinking: { type: "disabled" }
            output_config: { effort: "low" }
        fallbacks:
          - provider: "openai"
            model: "gpt-5-mini"
            options:
              reasoning_effort: "low"

    gm_complex:
      any:
        primary:
          provider: "openai"
          model: "gpt-5"
          options:
            reasoning_effort: "medium"

    gm_research:
      any:
        primary:
          provider: "google"
          model: "gemini-2.5-flash"
          options:
            thinking_budget: 0
            include_thoughts: false
        fallbacks:
          - provider: "google"
            model: "gemini-3-pro-preview"
            options:
              thinking_level: "low"
```

- Unknown option keys for a provider or non-mapping `options` values fail at configuration load with an error naming the activity
- Two activities using the same model with different `options` receive distinct cached clients; a target without `options` behaves identically to a default client
- When a fallback target is taken, that fallback target's own `options` are used (the primary target's options are not carried over)

Activities use the same complexity tiers (`low`, `medium`, `high`, `critical`) as the routing matrix, but instead of looking up a model from the matrix, they specify exact provider:model pairs. Use the `any` tier when the same model should handle all complexity levels.

```python
# Approach 1: Task type — system picks the model
response = llm_service.call_llm(
    messages=messages,
    routing_context={"task_type": "code_generation"},
)
# "debug" in the prompt → medium complexity → anthropic preferred
# → picks claude-sonnet-4-6 from routing_matrix

# Approach 2: Activity — you pick the model
response = llm_service.call_llm(
    messages=messages,
    routing_context={
        "activity": "code_generation",
        "complexity_override": "high",
    },
)
# → uses exactly anthropic:claude-sonnet-4-6 (the primary for code_generation:high)
# → if it fails, tries openai:gpt-4.1 (the configured fallback)
```

### Choosing between task types and activities

These are **alternative approaches**, not layers you need to stack:

| Approach | How it works | Best for |
|---|---|---|
| **Task types only** | You set provider preferences and complexity keywords. The routing matrix picks the model. | Most applications — simple setup, automatic model selection |
| **Activities only** | You pin exact provider:model pairs per complexity tier. Pass `complexity_override` to set the tier directly. | Workloads where you need a specific model every time |
| **Both** | Task type provides complexity keyword detection; activity pins the model for the detected tier. | Advanced — when you want keyword-based complexity detection AND pinned models |

If you're unsure, start with task types. Add activities later only if you need to lock down specific models.

When both are set with the same name (e.g., `task_type: "code_generation"` and `activity: "code_generation"`), the activity controls model selection and the task type is only used for its complexity keywords. If you also pass `complexity_override`, the task type has no effect at all.

---

## Complete Example

A production-ready LLM configuration with all options:

```yaml
llm:
  anthropic:
    api_key: "${ANTHROPIC_API_KEY}"
    model: "claude-sonnet-4-6"
    temperature: 0.7
    max_tokens: 4096

  openai:
    api_key: "${OPENAI_API_KEY}"
    model: "gpt-4.1-mini"
    temperature: 0.7

  google:
    api_key: "${GOOGLE_API_KEY}"
    model: "gemini-2.5-flash"
    temperature: 0.5

  resilience:
    retry:
      max_attempts: 3
      backoff_base: 2.0
      backoff_max: 30.0
      jitter: true
    circuit_breaker:
      failure_threshold: 5
      reset_timeout: 60

routing:
  enabled: true

  routing_matrix:
    anthropic:
      low: "claude-haiku-4-5-20251001"
      medium: "claude-sonnet-4-6"
      high: "claude-sonnet-4-6"
      critical: "claude-opus-4-6"
    openai:
      low: "gpt-4o-mini"
      medium: "gpt-4.1-mini"
      high: "gpt-4.1"
      critical: "o3"
    google:
      low: "gemini-2.5-flash-lite"
      medium: "gemini-2.5-flash"
      high: "gemini-2.5-pro"
      critical: "gemini-2.5-pro"

  fallback:
    default_provider: "anthropic"
    default_model: "claude-haiku-4-5-20251001"
    retry_with_lower_complexity: true
```

---

## Next Steps

- **[LLM Service Reference](../reference/services/llm-service)** — API usage, error handling, and code examples
- **[Main Configuration](./main-config)** — Memory, execution, logging, and other settings
- **[Environment Variables](./environment-variables)** — Secure API key management
