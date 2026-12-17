"""Dry-run assertions for the LGIM insert engine — build slice S2, spec §22.5 / §22.6.

    cd backend
    .\\.venv\\Scripts\\python.exe tests\\test_lgim.py

No pytest, no server, no network. The engine is driven as CLAUDE.md prescribes for an
engine smoke test — a real ``queue.Queue`` + ``threading.Event``, ``dry_run: True`` and
an **empty environment** (a dry run needs no host and no credentials) — and the payloads
are pulled back off the log.

Every shape is repeated, because the generator is unseeded. The 64-key list is written
out here from the spec's §22.5.2 table, not imported from the engine, so a key the
engine forgets cannot also be forgotten by its test.
"""
from __future__ import annotations

import csv
import json
import queue
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engines.bonds_engine import _figi_check  # noqa: E402
import lgim_store  # noqa: E402
import atexit  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402

# Dry-run inserts are stored (S3) — keep them out of the real lgim_deals.json.
_TMP = tempfile.mkdtemp(prefix="lgim_test_")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
lgim_store.STORE_PATH = Path(_TMP) / "lgim_deals.json"
from engines.lgim_engine import _post, run_lgim  # noqa: E402

REF = Path(__file__).resolve().parent.parent / "reference" / "lgim"
REPEATS = 4

STATUSES = ["MANDATE", "TALK", "REVISED TALK", "IPT", "NEW DEAL", "GUIDANCE",
            "REVISED GUIDANCE", "FINAL GUIDANCE", "FINAL SPREAD", "FINAL TERMS",
            "LAUNCH", "ALLOCATION OUT", "PRICED"]

# §22.5.2 rows marked "yes" (63) + flat CUSIP (§22.5.3) = 64.
LGIM_KEYS = [
    "AMT_OUTSTANDING", "BICS_LEVEL_1_SECTOR_NAME", "BICS_LEVEL_2_INDUSTRY_GROUP_NAME",
    "BICS_LEVEL_3_INDUSTRY_NAME", "BICS_LEVEL_4_SUB_INDUSTRY_CODE", "CALC_TYP",
    "CAPITAL_CONTINGENT_SECURITY", "CLASSIFICATION_LEVEL_1_NAME", "CLASSIFICATION_LEVEL_2_NAME",
    "CLASSIFICATION_LEVEL_3_NAME", "CLASSIFICATION_LEVEL_4_NAME", "CNTRY_OF_DOMICILE",
    "CNTRY_OF_INCORPORATION", "DAY_COUNT", "ERISA", "EXCH_NAMES", "INFLATION_LINKED_INDICATOR",
    "IS_144A", "IS_REG_S", "MINIMUM_PIECE", "MINIMUM_INCREMENT", "REFIX_FREQ", "RESET_IDX",
    "RTG_FITCH", "RTG_MDY_ISSUER", "RTG_MOODY", "RTG_SP", "ISSUER_COUNTRY", "COUPON",
    "COUPON_TYPE", "TRANCHE_CURRENCY", "FIGI", "ISIN", "ISSUER_NAME", "ASSET_CLASS_TYPE",
    "MATURITY_DATE", "SECURITY_DES", "ISSUER_TICKER", "FINAL_GUIDANCE", "GUIDANCE", "IPTS",
    "CURRENT_LEVEL", "REVISED_GUIDANCE", "CALL_INDICATOR", "FIRST_CALL_DATE", "IS_PERPETUAL",
    "PRELIMINARY_SECURITY_TENOR", "REGISTRATION_TYPE", "SEC_REGISTERED_SECURITY", "REG_RIGHTS",
    "BENCHMARK_FOR_PRICING", "EXPECTED_PRICING_DATE", "CALC_TYP_DES", "BICS_LEVEL_1_SECTOR_CODE",
    "BICS_LEVEL_2_INDUSTRY_GROUP_CODE", "BICS_LEVEL_3_INDUSTRY_CODE",
    "BICS_LEVEL_4_SUB_INDUSTRY_NAME", "CLASSIFICATION_LEVEL_1_CODE", "CLASSIFICATION_LEVEL_2_CODE",
    "CLASSIFICATION_LEVEL_3_CODE", "CLASSIFICATION_LEVEL_4_CODE", "NACE_CLASS_NAME",
    "ID_BB_COMPANY", "CUSIP",
]
FLOAT_ONLY = {"RESET_IDX", "REFIX_FREQ"}          # §22.5.5, §22.5.3 T2
NEVER_SENT = {"ISSUANCE_SECURITY_ID", "ISSUANCE_KEY", "DEAL_ID",
              "CURRENT_TBOOK_SIZE", "ICB_INDUSTRY_NAME", "ICB_SECTOR_NAME", "ICB_SUBSECTOR_NAME",
              "ICB_SUPERSECTOR_NAME", "ICB_SUPERSECTOR_NUM", "ICB_INDUSTRY_NUM", "ICB_SECTOR_NUM",
              "ICB_SUBSECTOR_NUM"}

