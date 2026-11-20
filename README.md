<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="logos/logo-full-light-800.png">
  <img src="logos/logo-full-800.png" alt="Palimpsest Gateway" width="420">
</picture>

### One OpenAI-compatible endpoint in front of all your LLM keys.
Pool OpenAI, Anthropic, Gemini, OpenRouter, Mistral, Groq, Z.ai, xAI, GitHub Models and custom OpenAI-compatible keys. Fail over automatically. Keep every conversation going.

[![CI](https://github.com/hammrouni/palimpsest-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/hammrouni/palimpsest-gateway/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11 | 3.12](https://img.shields.io/badge/python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Redis](https://img.shields.io/badge/Redis-DC382D?logo=redis&logoColor=white)](https://redis.io)
[![Docker Compose](https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white)](docker-compose.yml)
[![OpenAI compatible](https://img.shields.io/badge/API-OpenAI%20compatible-412991?logo=openai&logoColor=white)](#api-reference)
[![Self-hosted](https://img.shields.io/badge/self--hosted-yes-2B8AE6)](#quick-start)

[Quick start](#quick-start) ·
[Why](#why-palimpsest-gateway) ·
[Features](#features) ·
[Dashboard](#see-it-in-action) ·
[How it works](#how-a-request-flows) ·
[User Guide](docs/USER_GUIDE.md) ·
[API reference](#api-reference)

<br>

<img src="docs/screenshots/overview-dark.png" alt="The Palimpsest Gateway operator dashboard, dark theme, showing requests, success rate, latency, tokens, cost and pool health" width="920">

<sub>The operator dashboard, shown with demo data.</sub>

</div>

---

## Why Palimpsest Gateway

You have API keys from several LLM providers, some paid, some free-tier. Each one has a rate limit, a quota or a bad day. Today every app of yours handles that on its own, and every app holds your raw keys.

Palimpsest Gateway is one self-hosted endpoint that speaks the OpenAI API. Point your apps at it and it takes care of the rest: it spreads requests across your keys, moves on to the next key when one runs out, and keeps each conversation going while it does.

| | |
| :--- | :--- |
| **Your apps never see a provider key** | Apps get one URL and their own gateway key. Provider keys stay inside, encrypted at rest, and are never shown again. |
| **A dead key does not mean a failed request** | Rate limit, empty quota, outage or a refused key: the request moves to the next suitable key inside the same API call. |
| **Conversations survive the switch** | The gateway remembers each session, so the next provider gets the context and the user notices nothing. |
| **You see everything** | Live traffic, key health, per-user usage, latency, cost against your own prices, alerts and an audit trail. |

### Change one line

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="pgw_live_...")  # that is the whole migration
reply = client.chat.completions.create(
    model="palimpsest/supermode",  # or any model one of your keys serves
    messages=[{"role": "user", "content": "Hello"}],
)
```

Works with any OpenAI client, streaming and tool calls included.

## See it in action

### Supermode: ask for the best, get the best that is available

Request the model `palimpsest/supermode` and the gateway picks the strongest model your pool can serve right now, across every provider and key. It skips models that cannot take the request (too long, images, tools) or have no key ready, and if the pick fails the next best takes over. Disagree with a score? Set a model's starting score from the dashboard, with no restart.

![Supermode ranking: every model the pool can serve, with score, context window, capabilities and capacity left](docs/screenshots/supermode-ranking.png)

### Live Flow: watch requests move

One dot per request, travelling from the client through the gateway to a provider and model and back. See retries and moves to another key as they happen, with a history of every call and the keys and models it tried.

![Live Flow: clients on the left, the gateway in the middle, providers and models on the right](docs/screenshots/live.png)

### Pool Keys and Utilization: know what every key can still do

Add keys from any provider, test them with one real request, keep only the models an account can really use, and see each key's cap, state and next reset. When something is paused, the dashboard says why and when it comes back.

![Pool Keys: every provider key with its models, state and actions](docs/screenshots/pool-keys.png)

![Utilization and Failover: per-key use of its cap and the failover record](docs/screenshots/utilization-failover.png)

### Costs: spend against prices you set

Enter your own per-model prices and an optional monthly budget; the gateway shows spend by day, model and user, month to date and where you are heading. Nothing is bundled, so a price never goes stale without you knowing.

![Costs: spend per day, month to date, projection and budget, by model](docs/screenshots/costs.png)

### Performance: latency, errors and failovers

Latency percentiles, error causes, throttling, and how many requests were saved by a failover.

![Performance: latency percentiles and distribution, error rate, throttled requests, served after failover](docs/screenshots/performance.png)

## Features

Everything below is built in. Nothing needs a plugin, a sidecar or a SaaS account.

- **Drop-in OpenAI API**: `/v1/chat/completions` (streaming and non-streaming, tool calls), `/v1/models`.
- **Multi-provider key pool**: OpenAI, Anthropic, Google Gemini, OpenRouter, Mistral, Groq, Z.ai, xAI, GitHub Models and custom OpenAI-compatible keys, each with optional request cap, token budget, reset schedule and a label.
- **Master models**: send every request to one chosen model for the whole gateway, or to one chosen model per provider, picked from the models your keys serve. Optionally let every key of a provider share one model list.
- **Supermode**: ask for the model `palimpsest/supermode` and the gateway picks the best model your pool can serve right now, across every provider and key: quality first, then capacity left. Models that cannot take the request (too long, images, tools) or have no key ready are skipped, and if one fails the next best takes over. See [Supermode](#supermode). Pin a model's starting score from the dashboard when you disagree with the built-in one.
- **Learns from traffic**: context windows, vision and tool support, how reliable each model is, and a requests-per-minute limit for keys whose provider sends none are worked out from what succeeds and what is refused, so the next request avoids what blocked this one.
- **Live Flow**: watch requests travel from a client through the gateway to a provider and model, and the answer come back, with a history of every call and the keys and models it tried, and which key serves which model.
- **Key tests**: send one tiny real request through a key, or test every model of a key to find the ones the account can really use. A passing test also lifts a stale pause on that model.
- **Circuit breaker and concurrency gate**: a provider in a real outage is skipped for a short while instead of being hammered, and no provider gets more than a set number of requests in flight at once. Neither spends a retry. See [Provider protection](#provider-protection).
- **Limit sync**: check an OpenRouter key against OpenRouter's own numbers and correct the local cap and used count.
- **Clear pauses**: when a key or model is held back, the dashboard says why (out of credits, daily limit, rate limit, model not available) and when it returns.
- **Versioned**: releases follow Semantic Versioning and are listed in [CHANGELOG.md](CHANGELOG.md).
- **Automatic failover**: rate limits, outages, exhausted quotas and rejected keys are retried on the next key within a fixed retry budget. When nothing is left, the client gets a `503` with a retry hint.
- **Conversation memory**: per-user session history, so clients send only the new message, and failover keeps the context.
- **Fairness**: per-user daily request caps and a pool low-water mark that throttles before the pool runs dry.
- **Provider detail stays internal**: responses to users carry generic messages and stable error codes. Provider key material is never returned after creation.
- **Operator dashboard**: Overview, Live Flow, Supermode, Pool Keys, Utilization & Failover, Users, Usage, Sessions, Requests, Performance, Costs, Alerts, Audit & Export, System and Configuration.
- **Cost view from your own prices**: you enter per-model prices and an optional monthly budget; the gateway derives spend. Nothing is bundled, so prices never go stale silently.
- **Alerts**: low pool capacity, key problems, high error rate, users near their cap, with an optional webhook.
- **Audit trail and exports**: operator actions are recorded without key material; usage, requests and audit export as CSV.
- **Observability**: one structured JSON log line per request, a Prometheus `/operator/v1/metrics` endpoint, and an ops view (`/ops/overview`, `/metrics`) with provider and breaker state.


## How a request flows

```mermaid
flowchart LR
    A["Your app<br/>(any OpenAI client)"] -->|"POST /v1/chat/completions<br/>user API key"| G["Palimpsest Gateway"]
    G --> Q{"Within the user's<br/>daily cap?"}
    Q -->|no| R["429 to the app"]
    Q -->|yes| S["Load the session's<br/>recent history"]
    S --> K["Pick a key that serves<br/>the model"]
    K --> P["Call the provider"]
    P -->|answer| OK["Save the turn, meter the key,<br/>return the answer"]
    P -->|"rate limit / outage /<br/>bad key"| F["Rest, exhaust or suspend<br/>that key"]
    F -->|"retries left"| K
    F -->|"no key left"| X["429 pool_exhausted<br/>with a Retry-After hint"]
```


## Key terms

| Term | Meaning |
| :--- | :--- |
| **Pool key** | A provider API key added by the operator, with the model names it serves and optional request cap, token budget and reset schedule. |
| **User account** | A consumer of the gateway (an app, a team, a person) with its own `pgw_live_...` API keys and an optional daily request cap. |
| **Session** | One conversation. History is stored per account, so no account can read another's. |
| **Operator** | You, the administrator. An operator key (`pgw_opk_...`) opens the dashboard and the operator API. |
| **Failover** | Retrying a request on another pool key after a failure, with the conversation context carried over. |

## What it is not

- **Not a model host.** It runs no models; it forwards requests to providers.
- **Not a way around provider rules.** It does not create accounts, hide who you are from a provider, or lift any provider limit. It only uses the keys you give it, within the limits those keys have. See [Using it responsibly](#using-it-responsibly).
- **Not a guarantee of capacity.** If every key is out of quota the client gets a `503`. Free tiers can be small, and a provider can change or withdraw them at any time.
- **Not internet-ready on its own.** It has no TLS and no IP rate limiting. Put a reverse proxy in front before exposing it.

## Quick start

### Prerequisites

- Docker, with Compose v2 (`docker compose version` should work)

That is genuinely all - the image carries Python and every dependency, and Compose starts the one backing service it needs. Nothing to compile, no virtualenv, no manual key generation.

If you do not want to use Docker, [the User Guide](docs/USER_GUIDE.md#without-compose) covers running it against your own Redis and Python.

### 1. Clone

```bash
git clone https://github.com/hammrouni/palimpsest-gateway.git
cd palimpsest-gateway
```

### 2. Run

```bash
docker compose up -d --wait
```

That is the whole setup. `--wait` blocks until the stack reports healthy.

On first boot the container generates its own **master key** (which encrypts every stored credential) and a local **operator key**, and persists both in a Docker volume so they survive restarts. Nothing to paste, no `.env` required, no manual key generation.

```
  API          http://localhost:8000
  Dashboard    http://localhost:8000/dashboard/
  API docs     http://localhost:8000/docs
```

The startup log prints the dashboard URL and your operator key (`docker compose logs app`). You can also read the key any time with:

```bash
docker compose exec app cat /app/.secrets/operator_key
```

Set `PALIMPSEST_LOG_OPERATOR_KEY=false` on any deployment whose logs are collected or shared: the key grants the whole operator realm.

> [!SECURITY]
> **Before you open this in a browser, notice where it's listening.** By default the gateway binds `127.0.0.1:8000` - loopback only - and it has no TLS and no rate limiting. If you run this on a shared machine, in a container exposed to a network, or on a VPS and open `http://localhost:8000`, you get an unauthenticated, un-TLS endpoint with **account signup on by default** (`PALIMPSEST_ALLOW_SIGNUP=true`): anyone can create an account and spend your provider keys.
>
> To keep it on loopback, do not publish port 8000 (no `ports:` entry for the host, or keep it bound to `127.0.0.1`). To expose it at all, do it deliberately: set `PALIMPSEST_BIND=0.0.0.0` and `PALIMPSEST_PORT` in `.env`, put a reverse proxy in front with TLS, and set `PALIMPSEST_ALLOW_SIGNUP=false` with a `PALIMPSEST_USER_DAILY_CAP`.

### 3. Add a provider key

The gateway starts and serves its API without one. To serve `/v1/chat/completions`, give it a key:

```bash
echo 'PALIMPSEST_PROVIDER_API_KEY=sk-your-key' >> .env
docker compose up -d
```

On startup the gateway adds that key to the pool for provider `PALIMPSEST_PROVIDER_NAME` (default `openai`), serving model `PALIMPSEST_PROVIDER_MODEL` (default `gpt-4o-mini`). Clients request that exact model string. Restarting never adds it twice.

Better still, add pool keys through the dashboard or the Operator API - they are encrypted at rest and never returned after creation. `PALIMPSEST_PROVIDER_API_KEY` is the single-key shortcut.

### 4. Create a user and call it

In the dashboard, open **Users → + New user** and copy the API key it shows (it is shown once). Then use it from any OpenAI client by changing the base URL:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="pgw_live_...")
reply = client.chat.completions.create(
    model="gpt-4o-mini",  # a model one of your pool keys serves
    messages=[{"role": "user", "content": "Hello"}],
)
print(reply.choices[0].message.content)
```

To keep a conversation going server-side, send the same `X-Session-ID` header on each request (`extra_headers={"X-Session-ID": "my-chat"}`); the first reply returns one if you send none.

### 5. Verify

```bash
curl http://localhost:8000/healthz
```

It should return `{"status":"ok"}`. Then open the dashboard and sign in with the operator key.

### Handy commands

`make help` lists them all. Every target is a thin wrapper over plain `docker compose`.

| Command | Equivalent |
| :--- | :--- |
| `make up` | `docker compose up -d --wait --build` |
| `make dev` | Hot reload against your working tree |
| `make test` / `make lint` | Tests and ruff inside the dev container |
| `make logs` | Tail application logs |
| `make shell` | Shell inside the app container |
| `make ps` | Show container status |
| `make restart` | Restart the app container |
| `make redis-cli` | Open redis-cli against the running Redis |
| `make down` | Stop containers, keep data |
| `make clean` | **Destructive** - also deletes the data volumes and the master key |
| `make rotate-secrets` | **Destructive** - generate a fresh master key and operator key |
| `make help` | List every target with its description |

### Development with hot reload

```bash
make dev
```

Your working tree is mounted into the container and uvicorn reloads on save. Run tests and lint in the same environment with `make test` and `make lint`.

To work without containers instead, see [docs/USER_GUIDE.md](docs/USER_GUIDE.md).

### Port and secret notes

- The gateway binds `127.0.0.1:8000` by default. It has no TLS and no rate limiting, so keep it on loopback. Set `PALIMPSEST_BIND=0.0.0.0` in `.env` to expose it deliberately, behind a proxy.
- `PALIMPSEST_PORT` changes the host port if 8000 is taken.
- Redis is not published to the host at all - the app reaches it over the compose network. That avoids colliding with a locally installed Redis and keeps an unauthenticated store off the network.
- **The generated master key is the root of trust for every stored credential.** It lives in the `gateway_secrets` volume. `make clean` and `docker compose down -v` destroy it, making every stored pool key permanently undecryptable. Back up that volume, or set your own `PALIMPSEST_GATE_MASTER_KEY` in `.env` so you control it.

### If something goes wrong on first run

| Symptom | Cause and fix |
| :--- | :--- |
| `Bind for 127.0.0.1:8000 failed: port is already allocated` | Something else uses 8000. Use `PALIMPSEST_PORT=8010 docker compose up -d`. |
| `failed to resolve reference "redis:..."` | Your Docker cannot pull images - often a proxy or an offline machine. Check `docker pull redis:8.2-alpine`. |
| Containers start but never become healthy | Run `docker compose logs app`. Most often the image is still building, or a stale container is holding the port: `docker compose down`. |
| `401` on every request | Send a user API key (`pgw_live_…`) for `/v1/*` and the operator key for `/dashboard/`. See steps 3 and 4 above. |
| Chat returns `503` | No pool key can serve that model: check the model name, and the key's state in **Pool Keys** (a key the provider refused is suspended automatically). |
| Chat requests fail but the dashboard works | No provider key in the pool. Set `PALIMPSEST_PROVIDER_API_KEY` in `.env`, or add a pool key through the Operator API. Everything else works without one. |
| Dashboard loads but sign-in fails | You need the operator key, not a user key: `docker compose exec app cat /app/.secrets/operator_key`. |

## Supported providers

| `provider_name` | Provider | Key type | Notes |
| :--- | :--- | :--- | :--- |
| `openai` | OpenAI | `sk-...` | Requests routed as `openai/<model>`. |
| `anthropic` | Anthropic | `sk-ant-...` | Requests routed as `anthropic/<model>`. |
| `google` | Google Gemini | Gemini API key | Requests routed as `gemini/<model>`. |
| `openrouter` | OpenRouter | `sk-or-...` | Requests routed as `openrouter/<model>`; the dashboard can show the provider's view of remaining free requests, and the limit sync can correct a key's cap and used count. |
| `mistral` | Mistral | Mistral API key | Requests routed as `mistral/<model>`. Base URL override: `PALIMPSEST_MISTRAL_BASE_URL`. |
| `groq` | Groq | `gsk_...` | Requests routed as `groq/<model>`. Base URL override: `PALIMPSEST_GROQ_BASE_URL`. |
| `zai` | Z.ai (GLM) | Z.ai API key | Requests routed as `zai/<model>`. Set a key's `base_url` to `https://api.z.ai/api/coding/paas/v4` for the GLM coding plan. Base URL override: `PALIMPSEST_ZAI_BASE_URL`. |
| `xai` | xAI (Grok) | xAI API key (`xai-...`) | Requests routed as `xai/<model>`. Served from `https://api.x.ai/v1`. Base URL override: `PALIMPSEST_XAI_BASE_URL`. |
| `github` | GitHub Models | GitHub token with `models` access | Requests routed as `github/<model>`, models named like `openai/gpt-4.1`; served from `https://models.github.ai/inference`. Base URL override: `PALIMPSEST_GITHUB_BASE_URL`. |
| `custom` | Any OpenAI-compatible endpoint | The endpoint's key | Each key sets its own `base_url` (the dashboard asks for it); `PALIMPSEST_CUSTOM_BASE_URL` is only the default for keys that set none. |

Every OpenAI-compatible provider (all but Anthropic, Google and OpenRouter) takes an optional per-key `base_url`, so one gateway can pool several endpoints of the same kind (a local Ollama and a hosted vLLM, say). The provider key is sent to that URL, so it must be `http(s)://host[:port][/path]`; credentials in the URL, query strings and cloud metadata addresses are refused.

## Supermode

Ask for the model `palimpsest/supermode` and the gateway chooses the model for you, so a client needs no model list and no idea which provider has quota left.

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" \
  -d '{"model": "palimpsest/supermode", "messages": [{"role": "user", "content": "Hello"}]}'
```

For each request the gateway estimates its size and whether it carries images or tools, drops every model that cannot take it or has no key ready, and ranks the rest by quality, then by capacity left. If the chosen model fails, the next best, ranked again from the live pool, takes over, up to `PALIMPSEST_SUPERMODE_FALLBACK_MODELS` more (default 2), all inside one deadline. The model that answered is in the response `model` field and the `X-Palimpsest-Model` header. Quality, context window and capabilities start from a built-in table and are corrected by what the gateway learns; `PALIMPSEST_SUPERMODE_QUALITY` and `PALIMPSEST_SUPERMODE_PROFILES` let you set them yourself. The dashboard's **Supermode** page shows the live ranking, what was picked and why, and where requests went. Details in the [User Guide](docs/USER_GUIDE.md#supermode).

## Provider protection

Two guards sit in front of every upstream call, so one struggling provider cannot drag the rest down. Neither spends a retry: a skipped provider just means the next key is tried.

- **Circuit breaker.** When `PALIMPSEST_BREAKER_FAIL_THRESHOLD` provider-wide failures (5xx, timeouts, unreachable) land within `PALIMPSEST_BREAKER_WINDOW_SECONDS`, the provider opens and is skipped for `PALIMPSEST_BREAKER_OPEN_SECONDS`. Then one probe request decides whether it closes. A key the provider refuses (401, 429) is a key problem, not an outage, and never counts. If Redis cannot be read the breaker lets the call through and writes a `breaker_fail_open` audit entry.
- **Concurrency gate.** At most `PALIMPSEST_PROVIDER_MAX_CONCURRENT` attempts are in flight per provider. A slot covers the attempt and the wait for the first byte, not a whole stream, and a slot leaked by a crash expires by itself.

`GET /ops/overview` shows each provider's key states, in-flight count and breaker state; `GET /metrics` exposes the same as Prometheus gauges.

## Using paid and free keys

The gateway does not care how a key was obtained. It sees a provider, a model list and, optionally, a request cap. How you set those decides how the pool behaves.

### How keys are chosen

For each request, the gateway takes the keys that are `active`, serve the exact model string the client asked for, and are not resting for that model. It then orders them:

1. **Keys with a request cap and requests left**, the key with the most left first. Keys whose cap is used up are skipped until their window resets.
2. **Keys with no cap**, last.

Within each group, a key from the provider that served the earlier turns of the session is tried first.

The consequence is useful: **give limited keys a cap and leave unlimited keys uncapped, and the limited keys are used first**. The uncapped key is the fallback.

### Setups

| Your situation | How to set it up |
| :--- | :--- |
| **You pay for the keys.** You want reliability and a spending view, not rationing. | Add the keys without a request cap, or with a cap you choose as a safety limit. Enter model prices and a monthly budget under **Costs**, and turn on **Alerts**. Failover retries a key that is rate-limited or briefly down. |
| **You use free-tier keys.** You want to get the most from the allowance you have. | Add each free key with a `daily_cap` at or below that key's published allowance and the matching `reset_period_hours` / `reset_at`. The gateway spreads requests over keys with the most room left and stops sending to a key whose cap is spent until it resets. |
| **Mixed.** Free keys first, paid keys as a backstop. | Cap the free keys as above, leave the paid keys uncapped, and list the **same model string** on both. Free capacity is used first; paid capacity takes over when it runs out. |

### Things to know before you rely on it

- **The model string must match.** Failover only moves to a key that lists the same model string the client sent. A free key and a paid key that should back each other up must both list that string. Models with different names are different models to the gateway.
- **Caps are yours to set.** The gateway does not know a provider's allowance, so a cap is only as right as the number you enter. Allowances change; check the provider's current limits. For OpenRouter keys the dashboard can show the provider's own view of the key's remaining free requests.
- **The request cap is enforced; the token budget is not.** `daily_cap` stops a key from being picked. `token_cap` is an indicator on the dashboard and never blocks a key.
- **Usage outside the gateway is invisible to the gateway.** If a key is also used elsewhere, the gateway's count is a floor. The provider's own refusal (rate limit, quota) still triggers failover.
- **Free tiers are small and can change.** Expect `429 pool_exhausted` when every free key is spent and no backstop exists. The response carries `Retry-After` and `X-Palimpsest-Next-Reset` where a reset time is known.
- **Per-user limits are account-wide.** Every account shares the same daily request cap, which you can override for one account until the next UTC midnight. There is no per-user model or key restriction; an account can use any model the pool serves. If different groups need different keys, run separate gateways.
- **Free tiers may handle prompts differently.** Some providers use free-tier traffic to improve their products, or log it. Read each provider's terms before sending anything private through a free key.

## Using it responsibly

- **Use keys you are entitled to use.** Add keys that belong to you or your organization, for the purpose their terms allow.
- **Do not multiply free allowances.** Do not create extra accounts or projects only to collect more free keys. Providers generally prohibit this, and an account can be closed for it. The gateway makes spreading load easy; it does not make that permitted.
- **Check sharing rules before you give others access.** Many providers restrict sharing or reselling API access. If other people use your gateway, confirm what each provider's terms allow for your case. Gateway accounts are meant for your own apps and people you are responsible for.
- **Keep signup closed on anything reachable.** With `PALIMPSEST_ALLOW_SIGNUP=true` (the default), anyone who can reach the gateway can create an account and spend your keys. Set it to `false`, and set a `PALIMPSEST_USER_DAILY_CAP`.
- **You are responsible for what your users send.** Provider rules apply to the content passing through your keys, not to the gateway.

## Configuration

Everything is configured through `PALIMPSEST_*` environment variables. The full reference - every knob, its default and its bounds - is in [docs/USER_GUIDE.md](docs/USER_GUIDE.md).

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PALIMPSEST_GATE_MASTER_KEY` | generated | Fernet key encrypting credentials at rest. Not recoverable. |
| `PALIMPSEST_GATE_OPERATOR_KEY` | generated | Bootstrap operator key, seeded idempotently on startup. |
| `PALIMPSEST_LOG_OPERATOR_KEY` | `true` | Print the operator key and dashboard URL in the startup log. |
| `PALIMPSEST_PROVIDER_API_KEY` | - | Single-key shortcut: added to the pool on startup. |
| `PALIMPSEST_PROVIDER_NAME` | `openai` | Provider of that key: `openai`, `anthropic`, `google`, `openrouter`, `mistral`, `groq`, `zai`, `xai`, `github` or `custom`. |
| `PALIMPSEST_PROVIDER_MODEL` | `gpt-4o-mini` | Model that key serves; clients request this string. |
| `PALIMPSEST_PROVIDER_TIMEOUT` | `60` | Seconds per provider attempt. |
| `PALIMPSEST_ALLOW_SIGNUP` | `true` | Self-service `POST /v1/accounts`. Set `false` on any reachable gateway: then only an operator key can create accounts. |
| `PALIMPSEST_REDIS_URL` | `redis://redis:6379/0` | Store location (Compose default). |
| `PALIMPSEST_RETRY_BUDGET` | `3` | Retries after the first attempt (so at most 4 provider calls). Spending it returns `budget_exhausted` (`429` if every try was rate-limited, else `503`). |
| `PALIMPSEST_FAILOVER_MAX_WAIT_SECONDS` | `0` | Wait up to this many seconds for a rate-limited key to come back instead of answering `429`. `0` = off. |
| `PALIMPSEST_COOLDOWN_SECONDS` | `60` | How long a key rests after a transient failure. |
| `PALIMPSEST_VERBATIM_TURNS_N` | `4` | Recent turns re-sent verbatim when a provider fails over. |
| `PALIMPSEST_USER_DAILY_CAP` | - | Per-user daily request cap. Unset = no per-user cap. |
| `PALIMPSEST_BREAKER_FAIL_THRESHOLD` | `5` | Provider-wide failures inside the window that open a provider's circuit breaker. |
| `PALIMPSEST_BREAKER_WINDOW_SECONDS` | `60` | Window in which those failures are counted. |
| `PALIMPSEST_BREAKER_OPEN_SECONDS` | `30` | How long an open provider is skipped before one probe request is allowed. |
| `PALIMPSEST_PROVIDER_MAX_CONCURRENT` | `8` | Most upstream attempts in flight at once per provider. |
| `PALIMPSEST_SUPERMODE_FALLBACK_MODELS` | `2` | Other models supermode tries, best first, when the chosen one fails. `0` = none. |
| `PALIMPSEST_SUPERMODE_QUALITY` | `{}` | JSON of model id to quality score (0 to 100) that replaces the built-in score. |
| `PALIMPSEST_SUPERMODE_PROFILES` | `{}` | JSON of model id to `{"context", "vision", "tools"}` that replaces what the gateway believes about the model. |

*20 of ~49 settings; full reference with defaults and bounds → [docs/USER_GUIDE.md](docs/USER_GUIDE.md)*

Most of these are also tunable at runtime through the Operator API, without a restart.

## API reference

Errors always use the OpenAI envelope: `{"error": {"type", "message", "param", "code"}}`.

### User realm - authenticate with a user API key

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

Send `X-Session-ID` on every request in a conversation. Omit it and the gateway issues and returns a fresh one, starting a new session. Concurrent turns on the same session are serialized; a turn that cannot get the lock within the wait budget is rejected with `423 session_busy`.

### Operator realm - authenticate with an operator key

> The operator API is served under **two** prefixes. Both are current and both are documented here: `/v1/operator/*` for the pool, and `/operator/v1/*` for operator keys, accounts and configuration.

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/v1/operator/pool/keys` | `GET`, `POST` | List pool keys, or add one. Raw key material is never returned. |
| `/v1/operator/pool/keys/{key_id}` | `GET`, `PATCH`, `DELETE` | Inspect, edit or remove a single pool key. |
| `/v1/operator/pool/keys/{key_id}/suspend` | `POST` | Suspend a key from selection. |
| `/v1/operator/pool/keys/{key_id}/resume` | `POST` | Return a suspended key to selection. |
| `/v1/operator/pool/keys/{key_id}/test` | `POST` | Send one tiny request through a key and report whether it answered (`verdict`, latency, reply). Changes no state and counts no usage. |
| `/v1/operator/pool/keys/{key_id}/test-models` | `POST` | Test every model of a key (up to 30, three at a time) and list which ones answer, to find the models the account can really use. |
| `/v1/operator/pool/keys/{key_id}/provider-limits` | `GET` | The provider's rate-limit view of a key. |
| `/v1/operator/pool/keys/{key_id}/sync-limits` | `POST` | Check one OpenRouter key against OpenRouter and correct its local cap and used count. `?apply=false` only reports. |
| `/v1/operator/pool/sync-limits` | `POST` | The same check for every OpenRouter key. |
| `/v1/operator/pool/keys/{key_id}/available-models` | `GET` | Models the key's provider offers. |
| `/v1/operator/pool/available-models` | `POST` | Models a provider offers, for a key not yet in the pool. |
| `/v1/operator/pool/utilization` | `GET` | Per-key spend and remaining quota. |
| `/v1/operator/pool/failover-events` | `GET` | Recent failover history. |
| `/operator/v1/keys` | `GET`, `POST` | List or create operator keys. |
| `/operator/v1/keys/{key_id}` | `DELETE` | Revoke an operator key. The last active one cannot be revoked. |
| `/operator/v1/accounts` | `GET` | List user accounts. |
| `/operator/v1/accounts/{account_id}` | `DELETE` | Delete an account with its keys, sessions and quota counters. |
| `/operator/v1/accounts/{account_id}/keys` | `GET` | List a user account's keys. |
| `/operator/v1/accounts/{account_id}/sessions` | `GET` | List a user account's sessions (metadata only). |
| `/operator/v1/accounts/{account_id}/disable` | `POST` | Disable a user account. |
| `/operator/v1/accounts/{account_id}/enable` | `POST` | Re-enable a user account. |
| `/operator/v1/accounts/{account_id}/daily-cap` | `POST` | Override one account's request cap until the next UTC midnight. Refused with `409 pool_low_water` while the pool is at its low-water mark. |
| `/operator/v1/config` | `GET`, `PATCH` | Read and change runtime-tunable settings. |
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
| `/operator/v1/usage/recent` | `GET` | Recent requests filtered by `outcome`, `provider`, `account_id` and `since`. |
| `/ops/overview` | `GET` | Pool, per-provider key states, in-flight count and breaker state, live sessions and the recent request mix. A section is `null` when its source is down. |
| `/metrics` | `GET` | Prometheus text: `pgw_requests_total`, `pgw_provider_inflight`, `pgw_pool_keys`, `pgw_sessions_inflight`. Scrape with an operator bearer token. |
| `/operator/v1/live` | `GET` | Live request steps after a cursor, for the Live Flow page. Recorded only while a page is polling; metadata only. |
| `/operator/v1/calls` | `GET` | The newest finished requests, each with every key and model it tried. |
| `/operator/v1/system` | `GET` | Process and Redis health and retention. |
| `/operator/v1/metrics` | `GET` | Prometheus text format; scrape with an operator bearer token. |

`GET /healthz` and `GET /` are unauthenticated.

## Operator dashboard

`/dashboard/` is a static single-page app served by the same process. It has no auth of its own: it holds your operator key in `sessionStorage` and sends it as a bearer token, which the operator API authenticates as it does for any client. It is served under a strict Content-Security-Policy with framing disabled, and assets are sent `no-cache` so a redeployed bundle is picked up immediately.

Sections: **Overview**, **Live Flow**, **Supermode**, **Pool Keys**, **Utilization & Failover**, **Users**, **Usage**, **Sessions**, **Requests**, **Performance**, **Costs**, **Alerts**, **Audit & Export**, **System** and **Configuration**. Message content is never shown. See the [User Guide](docs/USER_GUIDE.md#operator-dashboard) for what each one does.

## Observability

Every request writes one structured JSON record to the `palimpsest.requests` logger, carrying the key chain that was attempted:

```json
{"timestamp": "2026-09-04T20:00:00Z", "request_id": "...", "account_id": "...", "session_id": "...", "model": "gpt-4o-mini", "status_code": 200, "latency_ms": 850, "outcome": "success", "chain": ["key_id_1"], "attempts": 1, "n": 4}
```

Prompt text is excluded by default. Set `PALIMPSEST_REQUEST_LOG_PROMPTS=true` to log the current turn's prompts; stored session history is never logged regardless.

## Development

The containerised loop is the primary path:

```bash
make dev      # hot reload against your working tree
make test     # the test suite in the dev container
make lint     # ruff in the dev container
```

Or on the host, without containers:

```bash
uv sync --frozen --extra dev
export PALIMPSEST_GATE_MASTER_KEY="<fernet key>"
export PALIMPSEST_REDIS_URL="redis://localhost:6379/0"
uv run uvicorn app.main:app --reload
```

Generate the master key with: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())`

### Layout

| Path | Purpose |
| :--- | :--- |
| `app/api/` | HTTP layer: user routes, operator routes, dashboard mount, error envelopes. |
| `app/pool/` | Provider key pool: registry, per-key state, quota reading. |
| `app/router/` | Quota-aware selection, error classification, bounded failover. |
| `app/session/` | Per-user session store and the per-turn lock. |
| `app/context/` | Failover context reconstruction - the verbatim window handed to a replacement provider. |
| `app/settlement/` | Single settlement point: admission, metering, quota reads. |
| `app/usage/` | Token counters, hourly and daily statistics, operator-set prices. |
| `app/alerts.py`, `app/audit.py` | Alert rules and webhook delivery; the operator audit trail. |
| `app/static/dashboard/` | Operator dashboard bundle (vanilla HTML/JS/CSS). |
| `docker/entrypoint.sh` | Generates and persists the master and operator keys, then drops privileges. |
| `logos/` | Brand assets and every icon and logo size made from them. |

## Security notes

- `.env` holds real secrets and is gitignored. `.dockerignore` keeps it out of the build context and out of the image.
- Provider credentials and operator keys are Fernet-encrypted at rest in Redis. Raw key material is returned only once, at creation.
- Redis is not published to the host - it is reachable only on the compose network, and holds encrypted credentials.
- The generated master key lives in the `gateway_secrets` volume. Losing it makes every stored credential undecryptable; see the notes above.
- `PALIMPSEST_CORS_ORIGINS` defaults to none. The dashboard is same-origin and non-browser clients ignore CORS, so nothing extra is needed. Add a JSON array only if a browser app on another origin must call the gateway.
- Account signup is open by default. Before exposing the gateway, set `PALIMPSEST_ALLOW_SIGNUP=false` and a `PALIMPSEST_USER_DAILY_CAP`, so strangers cannot spend your provider keys.
- Prompts are forwarded to the providers behind your keys and are subject to their terms and data handling.
- The gateway has no TLS of its own. Terminate TLS in front of it, and set `FORWARDED_ALLOW_IPS` to the proxy's address so `X-Forwarded-*` is trusted from it alone.

Report vulnerabilities privately to the maintainers rather than in a public issue.

## License

MIT licensed - see [LICENSE](LICENSE) for the full text.

## Need help?

- Report bugs / ask questions via [GitHub Issues](https://github.com/hammrouni/palimpsest-gateway/issues)
- Private vulnerability reports: send an email to the maintainers at `hammrouni.khaled@gmail.com`

