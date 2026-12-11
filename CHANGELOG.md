# Changelog

All notable changes to Palimpsest Gateway are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/): a new feature raises the minor
number, a fix raises the patch number, a breaking change raises the major one.

The version lives in three places that must agree: `pyproject.toml`,
`app/__init__.py` and the top entry below. `tests/test_version.py` fails if they
drift. The running version is shown in the dashboard's **System** section and in
`GET /operator/v1/system`.

## [Unreleased]

## [1.5.0] - 2026-12-11

### Added
- **Key routing strategies.** Keys that serve the same model can now share traffic by
  `priority` (the default, same behaviour as before), `round_robin`, `least_used` or
  `weighted`. Set `PALIMPSEST_ROUTING_STRATEGY` globally and `model_routing_strategies`
  per model name; both are runtime-tunable from the dashboard. Each key carries a
  **priority** (fallback level) and a **weight**.
- **Key groups and key pins.** `group:<name>` sends a request only to the keys in that
  group and fails over inside it; `key:<id-or-label>/<model>` pins a request to one key.
  Groups are managed from the dashboard and listed in `GET /v1/models`.
- **Failure backoff.** A key/model that keeps failing rests `cooldown x 2^(failures-1)`
  up to `PALIMPSEST_FAILURE_BACKOFF_MAX_SECONDS` (default 300) instead of returning after
  every cooldown; the streak resets on a success, a clear or a resume. A 5xx carrying
  Retry-After always rests for the provider's hint. `failure_streak` is returned by
  `GET` of a single pool key.
- Self-hosted keys (own `base_url`) that cannot be reached are paused after
  `PALIMPSEST_CONNECT_FAILURE_THRESHOLD` (default 2) consecutive connect failures, and
  the circuit breaker is scoped per server for them.
- Keys the gateway suspended after a 401/403 are re-tested in the background and resumed
  when the provider accepts them (`PALIMPSEST_AUTO_RESUME_SUSPENDED`, default on;
  `PALIMPSEST_AUTO_RESUME_INTERVAL_SECONDS`, default 300).
- `PALIMPSEST_STREAM_FIRST_CHUNK_TIMEOUT` (default 30 s, 0 = off): a stream whose provider
  sends nothing in that time fails over to the next key; a stream that has started is
  never cut. `PALIMPSEST_STREAM_MAX_SECONDS` (default 600) cuts a reply still running
  past the limit with one SSE error event.
- `PALIMPSEST_AUTH_CACHE_SECONDS` (default 0 = off): remember an API-key lookup in
  process to save a Redis round trip. With it on, a revoked key keeps working on other
  gateway instances for up to that long.
- Redis tuning: `PALIMPSEST_REDIS_MAX_CONNECTIONS`, `..._POOL_TIMEOUT`, `..._SOCKET_TIMEOUT`,
  `..._SOCKET_CONNECT_TIMEOUT`, `..._HEALTH_CHECK_INTERVAL`, and
  `PALIMPSEST_USAGE_MAX_PENDING` (background writes in flight; past it a record is
  dropped and counted in `pgw_usage_records_dropped_total`).
- **Key reveal and export.** With `PALIMPSEST_ALLOW_KEY_REVEAL=true` (environment only,
  default off) an operator can copy one provider key or download every key with its
  settings. Each reveal and export is audited, responses are `no-store`, and key
  material never reaches a log line or an audit record.
- Dashboard **Models** page and `GET /v1/operator/pool/models`: every model name clients
  can call, with providers, active keys, status and provider-pinned names. Metadata
  only, never key material.
- Dashboard change feed (`GET /operator/v1/changes`) drives per-page auto-refresh that
  pauses for open dialogs, unsaved forms and hidden tabs. The Supermode page refreshes
  too, held while the operator is typing.
- Pool Keys and Utilization are merged into one **Keys** page with key and user drawers,
  deep links, a groups editor and the routing settings.
- A paused model can be cleared on one key only (`key_id` on the clear-pause API).
- Request records name the serving key; the Requests page and its CSV export link to it.

### Changed
- `PALIMPSEST_FAILURE_BACKOFF_MAX_SECONDS` defaults to 300 (a 1 h cap kept every key of a
  shared free endpoint parked long after it recovered).
