"""LGIM router — spec §22 (build slice S4). Mounted at ``/api/lgim``.

Runs (insert and update, by ``action``) go through ``_shared`` like every tool; the
deal list, the status table and the lookup are plain REST.
"""
from typing import Any, Dict

from fastapi import APIRouter, HTTPException

import lgim_store
from config_manager import get_active_env, load_environments
from engines.lgim_engine import STATUS_TABLE, STATUSES, deal_warning, run_lgim, transition_warning
from engines.lgim_lookup import LookupFailed, lookup as lookup_deal
from routers._shared import get_tool_status, start_tool_run, stop_tool_run, stream_tool_run

router = APIRouter()


@router.post("/run")
async def start(params: Dict[str, Any]):
    return start_tool_run("lgim", params, run_lgim)


@router.get("/stream/{run_id}")
async def stream(run_id: str):
    return stream_tool_run(run_id)


@router.post("/stop/{run_id}")
async def stop(run_id: str):
    return stop_tool_run(run_id)


@router.get("/status/{run_id}")
async def status(run_id: str):
    return get_tool_status(run_id)


def _store_call(fn, *args, **kwargs):
    """A corrupt store raises rather than reading as empty (§22.8) — say so, don't 500."""
    try:
        return fn(*args, **kwargs)
    except RuntimeError as exc:
        raise HTTPException(500, str(exc))


@router.get("/deals")
def deals():
    """The store, filtered to the active environment (§22.9, §22.10). Each deal carries
    the §22.2 warning for every target, judged as the engine will judge it."""
    env_name = load_environments().get("active", "")
    out = _store_call(lgim_store.list_deals, env_name)
    for d in out:
        statuses = [t["status"] for t in d["tranches"]]
        d["transition_warnings"] = {s: deal_warning(statuses, s) for s in STATUSES}
    return {"env": env_name, "deals": out}


@router.get("/statuses")
def statuses():
    """The §22.2 sequence and the warning rule, both from ``lgim_engine`` — the one
    place they live. The rule is served as a full current × target matrix."""
    return {
        "statuses": [{"status": s, "position": p, "stage": st, "deal_status": d,
                      "book_status": b} for s, p, st, d, b in STATUS_TABLE],
        "warnings": {c: {t: transition_warning(c, t) for t in STATUSES} for c in STATUSES},
    }


@router.get("/lookup/{store_id}")
def lookup(store_id: str):
    """The platform's view of one stored live deal (§22.4). Plain REST, no SSE."""
    envs = load_environments()
    env_name = envs.get("active", "")
    deal = _store_call(lgim_store.get_deal, store_id)
    if deal is None:
        raise HTTPException(404, f"No stored LGIM deal {store_id!r}")
    if deal.get("env") != env_name:
        raise HTTPException(409, f"Deal {store_id} belongs to environment "
                                 f"{deal.get('env')!r}, not {env_name!r}")
    if deal.get("dry_run"):
        raise HTTPException(400, f"Deal {store_id} was a dry run — it is not on the platform")
    try:
        return lookup_deal(deal, get_active_env(envs))
    except LookupFailed as exc:
        raise HTTPException(exc.status, str(exc))
