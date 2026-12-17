"""Lookup client + backend wiring for LGIM — build slice S4, spec §22.2 / §22.4 / §22.8.

    cd backend
    .\\.venv\\Scripts\\python.exe tests\\test_lgim_lookup.py

No pytest, no server, no network. The deal store and environments.json are pointed at
temp files; the routes are driven through ``fastapi.testclient``; auth, the issuance
POST and the lookup GET hit a **stub** ``requests``.

The 8 (deal status, book status) → stage pairs below are written out **by hand** from
the §22.2 table, not read off the engine's table — a wrong row there must fail here.
"""
from __future__ import annotations

import atexit
import copy
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config_manager  # noqa: E402
import lgim_store  # noqa: E402
from engines import lgim_engine, lgim_lookup  # noqa: E402
from engines.lgim_engine import STATUSES  # noqa: E402
from engines.lgim_lookup import effective_status, match, parse_response, stage_for  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="lgim_lookup_test_"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
lgim_store.STORE_PATH = TMP / "lgim_deals.json"
config_manager.ENVIRONMENTS_PATH = TMP / "environments.json"

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "lgim_lookup_response.json")
                     .read_text(encoding="utf-8"))

FAILURES: list = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAILURES.append(msg)


# §22.2, by hand: the 8 stages and their distinct platform pairs.
PAIRS = {
    ("Investor Call", "Pending"): 1,
    ("Talk", "Pending"): 2,
    ("Announced", "Book Open"): 3,
    ("Update", "Book Open"): 4,
    ("Final Terms", "Book Open"): 5,
    ("Final Terms", "Book Closed"): 6,
    ("Allocated", "Book Closed"): 7,
    ("Pricing", "Book Closed"): 8,
}

ENV = {"host_name": "https://lgim.invalid", "verify_ssl": False,
       "credentials": {"lgim": {"username": "TRPUser", "password": "x"}}}


def write_envs(active: str, env: dict = None) -> None:
    config_manager.ENVIRONMENTS_PATH.write_text(json.dumps({
        "active": active,
        "environments": {"LgimTest": env or ENV, "Other": ENV},
        "reference_dirs": {},
    }), encoding="utf-8")


class _Resp:
    def __init__(self, status: int, body) -> None:
        self.status_code, self._body = status, body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _Net:
    """Stands in for `requests` in both lgim_engine (auth + issuance POST, always ACK)
    and lgim_lookup (the GET, answered with `reply`)."""

    RequestException = Exception

    def __init__(self) -> None:
        self.auth_calls, self.gets, self.reply = 0, [], {}

    def post(self, url, **kw):
        self.auth_calls += 1
        return _Resp(200, {"SESSION_AUTH_TOKEN": "tok"})

    def get(self, url, headers=None, **kw):
        self.gets.append((url, headers))
        return _Resp(200, self.reply(url) if callable(self.reply) else self.reply)

    def Session(self):                                        # noqa: N802 — mirrors requests
        class _S:
            def post(self, url, json=None, **kw):
                return _Resp(200, {"MESSAGE_TYPE": "EVENT_ACK"})
        return _S()


def reply_for(platform_tranches: list) -> dict:
    """A reply shaped like the fixture, one deal per entry of `platform_tranches`
    (a list of lists of (figi, ccy, tenor, deal status, book status))."""
    base_deal = FIXTURE["REPLY"][0]["DEALS"][0]
    deals = []
    for n, tranches in enumerate(platform_tranches):
        deal = copy.deepcopy(base_deal)
        deal["DEAL_ID"] = f"DID{n}"
        proto = deal["TRANCHES"][0]
        deal["TRANCHES"] = []
        for k, (figi, ccy, tenor, ds, bs) in enumerate(tranches):
            t = copy.deepcopy(proto)
            t["ISSUANCE_KEY"] = f"ik-{n}-{k}"
            t["CURRENCY_CODE"] = t["TRANCHE_CURRENCY"] = ccy
            t["TENOR"] = tenor
            t["TRANCHE_DETAILS"]["DEAL_STATUS"], t["TRANCHE_DETAILS"]["BOOK_STATUS"] = ds, bs
            t["SECURITIES"][0]["FIGI"] = figi
            deal["TRANCHES"].append(t)
        deals.append(deal)
    return {**FIXTURE, "REPLY": [{"DEALS": deals}]}


def platform_of(reply: dict) -> list:
    return parse_response(reply)[1]


def det(t: dict) -> dict:
    return t["payload"]["DETAILS"]