- `PALIMPSEST_REQUEST_LOG_TTL_HOURS` defaults to 1 (was 24) and `0` skips the write. It
  keeps the per-request `pgw:ops:request:<id>` record for troubleshooting only; no
  dashboard page reads it, and the dashboard now labels it that way. The key counter
  still settles.
- Session lock retries start after `PALIMPSEST_SESSION_LOCK_POLL_MS` (default 50, was 100)
  and double up to 1 s with jitter; the lock is taken in one Redis round trip.
- Text fields, number fields and drop-downs share one style across the dashboard.

### Fixed
- The provider stream is closed when the client disconnects.
- Fewer Redis round trips on the auth, session, persist, adapter and settle paths; the
  call-history prune is atomic; a failed alert webhook is retried; 503 and status are
  recorded correctly.
- Dashboard: duplicate Live polls and timers, out-of-order responses, stale rows after
  editing a shared model, and a Limits view that wrote on open.

## [1.4.0] - 2026-11-30

### Added
- **Provider pinning.** A model name alone is not unique: two providers can serve the
  same one, each with its own limits, tool support and health. A client can now send
  `<provider>/<model>` (for example `groq/openai/gpt-oss-120b`) to use only that
  provider's keys; the bare name still spreads over every provider that serves it, and
  a name served as-is always beats a prefix reading. Responses show the real model name,
  without the prefix. What the gateway learns and what supermode ranks is kept per
  provider when several serve a name, and under the bare name when only one does.
- `PALIMPSEST_LIST_PROVIDER_MODELS` (default `false`): when on, `GET /v1/models` also
  lists `<provider>/<model>` for every model that two or more providers serve.
- Session history is stored deflated (about 6x smaller); older plain-JSON entries are
  still read.
- `PALIMPSEST_CALLS_RETENTION_DAYS` (default 7) and `PALIMPSEST_CALLS_MAX` (default
  100000): the Live Flow call history is now bounded by age and a hard cap instead of
  the 500-record Requests limit, so the page shows a long history.
- Pool keys carry a **Supermode** flag. A key turned off still serves direct requests,
  but supermode no longer picks any of its models. Set it when adding or editing a key;
  the Pool Keys table shows the state, and the ranking names `supermode_off` as the reason
  a model was left out.
