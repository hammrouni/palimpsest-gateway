# API reference

For setup see the [README](../README.md); for behaviour and settings see the [User Guide](USER_GUIDE.md). The interactive reference of a running gateway is at `/docs`.

Errors always use the OpenAI envelope: `{"error": {"type", "message", "param", "code"}}`.

## User realm - authenticate with a user API key

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/v1/accounts` | `POST` | Create an account; the API key is returned once and never again. Open to anyone unless `PALIMPSEST_ALLOW_SIGNUP=false`, which requires an operator key. |
| `/v1/accounts/{account_id}/keys` | `GET`, `POST` | List or issue API keys for the account. |
| `/v1/accounts/{account_id}/keys/{key_id}` | `DELETE` | Revoke an API key. |
| `/v1/chat/completions` | `POST` | OpenAI-compatible chat completions, streaming and non-streaming. |
| `/v1/models`, `/v1/models/{model_id}` | `GET` | Models the pool currently serves. |
| `/v1/sessions` | `GET` | List your live sessions, most recently active first (metadata only). |
| `/v1/sessions/{session_id}` | `DELETE` | Delete one of your sessions and its stored history, permanently. |

Get started with a request:

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $USER_API_KEY" \
  -H "Content-Type: application/json" \
  -H "X-Session-ID: my-session" \
  -d '{"model":"gpt-4o-mini","messages":[{"role":"user","content":"Hello"}]}'
```

