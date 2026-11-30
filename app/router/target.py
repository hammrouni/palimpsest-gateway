"""Which provider a model name points at.

A model string alone is not a unique identity: two providers can serve the same
name (``openai/gpt-oss-120b`` on Groq and on a custom OpenAI-compatible endpoint).
Each one has its own limits, context window, tool support and health, so they must
not be merged when it matters. Two rules keep that clear:

* A client may qualify a model with its provider, ``groq/openai/gpt-oss-120b``, to
  use only that provider's keys. The bare name keeps working and spreads over every
  provider that serves it. A name served as-is always wins over a prefix reading,
  so a model that really is called ``groq/foo`` is never misread.
* What the gateway learns about a model (and what supermode ranks) is kept per
  provider when more than one provider serves the name, and under the bare name
  when only one does, so nothing already learned is lost for the usual case.
"""
from __future__ import annotations

from app.pool.models import KeyRecord, KeyState, Provider
from app.pool.registry import PoolRegistry


def qualified(provider: Provider, model: str) -> str:
    """``<provider>/<model>``: the name a client uses to pin one provider."""
    return f"{provider.value}/{model}"


def providers_by_model(
    records: list[KeyRecord], serving: dict[str, frozenset[str]]
) -> dict[str, set[Provider]]:
    """For each model, the providers that have a non-suspended key serving it."""
    out: dict[str, set[Provider]] = {}
    for record in records:
        if record.state == KeyState.SUSPENDED:
            continue
        for model in serving[record.id]:
            out.setdefault(model, set()).add(record.provider)
    return out


def providers_listing_model(
    records: list[KeyRecord], serving: dict[str, frozenset[str]]
) -> dict[str, set[Provider]]:
    """For each model, every provider whose keys list it, suspended or not.

    The learning name must not flip when the last key of one provider is
    suspended: facts are keyed by this stable set, while routing still uses
    ``providers_by_model`` (serving keys only).
    """
    out: dict[str, set[Provider]] = {}
    for record in records:
        for model in serving[record.id]:
            out.setdefault(model, set()).add(record.provider)
    return out


async def display_name(registry: PoolRegistry, name: str) -> str:
    """The model name a client should see for a routing target.

    A provider prefix is dropped only when the pool resolves it as a provider
    pin (``groq/openai/gpt-oss-120b`` -> ``openai/gpt-oss-120b``). A name served
    as-is, such as ``openai/gpt-oss-120b`` on Groq, is returned unchanged.
    """
    _provider, model = await resolve_target(registry, name)
    return model


def target_name(provider: Provider, model: str, providers: set[Provider] | None) -> str:
    """The name for one provider's model: qualified only when the name is ambiguous."""
    if providers is not None and len(providers) > 1:
        return qualified(provider, model)
    return model


def split_target(
    requested: str, providers: dict[str, set[Provider]]
) -> tuple[Provider | None, str]:
    """``(provider, model)`` for a requested name; provider is None for a bare name."""
    if requested in providers:
        return None, requested
    for provider in Provider:
        prefix = provider.value + "/"
        if requested.startswith(prefix):
            rest = requested[len(prefix):]
            if provider in providers.get(rest, ()):
                return provider, rest
    return None, requested


async def resolve_target(
    registry: PoolRegistry, requested: str
) -> tuple[Provider | None, str]:
    """Read the pool and resolve ``requested`` (see ``split_target``)."""
    if "/" not in requested:
        return None, requested
    records = await registry.list()
    return split_target(requested, providers_by_model(records, registry.serving_models(records)))


async def learn_name(registry: PoolRegistry, provider: Provider, model: str) -> str:
    """The key learned facts for ``model`` on ``provider`` are stored under."""
    records = await registry.list()
    providers = providers_listing_model(records, registry.serving_models(records))
    return target_name(provider, model, providers.get(model))
