"""Dry-run assertions for the LGIM insert engine — build slices S2 and S7, spec §22.5 /
§22.6 / §22.7.

Each insert is checked twice: the **complete** tranche the store keeps (every value,
the §22.5 / §22.6 rules) and the **sent** record at its status (the §22.7 matrix, which
is written out by hand below — like the key list, not imported from the engine).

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
from engines.lgim_engine import _post, run_lgim, stage_payload, to_wire  # noqa: E402

# §22.18 — EVENT_CREATE_NEW_ISSUANCE_DATA, from the live NACK of 2026-12-17 (by hand, not
# imported): every property it named as undefined, and every type it named.
WIRE_REJECTED = {"DATASOURCE_ID", "ISSUANCE_DATA_KEY", "PRELIMINARY_SECURITY_TENOR",
                 "CURRENCY_CODE", "ISSUER_RATING", "COUNTRY_OF_ISSUE", "FIRST_COUPON_DATE",
                 "REGISTRATION_TYPE", "SEC_REGS_ISIN", "SEC_REGS_CUSIP", "SEC_REGS_FIGI",
                 "SEC_REGS_TICKER", "RTG_MDY_ISSUER", "ID_BB_COMPANY", "RTG_MOODY", "RTG_SP",
                 "RTG_FITCH", "SECURITY_DES", "CALL_INDICATOR", "IS_144A", "IS_REG_S",
                 "SEC_REGISTERED_SECURITY", "REG_RIGHTS", "FIGI", "ISIN", "CUSIP",
                 # not in the dev's insert sample (2026-12-17): registration is per security
                 # now; BOOK_STATUS is derived by the handler; an insert names no tranche.
                 "TRANCHE_REG_TYPE", "BOOK_STATUS", "ISSUANCE_KEY", "DEAL_ID",
                 # not sent, by decision: Equity-only (§22.5.2) and paused (Q7).
                 "CURRENT_TBOOK_SIZE", "ICB_INDUSTRY_NAME", "ICB_SUPERSECTOR_NAME",
                 "ICB_SECTOR_NAME", "ICB_SUBSECTOR_NAME", "ICB_INDUSTRY_NUM",
                 "ICB_SUPERSECTOR_NUM", "ICB_SECTOR_NUM", "ICB_SUBSECTOR_NUM",
                 "TOTAL_ISSUED_AFTER_TAP"}               # a new issue is never tapped
# The dev's rule list (2026-12-17): these five are strings, every other flag a JSON boolean.
WIRE_STRING_FLAGS = ["CAPITAL_CONTINGENT_SECURITY", "ERISA", "INFLATION_LINKED_INDICATOR",
                     "IS_PERPETUAL", "IS_ESG"]          # "boolean found, string expected"
WIRE_INT_DATES = ["MATURITY_DATE", "TRANCHE_SETTLEMENT_DATE", "EXPECTED_PRICING_DATE",
                  "FIRST_CALL_DATE", "FIRST_COUPON_DT", "DEAL_CREATED_ON", "ANNOUNCEMENT_DT",
                  "TRANCHE_PRICING_DATE", "ISSUE_DT"]  # "string found, integer expected"
WIRE_NUMBERS = ["TOTAL_ISSUED_AMOUNT", "AMT_OUTSTANDING", "COUPON", "MINIMUM_PIECE",
                "MINIMUM_INCREMENT", "YEARS_TO_MATURITY", "NC_TILL", "SPREAD",
                "ORIGINAL_ISSUE_DISCOUNT", "YIELD_TO_WORST"]   # numbers in the sample
WIRE_BOOLS = ["EMERGING_MKT_IND", "IS_ROADSHOW", "IS_CONVERTIBLE", "PUT_INDICATOR",
              "TAPPED_INDICATOR", "WILL_NOT_GROW"]     # JSON booleans in the sample
# Strings in the sample that are numbers to look at: sent as strings, never converted.
WIRE_NUMERIC_STRINGS = ["RE_OFFER_PRICE", "RE_OFFER_YIELD", "LAUNCH_PRICE"]
# The values the NACK did not object to, which must survive the conversion untouched.
WIRE_SAME = ["IPTS", "GUIDANCE", "REVISED_GUIDANCE", "FINAL_GUIDANCE", "CURRENT_LEVEL",
             "CALC_TYP", "CALC_TYP_DES", "NACE_CLASS_NAME", "CNTRY_OF_DOMICILE",
             "BENCHMARK_FOR_PRICING", "BICS_LEVEL_4_SUB_INDUSTRY_CODE",
             "CLASSIFICATION_LEVEL_4_NAME", "ISSUER_NAME", "EXCH_NAMES", "TRANCHE_NAME",
             "MANDATE_TEXT", "ISSUER_LEI", "INVESTOR_STATUS", "NIP", "FINAL_TERMS"]
# Renamed onto the data class's names (§22.18).
WIRE_RENAMED = {"TENOR": "PRELIMINARY_SECURITY_TENOR",
                "TRANCHE_MOODYS": "RTG_MOODY", "TRANCHE_SP": "RTG_SP", "TRANCHE_FITCH": "RTG_FITCH"}
# TRANCHE_STATUS: the dev's eight values; §22.2's normalised deal status per source status.
WIRE_STATUS_VALUES = {"Investor Call", "Talk", "Announced", "Update", "Final Terms",
                      "Allocated", "Pricing", "Cancelled"}
WIRE_STATUS_OF = {"MANDATE": "Investor Call", "TALK": "Talk", "REVISED TALK": "Talk",
                  "IPT": "Announced", "NEW DEAL": "Announced", "GUIDANCE": "Update",
                  "REVISED GUIDANCE": "Update", "FINAL GUIDANCE": "Update",
                  "FINAL SPREAD": "Update", "FINAL TERMS": "Final Terms",
                  "LAUNCH": "Final Terms", "ALLOCATION OUT": "Allocated", "PRICED": "Pricing"}


def assert_wire(w: dict, staged: dict, sid: str) -> None:
    bad = sorted(k for k in w if k in WIRE_REJECTED or k.startswith(("SEC_", "DER_")))
    check(not bad, f"{sid}: wire carries keys the event rejects: {bad}")
    for k in WIRE_STRING_FLAGS:
        check(w.get(k) in ("true", "false"), f"{sid}: wire {k}={w.get(k)!r}, want 'true'/'false'")
    for k in WIRE_INT_DATES:
        check(w.get(k) is None or type(w[k]) is int, f"{sid}: wire {k}={w.get(k)!r} not an integer")
    check(w["MATURITY_DATE"] == int(staged["MATURITY_DATE"]), f"{sid}: wire MATURITY_DATE value")
    for k in WIRE_NUMBERS:
        v = w.get(k)
        check(v is None or (type(v) in (int, float)), f"{sid}: wire {k}={v!r} not a number")
        check((v is None) == (staged.get(k) is None), f"{sid}: wire {k} null-ness changed")
    for k in WIRE_BOOLS:
        check(type(w.get(k)) is bool, f"{sid}: wire {k}={w.get(k)!r} not a boolean")
    for k in WIRE_SAME:
        check(w.get(k) == staged.get(k), f"{sid}: wire {k} {w.get(k)!r} != {staged.get(k)!r}")
    for k in WIRE_NUMERIC_STRINGS:
        check(k not in w or isinstance(w[k], str), f"{sid}: wire {k}={w.get(k)!r} not a string")
    for wk, ik in WIRE_RENAMED.items():
        check(w.get(wk) == staged.get(ik), f"{sid}: wire {wk} is not {ik}")
    # The dev's NACK rules (2026-12-17).
    check(w["TRANCHE_STATUS"] in WIRE_STATUS_VALUES
          and w["TRANCHE_STATUS"] == WIRE_STATUS_OF[staged["TRANCHE_STATUS"]],
          f"{sid}: wire TRANCHE_STATUS {w['TRANCHE_STATUS']!r} for {staged['TRANCHE_STATUS']}")
    check(bool(w.get("ISSUER_TICKER")) and bool(w.get("ISSUER_NAME")), f"{sid}: ticker/name")
    if w["IS_ROADSHOW"]:
        check(bool((w.get("MANDATE_TEXT") or "").strip()), f"{sid}: roadshow without MANDATE_TEXT")
    else:
        check(bool(w.get("TRANCHE_CURRENCY")) and (w.get("TENOR") or w.get("MATURITY_DATE")
              or w.get("IS_PERPETUAL") == "true"), f"{sid}: non-roadshow needs currency + tenor")
    check(w.get("INVESTOR_STATUS") != "AUTOCLOSED", f"{sid}: INVESTOR_STATUS AUTOCLOSED")
    check(("ESG_TYPE" in w) == (w["IS_ESG"] == "true"), f"{sid}: ESG_TYPE without IS_ESG")
    check("ESG_TYPE" not in w or (isinstance(w["ESG_TYPE"], list) and w["ESG_TYPE"]),
          f"{sid}: ESG_TYPE {w.get('ESG_TYPE')!r} is not a non-empty list")
    # SECURITIES: one per registration leg, carrying the internal SEC_* identifiers.
    reg = staged["REGISTRATION_TYPE"]
    legs = {"144A": ["144A"], "Reg S": ["REGS"], "144A/Reg S": ["REGS", "144A"]}[reg]
    secs = w.get("SECURITIES") or []
    check([s.get("SECURITY_TYPE") for s in secs] == legs, f"{sid}: SECURITIES legs for {reg}")
    for s in secs:
        leg = "SEC_144A" if s.get("SECURITY_TYPE") == "144A" else "SEC_REGS"
        check(len(s.get("ISIN") or "") == 12 and len(s.get("CUSIP") or "") == 9,
              f"{sid}: ISIN/CUSIP length {s.get('ISIN')!r}/{s.get('CUSIP')!r}")
        check([s.get(p) for p in ("ISIN", "CUSIP", "FIGI")]
              == [staged.get(f"{leg}_{p}") for p in ("ISIN", "CUSIP", "FIGI")],
              f"{sid}: {leg} identifiers not carried into SECURITIES")
        check(s.get("SECURITY_STATUS") in ("ACTIVE", "INACTIVE"), f"{sid}: SECURITY_STATUS")
        check(s.get("REGISTRATION_TYPE") == {"144A": "144A", "REGS": "Reg S"}[s["SECURITY_TYPE"]],
              f"{sid}: security REGISTRATION_TYPE {s.get('REGISTRATION_TYPE')!r}")
        check(type(s.get("REG_RIGHTS")) is bool, f"{sid}: REG_RIGHTS not a boolean")
        # The platform generates it (UUID + "ISLO1", §22.4.2): an insert never sends one.
        check("ISSUANCE_SECURITY_ID" not in s, f"{sid}: an insert sent ISSUANCE_SECURITY_ID")
    rating = staged["ISSUER_RATING"].split("/")
    check([w.get(k) for k in ("ISSUER_MOODYS", "ISSUER_SP", "ISSUER_FITCH")] == rating,
          f"{sid}: issuer rating not split into ISSUER_MOODYS/SP/FITCH")
    check(("REFIX_FREQ" in w) == (staged["COUPON_TYPE"] == "Float"), f"{sid}: wire floater pair")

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
            "IS_REG_S", "CALL_INDICATOR", "IS_PERPETUAL", "SEC_REGISTERED_SECURITY", "REG_RIGHTS",
            "IS_CONVERTIBLE", "PUT_INDICATOR", "TAPPED_INDICATOR", "WILL_NOT_GROW", "IS_ESG"]
DATES = ["MATURITY_DATE", "FIRST_CALL_DATE", "EXPECTED_PRICING_DATE",
         "TRANCHE_SETTLEMENT_DATE", "FIRST_COUPON_DATE", "DEAL_CREATED_ON", "ANNOUNCEMENT_DT",
         "TRANCHE_PRICING_DATE", "ISSUE_DT"]
# Fields the server parses as numbers: "" NACKs `For input string: ""` (live S6). The only
# keys that may be null — absent, not blank: a bullet's call date, and the two staged
# numbers before their status (§22.7).
NUMERIC = DATES + ["COUPON", "AMT_OUTSTANDING", "MINIMUM_PIECE", "MINIMUM_INCREMENT",
                   "TOTAL_ISSUED_AMOUNT", "YEARS_TO_MATURITY", "NC_TILL", "SPREAD",
                   "ORIGINAL_ISSUE_DISCOUNT", "YIELD_TO_WORST"]
NULLABLE = {"FIRST_CALL_DATE", "COUPON", "AMT_OUTSTANDING", "NC_TILL", "ANNOUNCEMENT_DT",
            "SPREAD", "ORIGINAL_ISSUE_DISCOUNT", "YIELD_TO_WORST", "TRANCHE_PRICING_DATE",
            "ISSUE_DT"}
FIXED_ONLY = {"RE_OFFER_YIELD", "YIELD_TO_WORST"}  # a floater prices at par, no yield

# §22.7 matrix (S7), by hand from the agreed decision: the first status at which each
# staged field carries its value. Before it the field is null (a number) or "" (text).
# Every other key is sent unchanged at every status, except CURRENT_LEVEL and
# SECURITY_DES, which evolve (checked in assert_stage).
FIRST_STATUS = {"IPTS": "IPT", "RTG_MOODY": "IPT", "RTG_SP": "IPT", "RTG_FITCH": "IPT",
                "EXCH_NAMES": "IPT", "GUIDANCE": "GUIDANCE", "AMT_OUTSTANDING": "GUIDANCE",
                "REVISED_GUIDANCE": "REVISED GUIDANCE", "FINAL_GUIDANCE": "FINAL GUIDANCE",
                "COUPON": "FINAL TERMS",
                # §22.18 fields: announced with IPT, spread with the final level, the
                # pricing outcome at FINAL TERMS, the launch price at LAUNCH.
                "ANNOUNCEMENT_DT": "IPT", "ISSUE_EXPECTED_MOODYS": "IPT",
                "ISSUE_EXPECTED_SP": "IPT", "ISSUE_EXPECTED_FITCH": "IPT",
                "SPREAD": "FINAL GUIDANCE", "FINAL_TERMS": "FINAL TERMS", "NIP": "FINAL TERMS",
                "RE_OFFER_PRICE": "FINAL TERMS", "RE_OFFER_YIELD": "FINAL TERMS",
                "ORIGINAL_ISSUE_DISCOUNT": "FINAL TERMS", "YIELD_TO_WORST": "FINAL TERMS",
                "TRANCHE_PRICING_DATE": "FINAL TERMS", "ISSUE_DT": "FINAL TERMS",
                "LAUNCH_PRICE": "LAUNCH"}
STAGED_NUMBERS = {"AMT_OUTSTANDING", "COUPON", "ANNOUNCEMENT_DT", "SPREAD",
                  "ORIGINAL_ISSUE_DISCOUNT", "YIELD_TO_WORST", "TRANCHE_PRICING_DATE", "ISSUE_DT"}
BOOK_CLOSED = {"LAUNCH", "ALLOCATION OUT", "PRICED"}
# CURRENT_LEVEL: the latest level communicated. TALK / REVISED TALK sit 20 / 10 bp wide
# of IPT; from FINAL GUIDANCE on it is the final level.
LEVEL_FROM = {"IPT": "IPTS", "NEW DEAL": "IPTS", "GUIDANCE": "GUIDANCE",
              "REVISED GUIDANCE": "REVISED_GUIDANCE"}
TALK_WIDE = {"TALK": 20, "REVISED TALK": 10}


def known(field: str, status: str) -> bool:
    """STATUSES order puts NEW DEAL after IPT and FINAL SPREAD after FINAL GUIDANCE,
    so 'at or after the first status' also covers each one's position-sharer."""
    return STATUSES.index(status) >= STATUSES.index(FIRST_STATUS[field])

