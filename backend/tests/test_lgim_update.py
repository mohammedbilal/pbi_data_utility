"""Deal store + update assertions for LGIM — build slice S3, spec §22.2 / §22.3 / §22.8.

    cd backend
    .\\.venv\\Scripts\\python.exe tests\\test_lgim_update.py

No pytest, no server, no network. The store is pointed at a temp file. The live path is
exercised against a **stub** ``requests`` (auth + a session whose responses the test
scripts), so "store after the ACK" is checked without a host; every other run is a dry
run with an empty environment.

The 13 × 13 warning expectation below is written out **by hand** from spec §22.2, not
computed from the engine's position table — a wrong position in the engine must fail
here, not be copied into the expectation.
"""
from __future__ import annotations

import atexit
import json
import queue
import shutil
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lgim_store  # noqa: E402
from engines import lgim_engine  # noqa: E402
from engines.lgim_engine import STATUSES, run_lgim, transition_warning  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="lgim_update_test_"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
lgim_store.STORE_PATH = TMP / "lgim_deals.json"

FAILURES: list = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAILURES.append(msg)


# §22.2 — rows = current status, columns = target, both in STATUSES order:
# MANDATE TALK REV.TALK IPT NEW.DEAL GUIDANCE REV.GUID FINAL.GUID FINAL.SPREAD FINAL.TERMS
# LAUNCH ALLOCATION.OUT PRICED.   S = same status (warn), B = backward (warn), . = no warning.
# IPT/NEW DEAL and FINAL GUIDANCE/FINAL SPREAD share a position: '.' both ways (S6, T4).
EXPECTED = {
    "MANDATE":          "S............",
    "TALK":             "BS...........",
    "REVISED TALK":     "BBS..........",
    "IPT":              "BBBS.........",
    "NEW DEAL":         "BBB.S........",
    "GUIDANCE":         "BBBBBS.......",
    "REVISED GUIDANCE": "BBBBBBS......",
    "FINAL GUIDANCE":   "BBBBBBBS.....",
    "FINAL SPREAD":     "BBBBBBB.S....",
    "FINAL TERMS":      "BBBBBBBBBS...",
    "LAUNCH":           "BBBBBBBBBBS..",
    "ALLOCATION OUT":   "BBBBBBBBBBBS.",
    "PRICED":           "BBBBBBBBBBBBS",
}

ISSUER_KEYS = ["ISSUER_NAME", "ISSUER_TICKER", "ISSUER_COUNTRY", "ISSUER_RATING",
               "RTG_MDY_ISSUER", "NACE_CLASS_NAME", "ID_BB_COMPANY", "CNTRY_OF_DOMICILE",
               "CNTRY_OF_INCORPORATION", "ERISA", "BICS_LEVEL_4_SUB_INDUSTRY_CODE",
               "CLASSIFICATION_LEVEL_4_CODE", "EXPECTED_PRICING_DATE"]


def run(params: dict, env: dict = None) -> dict:
    """Run the engine; return {payloads, warns, errors, summary, ended}."""
    q: queue.Queue = queue.Queue()
    run_lgim(dict(params), env or {}, threading.Event(), q)
    out = {"payloads": [], "warns": [], "errors": [], "summary": None, "ended": False, "logs": []}
    while True:
        item = q.get()
        if item is None:
            out["ended"] = True
            break
        if item.get("type") == "summary":
            out["summary"] = item
            continue
        msg = item["msg"]
        out["logs"].append(msg)
        if msg.startswith("{"):
            out["payloads"].append(json.loads(msg))
        elif item["level"] == "warn":
            out["warns"].append(msg)
        elif item["level"] == "error":
            out["errors"].append(msg)
    return out


def store_bytes() -> bytes:
    return lgim_store.STORE_PATH.read_bytes() if lgim_store.STORE_PATH.exists() else b""