BOOLEANS = ["CAPITAL_CONTINGENT_SECURITY", "ERISA", "INFLATION_LINKED_INDICATOR", "IS_144A",
            "IS_REG_S", "CALL_INDICATOR", "IS_PERPETUAL", "SEC_REGISTERED_SECURITY", "REG_RIGHTS"]
DATES = ["MATURITY_DATE", "FIRST_CALL_DATE", "EXPECTED_PRICING_DATE",
         "TRANCHE_SETTLEMENT_DATE", "FIRST_COUPON_DATE"]
# Fields the server parses as numbers: "" NACKs `For input string: ""` (live S6). The only
# keys that may be null — absent, not blank: a bullet's call date, a Prelim's coupon.
NUMERIC = DATES + ["COUPON", "AMT_OUTSTANDING", "MINIMUM_PIECE", "MINIMUM_INCREMENT",
                   "TOTAL_ISSUED_AMOUNT"]
NULLABLE = {"FIRST_CALL_DATE", "COUPON"}

# §22.6: one row, read off, identical on every tranche of the deal.
ISSUER_COPIED = ([f"BICS_LEVEL_{i}_{n}_{p}" for i, n in ((1, "SECTOR"), (2, "INDUSTRY_GROUP"),
                  (3, "INDUSTRY"), (4, "SUB_INDUSTRY")) for p in ("CODE", "NAME")]
                 + [f"CLASSIFICATION_LEVEL_{i}_{p}" for i in range(1, 5) for p in ("CODE", "NAME")]
                 + ["NACE_CLASS_NAME", "ID_BB_COMPANY", "RTG_MDY_ISSUER",
                    "ISSUER_RATING"])
DEAL_LEVEL = ISSUER_COPIED + ["ISSUER_NAME", "ISSUER_TICKER", "ISSUER_COUNTRY", "CNTRY_OF_DOMICILE",
                              "CNTRY_OF_INCORPORATION", "ERISA", "TRANCHE_STATUS",
                              "REGISTRATION_TYPE", "TRANCHE_CURRENCY", "EXPECTED_PRICING_DATE",
                              "BOND_SENIORITY", "TRANCHE_SETTLEMENT_DATE"]

# §22.11 column lengths.
MAX_LEN = {"ISSUER_NAME": 100, "ISSUER_TICKER": 64, "TRANCHE_STATUS": 64, "ISSUANCE_DATA_KEY": 140}

FIGI_RE = re.compile(r"(BBG)[BCDFGHJKLMNPQRSTVWXYZ\d]{8}\d")
TALK_RE = re.compile(r"^(?P<bm>.+?)\+(?P<bps>\d+)(?P<tail>( area| \(\+/-\d\))?)$")

FAILURES: list = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAILURES.append(msg)


def rows(name: str) -> list:
    with (REF / name).open(newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


ISSUERS = {r["NAME"]: r for r in rows("issuers.csv")}
CALC = {(r["COUPON_TYPE"], r["CALC_TYP"], r["CALC_TYP_DES"]) for r in rows("calc_types.csv")}
REFIX = {r["REFIX_FREQ"] for r in rows("refix_freq.csv")}
TODAY_MS = str(int(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0,
                                                      microsecond=0).timestamp() * 1000))