# §22.6: one row, read off, identical on every tranche of the deal.
ISSUER_COPIED = ([f"BICS_LEVEL_{i}_{n}_{p}" for i, n in ((1, "SECTOR"), (2, "INDUSTRY_GROUP"),
                  (3, "INDUSTRY"), (4, "SUB_INDUSTRY")) for p in ("CODE", "NAME")]
                 + [f"CLASSIFICATION_LEVEL_{i}_{p}" for i in range(1, 5) for p in ("CODE", "NAME")]
                 + ["NACE_CLASS_NAME", "ID_BB_COMPANY", "RTG_MDY_ISSUER",
                    "ISSUER_RATING"])
DEAL_LEVEL = ISSUER_COPIED + ["ISSUER_NAME", "ISSUER_TICKER", "ISSUER_COUNTRY", "CNTRY_OF_DOMICILE",
                              "CNTRY_OF_INCORPORATION", "ERISA", "TRANCHE_STATUS",
                              "REGISTRATION_TYPE", "TRANCHE_CURRENCY", "EXPECTED_PRICING_DATE",
                              "BOND_SENIORITY", "TRANCHE_SETTLEMENT_DATE",
                              # §22.18: drawn once per deal
                              "ISSUER_LEI", "MANDATE_TEXT", "USE_OF_PROCEEDS", "OUTLOOK_MOODYS",
                              "OUTLOOK_SP", "OUTLOOK_FITCH", "IS_ESG", "ESG_TYPE",
                              "DEAL_DOCUMENT", "LEAD_MANAGER", "MARKETING_LINK",
                              "DEAL_CREATED_ON", "TRANCHE_SETTLEMENT_PERIOD"]