def only_status_changed(before: dict, after: dict, target: str, sid: str) -> None:
    b, a = before["DETAILS"], after["DETAILS"]
    changed = sorted(k for k in set(b) | set(a) if b.get(k) != a.get(k))
    check(changed in ([], ["TRANCHE_STATUS"]), f"{sid}: update changed {changed}")
    check(a["TRANCHE_STATUS"] == target, f"{sid}: TRANCHE_STATUS {a['TRANCHE_STATUS']} != {target}")
    check({k: v for k, v in before.items() if k != "DETAILS"}
          == {k: v for k, v in after.items() if k != "DETAILS"}, f"{sid}: envelope changed")


# ── 1. the warning rule, all 13 x 13 ──────────────────────────────────────────

def test_warning_matrix() -> None:
    check(list(EXPECTED) == STATUSES, "STATUSES order differs from spec §22.2")
    for cur, row in EXPECTED.items():
        for tgt, want in zip(STATUSES, row):
            w = transition_warning(cur, tgt)
            got = "." if w is None else ("S" if "current status" in w else "B")
            check(got == want, f"warning {cur} → {tgt}: got {got!r}, expected {want!r}")
    check(all(transition_warning(None, t) is None for t in STATUSES),
          "a deal with no sent status must never warn")


# ── 2. the store on its own ───────────────────────────────────────────────────

def test_store_round_trip() -> None:
    payload = {"MESSAGE_TYPE": "EVENT_NEW_ISSUANCE_DATA", "DETAILS": {
        "ISSUER_NAME": "ROUND TRIP INC", "ISSUER_TICKER": "RTI", "TRANCHE_STATUS": "TALK",
        "ISSUANCE_DATA_KEY": "BBG:BBGRTRP00001-F", "X": "1"}}
    sid = lgim_store.create_deal("EnvRT", False, payload, "run1")
    second = json.loads(json.dumps(payload))
    second["DETAILS"]["ISSUANCE_DATA_KEY"] = "BBG:BBGRTRP00002-F"
    lgim_store.record_sent(sid, second, "run1", "insert")

    deal = lgim_store.get_deal(sid)
    check(deal is not None and deal["env"] == "EnvRT" and deal["status"] == "TALK",
          "round trip: deal header")
    check(deal and [t["key"] for t in deal["tranches"]]
          == ["BBG:BBGRTRP00001-F", "BBG:BBGRTRP00002-F"], "round trip: tranche keys")
    check(deal and deal["tranches"][0]["payload"] == payload, "round trip: payload not byte-equal")
    check(deal and len(deal["status_history"]) == 1, "one run = one history entry")
    # get_deal is a copy: mutating it must not touch the store.
    deal["tranches"][0]["payload"]["DETAILS"]["X"] = "mutated"
    check(lgim_store.get_deal(sid)["tranches"][0]["payload"]["DETAILS"]["X"] == "1",
          "get_deal returned a live reference")
    listed = lgim_store.list_deals("EnvRT")
    check(len(listed) == 1 and "payload" not in listed[0]["tranches"][0],
          "list_deals must carry no payloads")
    check(not list(TMP.glob(".lgim_deals.*.tmp")), "atomic write left a temp file behind")

    # A corrupt store raises and is not overwritten by the next write.
    good = store_bytes()
    lgim_store.STORE_PATH.write_text("{not json", encoding="utf-8")
    for fn, label in ((lambda: lgim_store.list_deals(), "list_deals"),
                      (lambda: lgim_store.create_deal("E", True, payload, "r"), "create_deal")):
        try:
            fn()
            check(False, f"{label} on a corrupt store should raise")
        except RuntimeError:
            pass
    check(store_bytes() == b"{not json", "a corrupt store was overwritten")
    lgim_store.STORE_PATH.write_bytes(good)


# ── 3. dry-run insert, then a chain of updates ────────────────────────────────