def generate(params: dict) -> list:
    """Dry-run the engine with an empty env; return the logged payloads."""
    q: queue.Queue = queue.Queue()
    run_lgim({**params, "dry_run": True}, {}, threading.Event(), q)
    payloads, errors, summary, ended = [], [], None, False
    while True:
        item = q.get()
        if item is None:
            ended = True
            break
        if item.get("type") == "summary":
            summary = item
        elif item.get("type") == "log":
            if item["msg"].startswith("{"):
                payloads.append(json.loads(item["msg"]))
            elif item["level"] == "error":
                errors.append(item["msg"])
    check(not errors, f"{params}: engine logged errors: {errors[:3]}")
    check(ended and summary is not None, f"{params}: no summary + sentinel")
    if summary:
        check(summary["success"] == summary["total"] == len(payloads) and not summary["failed"],
              f"{params}: summary {summary} vs {len(payloads)} payloads")
    return payloads


def talk(v: str) -> tuple:
    m = TALK_RE.match(v)
    check(m is not None, f"talk {v!r} is not '<benchmark>+<bps>'")
    return (m["bm"], int(m["bps"])) if m else ("", 0)


def assert_tranche(det: dict, shape: dict) -> None:
    sid = f"{shape} {det.get('ISSUANCE_DATA_KEY')}"
    floater = det.get("COUPON_TYPE") == "Float"
    callable_ = det.get("CALL_INDICATOR") == "TRUE"

    # Keys: all 64, conditional ones exactly when their condition holds; nothing forbidden.
    for k in LGIM_KEYS:
        expected = floater if k in FLOAT_ONLY else True
        check((k in det) == expected, f"{sid}: key {k} present={k in det}, expected {expected}")
    bad = NEVER_SENT.intersection(det) | {k for k in det if k.startswith("DER_")}
    check(not bad, f"{sid}: never-sent keys {sorted(bad)}")

    # Formats (§22.5.3).
    # Strings, except an absent number/date, which is null (live S6 NACK `For input
    # string: ""` — the server parses these, so "" is never legal on them).
    check(all(isinstance(v, str) or (v is None and k in NULLABLE) for k, v in det.items()),
          f"{sid}: a non-string value")
    blank = sorted(k for k in NUMERIC if det.get(k) == "")
    check(not blank, f"{sid}: empty string on a numeric/date field {blank}")
    for k in BOOLEANS:
        check(det.get(k, "TRUE") in ("TRUE", "FALSE"), f"{sid}: {k}={det.get(k)!r}")
    for k in DATES:
        if det.get(k):                                 # FIRST_CALL_DATE is null on a bullet
            check(det[k].isdigit() and int(det[k]) % 86_400_000 == 0,
                  f"{sid}: {k}={det[k]} is not a UTC-midnight epoch ms")
    # Today — or tomorrow, if the suite crossed UTC midnight while running.
    check(int(det["EXPECTED_PRICING_DATE"]) in (int(TODAY_MS), int(TODAY_MS) + 86_400_000),
          f"{sid}: EXPECTED_PRICING_DATE is not the insert date")
    day_count = {("Float", "USD"): "ACT/360", ("Float", "EUR"): "ACT/360",
                 ("Float", "GBP"): "Actual/Actual", ("Fixed", "USD"): "30/360",
                 ("Fixed", "EUR"): "Actual/Actual", ("Fixed", "GBP"): "Actual/Actual"}
    check(det["DAY_COUNT"] == day_count.get(("Float" if floater else "Fixed", det["TRANCHE_CURRENCY"])),
          f"{sid}: DAY_COUNT {det['DAY_COUNT']} for {det['COUPON_TYPE']} {det['TRANCHE_CURRENCY']}")
    check(det["ASSET_CLASS_TYPE"] == "Corporate", f"{sid}: ASSET_CLASS_TYPE")
    check(det["COUPON_TYPE"] in ("Fixed", "Float", "Prelim"), f"{sid}: COUPON_TYPE")
    check((det["COUPON_TYPE"], det["CALC_TYP"], det["CALC_TYP_DES"]) in CALC,
          f"{sid}: CALC_TYP pair {det['CALC_TYP']}/{det['CALC_TYP_DES']} for {det['COUPON_TYPE']}")
    if floater:
        check(det["REFIX_FREQ"] in REFIX, f"{sid}: REFIX_FREQ {det['REFIX_FREQ']} is not a code")
        check(det["RESET_IDX"] == {"USD": "SOFRRATE", "GBP": "SONIO/N", "EUR": "ESTRON"}.get(
              det["TRANCHE_CURRENCY"]), f"{sid}: RESET_IDX {det['RESET_IDX']} for {det['TRANCHE_CURRENCY']}")
    check(det["TRANCHE_STATUS"] in STATUSES, f"{sid}: TRANCHE_STATUS {det['TRANCHE_STATUS']!r}")
    if shape.get("status"):
        check(det["TRANCHE_STATUS"] == shape["status"], f"{sid}: status param ignored")
    for k, n in MAX_LEN.items():
        check(len(det[k]) <= n, f"{sid}: {k} longer than {n}")

    # Registration truth table (§22.5.3 T1) and the flat-id rule.
    reg = det["REGISTRATION_TYPE"]
    check(reg in ("144A", "Reg S", "144A/Reg S"), f"{sid}: REGISTRATION_TYPE {reg!r}")
    if shape.get("registration_type"):
        check(reg == shape["registration_type"], f"{sid}: registration param ignored")
    want = {"144A": ("TRUE", "FALSE"), "Reg S": ("FALSE", "TRUE"), "144A/Reg S": ("TRUE", "TRUE")}
    check((det["IS_144A"], det["IS_REG_S"]) == want.get(reg), f"{sid}: IS_144A/IS_REG_S for {reg}")
    check(det["SEC_REGISTERED_SECURITY"] == "FALSE", f"{sid}: SEC_REGISTERED_SECURITY")
    legs = (["SEC_144A"] if "144A" in reg else []) + (["SEC_REGS"] if "Reg S" in reg else [])
    for leg in ("SEC_144A", "SEC_REGS"):
        check((f"{leg}_FIGI" in det) == (leg in legs), f"{sid}: {leg} bundle presence for {reg}")
    for part in ("FIGI", "ISIN", "CUSIP"):                 # 144A first when both exist
        check(bool(legs) and det[part] == det.get(f"{legs[0]}_{part}"),
              f"{sid}: flat {part} is not the {legs[0] if legs else '(no)'} leg's")

    # FIGIs and the key built from one of them.
    for k in [k for k in det if k == "FIGI" or k.endswith("_FIGI")]:
        check(FIGI_RE.fullmatch(det[k]) is not None, f"{sid}: {k}={det[k]} breaks the FIGI pattern")
        check(_figi_check(det[k][:11]) == det[k][11], f"{sid}: {k} check digit")
    check(det["ISSUANCE_DATA_KEY"] == f"BBG:{det['FIGI']}-F", f"{sid}: ISSUANCE_DATA_KEY vs FIGI")

    check(int(det["MINIMUM_PIECE"]) >= int(det["MINIMUM_INCREMENT"]), f"{sid}: piece < increment")
    if callable_:
        check(int(det["FIRST_CALL_DATE"]) < int(det["MATURITY_DATE"]), f"{sid}: call after maturity")
    else:
        check(det["FIRST_CALL_DATE"] is None, f"{sid}: bullet FIRST_CALL_DATE={det['FIRST_CALL_DATE']!r}")
    check(det["AMT_OUTSTANDING"] == det["TOTAL_ISSUED_AMOUNT"], f"{sid}: AMT_OUTSTANDING")

    # Issuer row (§22.6): every copied value, and the country fields.
    row = ISSUERS.get(det["ISSUER_NAME"])
    check(row is not None, f"{sid}: issuer {det['ISSUER_NAME']!r} not in issuers.csv")
    if row:
        for k in ISSUER_COPIED:
            check(det[k] == row[k], f"{sid}: {k}={det[k]!r} but issuers.csv has {row[k]!r}")
        for k in ("ISSUER_COUNTRY", "CNTRY_OF_DOMICILE", "CNTRY_OF_INCORPORATION",
                  "COUNTRY_OF_ISSUE", "RISK_COUNTRY"):
            check(det[k] == row["COUNTRY"], f"{sid}: {k}={det[k]} but issuer is {row['COUNTRY']}")
        if row["TICKER"]:
            # The minter upper-cases (_TickerMinter); 4 rows carry lower-case tickers.
            check(det["ISSUER_TICKER"] == row["TICKER"].strip().upper(),
                  f"{sid}: ticker not the issuer's own")
    check(det["RTG_MDY_ISSUER"] == det["ISSUER_RATING"].split("/")[0], f"{sid}: RTG_MDY_ISSUER")

    if det["COUPON_TYPE"] == "Prelim":
        # No pricing (§5.2.1): the keys are present and empty (COUPON null, the text
        # fields ""); SECURITY_DES prints 0.
        for k in ("IPTS", "GUIDANCE", "REVISED_GUIDANCE", "FINAL_GUIDANCE", "CURRENT_LEVEL"):
            check(det[k] == "", f"{sid}: Prelim carries {k}={det[k]!r}")
        check(det["COUPON"] is None, f"{sid}: Prelim carries COUPON={det['COUPON']!r}")
        check(det["SECURITY_DES"].split(" ")[1] == "0", f"{sid}: Prelim SECURITY_DES coupon")
        return
    # Talk tightens IPT -> guidance -> revised -> final, one benchmark; level = final.
    ladder = [talk(det[k]) for k in ("IPTS", "GUIDANCE", "REVISED_GUIDANCE", "FINAL_GUIDANCE")]
    check(len({bm for bm, _ in ladder}) == 1, f"{sid}: talk benchmarks differ {ladder}")
    bps = [b for _, b in ladder]
    check(bps == sorted(bps, reverse=True) and len(set(bps)) == 4, f"{sid}: talk not tightening {bps}")
    check(det["CURRENT_LEVEL"] == det["FINAL_GUIDANCE"], f"{sid}: CURRENT_LEVEL != FINAL_GUIDANCE")

    # SECURITY_DES prints the coupon and the maturity the payload carries.
    mat = datetime.fromtimestamp(int(det["MATURITY_DATE"]) / 1000, timezone.utc).strftime("%m/%d/%y")
    check(det["SECURITY_DES"].startswith(det["ISSUER_TICKER"] + " ")
          and det["SECURITY_DES"].endswith(" " + mat), f"{sid}: SECURITY_DES {det['SECURITY_DES']!r}")
    if not floater:
        cpn = float(det["COUPON"])
        check(cpn * 8 == int(cpn * 8), f"{sid}: fixed COUPON {cpn} is not on the 1/8 grid")


