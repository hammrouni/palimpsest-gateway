"""Supermode: the gateway picks the model.

A request for ``palimpsest/supermode`` is served by the best model the pool can
serve right now, across every provider and key. "Best" is quality first:

1. Every model a non-suspended key serves is a contender, except models whose
   keys all have supermode turned off (those keys still serve direct requests).
2. Contenders that cannot take this request are dropped: a context window too
   small for the prompt, no vision for a request with images, no tool calling
   for a request with ``tools``.
3. A model name two providers serve is ranked once per provider, as
   ``<provider>/<model>``: their context windows, tool support and health differ.
   A name only one provider serves stays bare.
4. Models that failed many times without a single success are dropped: they are
   not chat models this pool can use. One success in a direct request brings them back.
5. The rest are ranked by quality tier, highest first. Ties go to the model with
   more ready keys, then the most capacity left (uncapped keys, then remaining
   daily cap), then the name.
6. Only models with a key that can serve them now are kept.

The candidate reads are shared across targets: the pool, the used counters, the
observed rate limits and the learned limits are read once per ranking, not once
per model, so a large catalogue does not make the pick slower.

The result is an ordered list: the first model serves the request and the
others are tried in turn when every key of the one before is exhausted.

Quality, context window and capabilities come from a built-in table matched on
the model id (``app.router.supermode_profiles``), corrected by what traffic has
taught the gateway (``app.router.learning``): a learned context window, vision
or tool support, and a quality penalty for models that fail often or were just
throttled. A score set from the dashboard (``app.router.supermode_scores``), or
``supermode_quality`` (``SUPERMODE_QUALITY`` in the environment), overrides the
starting score of any model; the dashboard wins, and the penalty still applies.
No provider is called to rank: the choice is made from what the gateway knows,
so it costs no latency and no quota.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import groupby

from app.config import get_settings
from app.pool.models import KeyState, Provider
from app.pool.registry import PoolRegistry
from app.router.learning import Learned, Needs, learned_many, needs_from
from app.router.selection import candidates_for_targets
from app.router.supermode_profiles import ModelProfile, profile_for
from app.router.supermode_scores import effective_scores
from app.router.target import providers_by_model, target_name
from app.schemas.chat import ChatCompletionRequest

SUPERMODE_MODEL = "palimpsest/supermode"


def is_supermode(model: str) -> bool:
    return model.strip().lower() == SUPERMODE_MODEL


def needs_of(request: ChatCompletionRequest) -> Needs:
    """Estimated prompt plus reply tokens, and the capabilities the request uses."""
    return needs_from(
        [m.model_dump(exclude_none=True) for m in request.messages],
        request.tools,
        request.max_completion_tokens or request.max_tokens,
    )


def _profile_of(model: str) -> ModelProfile:
    """The built-in profile, with the operator's ``supermode_profiles`` laid over it."""
    base = profile_for(model)
    override = get_settings().supermode_profiles.get(model)
    if not override:
        return base
    return ModelProfile(
        quality=base.quality,
        context=override["context"] if "context" in override else base.context,
        vision=override["vision"] if "vision" in override else base.vision,
        tools=override["tools"] if "tools" in override else base.tools,
    )


def _with_learned(profile: ModelProfile, learned: Learned) -> ModelProfile:
    """The built-in profile corrected by what traffic has proven."""
    return ModelProfile(
        quality=profile.quality,
        context=learned.context(profile.context),
        vision=profile.vision if learned.vision is None else learned.vision,
        tools=profile.tools if learned.tools is None else learned.tools,
    )


# A model that has failed this many times without one success is not a chat model
# this pool can use (a speech or embedding model, a name the provider does not
# offer): leave it out instead of spending a retry on it for every request.
_NEVER_WORKED_AFTER = 10


def _never_worked(facts: Learned) -> bool:
    return facts.ok == 0 and facts.fail >= _NEVER_WORKED_AFTER


def _fits(profile: ModelProfile, needs: Needs) -> bool:
    if needs.vision and not profile.vision:
        return False
    if needs.tools and profile.tools is False:
        return False
    return profile.context is None or needs.tokens <= profile.context


def _capacity(candidates: list) -> float:
    """Capacity left for a model: infinite with an uncapped key, else the cap sum."""
    if any(c.remaining_cap is None for c in candidates):
        return math.inf
    return float(sum(c.remaining_cap for c in candidates))


def _targets(
    records: list, serving: dict[str, frozenset[str]]
) -> dict[str, tuple[str, Provider]]:
    """Every servable target by name: ``name -> (model, provider)``.

    A model two providers serve appears once per provider, named
    ``<provider>/<model>``; one served by a single provider keeps its bare name.
    """
    providers = providers_by_model(records, serving)
    targets: dict[str, tuple[str, Provider]] = {}
    for model, serving_providers in providers.items():
        for provider in serving_providers:
            targets[target_name(provider, model, serving_providers)] = (model, provider)
    return targets


def _has_route(
    records: list, serving: dict[str, frozenset[str]], model: str, provider: Provider
) -> bool:
    """Whether a key that may serve supermode traffic still lists ``model``.

    A paused or spent key counts: the model is left out because no key is ready,
    not because the operator turned it off for supermode. Only keys whose
    supermode flag is off are excluded here.
    """
    return any(
        record.state != KeyState.SUSPENDED
        and record.supermode
        and record.provider == provider
        and model in serving[record.id]
        for record in records
    )


