"""Operator view of every model name clients can call: ``GET /v1/operator/pool/models``.

``GET /v1/models`` is what a client sees. This is the operator's side of it: each
name with the providers that serve it and how many of their keys can take a call
right now, including names a client cannot use at the moment (every key serving
them is suspended). Metadata only, never key material.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends

from app.api.deps import get_store
from app.api.operator_deps import get_current_operator
from app.config import get_settings
from app.pool.models import KeyState
from app.pool.registry import PoolRegistry
from app.router.groups import GROUP_PREFIX, GroupStore
from app.router.supermode import SUPERMODE_MODEL
from app.router.target import providers_by_model, qualified
from app.store.redis_store import RedisStore

router = APIRouter(prefix="/v1/operator/pool/models", tags=["pool"])


def _status(states: list[KeyState]) -> str:
    """``available`` if a key is active, ``waiting`` if all are cooling or spent,
    ``paused`` if every serving key is suspended."""
    if KeyState.ACTIVE in states:
        return "available"
    if any(s != KeyState.SUSPENDED for s in states):
        return "waiting"
    return "paused"


@router.get("")
async def list_pool_models(
    store: Annotated[RedisStore, Depends(get_store)],
    operator: Annotated[dict, Depends(get_current_operator)],
) -> dict[str, Any]:
    registry = PoolRegistry(store.redis)
    records = await registry.list()
    serving = registry.serving_models(records)
    multi = providers_by_model(records, serving)
    expose = get_settings().list_provider_models

    by_model: dict[str, list] = {}
    for record in records:
        for model in serving[record.id]:
            by_model.setdefault(model, []).append(record)

    rows: list[dict[str, Any]] = []
    for model in sorted(by_model):
        keys = by_model[model]
        providers = sorted({k.provider.value for k in keys})
        status = _status([k.state for k in keys])
        rows.append(
            {
                "id": model,
                "kind": "model",
                "status": status,
                "listed": status != "paused",
                "providers": providers,
                "keys_total": len(keys),
                "keys_active": sum(k.state == KeyState.ACTIVE for k in keys),
                # What a client types to pin one provider; always routable.
                "pinned": sorted({qualified(k.provider, model) for k in keys})
                if len(multi.get(model, ())) > 1
                else [],
                "pinned_listed": expose and len(multi.get(model, ())) > 1,
            }
        )

    if any(r["listed"] for r in rows):
        rows.append(
            {
                "id": SUPERMODE_MODEL, "kind": "supermode", "status": "available", "listed": True,
                "providers": [], "keys_total": 0, "keys_active": 0, "pinned": [], "pinned_listed": False,
            }
        )
        state_of = {r.id: r.state for r in records}
        for group in await GroupStore(store.redis).list():
            # Listed like GET /v1/models: at least one member key is not suspended.
            states = [
                state_of[m.key_id]
                for m in group.members
                if state_of.get(m.key_id, KeyState.SUSPENDED) != KeyState.SUSPENDED
            ]
            if states:
                rows.append(
                    {
                        "id": GROUP_PREFIX + group.name, "kind": "group", "status": _status(states),
                        "listed": True, "providers": [], "keys_total": len(states),
                        "keys_active": states.count(KeyState.ACTIVE), "pinned": [], "pinned_listed": False,
                    }
                )
    return {"object": "list", "data": rows}