def test_update_chain() -> None:
    env_name = "EnvA"
    ins = run({"action": "insert", "dry_run": True, "env_name": env_name, "tranches": 3,
               "status": "TALK", "coupon_type": "Mixed", "registration_type": "144A/Reg S"})
    check(not ins["errors"] and ins["summary"]["success"] == 3, f"insert failed: {ins['errors']}")
    deals = [d for d in lgim_store.list_deals(env_name) if d["status"] == "TALK"]
    check(len(deals) == 1, f"expected one stored deal, got {len(deals)}")
    if not deals:
        return
    sid = deals[0]["id"]
    deal = lgim_store.get_deal(sid)
    check(deal["dry_run"] is True, "a dry-run insert must be stored with dry_run: true")
    check([t["payload"] for t in deal["tranches"]] == ins["payloads"],
          "stored payloads differ from the dumped ones")
    keys0 = [t["key"] for t in deal["tranches"]]
    issuer0 = {k: ins["payloads"][0]["DETAILS"][k] for k in ISSUER_KEYS}

    # (target, warning expected) — forward, skip, same, backward, shared position.
    chain = [("IPT", False), ("FINAL GUIDANCE", False), ("FINAL GUIDANCE", True),
             ("GUIDANCE", True), ("FINAL SPREAD", False), ("FINAL GUIDANCE", False),
             ("PRICED", False)]
    for i, (target, warns) in enumerate(chain):
        before = lgim_store.get_deal(sid)
        # Live requested on a dry-run deal: must be forced to dry run (stubs refuse network).
        up = run({"action": "update", "store_id": sid, "target_status": target.lower(),
                  "env_name": env_name, "dry_run": False}, env={"host_name": "https://x.invalid"})
        tag = f"update {i + 1} ({before['status']} → {target})"
        check(not up["errors"], f"{tag}: errors {up['errors']}")
        check(any("forced to dry run" in w for w in up["warns"]), f"{tag}: not forced to dry run")
        rule_warn = any("will not" in w for w in up["warns"])
        check(rule_warn == warns, f"{tag}: §22.2 warning logged={rule_warn}, expected {warns}")
        check(up["summary"]["success"] == 3, f"{tag}: warning must not block — {up['summary']}")
        after = lgim_store.get_deal(sid)
        check(len(up["payloads"]) == 3, f"{tag}: {len(up['payloads'])} payloads sent")
        for t_before, sent, t_after in zip(before["tranches"], up["payloads"], after["tranches"]):
            only_status_changed(t_before["payload"], sent, target, tag)
            check(t_after["payload"] == sent and t_after["status"] == target,
                  f"{tag}: store not updated to the sent payload")
        check(after["status"] == target, f"{tag}: deal status {after['status']}")
        check(len(after["status_history"]) == len(before["status_history"]) + 1,
              f"{tag}: one history entry per update run")

    final = lgim_store.get_deal(sid)
    check([t["key"] for t in final["tranches"]] == keys0, "ISSUANCE_DATA_KEY changed across updates")
    for t in final["tranches"]:
        for k, v in issuer0.items():
            check(t["payload"]["DETAILS"][k] == v, f"issuer field {k} changed across updates")
    check([h["status"] for h in final["status_history"]] == ["TALK"] + [t for t, _ in chain],
          f"status history {[h['status'] for h in final['status_history']]}")


# ── 4. environments ───────────────────────────────────────────────────────────

def test_environments() -> None:
    run({"action": "insert", "dry_run": True, "env_name": "EnvB", "status": "MANDATE"})
    a, b = lgim_store.list_deals("EnvA"), lgim_store.list_deals("EnvB")
    check(a and all(d["env"] == "EnvA" for d in a), "EnvA list offers another env's deal")
    check(len(b) == 1 and b[0]["env"] == "EnvB", "EnvB list wrong")
    # Updating it from EnvA is refused, and the store is untouched.
    snap = store_bytes()
    up = run({"action": "update", "store_id": b[0]["id"], "target_status": "TALK",
              "env_name": "EnvA", "dry_run": True})
    check(any("belongs to environment" in e for e in up["errors"]), "cross-env update not refused")
    check(up["summary"] is not None and up["ended"], "refused update must still end summary → sentinel")
    check(store_bytes() == snap, "a refused update wrote the store")
    for params, label in (({"store_id": "nope0000", "target_status": "TALK"}, "unknown id"),
                          ({"store_id": b[0]["id"], "target_status": "SOLD"}, "bad status"),
                          ({"target_status": "TALK"}, "no id")):
        up = run({"action": "update", "env_name": "EnvB", "dry_run": True, **params})
        check(up["errors"] and up["summary"]["total"] == 0, f"update with {label} should fail")
    check(store_bytes() == snap, "a failed update wrote the store")


