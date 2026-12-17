"""LGIM deal lookup — spec §22.4 (build slice S4).

``GET /gwf/REQ_DEAL_INFORMATION?REQUEST.ISSUER_NAME=…`` as ``TRPUser``: the platform's
view of a deal the tool created. It is **never needed to send** anything (§22.3); it
shows, per tranche, the platform's ``DEAL_STATUS`` / ``BOOK_STATUS`` and the **stage**
those two pin (§22.2), next to the status the store last sent.

Plain request/response — no SSE, no run. Split so everything but the HTTP call is
testable offline against ``tests/fixtures/lgim_lookup_response.json``:

* ``stage_for``       — (deal status, book status) → stage, or None for an unknown pair
* ``parse_response``  — the reply → (deal ids, a flat list of platform tranches)
* ``match``           — platform tranches ↔ stored tranches (the rule is in §22.4.3)
* ``effective_status``— §22.8: the warning uses the later of stored and platform
* ``lookup``          — the whole thing for one stored deal
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from engines.lgim_engine import STATUSES, STATUS_TABLE, _authenticate, deal_warning
from engines.url_utils import join_url, normalize_host

# §22.2 fact: the 8 stages map to 8 *distinct* (deal status, book status) pairs.
STAGE_BY_PAIR: Dict[Tuple[str, str], int] = {(d, b): s for _, _, s, d, b in STATUS_TABLE}
STAGE_OF: Dict[str, int] = {row[0]: row[2] for row in STATUS_TABLE}
# The lowest-position status of each stage — what "the platform is at stage N" can be
# taken to mean without overstating it (the lookup cannot see the position in a stage).
FIRST_OF_STAGE: Dict[int, str] = {}
for _st, _pos, _stage, _d, _b in STATUS_TABLE:
    FIRST_OF_STAGE.setdefault(_stage, _st)


class LookupFailed(Exception):
    """A lookup that could not be answered; ``status`` is the HTTP code to return."""

    def __init__(self, msg: str, status: int = 502) -> None:
        super().__init__(msg)
        self.status = status


def stage_for(deal_status: Any, book_status: Any) -> Optional[int]:
    return STAGE_BY_PAIR.get((str(deal_status or "").strip(), str(book_status or "").strip()))


def _tenor(v: Any) -> str:
    """'5Y', '5.0Y', ' 5y ' → '5Y'; anything else is compared as written, upper-cased."""
    s = str(v or "").strip().upper()
    try:
        n = float(s[:-1]) if s.endswith("Y") else None
    except ValueError:
        n = None
    return s if n is None else f"{n:g}Y"


def _ccy(v: Any) -> str:
    return str(v or "").strip().upper()


def parse_response(body: Any) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """(deal ids, platform tranches) — the reply flattened to one dict per tranche, every
    deal included. ``REPLY`` is a list in the sample; a bare object is accepted too.
    A NACK — an ``ERROR`` entry or ``EVENT_NACK``, which the handler can send with a
    200 (as ``lgim_engine._post`` knows) — or a malformed reply raises, so neither can
    read as "the platform has no deals"."""
    if not isinstance(body, dict):
        raise LookupFailed("Lookup reply is not a JSON object")
    errors = body.get("ERROR")
    if errors or body.get("MESSAGE_TYPE") == "EVENT_NACK":
        errs = (errors if isinstance(errors, list) else [errors]) if errors else []
        errs = errs or ["EVENT_NACK"]
        texts = [str(e.get("TEXT", e)) if isinstance(e, dict) else str(e) for e in errs]
        raise LookupFailed("Lookup NACK — " + " | ".join(texts))
    if "REPLY" not in body:
        raise LookupFailed(f"Unexpected lookup reply ({body.get('MESSAGE_TYPE')!r}, "
                           f"no REPLY): {str(body)[:300]}")
    replies = body.get("REPLY") or []
    if isinstance(replies, dict):
        replies = [replies]
    deal_ids: List[Any] = []
    out: List[Dict[str, Any]] = []
    try:
        for reply in replies:
            for deal in reply.get("DEALS") or []:
                deal_ids.append(deal.get("DEAL_ID"))
                for t in deal.get("TRANCHES") or []:
                    det = t.get("TRANCHE_DETAILS") or {}
                    deal_st, book_st = det.get("DEAL_STATUS"), det.get("BOOK_STATUS")
                    out.append({
                        "deal_id": deal.get("DEAL_ID"),
                        "issuer": deal.get("ISSUER_NAME"),
                        "issuance_key": t.get("ISSUANCE_KEY"),
                        "display_name": t.get("TRANCHE_DISPLAY_NAME"),
                        "currency": t.get("CURRENCY_CODE") or t.get("TRANCHE_CURRENCY"),
                        "tenor": t.get("TENOR") or det.get("PRELIMINARY_SECURITY_TENOR"),
                        "deal_status": deal_st,
                        "book_status": book_st,
                        "stage": stage_for(deal_st, book_st),
                        "figis": [s.get("FIGI") for s in t.get("SECURITIES") or []
                                  if s.get("FIGI")],
                        # The platform's own security ids (UUID + "ISLO1", §22.4.2): an
                        # update must name them to update a security, not add one (§22.18).
                        "security_ids": {s["FIGI"]: s["ISSUANCE_SECURITY_ID"]
                                         for s in t.get("SECURITIES") or []
                                         if s.get("FIGI") and s.get("ISSUANCE_SECURITY_ID")},
                    })
    except (AttributeError, TypeError) as exc:   # a list where an object was expected
        raise LookupFailed(f"Lookup reply has an unexpected shape ({exc})")
    return deal_ids, out


def _stored_figis(payload: Dict[str, Any]) -> set:
    det = payload.get("DETAILS") or {}
    return {v for k, v in det.items() if (k == "FIGI" or k.endswith("_FIGI")) and v}


def match(stored: List[Dict[str, Any]], platform: List[Dict[str, Any]]
          ) -> Tuple[Dict[int, Tuple[int, str]], List[str]]:
    """Pair each stored tranche with at most one platform tranche (§22.4.3).

    1. **FIGI** — a security FIGI the platform returns equals one this tranche sent
       (flat ``FIGI`` or a ``SEC_*_FIGI``). Exact identity, immune to other deals.
    2. **Currency + tenor** — only for a stored tranche FIGI left unmatched, and only
       *inside our deal*: the platform deal(s) FIGI already matched, or — when FIGI
       matched nothing — the reply's only deal, **if it carries no FIGIs at all**. A
       deal whose FIGIs are all foreign is someone else's (the Bonds pools share
       issuers, §22.4.2), and with several deals there is no telling which is ours, so
       in both cases nothing is guessed. Within that scope it
       needs exactly one unclaimed tranche with the pair (tenors are distinct within
       a tool-made deal); more is *ambiguous* and not matched.

    Returns ({stored index: (platform index, rule)}, warnings).
    """
    pairs: Dict[int, Tuple[int, str]] = {}
    claimed: set = set()
    warnings: List[str] = []
    ambiguous: set = set()
    for i, t in enumerate(stored):
        figis = _stored_figis(t["payload"])
        hits = [j for j, p in enumerate(platform)
                if j not in claimed and figis.intersection(p["figis"])]
        if len(hits) == 1:
            pairs[i] = (hits[0], "figi")
            claimed.add(hits[0])
        elif len(hits) > 1:
            ambiguous.add(i)                          # not re-tried by currency + tenor
            warnings.append(f"{t['key']}: its FIGI is on {len(hits)} platform tranches — "
                            f"not matched")
    ours = {platform[j]["deal_id"] for j, _ in pairs.values()}
    if not ours:
        all_deals = {p["deal_id"] for p in platform}
        if len(all_deals) == 1 and not any(p["figis"] for p in platform):
            ours = all_deals
        else:
            ours = set()
            if len(all_deals) == 1:
                warnings.append("The issuer's only platform deal carries none of this "
                                "deal's FIGIs — taken to be another deal, nothing matched")
    for i, t in enumerate(stored):
        if i in pairs or i in ambiguous:
            continue
        det = t["payload"].get("DETAILS") or {}
        want = (_ccy(det.get("TRANCHE_CURRENCY") or det.get("CURRENCY_CODE")),
                _tenor(det.get("PRELIMINARY_SECURITY_TENOR")))
        hits = [j for j, p in enumerate(platform)
                if j not in claimed and p["deal_id"] in ours
                and (_ccy(p["currency"]), _tenor(p["tenor"])) == want]
        if len(hits) == 1:
            pairs[i] = (hits[0], "currency+tenor")
            claimed.add(hits[0])
        elif len(hits) > 1:
            warnings.append(f"{t['key']}: {len(hits)} platform tranches are "
                            f"{want[0]} {want[1]} — ambiguous, not matched")
    return pairs, warnings


def effective_status(stored: str, platform_stage: Optional[int]) -> str:
    """§22.8: when stored and platform disagree, the warning uses the later of the two.

    The platform gives a stage, not a position within it, so a platform that is ahead
    stands for the **first** status of its stage: a target below that is certainly
    backward, and — when every tranche agrees — the first status itself is a re-send
    or backward, so it warns. A target later in the stage cannot be judged and does not
    warn. When the tranches' effective statuses differ (one matched and ahead, another
    missing or behind), ``deal_warning``'s per-tranche rule applies: only a move below
    the most advanced warns, so re-sending that first status does not (§22.4.3)."""
    if platform_stage is None or platform_stage <= STAGE_OF.get(stored, 0):
        return stored
    return FIRST_OF_STAGE.get(platform_stage, stored)


def fetch(env: Dict[str, Any], issuer: str, token: str) -> Any:
    """The HTTP call. The name is percent-encoded by hand (``%20``, not ``+``), since
    the screenshot shows a raw space and a ``+`` might be taken literally."""
    url = (join_url(env.get("host_name", ""), "/gwf/REQ_DEAL_INFORMATION")
           + "?REQUEST.ISSUER_NAME=" + quote(issuer, safe=""))
    try:
        r = requests.get(url, headers={"Accept": "application/json",
                                       "SESSION_AUTH_TOKEN": token},
                         timeout=30, verify=env.get("verify_ssl", True))
    except requests.RequestException as exc:
        raise LookupFailed(f"Lookup connection error: {exc}")
    if r.status_code >= 400:
        raise LookupFailed(f"Lookup failed (HTTP {r.status_code}): {r.text[:300]}")
    try:
        return r.json()
    except ValueError:
        raise LookupFailed(f"Lookup reply is not JSON: {r.text[:300]}")


def lookup(deal: Dict[str, Any], env: Dict[str, Any],
           fetch_fn: Callable[[Dict[str, Any], str, str], Any] = fetch,
           token: Optional[str] = None) -> Dict[str, Any]:
    """The platform's view of one stored deal (a ``lgim_store.get_deal`` record).
    The caller has already checked the deal is live and in this environment. ``token``
    is a session the caller already holds (the update engine, §22.18); without one the
    lookup logs in itself."""
    notes: List[str] = []
    # Configuration gaps are the user's to fix (400); everything after is upstream (502).
    if not str(env.get("host_name") or "").strip():
        raise LookupFailed("This environment has no host_name — set it in Settings", 400)
    creds = env.get("credentials", {}).get("lgim") or {}
    if not creds.get("username") or not creds.get("password"):
        raise LookupFailed("The 'lgim' credential set in this environment is missing or "
                           "has no password — set credentials.lgim {username, password} "
                           "in environments.json", 400)
    try:
        normalize_host(env["host_name"])
    except ValueError as exc:
        raise LookupFailed(f"{exc} — fix it in Settings", 400)
    if not token:
        try:
            token = _authenticate(env, lambda *_: None)
        except (RuntimeError, ValueError) as exc:
            raise LookupFailed(str(exc))
    deal_ids, platform = parse_response(fetch_fn(env, deal["issuer"], token))
    pairs, warnings = match(deal["tranches"], platform)

    tranches, effective = [], []
    for i, t in enumerate(deal["tranches"]):
        det = t["payload"].get("DETAILS") or {}
        row = {"key": t["key"], "currency": det.get("TRANCHE_CURRENCY"),
               "tenor": det.get("PRELIMINARY_SECURITY_TENOR"),
               "stored_status": t["status"], "stored_stage": STAGE_OF.get(t["status"]),
               "matched_by": None, "issuance_key": None, "security_ids": {},
               "display_name": None,
               "deal_id": None, "deal_status": None, "book_status": None, "stage": None}
        if i in pairs:
            j, rule = pairs[i]
            p = platform[j]
            row.update(matched_by=rule, issuance_key=p["issuance_key"],
                       security_ids=p["security_ids"],
                       display_name=p["display_name"], deal_id=p["deal_id"],
                       deal_status=p["deal_status"], book_status=p["book_status"],
                       stage=p["stage"])
            if p["stage"] is None:
                warnings.append(f"{t['key']}: unknown platform status pair "
                                f"({p['deal_status']!r}, {p['book_status']!r}) — no stage")
        else:
            warnings.append(f"{t['key']}: not found on the platform")
        row["effective_status"] = effective_status(t["status"], row["stage"])
        effective.append(row["effective_status"])
        tranches.append(row)

    matched = {j for j, _ in pairs.values()}
    others = [{k: p[k] for k in ("deal_id", "issuance_key", "display_name", "currency",
                                 "tenor", "deal_status", "book_status", "stage")}
              for j, p in enumerate(platform) if j not in matched]
    if not deal_ids:
        notes.append(f"The platform returned no deals for {deal['issuer']!r}")
    return {
        "store_id": deal["id"], "issuer": deal["issuer"], "env": deal["env"],
        "deals_found": len(set(deal_ids)),
        "tranches": tranches,
        "unmatched_platform_tranches": others,
        "warnings": notes + warnings,
        # The §22.2 rule against the effective statuses, for every target: the UI shows
        # it as-is and never re-implements the rule.
        "transition_warnings": {s: deal_warning(effective, s) for s in STATUSES},
    }