# ── offline units ────────────────────────────────────────────────────────────

def test_fixture() -> None:
    deal_ids, rows = parse_response(FIXTURE)
    check(deal_ids == ["DID1797407728660"], f"fixture deal ids {deal_ids}")
    check(len(rows) == 1, f"fixture: {len(rows)} tranches, expected 1")
    if rows:
        r = rows[0]
        check(r["stage"] == 3, f"fixture stage {r['stage']}, expected 3")
        check((r["deal_status"], r["book_status"]) == ("Announced", "Book Open"),
              "fixture statuses")
        check(r["figis"] == ["BBGVI70MXOW7"], f"fixture FIGIs {r['figis']}")
        check((r["currency"], r["tenor"]) == ("EUR", "5Y"), "fixture currency/tenor")
        check(r["deal_id"] == "DID1797407728660", "fixture deal id")
    # Failures never read as "no deals": NACKs (incl. a bare 200 EVENT_NACK), a reply
    # with no REPLY, and malformed items all raise.
    bad = [({"ERROR": [{"TEXT": "nope"}]}, "nope"),
           ({"MESSAGE_TYPE": "EVENT_NACK"}, "EVENT_NACK"),
           ({"MESSAGE_TYPE": "EVENT_NACK", "ERROR": []}, "EVENT_NACK"),
           ({"MESSAGE_TYPE": "SOMETHING_ELSE"}, "no REPLY"),
           ({"REPLY": ["x"]}, "unexpected shape"),
           ({"REPLY": [{"DEALS": [{"TRANCHES": [None]}]}]}, "unexpected shape"),
           ({"REPLY": [{"DEALS": [{"TRANCHES": [{"SECURITIES": [None]}]}]}]}, "unexpected shape"),
           ([], "not a JSON object")]
    for body, text in bad:
        try:
            parse_response(body)
            check(False, f"{body!r} must raise")
        except lgim_lookup.LookupFailed as exc:
            check(text in str(exc), f"{body!r}: message {exc}")
    # A deal with no tranches is still a deal found.
    ids, rows = parse_response({"REPLY": [{"DEALS": [{"DEAL_ID": "D1", "TRANCHES": []}]}]})
    check(ids == ["D1"] and rows == [], "an empty deal was not counted")


def test_pairs() -> None:
    check(len(lgim_lookup.STAGE_BY_PAIR) == 8, "the engine table must give 8 distinct pairs")
    for (ds, bs), stage in PAIRS.items():
        check(stage_for(ds, bs) == stage, f"({ds}, {bs}) → {stage_for(ds, bs)}, want {stage}")
    for ds, bs in [("Announced", "Book Closed"), ("Final Terms", "Pending"), ("", ""),
                   (None, None), ("Pricing", "Book Open")]:
        check(stage_for(ds, bs) is None, f"unknown pair ({ds}, {bs}) gave a stage")


def test_effective() -> None:
    cases = [  # (stored, platform stage, expected effective status)
        ("GUIDANCE", None, "GUIDANCE"),
        ("GUIDANCE", 5, "FINAL TERMS"),          # platform ahead → first status of its stage
        ("TALK", 4, "GUIDANCE"),
        ("MANDATE", 3, "IPT"),
        ("REVISED GUIDANCE", 4, "REVISED GUIDANCE"),  # same stage → the store knows more
        ("PRICED", 3, "PRICED"),                 # platform behind → the store is later
    ]
    for stored, stage, want in cases:
        got = effective_status(stored, stage)
        check(got == want, f"effective({stored}, {stage}) = {got}, want {want}")


def _stored_deal(n: int = 3) -> dict:
    """A dry-run insert through the engine — real payloads, real FIGIs."""
    import queue
    import threading
    q = queue.Queue()
    before = {d["id"] for d in lgim_store.list_deals("Units")}
    lgim_engine.run_lgim({"dry_run": True, "tranches": n, "env_name": "Units",
                          "registration_type": "144A/Reg S"}, {}, threading.Event(), q)
    while q.get() is not None:
        pass
    (sid,) = {d["id"] for d in lgim_store.list_deals("Units")} - before
    return lgim_store.get_deal(sid)