# ── 5. live path against a stub network ───────────────────────────────────────

class _Resp:
    def __init__(self, code: int, body: dict) -> None:
        self.status_code, self._body, self.text = code, body, json.dumps(body)

    def json(self) -> dict:
        return self._body


class _Net:
    """Stands in for `requests` inside lgim_engine: auth answers with a token, and each
    issuance POST answers from `script` (True = ACK, False = NACK) in order."""

    def __init__(self) -> None:
        self.script, self.posted, self.auth_calls = [], [], 0
        self.RequestException = Exception

    def post(self, url, **kw):
        self.auth_calls += 1
        return _Resp(200, {"SESSION_AUTH_TOKEN": "tok"})

    def Session(self):                                        # noqa: N802 — mirrors requests
        net = self

        class _S:
            def post(self, url, json=None, **kw):
                net.posted.append(json)
                ok = net.script.pop(0) if net.script else True
                return _Resp(200, {"MESSAGE_TYPE": "EVENT_ACK"} if ok else
                             {"MESSAGE_TYPE": "EVENT_NACK", "ERROR": [{"TEXT": "stub NACK"}]})
        return _S()


LIVE_ENV = {"host_name": "https://lgim.invalid",
            "credentials": {"lgim": {"username": "TRPUser", "password": "x"}}}


