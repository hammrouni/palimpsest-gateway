# Palimpsest Gateway: User Guide

Complete configuration and operations reference. For a quick start, see the [README](../README.md).

## Contents

- [Concepts](#concepts)
- [Deployment](#deployment)
- [Configuration reference](#configuration-reference)
- [Runtime configuration](#runtime-configuration)
- [Sessions](#sessions)
- [Provider key pool](#provider-key-pool)
- [Paid and free keys](#paid-and-free-keys)
- [Failover and context reconstruction](#failover-and-context-reconstruction)
- [Provider protection](#provider-protection)
- [Accounts and API keys](#accounts-and-api-keys)
- [Errors](#errors)
- [Operator dashboard](#operator-dashboard)
- [Costs, alerts and audit](#costs-alerts-and-audit)
- [Observability](#observability)
- [Operations](#operations)
- [Troubleshooting](#troubleshooting)

## Concepts

### Two realms

The gateway splits its surface into two realms, each authenticated by a different key type.

**User realm** (`/v1/...`) is what your application calls. It creates accounts, issues API keys, and serves chat completions. User API keys carry the `pgw_live_` prefix.

**Operator realm** (`/v1/operator/...` and `/operator/v1/...`) is the administrative surface. It manages the provider key pool, user accounts, operator keys and runtime configuration. Operator keys carry the `pgw_opk_` prefix.

The two key types are never interchangeable: a user key cannot reach the operator API, and an operator key is not a user account.

### What clients are not told

The gateway keeps two kinds of information out of its responses to users:

- **Credential material.** A provider key is returned exactly once, in the response that creates it. Every later read returns only a short hint. The same holds for operator keys.
- **Provider detail.** Which provider or key served a request is not part of any user response. Failures are reported as generic messages with a stable `code`, so a client can branch on the code without learning how the pool is built. A few messages do name the model the client itself requested, or say what the client can change (for example a too-long conversation, or image input the model cannot take).

This is about the gateway's own responses. The requested model name and the prompts go to the provider that serves the request, under that provider's terms.

All errors use the OpenAI envelope, so existing OpenAI client error handling works unchanged:

```json
{"error": {"type": "api_error", "message": "Internal error.", "param": null, "code": "internal_error"}}
```

## Deployment

### Docker Compose (recommended)

```bash
docker compose up -d --wait
```

No `.env`, and no manual key generation. On first boot `docker/entrypoint.sh` generates a master key and a local operator key and persists them in the `gateway_secrets` volume. Each secret is resolved in this order, and the order is what makes repeated boots safe:

1. an explicit `PALIMPSEST_*` variable from your environment or `.env` — always wins,
2. the value persisted in the secrets volume from a previous boot,
3. a freshly generated value, written to the volume.

Step 2 is the important one. The master key is the root of trust for every credential in Redis; regenerating it would make the whole pool permanently undecryptable. It is therefore generated exactly once.

Compose starts two services:

| Service | Role |
| :--- | :--- |
| `app` | The gateway API and dashboard on port 8000. |
| `redis` | Sessions, encrypted credentials and settlement state. Not published to the host. |

The app waits for Redis to report healthy before starting, so the first request never hits a half-up dependency. `--wait` blocks until both are healthy.

Read the generated operator key any time:

```bash
docker compose exec app cat /app/.secrets/operator_key
```

### Image targets

The Dockerfile has two targets:

| Target | Use |
| :--- | :--- |
| `runtime` (default) | Production. Non-editable install, no dev dependencies. |
| `dev` | Development. Adds the test/lint toolchain and the test suite, and runs uvicorn with `--reload`. |

```bash
make dev    # builds `dev`, mounts your working tree, reloads on save
make test   # pytest inside the dev container
make lint   # ruff inside the dev container
```

### Verifying a running stack

```bash
curl http://localhost:8000/healthz     # {"status":"ok"}
```

Then sign in to the dashboard with the operator key.

### Common tasks

| Task | Command |
| :--- | :--- |
| Tail logs | `make logs` |
| Container status | `make ps` |
| Shell in the app container | `make shell` |
| Redis console | `docker compose exec redis redis-cli` |
| Stop, keep data | `make down` |
| Change the host port | `PALIMPSEST_PORT=8010 docker compose up -d` |
| Expose on all interfaces | `PALIMPSEST_BIND=0.0.0.0 docker compose up -d` |
| Delete all data and the master key | `make clean` |

### Without Compose

Run Redis yourself, then start the app directly:

```bash
uv sync --frozen --extra dev
export PALIMPSEST_GATE_MASTER_KEY="<fernet key>"
export PALIMPSEST_REDIS_URL="redis://localhost:6379/0"
uv run uvicorn app.main:app --reload
```

See the [Configuration reference](#configuration-reference) for generating the master key.
## Configuration reference

Every setting is read from a `PALIMPSEST_`-prefixed environment variable. Unrecognised variables are ignored.

### Required

| Variable | Description |
| :--- | :--- |
| `PALIMPSEST_GATE_MASTER_KEY` | Fernet key used to encrypt credentials at rest. Generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. **Not recoverable** — changing or losing it makes every stored credential permanently undecryptable. |
| `PALIMPSEST_GATE_OPERATOR_KEY` | Bootstrap operator key, seeded idempotently on startup. Generate with `python -c "import secrets; print('pgw_opk_' + secrets.token_urlsafe(32))"`. Optional: with no operator key the Operator API has no way to authenticate until you create one. |

The bootstrap key is only seeded while no *active* operator key exists. It is a recovery path, not a permanent credential: once you have created operator keys through the API, the env value is ignored — except when every key has been revoked, at which point it restores access.

### Provider

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PALIMPSEST_PROVIDER_API_KEY` | *(empty)* | Single-key shortcut. On startup it is added to the pool (encrypted, idempotently) for `PROVIDER_NAME` serving `PROVIDER_MODEL`. Add further keys through the pool API. |
| `PALIMPSEST_PROVIDER_NAME` | `openai` | Provider of the env key: `openai`, `anthropic`, `google`, `openrouter`, `mistral`, `groq`, `zai`, `xai`, `github` or `custom`. An invalid value is logged and the key is not added. |
| `PALIMPSEST_PROVIDER_MODEL` | `gpt-4o-mini` | Model the env key serves. Clients must request this exact string. |
| `PALIMPSEST_PROVIDER_TIMEOUT` | `60.0` | Timeout in seconds for each provider attempt. |
| `PALIMPSEST_OPENROUTER_BASE_URL` | `https://openrouter.ai/api/v1` | Base URL for the OpenRouter adapter. |
| `PALIMPSEST_OPENAI_BASE_URL` | *(none)* | Override for the OpenAI adapter base URL. |
| `PALIMPSEST_MISTRAL_BASE_URL` | *(none)* | Override for the Mistral adapter base URL. |
| `PALIMPSEST_GROQ_BASE_URL` | *(none)* | Override for the Groq adapter base URL. |
| `PALIMPSEST_ZAI_BASE_URL` | *(none)* | Override for the Z.ai adapter base URL (default `https://api.z.ai/api/paas/v4`). |
| `PALIMPSEST_XAI_BASE_URL` | *(none)* | Override for the xAI adapter base URL (default `https://api.x.ai/v1`). |
| `PALIMPSEST_GITHUB_BASE_URL` | *(none)* | Override for the GitHub Models adapter base URL (default `https://models.github.ai/inference`). |
| `PALIMPSEST_CUSTOM_BASE_URL` | *(none)* | Default endpoint for `custom` keys that set no `base_url` of their own. Not needed when every custom key sets one. |

### Store and HTTP

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PALIMPSEST_REDIS_URL` | `redis://localhost:6379/0` | Store location. Compose sets this to `redis://redis:6379/0`. |
| `PALIMPSEST_REDIS_MAX_CONNECTIONS` | `200` | Most Redis connections one instance opens. When all are busy a request waits for one (see below) instead of failing. |
| `PALIMPSEST_AUTH_CACHE_SECONDS` | `0` | Remember a successful API-key lookup in process for this many seconds (at most 60), saving one Redis round trip per request. Off by default: with it on, a revoked key or disabled account keeps working on *other* gateway instances for up to this long; the instance that made the change forgets at once. |
| `PALIMPSEST_REDIS_POOL_TIMEOUT` | `2.0` | Seconds a request waits for a free Redis connection before the call fails (and the request answers `503`). |
| `PALIMPSEST_REDIS_SOCKET_TIMEOUT` | `5.0` | Seconds one Redis command may take before it fails, so a stalled Redis cannot hang a request or hold its session lock. |
| `PALIMPSEST_REDIS_SOCKET_CONNECT_TIMEOUT` | `2.0` | Seconds to open a Redis connection. |
| `PALIMPSEST_REDIS_HEALTH_CHECK_INTERVAL` | `30` | A connection idle this many seconds is pinged before reuse. `0` disables. |
| `PALIMPSEST_USAGE_MAX_PENDING` | `1000` | Background bookkeeping writes (statistics, call history, Live Flow) in flight at once. Past it a record is dropped rather than queued; drops are counted in `pgw_usage_records_dropped_total` on `/metrics`. |
| `PALIMPSEST_ALLOW_SIGNUP` | `true` | Self-service `POST /v1/accounts`. Set `false` on any reachable gateway; account creation then needs an operator key. |
| `PALIMPSEST_CONFIG_REFRESH_SECONDS` | `5` | How often each instance re-reads runtime overrides. `0` disables. |
| `PALIMPSEST_CORS_ORIGINS` | `[]` | JSON array of allowed origins. Empty means no cross-origin access. The dashboard is same-origin and non-browser clients ignore CORS, so nothing extra is needed by default. |

### Sessions

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PALIMPSEST_MAX_SESSION_ID_LENGTH` | `128` | Maximum length of a client-supplied `X-Session-ID`. |
| `PALIMPSEST_AUTO_CREATE_SESSIONS` | `false` | Create a session for an unknown `X-Session-ID` instead of returning `404 session_not_found`. Enable for clients that mint their own conversation IDs. Sessions remain per-account. |
| `PALIMPSEST_SESSION_TTL_HOURS` | `72` | Idle time after which a session and its history expire. 1 to 720. |
| `PALIMPSEST_SESSION_MAX_EXCHANGES` | `100` | Exchanges kept per session; older ones are trimmed on write. 1 to 1000. |
| `PALIMPSEST_SESSION_MAX_EXCHANGE_BYTES` | `65536` | Byte cap for one stored exchange. A larger prompt keeps its current turn with the content truncated, never an unbounded copy. |
| `PALIMPSEST_LIST_PROVIDER_MODELS` | `false` | List `<provider>/<model>` in `GET /v1/models` for models served by two or more providers, so a client can pin one. |
| `PALIMPSEST_POOL_CACHE_SECONDS` | `1` | In-process cache for the pool key list. Every registry write invalidates it; 0 disables. |
| `PALIMPSEST_USAGE_RETENTION_DAYS` | `90` | Days of per-account, per-model token counters kept for the dashboard's Usage page. 1 to 365. |
| `PALIMPSEST_USAGE_RECENT_MAX` | `500` | Recent-request records kept for the dashboard's Requests page. 10 to 10000. |
| `PALIMPSEST_CALLS_RETENTION_DAYS` | `7` | Days the per-request call history (Live Flow) is kept. 1 to 90. |
| `PALIMPSEST_CALLS_MAX` | `100000` | Hard cap on call-history records, whatever their age. 500 to 1000000. |
| `PALIMPSEST_SESSION_LOCK_WAIT_MS` | `120000` | Total wait budget for a session turn lock before rejecting. |
| `PALIMPSEST_SESSION_LOCK_POLL_MS` | `50` | First wait between lock attempts; each later wait doubles, up to 1 s (jittered). A client that disconnects while waiting leaves the queue at once (logged `499 client_closed`, not charged). |
| `PALIMPSEST_STREAM_MAX_SECONDS` | `600` | A streamed reply still running this many seconds after the request arrived is cut: one SSE error event `stream_deadline_exceeded`, no `[DONE]`, recorded as `stream_interrupted`. The provider call is metered and the session lock released. |
| `PALIMPSEST_STREAM_FIRST_CHUNK_TIMEOUT` | `30` | Streams only: a provider that accepted the stream but sends nothing at all for this many seconds is given up on, and the request fails over to the next key. Counted to the first chunk of any kind, so a model that thinks before writing is not cut once it has started. `0` leaves only the read timeout. |
| `PALIMPSEST_VERBATIM_TURNS_N` | `4` | Recent turns kept verbatim in the failover context. Minimum 1. |
| `PALIMPSEST_REQUEST_LOG_PROMPTS` | `false` | Log the current turn's prompts. Stored history is never logged. |

### Failover

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PALIMPSEST_RETRY_BUDGET` | `3` | Retries after the first attempt, so a request makes at most `RETRY_BUDGET + 1` provider calls. `0` disables failover (env only; the runtime API accepts 1–20). Spending it returns `budget_exhausted`: a `429` when every try was a rate or quota limit, otherwise a `503`. |
| `PALIMPSEST_COOLDOWN_SECONDS` | `60` | How long a key rests after a first transient provider failure (when the provider gives no retry hint). Minimum 1. |
| `PALIMPSEST_FAILURE_BACKOFF_MAX_SECONDS` | `300` | A key/model that keeps failing rests `COOLDOWN_SECONDS × 2^(failures−1)`, up to this. The count resets on its first success, on a manual clear or resume. Tunable. |
| `PALIMPSEST_CONNECT_FAILURE_THRESHOLD` | `2` | Consecutive "cannot connect" failures after which a key with its own `base_url` (a self-hosted server) rests like a failing key. Hosted providers are never paused for a connection failure. |
| `PALIMPSEST_ROUTING_STRATEGY` | `priority` | How keys serving the same model share traffic: `priority`, `round_robin`, `least_used` or `weighted`. See [Routing strategies](#routing-strategies). Tunable. |
| `PALIMPSEST_AUTO_RESUME_SUSPENDED` | `true` | Re-test keys the gateway suspended after a 401/403 and resume those the provider accepts again. Keys you suspended are never touched. Tunable. |
| `PALIMPSEST_AUTO_RESUME_INTERVAL_SECONDS` | `300` | How often that re-test runs (30–86400). Tunable. |
| `PALIMPSEST_FAILOVER_MAX_WAIT_SECONDS` | `0` | When every key for the model is paused but one comes back within this many seconds, the request waits for it instead of answering `429`. `0` turns it off; at most 30. The wait holds the session lock, so keep it short. |
| `PALIMPSEST_BREAKER_FAIL_THRESHOLD` | `5` | Provider-wide failures (5xx, timeout, unreachable) inside the window that open a provider's [circuit breaker](#provider-protection). Minimum 1. |
| `PALIMPSEST_BREAKER_WINDOW_SECONDS` | `60` | Window in which those failures are counted. Minimum 1. |
| `PALIMPSEST_BREAKER_OPEN_SECONDS` | `30` | How long an open provider is skipped before one probe request is allowed. Minimum 1. |
| `PALIMPSEST_PROVIDER_MAX_CONCURRENT` | `8` | Most upstream attempts in flight at once per provider; a provider at its cap is skipped. Minimum 1. |
| `PALIMPSEST_SUPERMODE_PROFILES` | `{}` | JSON object of model id to what the gateway should believe about it, for [supermode](#supermode): `{"my-model": {"context": 128000, "vision": true, "tools": true}}`. Each field replaces the built-in value; `context` and `tools` may be `null` (unknown, never filtered on). An unknown field or a bad value is refused at startup. |
| `PALIMPSEST_SUPERMODE_QUALITY` | `{}` | JSON object of model id to quality score (0–100) for [supermode](#supermode). Replaces the built-in score of that exact model, or scores a model the built-in table does not know. |
| `PALIMPSEST_SUPERMODE_FALLBACK_MODELS` | `2` | How many other models supermode tries, best first, when every key of its chosen model is spent. `0` turns model fallback off; at most 10. |

### Settlement, fairness and pool visibility

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PALIMPSEST_USER_DAILY_CAP` | *(none)* | Per-user daily request cap. Unset = no per-user cap; the pool layer still applies. |
| `PALIMPSEST_POOL_LOW_WATER_MARK` | `0` | Throttle admission when fewer than this many keys are usable. `0` disables the check. |
| `PALIMPSEST_REQUEST_LOG_TTL_HOURS` | `1` | Hours each request's settlement record (`pgw:ops:request:<id>`: key, outcome, tokens) is kept in Redis for troubleshooting with `redis-cli`. No dashboard page reads it, and every request adds one Redis key while it lives (at 100 requests/s, 1 h is about 360,000 keys). `0` does not write it; at most 8760. The Requests page (`USAGE_RECENT_MAX`) and call history (`CALLS_RETENTION_DAYS`) are kept separately. |
| `PALIMPSEST_SETTLE_ID_TTL_SECONDS` | `300` | Settlement idempotency marker TTL. Must exceed the longest plausible request (`PROVIDER_TIMEOUT × RETRY_BUDGET`) so a long streaming settlement is never mistaken for a duplicate. |
| `PALIMPSEST_FAILOVER_EVENT_LOG_SIZE` | `1000` | Bound on the failover-events mirror list. Minimum 1, maximum 1000000. |
| `PALIMPSEST_FAILOVER_EVENT_RETENTION_HOURS` | `168` | Failover events older than this are pruned and no longer served. Together with the size bound, this keeps the list's read cost from growing with the age of the instance. |

## Runtime configuration

The settings marked *tunable* below can be changed without a restart, via `PATCH /operator/v1/config`. Overrides are persisted in Redis and re-applied on restart. Values are re-validated against the same bounds on the way in and on the way back out, so an out-of-range or mistyped persisted value is ignored rather than applied.

| Setting | Bounds |
| :--- | :--- |
| `verbatim_turns_n` | ≥ 1 |
| `retry_budget` | 1–20 |
| `pool_low_water_mark` | ≥ 0 |
| `user_daily_cap` | ≥ 1, or `null` to clear the cap |
| `request_log_prompts` | boolean |
| `cooldown_seconds` | ≥ 1 |
| `failover_max_wait_seconds` | 0–30 |
| `failover_event_log_size` | 1–1000000 |
| `request_log_ttl_hours` | 0–8760 (0 = no per-request record) |
| `share_models_by_provider` | boolean; see [Model sharing and master models](#model-sharing-and-master-models) |
| `master_model` | a model some key serves, or `null` to turn it off |
| `provider_master_models` | `{"<provider>": "<model>"}`, each model served by that provider's keys; a blank model removes that provider's master |
| `routing_strategy` | `priority`, `round_robin`, `least_used` or `weighted` |
| `model_routing_strategies` | `{"<model>": "<strategy>"}`; a blank strategy removes that model's override |
| `failure_backoff_max_seconds` | 1–86400 |
| `auto_resume_suspended` | boolean |
| `auto_resume_interval_seconds` | 30–86400 |

Only these names are accepted. Credentials, the master key and the store URL are deliberately *not* runtime-tunable — a dashboard must never be a way to write a credential. An unrecognised key is rejected; a known key sent as `null` is refused, because assigning `null` onto a required setting would break arithmetic at request time.

```bash
curl -X PATCH http://localhost:8000/operator/v1/config \
  -H "Authorization: Bearer $OPERATOR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"retry_budget": 5, "cooldown_seconds": 120}'
```

## Sessions

Send `X-Session-ID` to bind a request to a conversation:

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $USER_API_KEY" \
  -H "Content-Type: application/json" \
  -H "X-Session-ID: support-ticket-4711" \
  -d '{"model":"gpt-4o-mini","messages":[{"role":"user","content":"Summarize this ticket"}]}'
```

The gateway returns the session id in the `X-Session-ID` response header. If you omit it, one is issued and a new conversation begins.

**Continuity.** The server holds history, so later turns in the same session do not need to resend earlier messages - send only the new turn. History is scoped to the authenticated account, so a session id is meaningless to any other account.

**Bounded memory.** History is a resumption buffer, not an archive. A session keeps at most `PALIMPSEST_SESSION_MAX_EXCHANGES` exchanges, each capped at `PALIMPSEST_SESSION_MAX_EXCHANGE_BYTES`, and expires after `PALIMPSEST_SESSION_TTL_HOURS` idle. A very large prompt is stored with its current turn and the content truncated rather than growing Redis without bound.

**Concurrency.** Turns on one session are serialized by a per-turn lock. A turn that cannot acquire the lock within `SESSION_LOCK_WAIT_MS` is rejected with `423 session_busy` rather than queued indefinitely. Two different sessions for the same account proceed in parallel.

**Isolation.** Session ids are namespaced per account. A client cannot read or continue another account's conversation by guessing its id.

## Provider key pool

Add keys through the operator API. The raw key is accepted once and never returned again — reads give a short hint only.

```bash
curl -X POST http://localhost:8000/v1/operator/pool/keys \
  -H "Authorization: Bearer $OPERATOR_KEY" \
  -H "Content-Type: application/json" \
  -d '{
        "provider": "openai",
        "models": ["gpt-4o-mini"],
        "key": "sk-...",
        "daily_cap": 500,
        "reset_period_hours": 24
      }'
```

Supported providers are `openai`, `anthropic`, `google`, `openrouter`, `mistral`, `groq`, `zai`, `xai`, `github` and `custom`. Adding another provider is a deliberate code change in `app/pool/models.py`.

**Endpoints.** `custom` is any OpenAI-compatible server (Ollama, vLLM, LM Studio, a hosted gateway): give the key its `base_url`, up to and including `/v1`, for example `"base_url": "http://localhost:11434/v1"`. The dashboard's Add key form shows a *Base URL* field for it. `openai`, `mistral`, `groq`, `zai` and `github` accept the same optional field to override their usual endpoint; `anthropic`, `google` and `openrouter` do not. A key without a `base_url` uses the provider's own endpoint (or `PALIMPSEST_CUSTOM_BASE_URL` for `custom`). It can be changed later with `PATCH`, and `null` removes it.

The provider key is sent to the base URL, so it must be `http(s)://host[:port][/path]` with no credentials, query string or fragment, and not a link-local or cloud-metadata address (`169.254.x.x`, `metadata.google.internal`). Private and `localhost` addresses are allowed, for self-hosted servers.

`zai` is Z.ai's GLM models; for the GLM coding plan set `"base_url": "https://api.z.ai/api/coding/paas/v4"`. `github` is GitHub Models: the key is a GitHub token with models access, and models are named `publisher/model`, for example `openai/gpt-4.1`.

### Key states

| State | Meaning |
| :--- | :--- |
| `active` | Eligible for selection. |
| `cooldown` | Rested after a transient failure; returns to `active` when the pause ends: the provider's own retry hint, or `COOLDOWN_SECONDS` when it gives none. Usually only the failing *model* rests and the key keeps serving its others. |
| `exhausted` | Out of quota or hard limit; stays out until its reset time or a manual resume. |
| `suspended` | Set by an operator and stays out until resumed. |

### Why a key or model is paused

When a key or one of its models is held back, the gateway stores the cause with the pause. The dashboard shows it with the time the key returns, for example "daily limit reached, back in 7h 14m".

| Reason | Meaning |
| :--- | :--- |
| `no_credits` | The account is out of money. Waiting does not help until it is topped up. |
| `daily_limit` | A per-day quota was reached; the key returns at the provider's reset. |
| `rate_limit` | A brief limit; the model rests for the provider's retry hint, or `COOLDOWN_SECONDS`. |
| `model_unavailable` | The provider does not offer the model (404, or a model-scoped 403), or its quota for this model is 0 (Google's free tier for Gemini Pro: `limit: 0, model: gemini-3.1-pro`). The model is paused for 24 hours and the key keeps serving its other models. A 404 pauses the model on every key of that provider. |

A 429 that names the model its quota belongs to (Google: `Quota exceeded for metric: ..., limit: N, model: ...`) pauses only that model on that key: until Google's `retryDelay` when the limit is above 0, for 24 hours when it is 0. Only a quota that names no model pauses the whole key.
| `network` | The provider timed out. |
| `provider_error` | A 5xx from the provider. |
| `auth` | The key was refused; it is suspended until an operator resumes it. |

A failure to reach the provider at all (DNS, connection refused) pauses nothing, because it says nothing about the key or the model. Models a key no longer serves never appear in the paused list.

### Pinning one provider

A model name is not always unique: two providers can serve the same one, with different limits, context windows and tool support. Send `<provider>/<model>` as the model, for example `groq/openai/gpt-oss-120b`, to use only that provider's keys. The bare name keeps working and spreads over every provider that serves it. A name that is served exactly as written always wins over a prefix reading. The response `model` field shows the real name, without the prefix. What the gateway learns about a model, and how supermode ranks it, is kept per provider when more than one serves the name.

Set `PALIMPSEST_LIST_PROVIDER_MODELS=true` to also list `<provider>/<model>` in `GET /v1/models` for every model that two or more providers serve. Off by default, so the listing names no provider. Requests with the prefix route either way.

### Key groups and pinning one key

A provider and a model name are not always the unit you think in. Two more model names address keys directly:

- **`group:<name>`**: a key group you define, an ordered list of *(key, model)* members with its own routing strategy. Members may mix providers and models, for example `coding` = `claude-sonnet` on key A, then `gpt-4.1` on key B. The client sends only `model="group:coding"` and never has to name a provider or a model.
- **`key:<key id or label>/<model>`**: exactly one key, by its id or its label (case-insensitive), for example `key:groq-main/llama-3.3-70b`. With no model (`key:groq-main`) the key's first model is used.

Both fail over, but only inside their members: when every member is paused or fails, the client gets `pool_exhausted`, never an answer from a key it did not ask for. A member's model does not have to be in the key's model list. Groups with at least one usable key are listed by `GET /v1/models`, and the response `model` field shows the model that answered.

Manage groups from the dashboard (Keys → Groups) or the API:

```bash
curl -X PUT http://localhost:8000/v1/operator/pool/groups/coding \
  -H "Authorization: Bearer $OPERATOR_KEY" -H "Content-Type: application/json" \
  -d '{"description": "best coder first", "strategy": "priority",
       "members": [{"key_id": "KEY_A", "model": "claude-sonnet-4-5"},
                   {"key_id": "KEY_B", "model": "gpt-4.1"}]}'
curl http://localhost:8000/v1/operator/pool/groups -H "Authorization: Bearer $OPERATOR_KEY"
curl -X DELETE http://localhost:8000/v1/operator/pool/groups/coding -H "Authorization: Bearer $OPERATOR_KEY"
```

Names use lowercase letters, digits, `-` and `_` (at most 64). Every member's key must exist when the group is saved; a member whose key is removed later is skipped and shown with `"missing": true`.

### Model sharing and master models

Three runtime settings change which model serves a request. Change them on the dashboard **Configuration** page or with `PATCH /operator/v1/config`. All three apply from the next request.

- **`share_models_by_provider`** (off by default). A key serves every model any non-suspended key of its provider lists. Saving the models of one key also copies that list to every other key of the same provider, so a removal reaches them all. With it off, each key serves only its own list.
- **`master_model`**. One model for the whole gateway. Every chat request is served by it, whatever model the client asked for, including a model nobody serves. The response `model` field names the master model. Choose it from the dropdown; the API refuses a model no key serves.
- **`provider_master_models`**. One model per provider. A request for any model a provider's keys serve is sent to that provider's master. A provider with no master keeps the requested model. If a model is served by more than one provider, the first provider with a master decides. A model no key serves is left alone, because no provider can be named for it.

`master_model` wins over `provider_master_models`. `GET /v1/models` still lists every served model. If no key serves the chosen master, requests fail with `429 pool_exhausted`.

```bash
curl -X PATCH http://localhost:8000/operator/v1/config \
  -H "Authorization: Bearer $OPERATOR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"provider_master_models": {"openrouter": "nvidia/nemotron-3-ultra-550b-a55b:free"}}'
```

### Supermode

Ask for the model `palimpsest/supermode` and the gateway picks the model for you: the best one the pool can serve right now, across every provider and key. `GET /v1/models` lists it whenever any model is served.

The choice is quality first:

1. Every model a non-suspended key serves is a contender, unless every key serving it has been turned off for Supermode on the *Keys* page.
2. A model that cannot take this request is dropped: a context window too small for the prompt plus the reply (`max_tokens`, or 1024 when unset), no vision for a message with an image, no tool calling for a request with `tools`.
3. The rest are ranked by quality, highest first. Equal quality goes to the model with more ready keys, then the most capacity left: an uncapped key first, then the most remaining daily cap.
4. A model with no key ready now (all exhausted, cooling down or capped out) is skipped.

A key can be marked **not** to be used in Supermode (the *Use in Supermode* box when adding or editing it, and the *Supermode* column on the Keys page). Its models are still served when a client asks for one by name; the automatic pick just skips them. That is how to keep an expensive or experimental key as a manual fallback.

The first model serves the request. The whole request, every model it moves through included, stays within twice the provider timeout, so a chain of slow models cannot hold the session for minutes. If every key of it is spent during the request, or the model turns the request down (too long, images, tools, a parameter it does not take, an upstream "bad request"), the gateway ranks again and the best model not tried yet takes over, up to `PALIMPSEST_SUPERMODE_FALLBACK_MODELS` more. The ranking is read live, so keys this request just paused are already out: when a provider's keys run out of credits, the next model comes from a provider that still has some. The response `model` field and the `X-Palimpsest-Model` header name the model that answered.

No provider is called to make the choice, so it adds no latency and spends no quota. Quality, context window and capabilities come from a built-in table matched on the model id (`app/router/supermode_profiles.py`); routing prefixes (`openai/gpt-4o`) and OpenRouter suffixes (`:free`) are ignored when matching. A model the table does not know gets a low score, so it is picked only when no known model can serve. A broad family row (a plain `llama`) leaves the context window unknown instead of guessing a small one; an unknown window is never filtered on, and the gateway learns the real one. Set `PALIMPSEST_SUPERMODE_QUALITY` to correct a score or rank your own models, and `PALIMPSEST_SUPERMODE_PROFILES` to give a model its real context window or capabilities:

```bash
PALIMPSEST_SUPERMODE_QUALITY='{"my-finetune": 92, "gpt-4o-mini": 60}'
```

#### Auto-improve

Every provider answer teaches the gateway something, kept in Redis, so the next request (anyone's) avoids what blocked this one. Nothing needs turning on.

| Learned | From | Effect |
| :--- | :--- | :--- |
| Context window | A success at N tokens proves the window holds N; a context-length refusal at N caps it below N. A later success above a refusal clears the refusal. | Supermode skips the model for prompts that would not fit, before calling anyone. |
| Vision, tool calling | A request with images or `tools` that succeeds proves the capability; one refused for it marks the model as lacking it. | Supermode skips the model for requests that need it. |
| Refused requests | A model turned a supermode request down and a later model served it, so the refusal was that model's. | The model loses 30 quality points for 30 minutes. A request that every model refuses blames none of them. |
| Reliability | Successes and provider-side failures per model (rate limits, outages, missing model). Capability refusals and network faults on our side do not count. Counts are halved past 200 so old history fades. | After 5 requests, a model loses up to 20 quality points for its failure rate, and 5 more for 2 minutes after a 429. |
| Requests per minute, per key | A 429 from a key whose provider sent no rate-limit headers: the requests that key took in the last 60 seconds, minus the refused one, become its learned limit, once it had taken at least 3 (a 429 after fewer is a daily or account limit, not a rate). The limit fades after an hour. A success past it raises it. | Keys at their learned limit over the last 60 seconds are tried last, for every model, supermode or not. They are not skipped, so a wrong guess never refuses a request. |

When a supermode request is refused because the chosen model cannot take it, the refusal is learned and the next model gets the request instead of the client seeing the error. Image parts count as a flat 1500 tokens in the estimate, not their base64 length. Learned model facts expire 30 days after the model was last used.

#### The Supermode page

The dashboard has a **Supermode** page (Monitoring group) that shows how it works and what it did. Choose the range at the top.

- **Cards:** requests, how many were answered, how often the best-ranked model did the work (*First pick answered*), how many moved to another model, average latency, requests nothing could serve, and requests that needed images or tools.
- **How supermode works / How a model is selected:** the steps above and the parts of a score, with your live settings (the number of other models it may try, any quality overrides).
- **What it would pick right now:** the live ranking for a request of the size and kind you choose (prompt plus reply tokens, with or without an image, with or without tools). Each model shows its score (hover for quality minus penalty), context window, image and tool support, keys ready, capacity left, and what the gateway has learned about it. A model that is left out says why: prompt too long for it, no image support, no tool support, or no key ready. The same data is at `GET /operator/v1/supermode/ranking?tokens=N&vision=true&tools=true`.
- **Where requests go:** answered requests by model (with how often each was the first pick), by provider and by client.
- **Why requests moved to another model:** every move counted by cause (every key spent or paused, prompt too long, no image support, no tool support, request refused).
- **Learned request limits:** the requests-per-minute limits the gateway worked out for keys whose provider sends none.
- **Recent supermode requests:** the last 50, with what was needed, the model first picked, each move and its cause, who answered, and the result.

The statistics start when supermode is first used after this version is installed. They are kept for 90 days (daily counters) and the last 300 requests, and hold only names, counts and timings, never message content. `GET /operator/v1/supermode?days=N` returns them. A request to a real model name is not counted. With a master model set the page says supermode is bypassed.

#### Setting a model's start score

The built-in table is a starting guess. To place a model yourself, open the **Supermode** page, type a score from 0 to 100 in the **Start score** column of the ranking and press **Set**; **Reset** returns the model to its table (or environment) value. It is stored in Redis, applies on the next request with no restart, and is audited (`supermode.score.set`, `supermode.score.clear`). It beats `PALIMPSEST_SUPERMODE_QUALITY` for the same exact model id. It is only the starting point: the failure, rate-limit and refusal penalties still apply on top, so a pinned model that starts failing sinks by itself.

```bash
curl -X PUT http://localhost:8000/operator/v1/supermode/score   -H "Authorization: Bearer $OPERATOR_KEY" -H "Content-Type: application/json"   -d '{"model": "gpt-4o-mini", "quality": 70}'
curl -X DELETE "http://localhost:8000/operator/v1/supermode/score?model=gpt-4o-mini"   -H "Authorization: Bearer $OPERATOR_KEY"
```

`master_model` still wins: with it set, supermode requests go to the master like any other. The pick is made per request, so two turns of one session can be answered by different models when capacity changes between them.

### Live Flow

The **Live Flow** page (Monitoring group) shows requests as they happen, like signals on a wire: a request leaves a client, enters the gateway, is sent to a provider and model, and the answer comes back.

- **The diagram:** clients on the left (named as on the Users page), the gateway in the middle, the providers of your pool on the right, each with the models it served lately. Every request is **one dot** that makes the whole trip:
  1. **blue**: leaves the client and enters the gateway;
  2. **cyan**: goes on to a provider and model, and **pulses** while it waits for the answer;
  3. **green**: the answer comes back to the gateway (it pulses there while a streamed reply is still running), then the dot returns to the client and disappears;
  4. **red**: the provider refused or failed. If the gateway tries another model or key, the dot turns cyan again and goes to that provider.

  A wire **glows and moves** while a request is on it, and the client and provider nodes light up. The gateway shows how the last request was routed (`supermode → model`, or the model asked for). If the page falls behind or the browser stops drawing frames, dots catch up by jumping instead of replaying old moves. **Slow motion** makes the dots about 2.5 times slower to follow them. With reduced motion set in the browser, dots jump instead of travelling and the wires stay still.
- **What is happening now:** the last six steps, written as plain sentences, for example "The gateway sends it to Google, model gemini-3.1-flash-lite, with key Google1".
- **In flight:** the requests being served now, what each is waiting for (the gateway, a provider and model, a retry) and how long each has been open. A streamed request stays open until the client has read the whole reply.
- **Cards:** requests in flight, requests started in the last minute, the share answered and the average time of the last 50 finished requests.
- **Buttons:** **Slow motion** makes the dots about 2.5 times slower. **Pause** freezes the screen: steps keep being recorded and the data keeps up behind it, and **Resume** shows what piled up at once, without replaying it. If the page was not polling for 15 seconds or more (a hidden tab), the call history is loaded again when it comes back. **Reload history** loads the call history and the key list again.

#### History

Under the diagram, three tabs hold the history. Every table has filters and pages (10 to 100 rows) and the filters you set stay while the page is open.

- **Calls:** one row per request, newest first, with the time, the client, what it asked for (with a badge when supermode or a master model routed it, and how many times it moved to another model), **every provider, key and model it was sent to** in order with ✓ or ✗, the status and time of each try, the result, the total time, the first-chunk time and the tokens in and out. Filter by words (request id, model, key, client), result (answered, failed, running now, retried or moved on), client and provider. **Details** opens the request: its fields and a timeline of its steps, with how long each try took.
- **Steps:** the individual steps (request in, sent out, answer or refusal, moves on, response) of the requests seen while the page is open, the last 500. Filter by step and by words. A request id opens the call.
- **Keys by model:** one group per model, and in it every key that can serve that model with the key's state now (available, paused, out of quota, suspended), how many calls it took, how many were answered and failed, its success rate, the average answer time, how many are in flight, when it was last used and how the last try went. A key that can serve a model but has not been asked shows zero calls. Filter by model or key, by provider, and to the keys that were used.

The call history is **kept by the gateway for every request, whether or not this page is open**, as a list kept for `PALIMPSEST_CALLS_RETENTION_DAYS` days (7 by default) and at most `PALIMPSEST_CALLS_MAX` records, so the page shows what happened before you opened it. `GET /operator/v1/calls?limit=N&account_id=…` returns it, up to 1000 calls. A failed or refused request is in it too, with an empty list of tries when no provider was reached.

The diagram and the **Steps** tab come from `GET /operator/v1/live`, polled once a second; the first poll returns the newest events and each next one only what is new (`after=<cursor>`). **Steps are recorded only while a page is open**: each poll keeps the recording on for 20 seconds, and a request checks that once when it starts. A request that began before the page opened is not drawn, though it is in **Calls**. With the page closed, the cost is one cheap check per request. At most 600 steps are kept.

Only metadata appears: account, key, provider and model names, status codes, token counts and timings. Never prompts, replies or keys, whatever `request_log_prompts` says.

### Copying or exporting your keys

By default a provider key is never shown again after it is added. If you need your keys back (moving to another gateway, a lost copy), turn copying on in the gateway's environment and restart it:

```bash
# .env
PALIMPSEST_ALLOW_KEY_REVEAL=true
```

It is an environment setting on purpose, not a dashboard one: someone holding only an operator key cannot switch it on. Then:

- **Copy one key:** open the key (Keys → click it) and press **Copy key**. The key goes straight to your clipboard and is never drawn on the page. The browser clipboard needs `https` or `localhost`; elsewhere the dashboard falls back to the browser's copy command.
- **Export every key:** **Export keys** on the Keys page downloads `palimpsest-keys-<time>.json` with each key in plain text and its settings (provider, label, models, base URL, caps, priority, weight). Each entry has the fields `POST /v1/operator/pool/keys` takes, so the file can be replayed into another gateway. A key the current master key cannot decrypt is listed with `key: null` and an `error`.

Every copy is audited as `pool_key.reveal` and every export as `pool_key.export` (with the number of keys); the key itself is never written to a log or the audit trail, and the responses are marked `no-store`. With the setting off, both answer `409 key_reveal_disabled`. The export file holds working credentials: keep it safe and delete it when done.

### Testing a key

After adding a key, check that it answers: **Test** on its row on the Keys page (or the API) sends one tiny real request through it, using the same endpoint and model mapping as live traffic, and reports the result.

```bash
curl -X POST http://localhost:8000/v1/operator/pool/keys/KEY_ID/test   -H "Authorization: Bearer $OPERATOR_KEY"   -H "Content-Type: application/json"   -d '{"model": "gpt-4o-mini"}'   # optional: defaults to the key's first model
```

The answer is always `200` with `ok` and a `verdict`: `ok`, `key_rejected` (the provider refused the key), `model_not_found`, `no_credits`, `rate_limited` (the key works but is limited right now), `unreachable` (wrong base URL or server down), `timeout`, `provider_error` or `bad_request`. It also carries `latency_ms`, the short `reply` and `tokens` on success, and on failure the provider's own words in `detail` with key-shaped strings removed. A test is a diagnostic, not traffic: nothing is settled, counted in usage or statistics, and a failed test changes no key or model state. A passing test lifts a pause on that model of that key (`pause_cleared: true`), because the provider just proved it serves it. It costs one request of a few tokens at the provider, and each run is audited as `pool_key.test`.

**Which models can this key really use?** A provider's model list says what exists, not what your account may call: some models need a paid balance, a plan or an allow-list (Z.ai, for example, answers `429 Insufficient balance or no resource package` for its paid models while its free ones work). **Test all models** in the Test dialog (`POST /v1/operator/pool/keys/{key_id}/test-models`) sends one tiny request per model of the key, three at a time, and lists which answered and why the rest did not. **Keep only the working models** then removes the failing ones from the key. At most 30 models are tested per run; a refused request costs nothing, so only the working models spend a few tokens. To check a model that is not listed, add it to the key with Edit first. The gateway holds no list of free or paid models of its own: it asks the provider.

### Syncing a key's limits with OpenRouter

The gateway counts only the requests it served, but OpenRouter counts every request on the account. For OpenRouter keys the gateway can ask OpenRouter (`GET /key`) and correct itself:

```bash
# report the difference only
curl -X POST "http://localhost:8000/v1/operator/pool/sync-limits?apply=false" \
  -H "Authorization: Bearer $OPERATOR_KEY"

# correct every OpenRouter key; use /v1/operator/pool/keys/{key_id}/sync-limits for one
curl -X POST http://localhost:8000/v1/operator/pool/sync-limits \
  -H "Authorization: Bearer $OPERATOR_KEY"
```

It compares two numbers per key: `daily_cap` (OpenRouter's free-model request limit: 50 a day on a free account, 1000 with credits) and the used counter for the current window. Each key reports one status: `ok`, `updated` (local fixed), `drift` (report only), `error` (OpenRouter could not be asked; nothing changed) or `unsupported` (not an OpenRouter key). Every applied fix is audited. Other providers have no such endpoint, so they cannot be synced. The sync runs only when you call it.

### Quotas

`daily_cap` bounds requests per key per `reset_period_hours` (1–720, default 24). Once a key reaches its cap it moves to `exhausted` and is skipped until the window resets. Leave `daily_cap` unset for no key-level cap; the pool-wide checks still apply.

`PALIMPSEST_USER_DAILY_CAP` bounds requests per *user account* per day, independent of which key serves them. This is the fairness layer: it stops one account from consuming the whole pool. `PALIMPSEST_POOL_LOW_WATER_MARK` throttles everyone when the pool itself gets thin.

### Daily caps and resets

A key's reset time is explicit at creation (`reset_at`), and the window advances from there. The gateway does not guess a provider's calendar day. `reset_at` must be in the future and must carry a timezone.

## Paid and free keys

The pool treats every key the same way. What changes behaviour is the cap you set on it.

### Order of selection

A [master model](#model-sharing-and-master-models), if one is set, replaces the requested model first. Then the candidates are the `active` keys that serve the model string (their own list, or the provider's combined list with `share_models_by_provider`) and are not cooling for that model. A key whose cap is used up is skipped until its window resets.

1. **Priority levels.** Every key has a `priority` (0–1000, default 100). All keys of the lowest number are tried before any key of the next, so a level is a fallback tier: free keys at `10`, paid keys at `50`.
2. **The routing strategy inside a level** (see below).
3. Keys that already sent their learned requests-per-minute go last, whatever the strategy.

Selection only reads state; failover changes it.

### Routing strategies

Set `routing_strategy` for the whole gateway, and `model_routing_strategies` to override it for one model (dashboard: Configuration). Groups carry their own.

| Strategy | Inside one priority level |
| :--- | :--- |
| `priority` (default) | The historical order: capped keys with the most requests left first, then uncapped keys by key id. Fills one key before using the next. After a failed attempt, the same provider's other keys come first. |
| `round_robin` | Each request starts on the next key, so every key takes its turn. Retries inside one request continue down the list; they do not skip keys. Counted per gateway instance. |
| `least_used` | The key that sent the fewest requests in the last minute first. |
| `weighted` | A random order where a key comes first with a chance proportional to its `weight` (1–100, default 1). |

Set `priority` and `weight` when adding or editing a key (dashboard, or `POST`/`PATCH /v1/operator/pool/keys` with `"priority": 10, "weight": 3`).

### A failing key backs off

The first transient failure of a key/model (5xx, timeout, 429) rests it for the provider's retry hint, else `cooldown_seconds`. A 5xx that carries a retry hint (a busy provider) always rests for that hint and does not grow. Each further failure in a row doubles the rest (60 s, 2 min, 4 min, ...) up to `failure_backoff_max_seconds` (default 5 min), so a key that keeps failing is tried less and less often instead of every minute. Its first success, a passing **Test**, **Clear pause** or **Resume** resets the count. The dashboard shows the count as `failure_streak` on the key.

A connection failure (DNS, connection refused) on a hosted provider is most likely the gateway's own network, so nothing is paused. On a key with its own `base_url`, that server is down: after `PALIMPSEST_CONNECT_FAILURE_THRESHOLD` failures in a row the whole key rests with the same back-off, and the circuit breaker counts it for that server only, not for every key of the provider.

Keys the gateway suspended after a 401/403 are re-tested every `auto_resume_interval_seconds` and resumed (audited as `pool_key.auto_resume`) when the provider accepts them again.

### Recommended setups

**All keys paid.** Add them with no `daily_cap`, or with a safety cap. Enter prices under **Costs** and set a monthly budget; turn on **Alerts** (pool capacity, error rate, key problems). Failover covers transient rate limits and outages.

**Free-tier keys.** Give every key a `daily_cap` at or below the allowance its provider publishes today, and set `reset_period_hours` and `reset_at` to match the provider's window. Requests then spread over the keys with the most room left, and a key stops being used when its cap is spent.

**Free first, paid as backstop.** Cap the free keys, leave the paid keys uncapped, and list the same model string on both. Free capacity is drained first.

```bash
# free key, capped
curl -X POST http://localhost:8000/v1/operator/pool/keys \
  -H "Authorization: Bearer $OPERATOR_KEY" -H "Content-Type: application/json" \
  -d '{"provider":"google","models":["gemini-2.5-flash"],"key":"...","label":"free","daily_cap":200,"reset_period_hours":24}'

# paid key, same model string, no cap
curl -X POST http://localhost:8000/v1/operator/pool/keys \
  -H "Authorization: Bearer $OPERATOR_KEY" -H "Content-Type: application/json" \
  -d '{"provider":"google","models":["gemini-2.5-flash"],"key":"...","label":"paid"}'
```

The numbers above are examples, not a statement of any provider's allowance.

### Limits of the approach

- Failover needs the **same model string** on the next key. Different model names are different models.
- Caps are what you enter. The gateway does not read a provider's allowance, except the OpenRouter view in the dashboard.
- Only `daily_cap` is enforced. `token_cap` is shown on the dashboard as an indicator and never blocks a key. Tokens from streams whose provider reports none are not counted.
- Requests made with the same key outside the gateway are not counted. The provider's own refusal still marks the key and fails over.
- There are no per-user tiers. All accounts share `PALIMPSEST_USER_DAILY_CAP`; you can override one account until the next UTC midnight. Any account can use any served model.
- With no capacity left, clients get `429 pool_exhausted` with `Retry-After`. The gateway answers it before taking the session lock or charging the user's daily cap.

### Using it responsibly

- Add keys you are entitled to use, for the purpose their terms allow.
- Do not open extra accounts or projects only to gather more free allowance. Providers generally forbid it.
- Check each provider's rules on sharing or reselling access before others use your gateway.
- Free tiers may be logged or used to improve the provider's products. Read the terms before sending private data through them.
- Keep `PALIMPSEST_ALLOW_SIGNUP=false` and set a user daily cap on any gateway others can reach.

## Failover and context reconstruction

When a provider attempt fails, the gateway classifies the error and retries on the next viable candidate, up to `RETRY_BUDGET` retries after the first attempt.

| Provider error | Gateway behaviour |
| :--- | :--- |
| Brief rate limit (429) | The **model** rests on that key for the provider's retry hint (or `COOLDOWN_SECONDS`); the key keeps serving its other models. Try the next candidate. |
| Quota exhausted / payment required (402, or a 429/403/400 saying the quota or credits are spent) | The key enters `exhausted` until the provider's reset time; try the next candidate. |
| Transient server error (5xx, timeout) | The model rests on that key; try the next candidate. |
| Model not available on the key (404, or a model-scoped 403) | The model is paused for 24 hours on that key; the key stays active. A 404 pauses it on every key of that provider. Try the next candidate. |
| Gateway cannot reach the provider (DNS, connection refused) | Nothing is paused, because the key and model are not at fault; try the next candidate. |
| Provider refuses the key (401 / 403) | Key is **suspended** (`last_modified_by: gateway:auth_rejected`); try the next candidate. Resume it from the dashboard once fixed. |
| Bad request or other client error | **Not retryable.** Returned to the client — retrying cannot help. |

Selection prefers a candidate that has remaining quota, so a nearly-exhausted key is used last rather than first. Every pause records its [reason](#why-a-key-or-model-is-paused), which the dashboard shows with the return time.

### Failover context

A replacement provider has no idea what the previous one was talking about. The gateway hands it the recent conversation, taken from server-side session history:

- The client's leading `system` / `developer` messages come first, exactly once.
- The most recent `VERBATIM_TURNS_N` stored exchanges are passed through verbatim, oldest first.
- The client's current turn is appended last: its last user message and everything after it, so an in-progress tool call and its result are kept.
- Nothing else is sent. Turns older than the window are not forwarded, and no summary of them is synthesized.

So the payload is bounded by the window rather than by the conversation length, and the client never has to resend history. When the session has no stored history (or it cannot be read), the replacement provider gets the same messages the first attempt got, so a client that sends its own history keeps it. A request with `"use_history": false` is always retried with exactly the messages it sent.

To give a replacement provider more context, raise `PALIMPSEST_VERBATIM_TURNS_N` (runtime-tunable). The trade-off is a larger payload on every failover.

## Provider protection

Two guards run before every upstream call. Neither spends a retry: a skipped provider just means the next suitable key is tried, and when nothing is left the usual `503 pool_exhausted` applies.

**Circuit breaker.** Provider-wide trouble (a 5xx, a timeout, an unreachable endpoint) is counted per provider, or per server for keys that bring their own `base_url`. When `PALIMPSEST_BREAKER_FAIL_THRESHOLD` of them land within `PALIMPSEST_BREAKER_WINDOW_SECONDS`, the provider opens and every request skips it for `PALIMPSEST_BREAKER_OPEN_SECONDS`. Then it is half open: exactly one request is let through, and its result closes the breaker or opens it again. A refusal tied to one key (401, 403, 429) is a key problem and never counts. State is kept in Redis, so every gateway process sees the same breaker. If Redis cannot be read, the breaker fails open (the call goes through) and writes a `breaker_fail_open` audit entry, so the outage stays visible.

**Concurrency gate.** At most `PALIMPSEST_PROVIDER_MAX_CONCURRENT` attempts are in flight per provider across the whole gateway. An attempt over the cap skips that provider instead of waiting. A slot is held for the attempt and the wait for the first byte, not for a whole stream, and a slot leaked by a crashed request expires by itself after twice the provider timeout.

Look at both through `GET /ops/overview` (per provider: key counts by state, `inflight`, `cap`, `breaker` state; plus pool, live sessions and the recent request mix) and `GET /metrics` (Prometheus text: `pgw_requests_total`, `pgw_provider_inflight`, `pgw_pool_keys`, `pgw_sessions_inflight`). Both need an operator bearer token, and a section of the overview is `null` when its source is down rather than failing the call. `GET /operator/v1/usage/recent` lists recent requests and filters by `outcome`, `provider`, `account_id` and `since` (ISO 8601).

## Accounts and API keys

```bash
curl -X POST http://localhost:8000/v1/accounts
```

The response contains the account id and its API key. **The key is shown once.** Store it immediately; it cannot be retrieved afterwards, only rotated — issue a new key and revoke the old one.

Issue additional keys per account, or from the operator realm under `/operator/v1/accounts/{account_id}/keys`. Disabling an account blocks its keys immediately without deleting its session history.

`POST /operator/v1/accounts/{account_id}/daily-cap` with `{"daily_cap": 500}` overrides one account's cap until the next UTC midnight, after which it returns to `PALIMPSEST_USER_DAILY_CAP`. It is refused with `409 pool_low_water` while the pool is at or below its low-water mark.

A request the provider never served — no capacity, every attempt failed, unknown session, session busy — does not count against the user's daily cap. A request the provider rejected as malformed (`400`) does.

### Sessions

Users list their own sessions with `GET /v1/sessions` and delete one, with its whole history, with `DELETE /v1/sessions/{session_id}`. A deleted session ID returns `404` on its next use.

A client that resends the whole conversation every turn (most OpenAI SDK clients) can still send `X-Session-ID`: the gateway detects the earlier turns in the request, does not prepend its stored copy, and stores only the new turn.

## Errors

All errors use the OpenAI envelope. Branch on `code`; treat `message` as human-facing prose that may change.

### Authentication and authorization

| Code | Status | Meaning |
| :--- | :--- | :--- |
| `missing_api_key` | 401 | No `Authorization` header supplied. |
| `invalid_api_key` | 401 | Malformed header, or the key is unknown, revoked or disabled. |
| `auth_failed` | 401 | Credential lookup failed. |
| `forbidden` | 403 | Key is valid but not permitted to reach this resource. |
| `operator_access_denied` | 403 | A non-operator key attempted an operator route. |

### Request and resource errors

| Code | Status | Meaning |
| :--- | :--- | :--- |
| `invalid_request` | 422 | Body failed validation. `param` names the offending field. |
| `not_tunable` | 422 | A known-but-not-runtime-tunable setting was sent to `PATCH /operator/v1/config`. |
| `duplicate_key` | 409 | A pool key with the same material already exists. |
| `last_operator_key` | 409 | Refusing to revoke the only active operator key. |
| `pool_low_water` | 409 | A per-account cap override was refused because the pool is at or below its low-water mark. |
| `key_not_found` | 404 | No such pool key or operator key. |
| `account_not_found` | 404 | No such user account. |
| `session_not_found` | 404 | The session id does not belong to this account. |
| `session_busy` | 423 | Could not acquire the session turn lock within the wait budget. |

### Capacity and dependency errors

| Code | Status | Meaning |
| :--- | :--- | :--- |
| `pool_exhausted` | 429 | No key had routable capacity. Wait for `Retry-After`, then retry. |
| `budget_exhausted` | 429 | The retry budget ran out and every key tried was rate-limited or out of quota. The message says how many keys were tried. Wait for `Retry-After`. |
| `budget_exhausted` | 503 | The retry budget ran out on other failures (outages, timeouts). |
| `provider_unavailable` | 503 | The provider call failed non-fatally and could not be recovered. |
| `service_unavailable` | 503 | Redis was unreachable at the admission gate. |
| `pool_unavailable` | 503 | The pool store was unreachable. |

### Server errors

| Code | Status | Meaning |
| :--- | :--- | :--- |
| `store_not_initialized` | 500 | The store was not ready when the request arrived. |
| `internal_error` | 500 | Unhandled fault. Details are logged, never returned. |
| `account_creation_failed`, `key_creation_failed`, `revoke_key_failed`, `list_keys_failed` | 5xx | The corresponding store operation failed. |

### Response headers

| Header | On | Meaning |
| :--- | :--- | :--- |
| `X-Request-ID` | every response | Correlates the response with the request log and settlement record. |
| `X-Session-ID` | chat responses | The session the turn was bound to. |
| `X-Palimpsest-Retry-Count` | failover and exhaustion errors | How many candidates were attempted. |
| `X-Palimpsest-Next-Reset` | `pool_exhausted`, `budget_exhausted` | When the next key is expected to recover. |
| `Retry-After` | `429` responses | Seconds to wait before retrying: until a key recovers, or until the user's daily cap resets. |

These carry retry counts and reset times only — never provider names, key hints or key ids.

## Operator dashboard

A bundled web UI for operators. The gateway serves it itself, so there is nothing extra to install or run.

### Opening it

1. Start the stack (`docker compose up -d`, or `uvicorn app.main:app --port 8000`).
2. Browse to **http://localhost:8000/dashboard/** (keep the trailing slash). If you changed `PALIMPSEST_PORT`, use that port.
3. Sign in with an **operator key** (`pgw_opk_...`). A user key is rejected. Get the generated operator key with:

   ```bash
   docker compose exec app cat /app/.secrets/operator_key
   ```

The key is kept in `sessionStorage` for that tab only. **Sign out** (top right) clears it, and closing the tab does too.

### Sections

| Section | What it does | API it uses |
|---|---|---|
| **Overview** | Headline numbers for a period against the previous one: requests, errors, tokens, active users, pool state, derived cost, firing alerts. | `/operator/v1/overview` |
| **Keys** | Every provider key on one table: provider, models, status (why a key or model is paused and a live countdown to when it is back), priority, weight, requests and tokens this period against their caps, the provider's own rate-limit headroom, and when the counters renew. Filter, sort, group, add, suspend, resume, test or remove. Tabs: *Paused models* (with *Clear pause*), *Failover events*, and *Groups* (create, edit, reorder and delete key groups, with the `group:<name>` model string to copy). A strip shows whether the master models, model sharing and the routing strategy are on. Click a key for its drawer (below). The old `#/pool-keys` and `#/utilization-failover` addresses open this page. | `/v1/operator/pool/keys`, `/v1/operator/pool/utilization`, `/v1/operator/pool/failover-events`, `/v1/operator/pool/groups` |
| **Users** | List and manage accounts: disable, enable, delete. Click a user for their drawer (below). | `/operator/v1/accounts` |
| **Usage** | Tokens by account, provider and model. | `/operator/v1/usage` |
| **Sessions** | A user's sessions, metadata only. | `/operator/v1/accounts/{id}/sessions` |
| **Requests** | Recent requests, metadata only. | `/operator/v1/requests` |
| **Performance** | Latency percentiles, error classes, per-key history, traffic by hour. | `/operator/v1/stats`, `/operator/v1/stats/hourly` |
| **Costs** | Spend by day, model and user from the prices you enter; month to date, projection, budget. | `/operator/v1/costs`, `/operator/v1/pricing` |
| **Alerts** | Alerts firing now, thresholds and the webhook. | `/operator/v1/alerts*` |
| **Audit & Export** | Operator actions, and CSV export of usage, requests and audit. | `/operator/v1/audit`, `/operator/v1/export/*` |
| **System** | Version, uptime, Redis health and memory, retention settings. | `/operator/v1/system` |
| **Configuration** | Edit runtime-tunable settings, including the master model and the per-provider master models, chosen from dropdowns of the models your keys serve, and *Key routing*: the routing strategy, per-model strategy overrides, the longest failure backoff and auto-resume of suspended keys. Credentials and the master key are deliberately not editable. | `/operator/v1/config` |

Everything the dashboard does is also available through the Operator API, so it can be scripted with curl.

### Key and user drawers

A key or a user named anywhere (Keys, Live Flow, Requests, failover events, Performance, Audit) is a link: it opens a side drawer over the page you are on, so you can look and act without losing your place. **Escape** or the close button shuts it. On the Keys and Users pages the address follows it (`#/keys/<id>`, `#/users/<id>`), so the link can be shared.

- **Key drawer**: *Status* (state and why, a ticking countdown to when it is back, consecutive failures per model, paused models with *Clear*, usage against its caps, renewal, provider limits, the groups it belongs to and the `key:<id>/<model>` strings that pin it), *Settings* (the full edit form, including priority and weight), *Errors* (its failover events and recent calls where it failed) and *Performance* (its reliability and daily requests). *Provider limits* only reads what the provider reports; *Sync now* in that dialog is the explicit step that copies the provider's cap and used count onto the key.
- **User drawer**: status, 30-day numbers, today's cap and an override for today, models used, API keys, sessions and recent requests; enable, disable or delete.

### Staying current

Pages refresh themselves; the *Refresh* button is only for "now". Every few seconds the dashboard asks the gateway what operators changed (`GET /operator/v1/changes`, fed by the audit log), and a page that shows what changed reloads at once, whether the change came from another operator or another tab. Changes the gateway makes by itself, such as a key cooling down, are picked up by a slow timer (15 s on Keys, Overview, Alerts, Sessions and Requests). The line under a page title says when it was last updated. Nothing refreshes while a dialog is open, while a form has unsaved edits (*auto-refresh paused while you edit*), or while the tab is hidden; filters, paging, folded groups and the scroll position are kept. Countdowns tick every second.

### If it does not load

- **404** at `/dashboard/`: the bundle is missing from the image. See [Troubleshooting](#troubleshooting).
- **Sign-in fails**: you used a user key. Use the operator key.
- **Connection refused from another machine**: the gateway binds `127.0.0.1` by default. Set `PALIMPSEST_BIND=0.0.0.0` behind a proxy; there is no built-in TLS.

## Costs, alerts and audit

### Costs

Prices are per 1M tokens, in one currency you choose. **Nothing is bundled**: a model with no price adds nothing to the totals, and the dashboard reports how many tokens went unpriced. A price matches a model exactly, or by the longest configured prefix (so a dated variant uses the base model's price). An optional monthly budget drives the month-to-date, projection and budget-used figures.

```bash
curl -X PUT http://localhost:8000/operator/v1/pricing \
  -H "Authorization: Bearer $OPERATOR_KEY" -H "Content-Type: application/json" \
  -d '{"currency":"USD","prices":{"gpt-4o-mini":{"input":0.15,"output":0.60}},"monthly_budget":50}'
```

The prices above are placeholders; enter the ones from your own provider invoices. Cost is an estimate from provider-reported token counts. It is not a bill.

A free-tier key still shows a cost if you price its model. Leave free models unpriced if you want the totals to reflect money you actually spend.

### Alerts

Rules are evaluated on demand (the dashboard bell) and every 60 seconds for webhook delivery. A firing alert is sent once an hour.

| Rule | Default | Fires when |
| :--- | :--- | :--- |
| `key_problems` | on | A key is suspended or exhausted, or no key is active. |
| `pool_remaining_pct` | 20 | Capped pool capacity left falls to this percentage. |
| `error_rate_pct` | 25 | The error rate this hour reaches it, with at least `error_rate_min_requests` (20) requests. |
| `user_cap_pct` | 90 | A user has used this share of the daily cap. Needs `PALIMPSEST_USER_DAILY_CAP`. |
| `webhook_url` | none | An `http(s)` URL receiving a JSON POST with the alerts and a `text` summary. |

Use `POST /operator/v1/alerts/test` to check the webhook. The webhook receives alert text only: ids, counts and key labels, never key material.

### Audit trail

Operator actions (pool key changes, account actions, config, pricing, alert rules) are recorded with the operator id, action, target and time. The newest 5000 records are kept. Writing the audit record is best-effort: if it fails, the action still completes and the failure is logged. Key material is never recorded.

### Exports and metrics

`/operator/v1/export/usage.csv`, `requests.csv` and `audit.csv` return CSV. Cells that start like a spreadsheet formula are prefixed to neutralise them. `GET /operator/v1/metrics` returns Prometheus text; authenticate the scraper with an operator bearer token.

## Observability

One structured JSON record per request is written to the `palimpsest.requests` logger:

```json
{"timestamp": "2026-09-04T20:00:00Z", "request_id": "...", "account_id": "...", "session_id": "...", "model": "gpt-4o-mini", "status_code": 200, "latency_ms": 850, "outcome": "success", "chain": ["key_id_1"], "attempts": 1, "n": 4}
```

- `chain` is the ordered list of key ids actually attempted — the most useful field when debugging failover.
- `outcome` distinguishes `success` from rejection and error classes.
- `n` is the verbatim turn count used in the context.

Prompts are excluded unless `REQUEST_LOG_PROMPTS=true`. Stored history is never logged either way.

For pool-level visibility use `GET /v1/operator/pool/utilization` and `GET /v1/operator/pool/failover-events`, or the dashboard.

## Operations

### Health

`GET /healthz` returns `{"status":"ok"}` once the app is serving. In Compose this backs the container healthcheck. `GET /readyz` additionally pings Redis: it returns `503` while Redis is unreachable or still loading, so a proxy can stop routing traffic without the container being restarted. `GET /` lists the mounted endpoints.

### Backup and restore

All durable state lives in Redis. The `redis_data` volume holds it. Back the volume up with `docker compose stop app redis` then copy the volume. Restoring requires the **same** `PALIMPSEST_GATE_MASTER_KEY` — credentials restored under a different key cannot be decrypted.

### Rotating the master key

There is no supported rotation path. Decrypt with the old key, re-encrypt with the new one, and swap atomically. Plan for this before you need it; the safe answer is to keep the key in a secret manager with its own rotation story.

### Scaling

The gateway is stateless apart from Redis, so instances scale horizontally. Session locks are held in Redis, so two instances can serve the same session without corrupting history. Admission and settlement run through Redis-side Lua scripts, so quota accounting stays correct across instances. A runtime config change made through one instance reaches the others within `PALIMPSEST_CONFIG_REFRESH_SECONDS` (default 5).

### Upgrading

`docker compose pull && docker compose up -d`. If you build from source, use `docker compose up -d --build`, then hard-refresh the dashboard so the browser loads the new page.

The running version is shown in the dashboard's **System** section and in `GET /operator/v1/system`. Read [CHANGELOG.md](../CHANGELOG.md) before upgrading: it lists what each release adds, changes and fixes.

## Troubleshooting

**Chat requests fail but the dashboard works** — expected without a provider key. Set `PALIMPSEST_PROVIDER_API_KEY`, or add a pool key through the Operator API. Everything else works without one.

**You cannot sign in to the dashboard** — you need an operator key, not a user key. The generated one is at `docker compose exec app cat /app/.secrets/operator_key`; create your own under Accounts.

**Throttled on the dashboard** — requests refused for lack of capacity (`pool_exhausted`, a rate-limited `budget_exhausted`, or a user cap) are counted as *throttled*, not as errors, and leave the error and success rates alone. A client that retries before its `Retry-After` is counted once; its further tries only add to *repeats* (Performance section).

**Every request returns `pool_exhausted`** — no usable key. Check `GET /v1/operator/pool/utilization`. Keys sitting in `cooldown` or `exhausted` are skipped; resume them or add keys. If a master model is set, make sure some key still serves it.

**Requests are answered by a different model than the client asked for** — a master model is on. See the ON/OFF strip on *Utilization & Failover*, or `GET /operator/v1/config` (`master_model`, `provider_master_models`).

**A key's counter disagrees with the provider** — the gateway counts only its own requests. For OpenRouter keys run the [limit sync](#syncing-a-keys-limits-with-openrouter).

**Every request returns `service_unavailable`** — Redis is unreachable. This fails closed by design: the gateway refuses to serve a request it cannot meter.

**`session_busy` under normal load** — concurrent turns on one session. Raise `SESSION_LOCK_WAIT_MS`, or spread load across session ids.

**Failover produces a thin context** — expected behaviour. The replacement provider receives only the last `VERBATIM_TURNS_N` exchanges plus the current turn; turns older than the window are not carried over. Raise `PALIMPSEST_VERBATIM_TURNS_N` if you need a wider window.

**Credentials will not decrypt after a restart** — the master key changed. Restore the previous `PALIMPSEST_GATE_MASTER_KEY`; without it, re-add every pool key.

**Dashboard is a 404** — the static bundle is missing from the image, which logs `dashboard bundle missing` and disables `/dashboard` rather than failing the API. Build the image with `app/` present.