def test_match() -> None:
    deal = _stored_deal(3)
    s0, s1, s2 = deal["tranches"]
    ccy = det(s0)["TRANCHE_CURRENCY"]
    platform = platform_of(reply_for([
        [  # our deal: T1 by its Reg S FIGI, T2 only by currency + tenor; T3 is missing
            (det(s0)["SEC_REGS_FIGI"], ccy, det(s0)["PRELIMINARY_SECURITY_TENOR"],
             "Update", "Book Open"),
            ("BBGZZZZZZZZ0", ccy.lower(), det(s1)["PRELIMINARY_SECURITY_TENOR"].lower(),
             "Talk", "Pending"),
        ],
        [  # another deal of the issuer, same currency + tenor as T1 but a foreign FIGI:
           # FIGI matching must claim T1's own tranche, not this one.
            ("BBGYYYYYYYY0", ccy, det(s0)["PRELIMINARY_SECURITY_TENOR"],
             "Pricing", "Book Closed"),
        ],
    ]))
    pairs, warns = match(deal["tranches"], platform)
    check(pairs.get(0) == (0, "figi"), f"T1 should match by FIGI, got {pairs.get(0)}")
    check(pairs.get(1) == (1, "currency+tenor"), f"T2 should match by ccy+tenor, got {pairs.get(1)}")
    check(2 not in pairs, "T3 is not on the platform but matched")
    check(not warns, f"unexpected warnings {warns}")

    t1 = (ccy, det(s0)["PRELIMINARY_SECURITY_TENOR"])
    t3 = (ccy, det(s2)["PRELIMINARY_SECURITY_TENOR"])
    # The fallback stays inside our deal: T3's currency + tenor on *another* deal of
    # the issuer is not T3, even though nothing else claims it.
    other = platform_of(reply_for([[(det(s0)["FIGI"], *t1, "Talk", "Pending")],
                                   [("BBGXXXXXXXX0", *t3, "Pricing", "Book Closed")]]))
    pairs, _ = match(deal["tranches"], other)
    check(pairs.get(0) == (0, "figi") and 2 not in pairs,
          f"fallback crossed into another deal: {pairs}")

    # No FIGI hit at all: the only deal, carrying no FIGIs, is ours — the fallback runs ...
    single = platform_of(reply_for([[("", *t3, "Talk", "Pending")]]))
    pairs, _ = match(deal["tranches"], single)
    check(pairs.get(2) == (0, "currency+tenor"), f"single-deal fallback: {pairs}")
    # ... but an only deal whose FIGIs are all foreign is someone else's.
    foreign = platform_of(reply_for([[("BBGXXXXXXXX0", *t3, "Talk", "Pending")]]))
    pairs, warns = match(deal["tranches"], foreign)
    check(not pairs and any("none of this deal's FIGIs" in w for w in warns),
          f"foreign-FIGI single deal matched: {pairs} {warns}")
    # ... but with several deals there is no telling which is ours.
    two = platform_of(reply_for([[("BBGXXXXXXXX0", *t3, "Talk", "Pending")],
                                 [("BBGWWWWWWWW0", *t3, "Talk", "Pending")]]))
    pairs, _ = match(deal["tranches"], two)
    check(not pairs, f"multi-deal fallback with no FIGI hit guessed: {pairs}")

    # A FIGI on two platform tranches is not matched — and not re-tried by ccy+tenor.
    dup = platform_of(reply_for([[(det(s1)["FIGI"], *t3, "Talk", "Pending"),
                                  (det(s0)["FIGI"], *t1, "Talk", "Pending"),
                                  (det(s0)["FIGI"], "JPY", "99Y", "Talk", "Pending")]]))
    pairs, warns = match(deal["tranches"], dup)
    check(0 not in pairs and any("not matched" in w for w in warns),
          f"FIGI-ambiguous tranche was matched: {pairs} {warns}")

    # Ambiguity inside our deal: two tranches share T3's currency + tenor → no guess.
    amb = platform_of(reply_for([[(det(s0)["FIGI"], *t1, "Talk", "Pending"),
                                  ("BBGXXXXXXXX0", *t3, "Talk", "Pending"),
                                  ("BBGWWWWWWWW0", *t3, "Talk", "Pending")]]))
    pairs, warns = match(deal["tranches"], amb)
    check(2 not in pairs and any("ambiguous" in w for w in warns),
          f"ambiguous ccy+tenor must not match: {pairs} {warns}")

    # Tenor spellings: '5Y' and '5.0Y' are one tenor.
    check(lgim_lookup._tenor("5.0y") == lgim_lookup._tenor("5Y") == "5Y", "tenor normalising")
    check(lgim_lookup._tenor("5.5Y") == "5.5Y", "5.5Y mangled")


# ── routes ───────────────────────────────────────────────────────────────────

