# Getting started

The first minutes with Palimpsest Gateway: add a provider key, create a user, make a call. Start from the [README](../README.md) quick start (clone and run), then continue here. For every setting see the [User Guide](USER_GUIDE.md).

## 1. Add a provider key

The gateway starts and serves its API without one. To serve `/v1/chat/completions`, give it a key:

```bash
echo 'PALIMPSEST_PROVIDER_API_KEY=sk-your-key' >> .env
docker compose up -d
```

On startup the gateway adds that key to the pool for provider `PALIMPSEST_PROVIDER_NAME` (default `openai`), serving model `PALIMPSEST_PROVIDER_MODEL` (default `gpt-4o-mini`). Clients request that exact model string. Restarting never adds it twice.

Better still, add pool keys through the dashboard or the Operator API - they are encrypted at rest and never returned after creation. `PALIMPSEST_PROVIDER_API_KEY` is the single-key shortcut.

## 2. Create a user and call it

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

## 3. Verify

```bash
curl http://localhost:8000/healthz
```

It should return `{"status":"ok"}`. Then open the dashboard and sign in with the operator key.

## Port and secret notes

- The gateway binds `127.0.0.1:8000` by default. It has no TLS and no rate limiting, so keep it on loopback. Set `PALIMPSEST_BIND=0.0.0.0` in `.env` to expose it deliberately, behind a proxy.
- `PALIMPSEST_PORT` changes the host port if 8000 is taken.
- Redis is not published to the host at all - the app reaches it over the compose network. That avoids colliding with a locally installed Redis and keeps an unauthenticated store off the network.
- **The generated master key is the root of trust for every stored credential.** It lives in the `gateway_secrets` volume. `make clean` and `docker compose down -v` destroy it, making every stored pool key permanently undecryptable. Back up that volume, or set your own `PALIMPSEST_GATE_MASTER_KEY` in `.env` so you control it.