def test_live_path() -> None:
    real, net = lgim_engine.requests, _Net()
    lgim_engine.requests = net
    try:
        # Insert: T2 NACKs, so only T1 and T3 are stored.
        net.script = [True, False, True]
        ins = run({"action": "insert", "env_name": "EnvLive", "tranches": 3, "sleep_ms": 0,
                   "status": "MANDATE"}, LIVE_ENV)
        check(net.auth_calls == 1 and len(net.posted) == 3, "live insert: auth/post counts")
        live = lgim_store.list_deals("EnvLive")
        check(len(live) == 1 and live[0]["dry_run"] is False, "live insert not stored as live")
        if not live:
            return
        sid, deal = live[0]["id"], lgim_store.get_deal(live[0]["id"])
        sent_keys = [p["DETAILS"]["ISSUANCE_DATA_KEY"] for p in net.posted]
        check([t["key"] for t in deal["tranches"]] == [sent_keys[0], sent_keys[2]],
              "a NACKed tranche was stored, or an ACKed one was not")
        check(ins["summary"] == {"type": "summary", "success": 2, "failed": 1, "total": 3},
              f"live insert summary {ins['summary']}")

        # A dry-run update of a live deal previews only: no network, store untouched.
        snap, posted = store_bytes(), len(net.posted)
        prev = run({"action": "update", "store_id": sid, "target_status": "TALK",
                    "env_name": "EnvLive", "dry_run": True}, LIVE_ENV)
        check(len(prev["payloads"]) == 2 and len(net.posted) == posted and net.auth_calls == 1,
              "preview must dump both tranches and touch no network")
        check(store_bytes() == snap, "a dry-run update of a live deal wrote the store")

        # Live update: T2 NACKs — T1 is recorded at the new status, T2 keeps the old one.
        net.script = [True, False]
        up = run({"action": "update", "store_id": sid, "target_status": "IPT",
                  "env_name": "EnvLive", "sleep_ms": 0}, LIVE_ENV)
        after = lgim_store.get_deal(sid)
        check(after["mixed"] is True, "a partial update must mark the deal mixed")
        check([t["status"] for t in after["tranches"]] == ["IPT", "MANDATE"],
              f"per-tranche store after a partial update: {[t['status'] for t in after['tranches']]}")
        for before_t, sent in zip(deal["tranches"], net.posted[-2:]):
            only_status_changed(before_t["payload"], sent, "IPT", "live update")
        check(up["summary"]["failed"] == 1, "live update summary")

        # Mixed [IPT, MANDATE]: TALK sends T1 backward — warn (preview, no network).
        back = run({"action": "update", "store_id": sid, "target_status": "TALK",
                    "env_name": "EnvLive", "dry_run": True}, LIVE_ENV)
        check(any("IPT → TALK" in w and "backward" in w for w in back["warns"]),
              f"mixed deal: backward move for the advanced tranche not warned: {back['warns']}")

        # Re-sending IPT to finish the job is a forward move for T2, not a "re-send".
        net.script = [True, True]
        again = run({"action": "update", "store_id": sid, "target_status": "IPT",
                     "env_name": "EnvLive", "sleep_ms": 0}, LIVE_ENV)
        check(any("disagree" in w for w in again["warns"])
              and not any("will not" in w for w in again["warns"]),
              f"partial-update recovery warned wrongly: {again['warns']}")
        healed = lgim_store.get_deal(sid)
        check([t["status"] for t in healed["tranches"]] == ["IPT", "IPT"] and healed["mixed"] is False,
              "recovery update did not bring both tranches to IPT")

        # A live run without an environment name is refused before any network call.
        calls = (net.auth_calls, len(net.posted))
        for params in ({"action": "insert"}, {"action": "update", "store_id": sid,
                                              "target_status": "PRICED"}):
            r = run(params, LIVE_ENV)
            # Insert: the env_name check. Update: the deal's own env refuses first.
            check(any("env_name" in e or "belongs to environment" in e for e in r["errors"]),
                  f"live {params['action']} without env_name ran")
        check((net.auth_calls, len(net.posted)) == calls, "a refused live run touched the network")

        # A new live insert avoids issuers that already have a live deal here.
        names = {lgim_store.get_deal(sid)["issuer"]}
        ref = lgim_engine.LgimRef(lgim_engine.DEFAULT_REF_DIR)
        keep = ref.issuers[0]["NAME"] if ref.issuers[0]["NAME"] not in names else ref.issuers[1]["NAME"]
        avoid = frozenset(r["NAME"] for r in ref.issuers if r["NAME"] != keep)
        bonds = lgim_engine.BondsRefData(lgim_engine.DEFAULT_BONDS_REF_DIR)
        got = lgim_engine.build_insert(ref, bonds, lgim_engine._TickerMinter(), 1, "TALK",
                                       None, None, None, avoid)
        check(got[0]["DETAILS"]["ISSUER_NAME"] == keep, "build_insert ignored avoid_issuers")
        tickers, issuers = lgim_store.live_tickers_and_issuers("EnvLive")
        check(issuers == names and lgim_store.live_tickers_and_issuers("EnvA") == (set(), set()),
              "live_tickers_and_issuers must cover live deals of the env only")
    finally:
        lgim_engine.requests = real


# ── 6. store failure modes ────────────────────────────────────────────────────