- `GET /v1/operator/pool/unavailable-models` lists models paused on at least one key,
  merged across keys with provider, key count, reason and time remaining.
  `POST /v1/operator/pool/unavailable-models/clear` lifts one model's pauses on every
  key that serves it (or one provider's keys), so a wrong 24-hour pause no longer needs
  one edit per key. Both are audited; the Utilization page gets a *Clear pause* action.
- The Utilization page shows the rate-limit headroom the provider itself reported on
  each key's last request (requests/tokens left, reset and Retry-After), parsed from the
  free response headers. No extra provider call is made.
- `PALIMPSEST_FAILOVER_EVENT_RETENTION_HOURS` (default 168): failover events older than
  this are pruned and never served. The dashboard also keeps at most 500 loaded events,
  so "Load older" cannot make the tab slower forever, and key names are resolved through
  one map per draw instead of a search per row.

### Fixed
- The **Use in Supermode** switch on a pool key now sticks. The flag was stored correctly
  but dropped from the key record the API returned, so the dashboard drew the key as "On"
  again the moment it was saved and the operator's change looked lost.
- Authentication failures (401), malformed bodies (422) and any other chat error raised
  before the request handler could log itself are now recorded in the request log, the
  day counters and the usage statistics, so they appear in the Requests page and the
  error charts. Every other terminal path marks the request as recorded, so nothing is
  counted twice.
- A 404 pauses a model only on keys that actually list it, instead of planting an
  invisible pause on every key of the provider.
- Streaming turns now finish under a shielded scope: persistence, settlement and the
  session-lock release happen before `[DONE]`, so a client that disconnects as soon as it
  sees `[DONE]` can no longer drop the exchange, the usage record or leave the session
  locked. Aborts mid-reply still settle and log.
- Time-to-first-token is recorded on the first forwarded chunk (it was declared and read
  but never assigned, so the metric was always empty).
- Failover context rebuilds read only the turns they replay (`VERBATIM_TURNS_N`), not up
  to 1000 stored exchanges, and a turn whose client resends its own history skips the
  stored-history read entirely.
- Startup retries Redis reads while the server is loading its dataset (`BUSY`) or briefly
  unreachable, instead of exiting and restarting in a loop. A new `/readyz` reports 503
  while Redis cannot answer; `/healthz` stays a liveness probe.
- Session token counters and `last_used_at` are written conditionally in one script, so a
  delete racing the write cannot recreate an immortal partial hash.
- Exclusion markers and token carry-over are compare-and-set scripts: a short cooldown can
  no longer replace a live exhaustion, and a concurrent token increment is never lost.
- Usage, stats and supermode day counters no longer carry a TTL, so Redis `volatile-lru`
  can never evict days of history under memory pressure; the week past retention is
  deleted explicitly instead.
- Settlement clamps the counter at the key's daily cap instead of overshooting it.
- The circuit breaker allows exactly one half-open probe (other callers stay blocked) and
  a straggler success can no longer close a breaker that is still open.
- A 403 flagged by moderation is a fatal 400 for that request (no key or model pause); a
  region/country restriction pauses only that model on that key. The uncommitted
  classifier change that treated both as transient is superseded.
- A 422 invalid session ID now writes the request-log/usage record like every other
  terminal path, and a Redis fault between admission and the lock refunds the unit and
  records a 503 instead of an unlogged 500.
- Dashboard charts and the Live Flow diagram no longer scale with the window: every SVG
  was drawn in a fixed viewBox inside a full-width element, so on a wide screen the axis
  text, labels and nodes grew until the chart spilled out of its panel. Charts are now
  drawn at their real pixel width and repainted on resize, and the Live Flow diagram
  spreads its columns across the panel at a fixed label size.
- Live Flow shows a **Traffic, last two minutes** chart: requests started, answers
  returned and failures per second, drawn from the calls the page already keeps, and
  repainted once a second at the panel width.
- Requests and failures no longer share one y axis. Requests run in the thousands and
  errors in the tens, so the error line sat on zero and the chart read as "no errors"
  while the request log had them. The volume keeps the top chart; failed provider tries,
  errors and throttled requests get their own scale under it. The failures chart also
  shows failed provider tries, the red "Failed tries" column of the request log, so the
  chart matches what the log shows.

### Changed
- The default `SESSION_TTL_HOURS` is 72 (was 48), and `SESSION_LOCK_WAIT_MS` is 120000
  (was 2000) so a long reply no longer makes the next turn of a session fail early.
- Supermode skips models that have never worked on any key instead of retrying them on
  every pick; the ranking names `never_worked` as the reason. Candidate state is read in
  batches.
- The dashboard shows each provider's limits, the models currently unavailable and the
  reason a call failed, and the Live Flow, Requests and chart pages were reworked.
- Supermode's ranking reads the pool once for all targets (used counters, observed rate
  limits, model pauses and learned limits) instead of once per model, and a tie now goes
  to the model with more ready keys before capacity. A large model catalogue no longer
  makes the pick slower.
- Live Flow: an Errors KPI, a *Only failures* filter on the "now" list, a richer in-flight
  table (asked-for model, current stage, tries) and a quiet-period hint. The last-event
  age is shown instead of leaving a stalled feed looking live.
- Session storage is bounded: exchanges are capped by bytes
  (`SESSION_MAX_EXCHANGE_BYTES`, default 64 KiB), a session by exchange count
  (`SESSION_MAX_EXCHANGES`, default 100) and idle time (`SESSION_TTL_HOURS`, default 72).
  The session index is a ZSET scored by last activity, so expiry is one range delete; the
  old SET index is drained into it in small batches. `GET /v1/sessions` is paged
  (`limit`/`offset`).
- The pool key list is cached in-process for `POOL_CACHE_SECONDS` (default 1 s) and
  invalidated by every registry write; only capped keys are queried for remaining quota;
  utilization reads all counters in one pipeline; `last_used_at` is throttled to one write
  a minute per key.