def assert_deal(payloads: list, shape: dict) -> None:
    n = shape.get("tranches", 1)
    check(len(payloads) == n, f"{shape}: {len(payloads)} payloads for {n} tranches")
    for p in payloads:
        check(p.get("MESSAGE_TYPE") == "EVENT_NEW_ISSUANCE_DATA"
              and p.get("SERVICE_NAME") == "ISSUANCE_EVENT_HANDLER", f"{shape}: envelope")
        assert_tranche(p["DETAILS"], shape)
    dets = [p["DETAILS"] for p in payloads]
    for k in DEAL_LEVEL:
        check(len({d.get(k) for d in dets}) == 1, f"{shape}: {k} differs across the deal's tranches")
    keys = [d["ISSUANCE_DATA_KEY"] for d in dets]
    check(len(set(keys)) == len(keys), f"{shape}: duplicate ISSUANCE_DATA_KEY in one deal")
    types = [d["COUPON_TYPE"] for d in dets]
    ct = shape.get("coupon_type")
    if ct in ("Fixed", "Float", "Prelim"):
        check(set(types) == {ct}, f"{shape}: coupon_type param ignored: {types}")
    elif ct == "Mixed" and n > 1:
        check(types.count("Float") == 1, f"{shape}: Mixed must carry exactly one Float: {types}")
    elif not ct:
        check(len(set(types)) == 1, f"{shape}: blank coupon_type must be one draw per deal")