# The LGIM app's BOND_SENIORITY drop-down (user, 2026-12-17), spelled exactly as given —
# "Covered Pfanbriefe" included.
SENIORITY_DROPDOWN = {
    "Additional Tier 1", "Additional Tier 2", "Asset Backed", "Corporate Hybrid",
    "Covered Pfanbriefe", "ESOP", "FRCS", "Insurance RT1", "Insurance T2/T3",
    "Junior Subordinated", "Preferred", "Secured", "Senior Bank", "Senior Holdco",
    "Senior Non-Preferred", "Senior Preferred", "Senior Secured", "Senior Subordinated",
    "Senior Unsecured", "Sub Bank", "Sub Holdco", "Subordinated", "SUKUK", "Tier 2",
    "Unsecured"}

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
    """Dry-run the engine with an empty env; return (sent, complete) pairs — the logged
    payloads, and the complete tranches the dry-run insert stored for them."""
    sent = _generate(params)
    # The wire carries no ISSUANCE_DATA_KEY (§22.18), so the deal is the newest stored
    # one — runs are sequential — checked by issuer and tranche count.
    listed = lgim_store.list_deals()
    deal = lgim_store.get_deal(listed[0]["id"]) if listed else None
    if deal and not (deal["issuer"] == sent[0]["DETAILS"]["ISSUER_NAME"]
                     and len(deal["tranches"]) == len(sent)):
        deal = None
    check(deal is not None, f"{params}: the insert was not stored")
    complete = [t["payload"] for t in deal["tranches"]] if deal else sent
    return list(zip(sent, complete))