def _run(client, params: dict) -> str:
    r = client.post("/api/lgim/run", json=params)
    check(r.status_code == 200, f"/run {r.status_code} {r.text}")
    run_id = r.json()["run_id"]
    with client.stream("GET", f"/api/lgim/stream/{run_id}") as s:
        for line in s.iter_lines():
            if '"done"' in line:
                break
    for _ in range(100):  # the thread marks the run done just after the sentinel
        if client.get(f"/api/lgim/status/{run_id}").json()["status"] == "done":
            break
        time.sleep(0.02)
    return run_id


def test_routes() -> None:
    from fastapi.testclient import TestClient

    import main
    client = TestClient(main.app)
    write_envs("LgimTest")
    lgim_store.STORE_PATH.unlink(missing_ok=True)

    # /statuses — the table and the full matrix, spot-checked against §22.2.
    st = client.get("/api/lgim/statuses").json()
    check([r["status"] for r in st["statuses"]] == STATUSES, "/statuses order")
    check(len(st["warnings"]) == 13 and all(len(v) == 13 for v in st["warnings"].values()),
          "/statuses matrix is not 13 × 13")
    w = st["warnings"]
    check(w["PRICED"]["MANDATE"] and w["TALK"]["TALK"], "/statuses: backward/same must warn")
    check(w["IPT"]["NEW DEAL"] is None and w["NEW DEAL"]["IPT"] is None
          and w["FINAL SPREAD"]["FINAL GUIDANCE"] is None and w["TALK"]["PRICED"] is None,
          "/statuses: shared-position or forward moves must not warn")

    # A dry-run insert; a client-sent env_name is overridden by the active environment.
    _run(client, {"action": "insert", "dry_run": True, "tranches": 2, "status": "TALK",
                  "env_name": "Other"})
    deals = client.get("/api/lgim/deals").json()
    check(deals["env"] == "LgimTest" and len(deals["deals"]) == 1,
          f"/deals after a dry-run insert: {deals}")
    if not deals["deals"]:
        return
    dry = deals["deals"][0]
    check(dry["env"] == "LgimTest", "env_name was not forced to the active environment")
    check("payload" not in dry["tranches"][0], "/deals must not ship payloads")
    tw = dry["transition_warnings"]
    check(tw["TALK"] and tw["MANDATE"] and tw["GUIDANCE"] is None,
          f"/deals transition warnings wrong for TALK: {tw}")

    # An update through the route.
    _run(client, {"action": "update", "store_id": dry["id"], "target_status": "guidance",
                  "dry_run": True})
    after = client.get("/api/lgim/deals").json()["deals"][0]
    check(after["status"] == "GUIDANCE" and [t["status"] for t in after["tranches"]]
          == ["GUIDANCE", "GUIDANCE"], f"update did not land: {after['status']}")

    # Lookup refusals.
    check(client.get(f"/api/lgim/lookup/{dry['id']}").status_code == 400, "dry-run lookup not 400")
    check(client.get("/api/lgim/lookup/nope").status_code == 404, "unknown store_id not 404")

    # A live insert and its lookup, all against the stub.
    net = _Net()
    real_engine, real_lookup = lgim_engine.requests, lgim_lookup.requests
    lgim_engine.requests = lgim_lookup.requests = net
    try:
        # The insert reads T1's DEAL_ID by issuer name after its ACK (§22.18): the platform
        # lists what the store holds by then — T1, under DID0.
        def listed(_url):
            d = lgim_store.get_deal(lgim_store.list_deals(live_only=True)[0]["id"])
            return reply_for([[(det(t)["FIGI"], det(t)["TRANCHE_CURRENCY"],
                                det(t)["PRELIMINARY_SECURITY_TENOR"], "Announced", "Book Open")
                               for t in d["tranches"]]])
        net.reply = listed
        _run(client, {"action": "insert", "tranches": 2, "status": "IPT", "sleep_ms": 0})
        check(len(net.gets) == 1, f"live insert: {len(net.gets)} DEAL_ID lookups, expected 1")
        live = [d for d in client.get("/api/lgim/deals").json()["deals"] if not d["dry_run"]]
        check(len(live) == 1, f"live insert via the route: {len(live)} live deals")
        if not live:
            return
        deal = lgim_store.get_deal(live[0]["id"])
        t0, t1 = deal["tranches"]
        net.reply = reply_for([[
            (det(t0)["FIGI"], det(t0)["TRANCHE_CURRENCY"], det(t0)["PRELIMINARY_SECURITY_TENOR"],
             "Update", "Book Open"),                         # app ahead of the store
            ("BBGQQQQQQQQ0", "JPY", "99Y", "Weird", "Status"),  # not ours, unknown pair
        ]])
        r = client.get(f"/api/lgim/lookup/{deal['id']}")
        check(r.status_code == 200, f"/lookup {r.status_code} {r.text}")
        body = r.json()
        url, headers = net.gets[-1]
        check("/gwf/REQ_DEAL_INFORMATION?REQUEST.ISSUER_NAME=" in url and "/gwf//" not in url,
              f"lookup URL {url}")
        check(" " not in url and "+" not in url.split("=", 1)[1], f"issuer not %-encoded: {url}")
        check(headers.get("SESSION_AUTH_TOKEN") == "tok", "token not in SESSION_AUTH_TOKEN")
        rows = body["tranches"]
        check([x["matched_by"] for x in rows] == ["figi", None], f"lookup matching {rows}")
        check(rows[0]["stage"] == 4 and rows[0]["stored_stage"] == 3
              and rows[0]["effective_status"] == "GUIDANCE",
              f"lookup T1 stage/effective {rows[0]}")
        check(rows[1]["stage"] is None and rows[1]["effective_status"] == "IPT",
              "an unmatched tranche keeps its stored status")
        check(len(body["unmatched_platform_tranches"]) == 1
              and body["unmatched_platform_tranches"][0]["stage"] is None,
              "the foreign platform tranche is not reported")
        check(any("not found" in x for x in body["warnings"]), "missing tranche not warned")
        # Effective statuses are GUIDANCE / IPT (apart): IPT goes back for T1 → warns;
        # GUIDANCE is no re-send since T2 is not there yet → no warning (§22.8, S3 rule).
        tw = body["transition_warnings"]
        check(tw["IPT"] and tw["GUIDANCE"] is None and tw["PRICED"] is None,
              f"lookup transition warnings {tw}")

        # A 200 EVENT_NACK is a failure (502), not "no deals".
        net.reply = {"MESSAGE_TYPE": "EVENT_NACK"}
        r = client.get(f"/api/lgim/lookup/{deal['id']}")
        check(r.status_code == 502, f"EVENT_NACK lookup: {r.status_code} {r.text[:120]}")

        # Configuration gaps → 400: missing credentials, an invalid host.
        write_envs("LgimTest", {"host_name": "https://lgim.invalid", "credentials": {}})
        check(client.get(f"/api/lgim/lookup/{deal['id']}").status_code == 400,
              "missing lgim credentials not 400")
        write_envs("LgimTest", {**ENV, "credentials": {"lgim": {"username": "TRPUser",
                                                                "password": ""}}})
        check(client.get(f"/api/lgim/lookup/{deal['id']}").status_code == 400,
              "blank lgim password not 400")
        write_envs("LgimTest", {**ENV, "host_name": "ftp://lgim"})
        r = client.get(f"/api/lgim/lookup/{deal['id']}")
        check(r.status_code == 400, f"invalid host: {r.status_code} {r.text[:120]}")
        # Another active environment → 409, and no deals offered.
        write_envs("Other")
        check(client.get(f"/api/lgim/lookup/{deal['id']}").status_code == 409,
              "a deal from another environment was looked up")
        check(client.get("/api/lgim/deals").json()["deals"] == [],
              "/deals offered another environment's deals")
    finally:
        lgim_engine.requests, lgim_lookup.requests = real_engine, real_lookup
        write_envs("LgimTest")

    # A corrupt store answers with its message, not a bare 500 or an empty list.
    good = lgim_store.STORE_PATH.read_bytes()
    lgim_store.STORE_PATH.write_text("{not json", encoding="utf-8")
    try:
        r = client.get("/api/lgim/deals")
        check(r.status_code == 500 and "unreadable" in r.json()["detail"],
              f"corrupt store: {r.status_code} {r.text[:120]}")
    finally:
        lgim_store.STORE_PATH.write_bytes(good)


def main() -> int:
    for fn in (test_fixture, test_pairs, test_effective, test_match, test_routes):
        n = len(FAILURES)
        try:
            fn()
        except Exception as exc:  # a crash is a failure, not an abort
            import traceback
            traceback.print_exc()
            FAILURES.append(f"{fn.__name__} raised {exc!r}")
        print(f"{'ok  ' if len(FAILURES) == n else 'FAIL'} {fn.__name__}")
    for f in FAILURES:
        print("  -", f)
    print(f"\n{'PASS' if not FAILURES else 'FAIL'} — {len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