- Moderation/region regexes are split in the classifier; usage marker keys hash the
  client-supplied model name so it cannot mint unbounded Redis keys.
- The Compose Redis service caps memory at 1 GiB with `volatile-lru`: only keys that carry
  a TTL (session history) can be evicted; the gateway passes the new session and cache
  settings through.
- `anyio` is now a direct dependency (the streaming finalizer relies on its shielded
  cancel scope).

## [1.3.1] - 2026-11-20

### Changed
- README rewritten as a product page: the problem, a one-line migration and dashboard
  screenshots (made from demo data). Setup steps, the API reference and make targets moved
  to `docs/GETTING_STARTED.md`, `docs/API.md` and `docs/DEVELOPMENT.md`; the settings
  reference stays in the User Guide.
- "How a request flows" shows model choice, supermode, the provider breaker and
  concurrency gate, and the supermode fallback.
- User Guide lists every provider name accepted by `PALIMPSEST_PROVIDER_NAME`.

## [1.3.0] - 2026-11-20

### Added
- Per-provider circuit breaker: after `PALIMPSEST_BREAKER_FAIL_THRESHOLD` (default 5)
  provider-wide failures (5xx, timeout, unreachable) inside
  `PALIMPSEST_BREAKER_WINDOW_SECONDS` (60) a provider opens for
  `PALIMPSEST_BREAKER_OPEN_SECONDS` (30). Requests skip an open provider without spending
  a retry; after the pause one probe request decides whether it closes. Per-key refusals
  (401, 429) never count. If Redis cannot be read the breaker lets the call through and
  writes a `breaker_fail_open` audit entry.
- Per-provider concurrency gate: at most `PALIMPSEST_PROVIDER_MAX_CONCURRENT` (default 8)
  upstream attempts are in flight per provider; a provider at its cap is skipped, not
  waited on. A slot covers the attempt and time to first byte, not a whole stream, and a
  slot leaked by a crash expires on its own.
- Ops view for operators: `GET /ops/overview` (pool, per-provider key states, in-flight
  count, breaker state, live sessions, recent request mix; a section is `null` when its
  source is down) and `GET /metrics` in Prometheus text (`pgw_requests_total`,
  `pgw_provider_inflight`, `pgw_pool_keys`, `pgw_sessions_inflight`).
- `GET /operator/v1/usage/recent`: recent requests filtered by `outcome`, `provider`,
  `account_id` and `since`.
- Supermode start score: set a model's score (0 to 100) from the Supermode page
  (**Start score** column, Set and Reset) or `PUT` / `DELETE /operator/v1/supermode/score`.
  It applies on the next request, needs no restart, beats `PALIMPSEST_SUPERMODE_QUALITY`
  for the same model, and is audited. Failure, throttle and refusal penalties still apply
  on top, so a pinned model that starts failing sinks by itself.
- README rewritten as a product page, with dashboard screenshots made from demo data.

### Changed
- A passing key test now lifts a stale pause on the tested model of that key, since the
  provider just proved it serves it. The test result carries `pause_cleared`. A failed
  test still changes no state.
- Supermode's built-in score table knows `gemini-4-hydrogen` (99).

### Fixed
- Gemini 3 and later (including `gemini-4-*`) no longer fail with a 400 when a
  conversation with earlier tool calls moves to them from another model: the placeholder
  thought signature is now sent for every `gemini-N` with N of 3 or more.

## [1.2.0] - 2026-11-13

### Added
- New provider: xAI (`xai`, Grok models), served from `https://api.x.ai/v1`; override
  with `PALIMPSEST_XAI_BASE_URL` or a key's own `base_url`.
- Dashboard light/dark switch in the top bar. The choice is remembered and applied
  before the page paints; with no choice the dashboard follows the system theme.
- Supermode: request the model `palimpsest/supermode` and the gateway picks the best
  model the pool can serve now, across every provider and key. Quality first, then
  capacity left; models whose context window, vision or tool support cannot take the
  request are skipped, and so are models with no key ready. When every key of the
  chosen model is spent, the next best model takes over. The answering model is in the
  response `model` field and the `X-Palimpsest-Model` header. Scores come from a
  built-in table; `PALIMPSEST_SUPERMODE_QUALITY` overrides them and
  `PALIMPSEST_SUPERMODE_FALLBACK_MODELS` sets how many other models are tried.