def _generate(params: dict) -> list:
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


def assert_format(det: dict, sid: str) -> None:
    """Shape and wire format — holds for the sent record and the complete tranche alike."""
    floater = det.get("COUPON_TYPE") == "Float"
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


def assert_stage(det: dict, full: dict, sid: str) -> None:
    """The §22.7 matrix: the sent record is the complete tranche with the not-yet-known
    fields emptied, CURRENT_LEVEL at the latest level, and a 0 coupon in SECURITY_DES
    until FINAL TERMS. Nothing else differs."""
    status = det["TRANCHE_STATUS"]
    check(status == full["TRANCHE_STATUS"], f"{sid}: stored status differs from sent")
    for k in FIRST_STATUS:
        if k not in full:                              # fixed-only on a floater
            check(k not in det, f"{sid}: {k} appeared in the staged view")
            continue
        if known(k, status):
            check(det[k] == full[k] and det[k] not in (None, ""),
                  f"{sid}: {k} should be sent at {status}, got {det[k]!r}")
        else:
            empty = None if k in STAGED_NUMBERS else ""
            check(det[k] == empty, f"{sid}: {k} should be {empty!r} at {status}, got {det[k]!r}")
    evolving = {"CURRENT_LEVEL", "SECURITY_DES", "TRANCHE_NAME", "WILL_NOT_GROW",
                "INVESTOR_STATUS"}
    diff = sorted(k for k in set(det) | set(full)
                  if k not in FIRST_STATUS and k not in evolving and det.get(k) != full.get(k))
    check(not diff, f"{sid}: fields outside the matrix differ from the complete tranche: {diff}")

    if status == "MANDATE":
        want = ""
    elif status in TALK_WIDE:
        bm, ipt = talk(full["IPTS"])
        want = f"{bm}+{ipt + TALK_WIDE[status]} area"
    else:
        want = full[LEVEL_FROM.get(status, "FINAL_GUIDANCE")]
    check(det["CURRENT_LEVEL"] == want, f"{sid}: CURRENT_LEVEL {det['CURRENT_LEVEL']!r} at "
                                         f"{status}, expected {want!r}")

    # §22.18 evolving values: the book stops growing at the final level, closes to
    # investors at LAUNCH, and the tranche is named by its coupon once that is set.
    check(det["WILL_NOT_GROW"] == ("TRUE" if known("FINAL_GUIDANCE", status) else "FALSE"),
          f"{sid}: WILL_NOT_GROW {det['WILL_NOT_GROW']} at {status}")
    check(det["INVESTOR_STATUS"] == ("CLOSED" if status in BOOK_CLOSED else "OPEN"),
          f"{sid}: INVESTOR_STATUS {det['INVESTOR_STATUS']} at {status}")
    if known("COUPON", status):
        check(det["TRANCHE_NAME"] == full["TRANCHE_NAME"], f"{sid}: TRANCHE_NAME at {status}")
    else:
        want_name = (f"{full['ISSUER_TICKER']} {full['TRANCHE_CURRENCY']} "
                     f"{full['PRELIMINARY_SECURITY_TENOR']}"
                     + (" FRN" if full["COUPON_TYPE"] == "Float" else ""))
        check(det["TRANCHE_NAME"] == want_name,
              f"{sid}: TRANCHE_NAME {det['TRANCHE_NAME']!r} before pricing, want {want_name!r}")

    if full["COUPON_TYPE"] == "Fixed" and not known("COUPON", status):
        mat = full["SECURITY_DES"].rsplit(" ", 1)[-1]
        check(det["SECURITY_DES"] == f"{full['ISSUER_TICKER']} 0 {mat}",
              f"{sid}: SECURITY_DES {det['SECURITY_DES']!r} should print a 0 coupon at {status}")
    else:
        check(det["SECURITY_DES"] == full["SECURITY_DES"], f"{sid}: SECURITY_DES at {status}")