def shapes() -> list:
    out, i = [], 0
    for n in (1, 2, 3):
        for reg in ("144A", "Reg S", "144A/Reg S"):
            for ct in ("Fixed", "Float"):
                out.append({"tranches": n, "registration_type": reg, "coupon_type": ct,
                            "status": STATUSES[i % len(STATUSES)]})
                i += 1
    out += [{"tranches": 4, "coupon_type": "Mixed", "status": "PRICED"},
            {"tranches": 2, "coupon_type": "Prelim", "currency": "GBP", "status": "MANDATE"},
            {"tranches": 3, "currency": "EUR"},                      # everything drawn
            {"tranches": 1}]
    return out


def main() -> int:
    n = 0
    for shape in shapes():
        for _ in range(REPEATS):
            payloads = generate(dict(shape))
            assert_deal(payloads, shape)
            n += len(payloads)

    # Bad params warn and draw rather than failing the run (Bonds' convention).
    q: queue.Queue = queue.Queue()
    run_lgim({"dry_run": True, "status": "BOGUS", "coupon_type": "Zero", "currency": "CHF",
              "sleep_ms": None}, {}, threading.Event(), q)
    msgs = []
    while (item := q.get()) is not None:
        msgs.append(item)
    check(sum(1 for m in msgs if m.get("level") == "warn" and "Unsupported" in m.get("msg", "")) == 3
          and sum(1 for m in msgs if m.get("level") == "warn" and "Unsupported currency" in m.get("msg", "")) == 1,
          "bad status / coupon_type / currency should each warn")
    check(any(m.get("type") == "summary" and m["success"] == 1 for m in msgs),
          "bad params should still produce a deal")

    # A fatal error still ends summary-then-sentinel (CLAUDE.md engine contract).
    q = queue.Queue()
    run_lgim({"dry_run": True, "ref_dir": str(REF / "_no_such_dir")}, {}, threading.Event(), q)
    msgs = []
    while (item := q.get()) is not None:
        msgs.append(item)
    check(any(m.get("level") == "error" for m in msgs) and msgs[-1].get("type") == "summary",
          "a fatal error must log, then emit a summary before the sentinel")

    # A 200 can still be a NACK; every ERROR entry is reported (no network: a stub session).
    class _Resp:
        def __init__(self, code, body):
            self.status_code, self._body, self.text = code, body, json.dumps(body)

        def json(self):
            return self._body

    class _Sess:
        def __init__(self, resp):
            self.resp = resp

        def post(self, *a, **k):
            return self.resp

    nack = {"MESSAGE_TYPE": "EVENT_NACK", "ERROR": [{"TEXT": "$.DETAILS.CALC_TYP: bad"},
                                                     {"TEXT": "$.DETAILS.COUPON: bad"}]}
    got = _post(_Sess(_Resp(200, nack)), "u", {}, {}, True)
    check(got is not None and len(got) == 2 and "CALC_TYP" in got[0] and "COUPON" in got[1],
          f"200 + EVENT_NACK must fail with every ERROR line, got {got}")
    check(_post(_Sess(_Resp(200, {"MESSAGE_TYPE": "EVENT_ACK"})), "u", {}, {}, True) is None,
          "a plain ACK must pass")
    check(_post(_Sess(_Resp(500, {"ERROR": []})), "u", {}, {}, True) is not None,
          "a 500 must fail")

    print(f"lgim: {n} tranche payloads asserted across {len(shapes())} shapes x {REPEATS} repeats")
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for f in list(dict.fromkeys(FAILURES))[:40]:
            print("  -", f)
        return 1
    print("      all §22.5 / §22.6 insert rules hold.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