def test_store_failures() -> None:
    # The first store write fails: no later tranche is stored as a separate deal, and the
    # run names every sent-but-unstored key.
    real_create = lgim_store.create_deal
    lgim_store.create_deal = lambda *a, **k: (_ for _ in ()).throw(OSError("locked"))
    try:
        before = len(lgim_store.list_deals("EnvFail"))
        r = run({"action": "insert", "dry_run": True, "env_name": "EnvFail", "tranches": 3})
    finally:
        lgim_store.create_deal = real_create
    check(len(lgim_store.list_deals("EnvFail")) == before, "a failed create still stored a deal")
    check(any("NOT recorded in the deal store" in e and e.count("BBG:") == 3 for e in r["errors"]),
          f"unstored tranches not reported: {r['errors']}")
    check(r["summary"]["success"] == 3, "a store failure must not fail the sends")

    # A corrupt store: a dry-run insert still dumps its payloads; a live one is refused.
    good = store_bytes()
    lgim_store.STORE_PATH.write_text("[]", encoding="utf-8")
    try:
        r = run({"action": "insert", "dry_run": True, "env_name": "EnvA", "tranches": 2})
        check(len(r["payloads"]) == 2 and any("will not be stored" in w for w in r["warns"])
              and not r["errors"], f"a corrupt store blocked or reddened a dry run: {r['errors']}")
        r = run({"action": "insert", "env_name": "EnvA"}, LIVE_ENV)
        check(any("unexpected shape" in e for e in r["errors"]) and not r["payloads"],
              "a corrupt store did not stop a live insert")
        check(store_bytes() == b"[]", "a corrupt store was overwritten")
    finally:
        lgim_store.STORE_PATH.write_bytes(good)

    # Dry-run deals are capped; live ones never pruned.
    real_cap, lgim_store.MAX_DRY_RUN_DEALS = lgim_store.MAX_DRY_RUN_DEALS, 2
    try:
        lives = {d["id"] for d in lgim_store.list_deals(live_only=True)}
        for _ in range(3):
            run({"action": "insert", "dry_run": True, "env_name": "EnvCap"})
        check(len([d for d in lgim_store.list_deals() if d["dry_run"]]) == 2, "dry-run cap not applied")
        check({d["id"] for d in lgim_store.list_deals(live_only=True)} == lives, "the cap pruned a live deal")
    finally:
        lgim_store.MAX_DRY_RUN_DEALS = real_cap


def test_replace_retry() -> None:
    """Windows refuses a rename over a file a scanner holds for a moment (WinError 5).
    Simulated here, since the real lock is too rare to hit on demand: the save rides out
    a brief lock, and a lock that never lifts still fails loudly with no temp file left."""
    real_replace, real_waits = lgim_store.os.replace, lgim_store.REPLACE_RETRY_WAITS
    lgim_store.REPLACE_RETRY_WAITS = (0, 0, 0, 0, 0)
    calls = {"n": 0, "fail": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] <= calls["fail"]:
            raise PermissionError(5, "Access is denied")
        real_replace(src, dst)

    lgim_store.os.replace = flaky
    try:
        # Locked for 3 tries: the insert is stored as normal, with no error.
        calls.update(n=0, fail=3)
        before = len(lgim_store.list_deals("EnvRetry"))
        r = run({"action": "insert", "dry_run": True, "env_name": "EnvRetry", "tranches": 2})
        check(not r["errors"], f"a brief lock still failed the store write: {r['errors']}")
        deals = lgim_store.list_deals("EnvRetry")
        check(len(deals) == before + 1 and len(deals[0]["tranches"]) == 2,
              "a brief lock lost the deal or a tranche")

        # Locked for good: the write fails as before (logged, keys listed), the store is
        # untouched, and no temp file is left behind.
        calls.update(n=0, fail=10 ** 6)
        snap = store_bytes()
        r = run({"action": "insert", "dry_run": True, "env_name": "EnvRetry", "tranches": 1})
        check(any("NOT recorded in the deal store" in e for e in r["errors"]),
              f"a lasting lock was not reported: {r['errors']}")
        check(calls["n"] == len(lgim_store.REPLACE_RETRY_WAITS) + 1,
              f"expected {len(lgim_store.REPLACE_RETRY_WAITS) + 1} rename tries, got {calls['n']}")
        check(store_bytes() == snap, "a failed save changed the store")
        check(not list(lgim_store.STORE_PATH.parent.glob(".lgim_deals.*.tmp")),
              "a failed save left a temp file")
    finally:
        lgim_store.os.replace, lgim_store.REPLACE_RETRY_WAITS = real_replace, real_waits


def main() -> int:
    test_warning_matrix()
    test_store_round_trip()
    test_update_chain()
    test_environments()
    test_live_path()
    test_store_failures()
    test_replace_retry()
    print(f"lgim update: 169 warning pairs, store round trip, a 7-step update chain, "
          f"env isolation, and the live path against a stub network")
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for f in list(dict.fromkeys(FAILURES))[:40]:
            print("  -", f)
        return 1
    print("      all §22.2 / §22.3 / §22.8 update rules hold.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