def assert_tranche(det: dict, shape: dict) -> None:
    """The complete tranche (what the store keeps): every §22.5 / §22.6 value rule."""
    sid = f"{shape} {det.get('ISSUANCE_DATA_KEY')}"
    floater = det.get("COUPON_TYPE") == "Float"
    callable_ = det.get("CALL_INDICATOR") == "TRUE"
    assert_format(det, sid)
    for k in FIRST_STATUS:
        if k in FIXED_ONLY and floater:
            check(k not in det, f"{sid}: a floater carries {k}")
            continue
        check(det.get(k) not in (None, ""), f"{sid}: the complete tranche lacks {k}")
    # Today — or tomorrow, if the suite crossed UTC midnight while running.
    check(int(det["EXPECTED_PRICING_DATE"]) in (int(TODAY_MS), int(TODAY_MS) + 86_400_000),
          f"{sid}: EXPECTED_PRICING_DATE is not the insert date")
    # The standard codes — DAY_COUNT is free text on the LGIM event (user, 2026-12-17).
    day_count = {("Float", "USD"): "ACT/360", ("Float", "EUR"): "ACT/360",
                 ("Float", "GBP"): "ACT/365F", ("Fixed", "USD"): "30/360",
                 ("Fixed", "EUR"): "ACT/ACT", ("Fixed", "GBP"): "ACT/ACT"}
    check(det["DAY_COUNT"] == day_count.get(("Float" if floater else "Fixed", det["TRANCHE_CURRENCY"])),
          f"{sid}: DAY_COUNT {det['DAY_COUNT']} for {det['COUPON_TYPE']} {det['TRANCHE_CURRENCY']}")
    check(det["ASSET_CLASS_TYPE"] == "Corporate", f"{sid}: ASSET_CLASS_TYPE")
    check(det["BOND_SENIORITY"] in SENIORITY_DROPDOWN,
          f"{sid}: BOND_SENIORITY {det['BOND_SENIORITY']!r} is not on the LGIM drop-down")
    check(det["COUPON_FREQUENCY"] in ("Annual", "Semi-Annual", "Quarterly", "Monthly"),
          f"{sid}: COUPON_FREQUENCY {det['COUPON_FREQUENCY']!r}")
    check(det["COUPON_TYPE"] in ("Fixed", "Float"), f"{sid}: COUPON_TYPE")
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

    # §22.18 values: derived from the ones above, so they must agree with them.
    final_bps = talk(det["FINAL_GUIDANCE"])[1]
    check(det["SPREAD"] == str(final_bps) and det["FINAL_TERMS"] == det["FINAL_GUIDANCE"],
          f"{sid}: SPREAD {det['SPREAD']} / FINAL_TERMS {det['FINAL_TERMS']} vs final level")
    ig = det["BOND_CLASS"] == "Investment Grade"
    check((det["TRADE_DESK"], det["RATING_CLASSIFICATION"])
          == (("IG", "Investment Grade") if ig else ("HY", "High Yield")), f"{sid}: TRADE_DESK")
    check([det[f"ISSUE_EXPECTED_{a}"] for a in ("MOODYS", "SP", "FITCH")]
          == [det["RTG_MOODY"], det["RTG_SP"], det["RTG_FITCH"]], f"{sid}: ISSUE_EXPECTED_*")
    lei = det["ISSUER_LEI"]
    check(len(lei) == 20 and int("".join(str(int(c, 36)) for c in lei)) % 97 == 1,
          f"{sid}: ISSUER_LEI {lei} fails its ISO 7064 check")
    check(det["LEAD_MANAGER"] == det["BOOKRUNNERS"].split("/")[0], f"{sid}: LEAD_MANAGER")
    check(det["ISSUE_DT"] == det["TRANCHE_SETTLEMENT_DATE"], f"{sid}: ISSUE_DT")
    check(re.fullmatch(r"T\+\d+", det["TRANCHE_SETTLEMENT_PERIOD"]) is not None,
          f"{sid}: TRANCHE_SETTLEMENT_PERIOD {det['TRANCHE_SETTLEMENT_PERIOD']!r}")
    check(("ESG_TYPE" in det) == (det["IS_ESG"] == "TRUE"), f"{sid}: ESG_TYPE vs IS_ESG")
    check((det["NC_TILL"] is None) == (not callable_), f"{sid}: NC_TILL vs callability")
    check(det["TAPPED_INDICATOR"] == "FALSE" and "TOTAL_ISSUED_AFTER_TAP" not in det,
          f"{sid}: a new issue is not a tap")
    px = float(det["RE_OFFER_PRICE"])
    check(det["LAUNCH_PRICE"] == det["RE_OFFER_PRICE"], f"{sid}: LAUNCH_PRICE")
    check(abs(float(det["ORIGINAL_ISSUE_DISCOUNT"]) - max(0.0, 100 - px)) < 1e-6, f"{sid}: OID")
    year = datetime.fromtimestamp(int(det["MATURITY_DATE"]) / 1000, timezone.utc).year
    if floater:
        check(px == 100 and det["COUPON_INDEX"] == det["RESET_IDX"], f"{sid}: floater price/index")
        check(det["TRANCHE_NAME"] == f"{det['ISSUER_TICKER']} FRN {year}", f"{sid}: TRANCHE_NAME")
    else:
        y = float(det["RE_OFFER_YIELD"])
        check(det["YIELD_TO_WORST"] == det["RE_OFFER_YIELD"], f"{sid}: YIELD_TO_WORST")
        # Priced off the coupon: a coupon under the yield is a discount, over it a premium.
        check(95 < px < 105 and (px < 100) == (cpn < y - 1e-9) and (px > 100) == (cpn > y + 1e-9),
              f"{sid}: price {px} inconsistent with coupon {cpn} / yield {y}")
        check(det["TRANCHE_NAME"] == f"{det['ISSUER_TICKER']} {det['COUPON']}% {year}",
              f"{sid}: TRANCHE_NAME {det['TRANCHE_NAME']!r}")


