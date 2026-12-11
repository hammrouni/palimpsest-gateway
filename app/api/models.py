"""OpenAI-compatible model listing: ``GET /v1/models`` and ``GET /v1/models/{id}``.

The model strings served by pool keys that are not suspended, plus
``palimpsest/supermode`` when any is. ``owned_by`` is fixed and the listing names
no provider, unless ``list_provider_models`` is on: a model that two or more
providers serve is then also listed as ``<provider>/<model>`` per provider, so a
client can pin one. Requests with that prefix route either way.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path

from app.api.deps import get_current_account, get_store
from app.config import get_settings
from app.errors import GatewayError
from app.pool.models import KeyState
from app.pool.registry import PoolRegistry
from app.router.groups import GROUP_PREFIX, GroupStore
from app.router.supermode import SUPERMODE_MODEL
from app.router.target import providers_by_model, qualified
from app.store.redis_store import RedisStore

router = APIRouter(prefix="/v1/models", tags=["models"])

_OWNER = "palimpsest"


async def _served_models(store: RedisStore) -> list[dict]:
    """One OpenAI model object per distinct model string, sorted by id."""
    created: dict[str, int] = {}
    registry = PoolRegistry(store.redis)
    records = await registry.list()
    serving = registry.serving_models(records)
    providers = providers_by_model(records, serving)
    expose = get_settings().list_provider_models
    for record in records:
        if record.state == KeyState.SUSPENDED:
            continue
        stamp = int(record.created_at.timestamp())
        for model in serving[record.id]:
            created[model] = min(stamp, created.get(model, stamp))
            if expose and len(providers[model]) > 1:
                pinned = qualified(record.provider, model)
                created[pinned] = min(stamp, created.get(pinned, stamp))
    if created:
        # Supermode is served whenever anything is: the gateway picks the model.
        created[SUPERMODE_MODEL] = min(created.values())
        # Operator-defined key groups are model names too (group:<name>).
        active = {r.id for r in records if r.state != KeyState.SUSPENDED}
        for group in await GroupStore(store.redis).list():
            if any(m.key_id in active for m in group.members):
                created[GROUP_PREFIX + group.name] = created[SUPERMODE_MODEL]
    return [
        {"id": model, "object": "model", "created": created[model], "owned_by": _OWNER}
        for model in sorted(created)
    ]


@router.get("")
async def list_models(
    store: Annotated[RedisStore, Depends(get_store)],
    account: Annotated[dict, Depends(get_current_account)],
) -> dict:
    """Models the gateway can currently serve, in the OpenAI list format."""
    return {"object": "list", "data": await _served_models(store)}


@router.get("/{model_id:path}")
async def get_model(
    model_id: Annotated[str, Path()],
    store: Annotated[RedisStore, Depends(get_store)],
    account: Annotated[dict, Depends(get_current_account)],
) -> dict:
    """One model object, or 404 ``model_not_found`` if the pool does not serve it."""
    for model in await _served_models(store):
        if model["id"] == model_id:
            return model
    raise GatewayError(
        message=f"The model '{model_id}' does not exist.",
        status_code=404,
        error_type="invalid_request_error",
        code="model_not_found",
    )