def _supermode_keys(records: list) -> frozenset[str]:
    """Keys supermode may use; the rest still serve direct requests."""
    return frozenset(record.id for record in records if record.supermode)


def _score_override(name: str, model: str, overrides: dict[str, int]) -> int | None:
    """The operator's score for this exact target, else for the model name."""
    return overrides.get(name, overrides.get(model))


def _rank_key(candidates: list, capacity: float) -> tuple:
    """Tie-break after quality: more ready keys, then more room, then the name.

    ``capacity`` is infinite as soon as one key is uncapped, so it alone cannot
    tell a model with one key from one with five. More ready keys means more
    places the request can go before supermode has to move on.
    """
    return (-len(candidates), -capacity)


async def rank_models(
    registry: PoolRegistry,
    needs: Needs,
    limit: int | None = None,
    exclude: frozenset[str] = frozenset(),
) -> list[str]:
    """Models able to serve ``needs`` now, best first; at most ``limit`` of them.

    Read live: a key paused a moment ago (out of credits, throttled) is already
    left out, so asking again after a failure gives the next model that can
    really serve, whatever provider it is on. ``exclude`` drops models tried.
    Keys whose operator turned supermode off are read for the model list but are
    never candidates themselves.
    """
    if limit is None:
        limit = get_settings().supermode_fallback_models + 1
    records = await registry.list()
    serving = registry.serving_models(records)
    targets = {
        name: target for name, target in _targets(records, serving).items() if name not in exclude
    }
    candidates_by_target = await candidates_for_targets(
        registry, targets, records, allowed_keys=_supermode_keys(records)
    )
    learned = await learned_many(registry.redis, sorted(targets))
    overrides = await effective_scores(registry.redis)
    contenders = []
    for name, (model, _provider) in targets.items():
        facts = learned[name]
        profile = _with_learned(_profile_of(model), facts)
        if _fits(profile, needs) and not _never_worked(facts):
            base = _score_override(name, model, overrides)
            quality = profile.quality if base is None else base
            contenders.append((quality - facts.penalty(), name))
    contenders.sort(key=lambda item: (-item[0], item[1]))

    ranked: list[str] = []
    for _quality_tier, tier in groupby(contenders, key=lambda item: item[0]):
        scored = []
        for _, name in tier:
            candidates = candidates_by_target.get(name) or []
            if candidates:
                scored.append((*_rank_key(candidates, _capacity(candidates)), name))
        ranked.extend(name for *_, name in sorted(scored))
        if len(ranked) >= limit:
            break
    return ranked[:limit]


@dataclass(frozen=True)
class RankEntry:
    """One served model as supermode sees it for a given request."""

    model: str
    providers: tuple[str, ...]
    base_quality: int  # the built-in table's score
    override: int | None  # the operator's score for this exact model, if any
    penalty: int  # points taken off for failures, throttles, refused requests
    score: int  # what the ranking uses: (override or base) minus penalty
    context: int | None  # tokens it holds (table, corrected by what was learned)
    vision: bool
    tools: bool | None
    keys_ready: int
    capacity: float | None  # remaining daily cap over its ready keys; None = uncapped
    reason: str | None  # why it was left out: context, vision, tools, never_worked, no_key_ready, supermode_off
    learned: Learned

    @property
    def ranked(self) -> bool:
        return self.reason is None


async def explain_ranking(registry: PoolRegistry, needs: Needs) -> list[RankEntry]:
    """Every served model with its score and, if dropped, why: ranked first, best first.

    The same rules as ``rank_models``, but nothing is cut short, for the dashboard.
    """
    records = await registry.list()
    serving = registry.serving_models(records)
    targets = _targets(records, serving)
    candidates_by_target = await candidates_for_targets(
        registry, targets, records, allowed_keys=_supermode_keys(records)
    )
    learned = await learned_many(registry.redis, sorted(targets))
    overrides = await effective_scores(registry.redis)

    entries: list[RankEntry] = []
    for name in sorted(targets):
        model, provider = targets[name]
        facts = learned[name]
        base = _profile_of(model)
        profile = _with_learned(base, facts)
        reason = None
        if needs.vision and not profile.vision:
            reason = "vision"
        elif needs.tools and profile.tools is False:
            reason = "tools"
        elif profile.context is not None and needs.tokens > profile.context:
            reason = "context"
        elif _never_worked(facts):
            reason = "never_worked"
        candidates = candidates_by_target.get(name) or []
        if reason is None and not candidates:
            # Distinguish "every key is paused or spent" from "the operator
            # turned this model's keys off for supermode": both leave it out,
            # for different reasons and fixes.
            reason = (
                "no_key_ready"
                if _has_route(records, serving, model, provider)
                else "supermode_off"
            )
        if reason is not None:
            candidates = []
        capacity = _capacity(candidates) if candidates else 0.0
        override = _score_override(name, model, overrides)
        quality = base.quality if override is None else override
        entries.append(
            RankEntry(
                model=name,
                providers=(provider.value,),
                base_quality=base.quality,
                override=override,
                penalty=facts.penalty(),
                score=quality - facts.penalty(),
                context=profile.context,
                vision=profile.vision,
                tools=profile.tools,
                keys_ready=len(candidates),
                capacity=None if math.isinf(capacity) else capacity,
                reason=reason,
                learned=facts,
            )
        )
    entries.sort(
        key=lambda e: (
            not e.ranked,
            -e.score,
            -e.keys_ready,
            0 if e.capacity is None else 1,
            -(e.capacity or 0.0),
            e.model,
        )
    )
    return entries
