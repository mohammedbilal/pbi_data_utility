"""LGIM deal store — spec §22.8 (build slice S3).

``lgim_deals.json`` in ``STATE_DIR``: every deal the LGIM tab created, so an update can
re-send the **full tranche** (§22.3) with the same ``ISSUANCE_DATA_KEY``. Only deals in
here can be updated (§22.3, S2) — the store is what makes a deal updatable at all.

Shape::

    {"version": 1,
     "deals": {"<id>": {
        "id", "env", "dry_run", "issuer", "ticker", "created", "updated",
        "status",                      # last-sent source status (§22.2 position source)
        "mixed",                       # True when the tranches' statuses disagree (a NACK
                                       # or Stop mid-update) — then "status" overstates
        "status_history": [{"status", "action", "run_id", "dry_run", "ts"}],
        "tranches": [{"key", "status", "sent", "payload"}]}}}

Two differences from ``history_manager`` (the JSON-store pattern this follows):

* **Atomic writes** — a temp file in the same folder, then ``os.replace``. A crash
  mid-write leaves the old file whole.
* **A corrupt file raises instead of reading as empty.** History can lose a run; this
  store cannot lose a deal, and treating garbage as ``{}`` would let the next write
  replace every stored deal with one.

The engine writes per tranche: a live insert or update records a tranche only **after
its ACK**, so the store never claims the platform holds something it NACKed.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from paths import STATE_DIR

STORE_PATH = STATE_DIR / "lgim_deals.json"      # tests repoint this at a temp file
VERSION = 1
# Dry-run deals reach nothing, so only the newest are kept; live deals are never
# pruned — dropping one would make a deal on the platform un-updatable.
MAX_DRY_RUN_DEALS = 200
# Seconds to wait after each refused rename before trying again (see _replace): about
# 1.5 s in all, far longer than a scanner holds a just-written file.
REPLACE_RETRY_WAITS = (0.05, 0.1, 0.2, 0.4, 0.8)

_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load() -> Dict[str, Any]:
    if not STORE_PATH.exists():
        return {"version": VERSION, "deals": {}}
    try:
        data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"LGIM deal store {STORE_PATH} is unreadable ({exc}) — "
                           f"fix or move it; it was not overwritten") from exc
    if not isinstance(data, dict) or not isinstance(data.get("deals"), dict):
        raise RuntimeError(f"LGIM deal store {STORE_PATH} has an unexpected shape — "
                           f"fix or move it; it was not overwritten")
    return data


def _replace(src: str, dst: Path) -> None:
    """``os.replace`` that rides out Windows' transient sharing lock.

    On Windows a rename over a file that something else has open for a moment — an
    antivirus scan or the search indexer, typically just after the file was written —
    fails with ``PermissionError`` (WinError 5). That isn't a real error; a few tries a
    short way apart get through. A lock that outlasts the retries re-raises as before."""
    for wait in REPLACE_RETRY_WAITS:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(wait)
    os.replace(src, dst)                   # last try: its error propagates


def _save(data: Dict[str, Any]) -> None:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".lgim_deals.", suffix=".tmp", dir=STORE_PATH.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())          # on disk before the rename, or a crash can
        _replace(tmp, STORE_PATH)          # leave the renamed file empty
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _summary(deal: Dict[str, Any]) -> Dict[str, Any]:
    """A deal without its payloads — what a list needs."""
    out = {k: v for k, v in deal.items() if k != "tranches"}
    out["tranches"] = [{k: v for k, v in t.items() if k != "payload"} for t in deal["tranches"]]
    return out


def list_deals(env: Optional[str] = None, *, live_only: bool = False) -> List[Dict[str, Any]]:
    """Deals newest first, without payloads. ``env`` filters to one environment, so
    deals from another environment are never offered (§22.9, §22.10)."""
    with _lock:
        deals = list(_load()["deals"].values())
    deals = [d for d in deals if (env is None or d.get("env") == env)
             and not (live_only and d.get("dry_run"))]
    deals.sort(key=lambda d: d.get("updated") or "", reverse=True)
    return [_summary(d) for d in deals]


def get_deal(store_id: str) -> Optional[Dict[str, Any]]:
    """One deal with its stored payloads (a copy — mutate freely)."""
    with _lock:
        deal = _load()["deals"].get(store_id)
    return copy.deepcopy(deal) if deal else None


def _history(deal: Dict[str, Any], status: str, action: str, run_id: str, dry_run: bool,
             ts: str) -> None:
    """One history entry per run, written with the run's first recorded tranche."""
    hist = deal["status_history"]
    if not hist or hist[-1].get("run_id") != run_id:
        hist.append({"status": status, "action": action, "run_id": run_id,
                     "dry_run": dry_run, "ts": ts})
    deal["status"] = status
    deal["updated"] = ts


def create_deal(env: str, dry_run: bool, payload: Dict[str, Any], run_id: str) -> str:
    """Store a new deal with its first sent tranche; returns the deal's store id."""
    det = payload["DETAILS"]
    ts = _now()
    store_id = uuid.uuid4().hex[:8]
    deal = {
        "id": store_id, "env": env, "dry_run": bool(dry_run),
        "issuer": det["ISSUER_NAME"], "ticker": det["ISSUER_TICKER"],
        "created": ts, "updated": ts, "status": det["TRANCHE_STATUS"], "mixed": False,
        "status_history": [],
        "tranches": [{"key": det["ISSUANCE_DATA_KEY"], "status": det["TRANCHE_STATUS"],
                      "sent": ts, "payload": copy.deepcopy(payload)}],
    }
    _history(deal, det["TRANCHE_STATUS"], "insert", run_id, bool(dry_run), ts)
    with _lock:
        data = _load()
        while store_id in data["deals"]:           # 8 hex chars — vanishingly rare
            store_id = deal["id"] = uuid.uuid4().hex[:8]
        data["deals"][store_id] = deal
        dry = sorted((d for d in data["deals"].values() if d.get("dry_run")),
                     key=lambda d: d.get("updated") or "", reverse=True)
        for old in dry[MAX_DRY_RUN_DEALS:]:
            del data["deals"][old["id"]]
        _save(data)
    return store_id


def record_sent(store_id: str, payload: Dict[str, Any], run_id: str, action: str) -> None:
    """Record one sent tranche: added if its key is new (the rest of an insert), else
    its stored payload and status are replaced (an update)."""
    det = payload["DETAILS"]
    key, status, ts = det["ISSUANCE_DATA_KEY"], det["TRANCHE_STATUS"], _now()
    with _lock:
        data = _load()
        deal = data["deals"].get(store_id)
        if deal is None:
            raise KeyError(f"no LGIM deal {store_id!r} in the store")
        entry = {"key": key, "status": status, "sent": ts, "payload": copy.deepcopy(payload)}
        for i, t in enumerate(deal["tranches"]):
            if t["key"] == key:
                deal["tranches"][i] = entry
                break
        else:
            deal["tranches"].append(entry)
        _history(deal, status, action, run_id, deal["dry_run"], ts)
        deal["mixed"] = len({t["status"] for t in deal["tranches"]}) > 1
        _save(data)


def live_tickers_and_issuers(env: str) -> tuple:
    """(tickers, issuer names) of the **live** deals in ``env``. A new live insert avoids
    both: an issuer already on the platform would make the issuer-name lookup (§22.4)
    ambiguous, and a shared ticker would make two issuers look like one. Dry-run deals
    never reached the platform, so they reserve nothing."""
    deals = list_deals(env, live_only=True)
    return {d["ticker"] for d in deals}, {d["issuer"] for d in deals}