- Auto-improve: the gateway learns from every provider answer. Context windows, vision
  and tool support are corrected by what succeeds and what is refused; models that
  fail often or were just throttled rank lower in supermode; a key throttled without
  rate-limit headers gets a learned requests-per-minute limit, and keys at it are
  tried last so other requests go elsewhere first. A supermode request refused for a
  missing capability moves to the next model instead of failing.
- Live Flow page in the dashboard: requests drawn as one dot per request travelling from
  a client through the gateway to a provider and model and back (it waits, pulsing, for
  the answer and turns red on a refusal), glowing wires, a plain-words list of the latest
  steps and the requests in flight. A history under it with Calls (one row per request,
  with every provider, key and model it tried, filters, pages and a detail dialog), Steps
  (filters and pages) and Keys by model (each key that can serve a model with its state,
  calls and success rate). The gateway now keeps a record of every call, with the keys
  and models it tried, whether or not the page is open (the newest
  `usage_recent_max`), at `GET /operator/v1/calls`. Steps are recorded only while the page
  is open and carry no message content. `GET /operator/v1/live`.
- Supermode page in the dashboard: how it works and how a model is scored, a live
  ranking for a request of any size, with or without images or tools (every model with
  its score, context window, keys ready, what was learned, and why it was left out),
  statistics for the last 1 to 90 days (answered, first pick answered, moves to another
  model and their causes, latency), where requests go by model, provider and client,
  the request limits the gateway learned for keys, and the last 50 supermode requests.
  `GET /operator/v1/supermode` and `GET /operator/v1/supermode/ranking`.
- Test all models: the Test dialog can test every model of a key (a tiny request each,
  three at a time, up to 30) and show which ones answer, then **Keep only the working
  models**. A provider's list names what exists, not what an account may call; this
  finds out without the gateway knowing anything provider-specific. `POST
  /v1/operator/pool/keys/{key_id}/test-models`, audited as `pool_key.test_models`.