def assert_deal(pairs: list, shape: dict) -> None:
    n = shape.get("tranches", 1)
    check(len(pairs) == n, f"{shape}: {len(pairs)} payloads for {n} tranches")
    staged_all = []
    for sent, full in pairs:
        check(sent.get("MESSAGE_TYPE") == "EVENT_CREATE_NEW_ISSUANCE_DATA"
              and sent.get("SERVICE_NAME") == "ISSUANCE_EVENT_HANDLER", f"{shape}: envelope")
        assert_tranche(full["DETAILS"], shape)
        sid = f"{shape} {full['DETAILS'].get('ISSUANCE_DATA_KEY')} (sent)"
        # The matrix is judged on the internal staged view; the wire is that view converted.
        staged = stage_payload(full)
        check(sent == to_wire(staged), f"{sid}: wire is not to_wire(stage_payload(stored))")
        assert_format(staged["DETAILS"], sid)
        assert_stage(staged["DETAILS"], full["DETAILS"], sid)
        assert_wire(sent["DETAILS"], staged["DETAILS"], sid)
        staged_all.append(staged)
    dets = [s["DETAILS"] for s in staged_all]
    for k in DEAL_LEVEL:
        check(len({d.get(k) for d in dets}) == 1, f"{shape}: {k} differs across the deal's tranches")
    keys = [d["ISSUANCE_DATA_KEY"] for d in dets]
    check(len(set(keys)) == len(keys), f"{shape}: duplicate ISSUANCE_DATA_KEY in one deal")
    types = [d["COUPON_TYPE"] for d in dets]
    ct = shape.get("coupon_type")
    if ct in ("Fixed", "Float"):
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
            {"tranches": 3, "coupon_type": "Mixed", "currency": "GBP", "status": "MANDATE"},
            {"tranches": 3, "currency": "EUR"},                      # everything drawn
            {"tranches": 1}]
    # §22.7: every status with both coupon types, so each matrix cell is exercised.
    out += [{"tranches": 1, "coupon_type": ct, "status": st}
            for st in STATUSES for ct in ("Fixed", "Float")]
    return out


def main() -> int:
    n = 0
    for shape in shapes():
        for _ in range(REPEATS):
            payloads = generate(dict(shape))
            assert_deal(payloads, shape)
            n += len(payloads)

    # Bad params warn and draw rather than failing the run (Bonds' convention). Prelim is
    # one of them now: the LGIM app rejects it (§22.7, S7).
    q: queue.Queue = queue.Queue()
    run_lgim({"dry_run": True, "status": "BOGUS", "coupon_type": "Prelim", "currency": "CHF",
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
    print("      all §22.5 / §22.6 insert rules and the §22.7 stage matrix hold.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