Besides a model name, `model` may be `palimpsest/supermode`, `<provider>/<model>` (one provider's keys), `group:<name>` (an operator-defined key group) or `key:<key id or label>/<model>` (exactly one key). See the [User Guide](USER_GUIDE.md#key-groups-and-pinning-one-key).

Send `X-Session-ID` on every request in a conversation. Omit it and the gateway issues and returns a fresh one, starting a new session. Concurrent turns on the same session are serialized; a turn that cannot get the lock within the wait budget is rejected with `423 session_busy`.

A streamed reply has a total time limit (`PALIMPSEST_STREAM_MAX_SECONDS`, default 600 s from the request's arrival). Past it the stream ends with one SSE error event whose `code` is `stream_deadline_exceeded`, and no `[DONE]`; a provider failure mid-stream ends the same way with `provider_stream_interrupted`.

## Operator realm - authenticate with an operator key

> The operator API is served under **two** prefixes. Both are current and both are documented here: `/v1/operator/*` for the pool, and `/operator/v1/*` for operator keys, accounts and configuration.

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/v1/operator/pool/keys` | `GET`, `POST` | List pool keys, or add one. Raw key material is never returned. |
| `/v1/operator/pool/models` | `GET` | Every model name clients can call (models, `group:<name>`, supermode) with providers, active key counts and status. Feeds the dashboard **Models** page. |
| `/v1/operator/pool/keys/{key_id}` | `GET`, `PATCH`, `DELETE` | Inspect, edit or remove a single pool key. |
| `/v1/operator/pool/keys/{key_id}/suspend` | `POST` | Suspend a key from selection. |
| `/v1/operator/pool/keys/{key_id}/resume` | `POST` | Return a suspended key to selection. |
| `/v1/operator/pool/keys/{key_id}/test` | `POST` | Send one tiny request through a key and report whether it answered (`verdict`, latency, reply). Changes no state and counts no usage. |
| `/v1/operator/pool/keys/{key_id}/test-models` | `POST` | Test every model of a key (up to 30, three at a time) and list which ones answer, to find the models the account can really use. |
| `/v1/operator/pool/keys/{key_id}/provider-limits` | `GET` | The provider's rate-limit view of a key. |
| `/v1/operator/pool/keys/{key_id}/sync-limits` | `POST` | Check one OpenRouter key against OpenRouter and correct its local cap and used count. `?apply=false` only reports. |
| `/v1/operator/pool/sync-limits` | `POST` | The same check for every OpenRouter key. |
| `/v1/operator/pool/keys/{key_id}/reveal` | `POST` | The decrypted provider key (`{"key_id", "key"}`). Only with `PALIMPSEST_ALLOW_KEY_REVEAL=true`, otherwise `409 key_reveal_disabled`. Audited, `no-store`. |
| `/v1/operator/pool/export-keys` | `POST` | Every provider key, decrypted, with its settings, as a JSON download. Same switch, audit and caching rules as `reveal`. |
| `/v1/operator/pool/groups` | `GET` | List key groups: `name`, the client `model` (`group:<name>`), `strategy`, `members` (`key_id`, `model`, `missing`). |
| `/v1/operator/pool/groups/{name}` | `GET`, `PUT`, `DELETE` | Inspect, create/replace (`{"description", "strategy", "members": [{"key_id", "model"}]}`) or delete a key group. |
| `/v1/operator/pool/keys/{key_id}/available-models` | `GET` | Models the key's provider offers. |
| `/v1/operator/pool/available-models` | `POST` | Models a provider offers, for a key not yet in the pool. |
| `/v1/operator/pool/utilization` | `GET` | Per-key spend, remaining quota, provider-reported rate-limit headroom, and per-model pauses. |
| `/v1/operator/pool/unavailable-models` | `GET` | Models paused on at least one key, merged across keys, with provider, count and time remaining. |
| `/v1/operator/pool/unavailable-models/clear` | `POST` | Lift a paused model on every key (`{"model": "..."}`), one provider's keys (`provider`) or one key (`key_id`). Audited. |
| `/v1/operator/pool/failover-events` | `GET` | Recent failover history, newest first, bounded by `FAILOVER_EVENT_LOG_SIZE` and `FAILOVER_EVENT_RETENTION_HOURS`. |
| `/operator/v1/keys` | `GET`, `POST` | List or create operator keys. |
| `/operator/v1/keys/{key_id}` | `DELETE` | Revoke an operator key. The last active one cannot be revoked. |
| `/operator/v1/accounts` | `GET` | List user accounts. |
| `/operator/v1/accounts/{account_id}` | `DELETE` | Delete an account with its keys, sessions and quota counters. |
| `/operator/v1/accounts/{account_id}/keys` | `GET` | List a user account's keys. |
| `/operator/v1/accounts/{account_id}/sessions` | `GET` | List a user account's sessions (metadata only). |
| `/operator/v1/accounts/{account_id}/disable` | `POST` | Disable a user account. |
| `/operator/v1/accounts/{account_id}/enable` | `POST` | Re-enable a user account. |
| `/operator/v1/accounts/{account_id}/daily-cap` | `POST` | Override one account's request cap until the next UTC midnight. Refused with `409 pool_low_water` while the pool is at its low-water mark. |
| `/operator/v1/config` | `GET`, `PATCH` | Read and change runtime-tunable settings, including `routing_strategy` (`priority`, `round_robin`, `least_used`, `weighted`), per-model `model_routing_strategies`, `failure_backoff_max_seconds` and `auto_resume_*`. |
| `/operator/v1/usage` | `GET` | Token usage by account, provider and model. |
| `/operator/v1/requests` | `GET` | Recent requests (metadata only). |
| `/operator/v1/overview` | `GET` | Headline numbers for a period against the one before it. |
| `/operator/v1/stats`, `/operator/v1/stats/hourly` | `GET` | Latency percentiles, error classes, per-key history, traffic per hour. |
| `/operator/v1/accounts/{account_id}/stats` | `GET` | One user: trend, models, recent requests, cap use. |
| `/operator/v1/pricing` | `GET`, `PUT` | The price table and optional monthly budget you enter. |
| `/operator/v1/costs` | `GET` | Spend by day, model and user, month to date and projection. |
| `/operator/v1/alerts` | `GET` | Alerts firing now. |
| `/operator/v1/alerts/rules` | `GET`, `PUT` | Alert thresholds and the optional webhook URL. |
| `/operator/v1/alerts/test` | `POST` | Send one test message to the webhook. |
| `/operator/v1/audit` | `GET` | Operator actions, newest first. |
| `/operator/v1/export/usage.csv`, `requests.csv`, `audit.csv` | `GET` | CSV exports. |
| `/operator/v1/supermode` | `GET` | Supermode settings, statistics for 1 to 90 days, recent supermode requests and the request limits learned for keys. |
| `/operator/v1/supermode/ranking` | `GET` | The ranking supermode would use now for a request of a given size (`tokens`, `vision`, `tools`), with the reason each dropped model was left out. |
| `/operator/v1/supermode/score` | `PUT`, `DELETE` | Set (`{"model", "quality"}`, 0 to 100) or drop a model's starting score. Applies on the next request; audited. |
| `/operator/v1/changes` | `GET` | Change feed the dashboard polls to refresh a page only when its data moved. Cheap; metadata only. |
| `/operator/v1/usage/recent` | `GET` | Recent requests filtered by `outcome`, `provider`, `account_id` and `since`. |
| `/ops/overview` | `GET` | Pool, per-provider key states, in-flight count and breaker state, live sessions and the recent request mix. A section is `null` when its source is down. |
| `/metrics` | `GET` | Prometheus text: `pgw_requests_total`, `pgw_provider_inflight`, `pgw_pool_keys`, `pgw_sessions_inflight` (refreshed at most every 30 s), `pgw_usage_records_dropped_total`. Scrape with an operator bearer token. |
| `/operator/v1/live` | `GET` | Live request steps after a cursor, for the Live Flow page. Recorded only while a page is polling; metadata only. |
| `/operator/v1/calls` | `GET` | The newest finished requests, each with every key and model it tried. |
| `/operator/v1/system` | `GET` | Process and Redis health and retention. |
| `/operator/v1/metrics` | `GET` | Prometheus text format; scrape with an operator bearer token. |

`GET /healthz`, `GET /readyz` and `GET /` are unauthenticated.