- Test reports a billing refusal phrased as a 429 ("Insufficient balance", "no
  resource package") as out of credits instead of a rate limit.
- Test button on every pool key: sends one tiny real request through the key (same
  endpoint and model mapping as live traffic) and shows whether it answered, how
  fast, and a plain verdict (key refused, model not found, out of credits,
  rate-limited, endpoint unreachable, timeout...). `POST
  /v1/operator/pool/keys/{key_id}/test`. A test changes no key or model state and
  counts no usage; it is audited as `pool_key.test`.
- Pool keys take their own `base_url` (OpenAI-compatible providers: custom, OpenAI,
  Mistral, Groq, Z.ai, GitHub Models). The Add key and Edit forms show a Base URL
  field, the model picker lists from it, and the pool API accepts it on create and
  `PATCH`. A custom key no longer depends on the single `PALIMPSEST_CUSTOM_BASE_URL`,
  so one gateway can pool several endpoints. URLs with credentials, query strings or
  link-local and cloud-metadata hosts are refused.
- New providers: Z.ai (`zai`, GLM models, including the coding-plan endpoint via
  `base_url`) and GitHub Models (`github`, `publisher/model` names). Both can list
  their models from the dashboard.
- Rate-limit refusals are counted as **throttled**, not as errors. `pool_exhausted`,
  a rate-limited `budget_exhausted` and user-cap refusals no longer raise the error
  rate, lower the success rate or skew latency; the dashboard draws them as their own
  line (Overview, Performance, user details).
- A client that retries before its `Retry-After` is recorded once per account and
  model; further refusals in that window only count as repeats.
- `failover_max_wait_seconds` (env `PALIMPSEST_FAILOVER_MAX_WAIT_SECONDS`, runtime
  0-30, default 0 = off): when every key is paused but one is back within that time,
  the request waits for it instead of answering 429.

### Changed
- Dashboard redesign: a blue-grey page with white panels, the Inter font (self-hosted,
  shipped with the package), headline figures in one sheet, drawn icons instead of
  text glyphs and quieter tables. Labels sit beside their inputs; a page's filters
  share the header with its buttons, or get a toolbar row when there are three or
  more; long page descriptions stay on one line with the full text on hover.
- Dashboard on small screens: the sidebar folds behind a menu button, the page scrolls
  as one, wide tables scroll inside their own box and touch screens get larger
  controls.
- An empty pool is refused right after admission, before the session lock and history
  read, and the admission is given back.
- A retry budget spent only on rate or quota limits answers `429 budget_exhausted`
  with `Retry-After` and "All N keys tried for model ... are rate-limited"; other
  spent budgets stay `503`.
- A user-cap `429` now carries `Retry-After` (until the cap resets).
- Docs: `pool_exhausted` is documented as the `429` it already was.
- Dashboard views are much faster on a busy gateway. The pool state read no longer
  scans the whole Redis keyspace once per key (Utilization, Alerts and Overview took
  8-17 s with 40 keys and 20k requests; now under 0.3 s). Analytics summaries group
  counters once instead of rescanning them per user, model and key; Overview reads
  the previous window's totals only and evaluates alerts on the pool view it already
  holds. `redis[hiredis]` adds the C reply parser.
- Dashboard: sections show a loading placeholder instead of a blank panel, scrollbars
  are thin and themed, account names are fetched once per page load, and the
  "Last modified by" column shows a short operator id (full id on hover).
- Landing site: the header logo loads a 64 px image instead of the 512 px one, and
  the hero logo reserves its real aspect ratio.

### Fixed
- Review fixes: a supermode request moving through several models now shares one deadline
  (twice the provider timeout) instead of getting a new one per model, which could hold the
  session lock for minutes. Learning writes run in the background and the request's needs
  are worked out once, so they no longer delay the first byte. A key's learned
  requests-per-minute limit counts over the last 60 seconds (not the calendar minute), is
  learned only after at least 3 requests, and fades after an hour. Parameters are dropped
  silently for a provider only when the request has no tools. Refused calls repeated by the
  same client for the same model are kept in the call history once per 30 seconds. Broad
  model-family rows no longer guess a small context window, a model's context window and
  capabilities can be set with `PALIMPSEST_SUPERMODE_PROFILES`, and ranking reads the key
  pool once. In the Live Flow page, flights with no news for minutes release their in-flight
  counts, the calls kept in memory are capped, and pausing no longer loses what happens
  while paused or while the tab was hidden.
- A Google 429 for a quota that belongs to one model (`limit: 0, model: gemini-3.1-pro`
  on the free tier) paused the whole key for 24 hours as "out of credits", taking the
  key's other models down with it. It now pauses only that model on that key: for 24
  hours when the limit is 0 (shown as `model_unavailable`), otherwise until Google's
  `retryDelay`.
- A 400 saying the model "is currently unavailable" (or temporarily unavailable or
  disabled) was returned to the client as a bad request. The model is now paused
  briefly on that key and the request goes to another key or, in supermode, another
  model.
- A stream that failed on its first read kept only 500 characters of the provider's
  error, which cut off Google's `limit: N, model: X` detail, so a per-model rate limit
  on a free Flash model still paused the whole key as "out of credits".
- Supermode ranks the next model live after a failure instead of using a list fixed
  when the request arrived: when one provider's keys ran out of credits, every backup
  on that provider failed with it and the client got 429.
- Supermode moves to the next model on any refusal of the request itself (an
  unsupported parameter, an upstream "bad request"), and a model that refused what a
  later model served ranks lower for 30 minutes.
- `max_completion_tokens` is sent as `max_tokens` to providers other than OpenAI,
  OpenRouter and GitHub Models, and parameters a provider does not take are dropped:
  Z.ai answered every such request with 400 `UnsupportedParamsError`.
- Pool Keys: the State, Provider and Search filters had no effect (they were sent to
  an API that ignores them) and every redraw refetched the list.
- Limits dialog: no second provider call after the first one failed, no doubled full
  stop in the sync message, a failed sync no longer hides the dialog, and the table
  refreshes after a sync changes the cap or used count.
- New user and operator keys no longer report a "last used" time before their first
  use; the API returns `null` until then.
- Charts: the last date label is no longer cut off, and it no longer overlaps the
  label before it.
- Costs: a zero amount shows as 0.00 instead of 0.0000.

## [1.1.1] - 2026-11-07

### Changed
- The user guide's failover table, key states, selection order and troubleshooting now
  match model-scoped pauses and master models; README uses plain hyphens.
- Package metadata uses the maintainer contact email.

### Fixed
- Import order in the failover module, so the CI lint step passes.
- Development now follows Git Flow: `develop` is the integration branch, `main` holds
  tagged releases. Documented in `docs/DEVELOPMENT.md` and `CONTRIBUTING.md`; CI also
  runs on `develop`.

## [1.1.0] - 2026-11-07

### Added
- **Providers:** Mistral, Groq and a `custom` OpenAI-compatible provider, with
  `PALIMPSEST_MISTRAL_BASE_URL`, `PALIMPSEST_GROQ_BASE_URL` and
  `PALIMPSEST_CUSTOM_BASE_URL`.
- **Limit sync:** `POST /v1/operator/pool/sync-limits` and
  `POST /v1/operator/pool/keys/{key_id}/sync-limits` read OpenRouter's `GET /key`
  and correct a key's local `daily_cap` and used counter. `?apply=false` reports
  the drift without writing.
- **Master model** (`master_model`): one model that serves every chat request,
  whatever model the client asked for.
- **Per-provider master model** (`provider_master_models`): one master model per
  provider. The gateway-wide master wins when both are set. Masters are picked
  from dropdowns of models the pool serves, and the API refuses a model no key
  serves.
- **Model sharing** (`share_models_by_provider`): every key serves the combined
  model list of its provider, and saving one key's models copies that list to the
  provider's other keys.
- **Pause reasons:** every cooldown or exhaustion records why (`no_credits`,
  `daily_limit`, `rate_limit`, `network`, `provider_error`, `model_unavailable`,
  `auth`) and the dashboard shows the cause and the return time.
- **Dashboard:** an *Unavailable models* list, an ON/OFF strip for the routing
  options on *Utilization & Failover*, selected-model chips with
  select/unselect-shown in the model picker, and master-model dropdowns on
  *Configuration*.
- `CHANGELOG.md` and a test that keeps the version in step everywhere.

### Changed
- A 404 from a provider pauses that model on every key of the provider instead of
  spending one retry per key.
- A DNS or connection failure on our side pauses neither the key nor the model.
- A 429 is classed by its message: a spent quota exhausts the key, a brief limit
  pauses only the model; OpenRouter's reset time is read from the error body when
  headers are missing.
- The app version is defined once (`app/__init__.py`) and `project_version`
  follows it.

### Fixed
- Provider timeouts were passed to litellm as a tuple, which made every upstream
  call fail before sending, put keys into cooldown and returned 429/503 to
  clients.
- A model-scoped 403 or 404 no longer suspends the whole key.
- Models removed from a key no longer linger in the paused-models view, and
  their pause entries are deleted when the key's models are saved.
- asyncio's repeated `socket.send() raised exception` warning is limited to one
  log line a minute.

## [1.0.0] - 2026-10-10

### Added
- First public release: OpenAI-compatible `/v1/chat/completions` and
  `/v1/models`, a pool of OpenAI, Anthropic, Google Gemini and OpenRouter keys
  with failover, per-key and per-user caps, session history, an operator API and
  dashboard.

[Unreleased]: https://github.com/hammrouni/palimpsest-gateway/compare/v1.4.0...HEAD
[1.4.0]: https://github.com/hammrouni/palimpsest-gateway/compare/v1.3.1...v1.4.0
[1.3.1]: https://github.com/hammrouni/palimpsest-gateway/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/hammrouni/palimpsest-gateway/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/hammrouni/palimpsest-gateway/compare/v1.1.1...v1.2.0
[1.1.1]: https://github.com/hammrouni/palimpsest-gateway/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/hammrouni/palimpsest-gateway/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/hammrouni/palimpsest-gateway/releases/tag/v1.0.0
