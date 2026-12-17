"""LGIM engine — spec §22. Slices S2 (insert), S3 (deal store + update), S7 (per-stage data).

Two actions, both posting one tranche per request to the Bonds endpoint (§5.1, §22.3):

* ``insert`` — one deal of N tranches at a chosen source status (§22.2), remembered in
  the deal store (`lgim_store`, §22.8).
* ``update`` — one stored deal re-sent at a target status: every tranche. A backward or
  repeated status warns and is never blocked (R5, S6). The event identifies the tranche
  to update by ``ISSUANCE_KEY`` + ``DEAL_ID`` (§22.18), which only the platform knows: a
  live update reads them off the lookup (§22.4) and does not send a tranche it cannot
  find, since without them the re-send would create a new tranche. The store still keys
  tranches by ``ISSUANCE_DATA_KEY``, internally.

**What is sent at a status is a view of the complete tranche (S7, §22.7).** The insert
builds every value once, as if the deal had priced, and the store keeps that complete
tranche. Each send — insert or update — posts `stage_payload(complete)` at its status:
the fields not yet known there are null / "". The record therefore depends only on the
status (§22.7 decision 1a): a re-sent status carries identical values, and an update to
a status equals an insert at it.

**The payload is the Bonds payload plus 64 LGIM keys** (§22.5.3: 63 fields and a flat
`CUSIP`). The Bonds half comes from `bonds_engine._build_tranche`, *imported and never
edited* — every LGIM difference is an overlay applied here, so the Bonds tab's behaviour
cannot change (implementation.md, "rules for every slice").

Issuer-level values come off one `reference/lgim/issuers.csv` row, drawn once per deal
(§22.6). The deal-level economics are drawn once and the tranche values are *derived*
from them, never drawn independently: one spread ladder per tranche gives IPTS →
GUIDANCE → REVISED_GUIDANCE → FINAL_GUIDANCE, the coupon is base rate + final spread,
and SECURITY_DES / BENCHMARK_FOR_PRICING print those numbers.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import json
import queue
import random
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

import lgim_store
from engines.bonds_engine import (
    BOND_SENIORITY, BOOKRUNNERS, RefData as BondsRefData, _TickerMinter, _build_tranche,
    _epoch_ms, _figi_check,
)
from engines.url_utils import join_url
from paths import BACKEND_DIR

DEFAULT_REF_DIR = BACKEND_DIR / "reference" / "lgim"
DEFAULT_BONDS_REF_DIR = BACKEND_DIR / "reference" / "bonds"

# §22.2 — THE status table. The one place it lives: the warning rule below reads it,
# and S4 serves it to the frontend, so it is never duplicated in JSX. Rows are the
# source statuses in sequence order, spelled as sent: (status, position, stage,
# normalised deal status, normalised book status). Statuses sharing a position
# (IPT · NEW DEAL, FINAL GUIDANCE · FINAL SPREAD) move between each other silently.
STATUS_TABLE = [
    ("MANDATE",          1,  1, "Investor Call", "Pending"),
    ("TALK",             2,  2, "Talk",          "Pending"),
    ("REVISED TALK",     3,  2, "Talk",          "Pending"),
    ("IPT",              4,  3, "Announced",     "Book Open"),
    ("NEW DEAL",         4,  3, "Announced",     "Book Open"),
    ("GUIDANCE",         5,  4, "Update",        "Book Open"),
    ("REVISED GUIDANCE", 6,  4, "Update",        "Book Open"),
    ("FINAL GUIDANCE",   7,  4, "Update",        "Book Open"),
    ("FINAL SPREAD",     7,  4, "Update",        "Book Open"),
    ("FINAL TERMS",      8,  5, "Final Terms",   "Book Open"),
    ("LAUNCH",           9,  6, "Final Terms",   "Book Closed"),
    ("ALLOCATION OUT",  10,  7, "Allocated",     "Book Closed"),
    ("PRICED",          11,  8, "Pricing",       "Book Closed"),
]
STATUSES = [row[0] for row in STATUS_TABLE]
POSITION = {row[0]: row[1] for row in STATUS_TABLE}
# What the event accepts as TRANCHE_STATUS (§22.18): the normalised deal status, one of
# Investor Call · Talk · Announced · Update · Final Terms · Allocated · Pricing · Cancelled.
# The handler derives the book status from it, so BOOK_STATUS is not sent.
WIRE_STATUS = {row[0]: row[3] for row in STATUS_TABLE}
BOOK_CLOSED = {row[0] for row in STATUS_TABLE if row[4] == "Book Closed"}


def transition_warning(current: Optional[str], target: str) -> Optional[str]:
    """The §22.2 rule: warn when the target **is** the current status, or sits at a
    **lower position**. Never blocks — the caller logs it and carries on (R5)."""
    if current not in POSITION:
        return None                                     # nothing sent yet
    if target == current:
        return (f"Re-sending the current status {target} — the app will not move the "
                f"deal (sent anyway)")
    if POSITION[target] < POSITION[current]:
        return (f"{current} → {target} moves backward — it will not work on the app "
                f"(sent anyway)")
    return None


def deal_warning(statuses: List[str], target: str) -> Optional[str]:
    """The §22.2 rule for a whole deal, one current status per tranche (R4).

    One status per deal — but a NACK or Stop mid-run leaves tranches apart. Then the
    move is judged per tranche: backward if *any* tranche would go back (judged from
    the most advanced), and a "re-send" only if *every* tranche is already there.
    Re-sending the target to the tranches that missed it is a forward move. The engine
    logs this; the router serves it, so the rule is never re-implemented in JSX."""
    if not statuses:
        return None
    hi = max(statuses, key=lambda st: POSITION.get(st, 0))
    if len(set(statuses)) > 1:
        return (transition_warning(hi, target)
                if POSITION[target] < POSITION.get(hi, 0) else None)
    return transition_warning(hi, target)

REGISTRATION_TYPES = ["144A", "Reg S", "144A/Reg S"]
# No Prelim (§22.7, S7): the LGIM app rejects it, and the early statuses now carry the
# "no pricing yet" shape that Prelim used to stand for.
COUPON_TYPES = ["Fixed", "Float", "Mixed"]

# §22.7 (S7) — the per-stage matrix. Each staged field first carries its value at this
# position on STATUS_TABLE; before it, null on a number and "" on text (the S6 rule).
# Every field not listed is sent from MANDATE on. CURRENT_LEVEL and SECURITY_DES evolve
# rather than appear — see stage_payload.
FIRST_POSITION = {
    "IPTS": 4, "RTG_MOODY": 4, "RTG_SP": 4, "RTG_FITCH": 4, "EXCH_NAMES": 4,  # IPT / NEW DEAL
    "ANNOUNCEMENT_DT": 4, "ISSUE_EXPECTED_MOODYS": 4, "ISSUE_EXPECTED_SP": 4,
    "ISSUE_EXPECTED_FITCH": 4,
    "GUIDANCE": 5, "AMT_OUTSTANDING": 5,                                      # GUIDANCE
    "REVISED_GUIDANCE": 6,                                                    # REVISED GUIDANCE
    "FINAL_GUIDANCE": 7, "SPREAD": 7,                                         # FINAL GUIDANCE / SPREAD
    "COUPON": 8, "FINAL_TERMS": 8, "NIP": 8, "RE_OFFER_PRICE": 8,             # FINAL TERMS
    "RE_OFFER_YIELD": 8, "ORIGINAL_ISSUE_DISCOUNT": 8, "YIELD_TO_WORST": 8,
    "TRANCHE_PRICING_DATE": 8, "ISSUE_DT": 8,
    "LAUNCH_PRICE": 9,                                                        # LAUNCH
}
STAGED_NUMERIC = {"AMT_OUTSTANDING", "COUPON", "ANNOUNCEMENT_DT", "SPREAD",
                  "ORIGINAL_ISSUE_DISCOUNT", "YIELD_TO_WORST", "TRANCHE_PRICING_DATE", "ISSUE_DT"}
WILL_NOT_GROW_FROM = 7          # the book stops growing once the final level is set
# Talk sits wider than IPT: TALK at IPT + 20 bp, REVISED TALK at IPT + 10 bp. Fixed
# offsets, not draws, so they are derived from the stored IPTS and need no store change.
TALK_OVER_IPT = {2: 20, 3: 10}
_LEVEL_RE = re.compile(r"(?P<bm>.+?)\+(?P<bps>\d+) area")

# Keys the generated (and stored) record must never carry (§22.5.2, §22.5.4, §22.11): they
# are the platform's. Only `to_wire` puts them on the wire, and only as §22.18 allows —
# ISSUANCE_KEY + DEAL_ID on an update, read off the lookup; ISSUANCE_SECURITY_ID inside
# SECURITIES.
NEVER_SENT = {"ISSUANCE_SECURITY_ID", "ISSUANCE_KEY", "DEAL_ID"}
FLOAT_ONLY = ("RESET_IDX", "REFIX_FREQ", "COUPON_INDEX")   # §22.5.5: a fixed tranche has neither
FIXED_ONLY = ("RE_OFFER_YIELD", "YIELD_TO_WORST")          # a floater is priced at par, no yield

# §22.18 deal-level text. Drawn once per deal; the ESG proceeds line goes with IS_ESG.
USE_OF_PROCEEDS = ["General corporate purposes", "General corporate purposes and refinancing",
                   "Refinancing of existing indebtedness", "Funding of acquisition"]
ESG_TYPES = [["Green"], ["Social"], ["Sustainability"], ["Sustainability-Linked"],
             ["Green", "Sustainability"]]
OUTLOOKS = [("Stable", 70), ("Positive", 15), ("Negative", 15)]
# The offering document follows the registration: Reg S alone off a programme, else an
# indenture.
DEAL_DOCUMENT = {"Reg S": "EMTN Programme", "144A": "Indenture", "144A/Reg S": "Indenture"}
FREQ_PER_YEAR = {"Annual": 1, "Semi-Annual": 2, "Quarterly": 4, "Monthly": 12}

# FIGI: consonants and digits only, check digit last (§22.5.5).
FIGI_BODY = "BCDFGHJKLMNPQRSTVWXYZ0123456789"

TENORS_SINGLE = [3, 5, 7, 10]                            # as bonds_engine._build_single
TENOR_POOL = [2, 3, 4, 5, 5.5, 6, 7, 7.5, 8, 9, 10, 12, 12.5, 15, 20, 30]   # as _build_multi

# Per currency: (spread benchmark in talk, govt ticker for BENCHMARK_FOR_PRICING,
# base rate % the coupon is built on, Bloomberg reset index). These three are the only
# currencies LGIM sends (they are also all of reference/bonds/currencies.csv): a
# convention-less currency would print a floater's talk over one index and reset it on
# another, so another pinned currency warns and draws instead.
CCY_CONVENTIONS = {
    "USD": ("T", "T", 4.25, "SOFRRATE"),
    "GBP": ("G", "UKT", 4.50, "SONIO/N"),
    "EUR": ("MS", "DBR", 2.50, "ESTRON"),
}

# Seniority -> notches below the issuer rating (negative = better). Secured debt rates
# above the issuer, subordinated below it.
SENIORITY_NOTCH = {"Secured": -1, "Senior Unsecured": 0, "Senior Preferred": 0,
                   "Senior Non-Preferred": 1, "Junior Subordinated": 3}
IG_LAST_RANK = 10                                        # Baa3/BBB-/BBB- on ratings.csv

# Market day-count convention by (coupon type, currency), as the standard codes: the
# LGIM field is free text (user, 2026-12-17, §22.18.1), so this is not Bonds' vocabulary.
# SOFR / €STR floaters accrue ACT/360, SONIA ACT/365F; USD fixed 30/360, EUR/GBP fixed
# ACT/ACT.
DAY_COUNT = {("Float", "USD"): "ACT/360", ("Float", "EUR"): "ACT/360",
             ("Float", "GBP"): "ACT/365F", ("Fixed", "USD"): "30/360",
             ("Fixed", "EUR"): "ACT/ACT", ("Fixed", "GBP"): "ACT/ACT"}

# A floater's coupon frequency is its reset frequency. Free text on the LGIM event
# (user, 2026-12-17): Annual / Semi-Annual / Quarterly / Monthly.
FREQ_BY_REFIX = {"1": "Annual", "2": "Semi-Annual", "4": "Quarterly", "12": "Monthly"}

# Piece >= increment (§22.5.5). Real primary-market pairs, Bonds' string format.
PIECE_INCREMENT = [("200000", "1000"), ("100000", "1000"), ("2000", "1000"),
                   ("1000", "1000"), ("150000", "1000"), ("10000", "1000")]

_EIGHTHS = ["", "1/8", "1/4", "3/8", "1/2", "5/8", "3/4", "7/8"]


# ── reference data ────────────────────────────────────────────────────────────

class LgimRef:
    """`reference/lgim/` (built by S1's `_generate.py`). Unlike the other tools these
    files are **required**: a fallback would have to invent BICS / Classification /
    NACE chains, which is exactly what the reference data exists to prevent."""

    FILES = ("issuers.csv", "ratings.csv", "calc_types.csv", "refix_freq.csv")

    def __init__(self, ref_dir: Path) -> None:
        missing = [f for f in self.FILES if not (ref_dir / f).exists()]
        if missing:
            raise RuntimeError(f"LGIM reference data missing in {ref_dir}: "
                               f"{', '.join(missing)} — run reference/lgim/_generate.py")
        self.issuers = self._rows(ref_dir / "issuers.csv")
        ladder = sorted(self._rows(ref_dir / "ratings.csv"), key=lambda r: int(r["RANK"]))
        self.ladder: List[Tuple[str, str, str]] = [
            (r["RTG_MOODY"], r["RTG_SP"], r["RTG_FITCH"]) for r in ladder]
        self.rank = {m: i for i, (m, _, _) in enumerate(self.ladder)}
        self.calc: Dict[str, List[Tuple[Tuple[str, str], int]]] = {}
        for r in self._rows(ref_dir / "calc_types.csv"):
            self.calc.setdefault(r["COUPON_TYPE"], []).append(
                ((r["CALC_TYP"], r["CALC_TYP_DES"]), int(r["WEIGHT"])))
        self.refix = [(r["REFIX_FREQ"], int(r["WEIGHT"]))
                      for r in self._rows(ref_dir / "refix_freq.csv")]
        if not self.issuers or not self.ladder or not self.refix:
            raise RuntimeError(f"LGIM reference data in {ref_dir} is empty")
        off = sorted({r["RTG_MDY_ISSUER"] for r in self.issuers} - set(self.rank))
        if off:
            raise RuntimeError(f"issuers.csv ratings not on ratings.csv: {off[:5]}")
        for ct in ("Fixed", "Float"):
            if ct not in self.calc:
                raise RuntimeError(f"calc_types.csv has no {ct} rows")

    @staticmethod
    def _rows(path: Path) -> List[Dict[str, str]]:
        with path.open(newline="", encoding="utf-8-sig") as fh:
            return [{k: (v or "").strip() for k, v in r.items()} for r in csv.DictReader(fh)]


def _wchoice(items: List[Tuple[Any, int]]) -> Any:
    return random.choices([i for i, _ in items], weights=[w for _, w in items])[0]


# ── value helpers ─────────────────────────────────────────────────────────────

def _gen_figi() -> str:
    """A FIGI to the Bloomberg pattern. `bonds_engine._gen_figi` draws base-36, which
    includes vowels, so it is not reused; its check-digit function is."""
    root = "BBG" + "".join(random.choice(FIGI_BODY) for _ in range(8))
    return root + _figi_check(root)


def _utc_midnight(d: datetime) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def _from_ms(ms: str) -> datetime:
    return datetime.fromtimestamp(int(ms) / 1000, timezone.utc)


def _frac(c: float) -> str:
    """4.875 -> '4 7/8', 4.0 -> '4' (Bloomberg SECURITY_DES coupon form)."""
    whole, eighths = int(c), round((c - int(c)) * 8)
    if eighths == 8:
        whole, eighths = whole + 1, 0
    return f"{whole} {_EIGHTHS[eighths]}" if eighths else str(whole)


def _num(x: float) -> str:
    """4.875 -> '4.875', 4.5 -> '4.5', 4.0 -> '4'."""
    return f"{x:.3f}".rstrip("0").rstrip(".")


def _round5(x: float) -> int:
    return int(5 * round(x / 5))


def _erisa(name: str) -> str:
    """Stable per issuer, not per deal: Bloomberg treats ERISA as an issuer property
    (§22.5.5), and issuers.csv does not carry it."""
    return "TRUE" if int(hashlib.sha256(name.encode()).hexdigest(), 16) % 10 < 8 else "FALSE"


def _lei(name: str) -> str:
    """A 20-character LEI, stable per issuer (like ERISA): a 4-character LOU prefix, "00",
    12 characters, then the ISO 7064 MOD 97-10 check digits a real LEI carries."""
    body = "549300" + hashlib.sha256(f"lei:{name}".encode()).hexdigest().upper()[:12]
    num = int("".join(str(int(ch, 36)) for ch in body + "00"))
    return f"{body}{98 - num % 97:02d}"


def _price(coupon: float, yld: float, years: float, freq: int) -> float:
    """Price per 100 of a fixed bond at issue: its cash flows discounted at the yield."""
    n, r, c = max(1, round(years * freq)), yld / 100 / freq, coupon / freq
    return c * (1 - (1 + r) ** -n) / r + 100 * (1 + r) ** -n


def _business_days(start: datetime, end: datetime) -> int:
    """Weekdays after `start` up to and including `end` — the T+n settlement lag."""
    return sum(1 for d in range(1, (end - start).days + 1)
               if (start + timedelta(days=d)).weekday() < 5)


# ── deal construction ─────────────────────────────────────────────────────────

def _plan_coupons(coupon_type: Optional[str], n: int) -> Tuple[List[float], List[str]]:
    """Tenors and coupon types, the Bonds way (§5.2.1): blank = one Fixed/Float draw per
    deal; Fixed/Float pin; Mixed = a Fixed ladder plus one Float twin of the shortest
    tenor (a single tranche cannot be mixed, so it draws). No Prelim (§22.7, S7)."""
    if n == 1:
        tenors: List[float] = [random.choice(TENORS_SINGLE)]
    else:
        tenors = random.sample(TENOR_POOL, min(n, len(TENOR_POOL)))
        tenors += [TENOR_POOL[-1] + i + 1 for i in range(n - len(TENOR_POOL))]
    if coupon_type == "Mixed" and n > 1:
        tenors = tenors[:n - 1]
        short = tenors.index(min(tenors))
        tenors.insert(short + 1, tenors[short])
        coupons = ["Fixed"] * n
        coupons[short + 1] = "Float"
        return tenors, coupons
    pinned = None if coupon_type == "Mixed" else coupon_type
    return tenors, [pinned or random.choice(["Fixed", "Float"])] * n


def _lgim_fields(det: Dict[str, Any], ref: LgimRef, issuer: Dict[str, str],
                 deal: Dict[str, Any], tenor: float, coupon_type: str,
                 refix: Optional[str]) -> Dict[str, Optional[str]]:
    """The 64 LGIM keys for one tranche, plus the Bonds keys LGIM must override so the
    tranche tells one story. Every value is a string, as in the Bonds payload — except an
    absent number/date, which is None (null), never "" (see FIRST_CALL_DATE)."""
    ccy = det["TRANCHE_CURRENCY"]
    spread_bm, govt, base, reset_idx = CCY_CONVENTIONS[ccy]
    floater = coupon_type == "Float"
    reg = det["REGISTRATION_TYPE"]

    # Tranche rating: the issuer's, notched by seniority, clamped to the ladder.
    idx = ref.rank[issuer["RTG_MDY_ISSUER"]] + SENIORITY_NOTCH.get(deal["seniority"], 0)
    idx = max(0, min(len(ref.ladder) - 1, idx))
    moody, sp, fitch = ref.ladder[idx]

    # One spread ladder: talk tightens from IPT to final; the coupon is built on it.
    final = _round5(60 + 12 * idx + 3 * tenor + random.uniform(-10, 10))
    revised, guidance = final + 5, final + random.choice([10, 15])
    ipt = guidance + random.choice([20, 25, 30])
    bm = (det["IPTS"].split(" + ")[0] if floater else spread_bm) or spread_bm

    maturity = _from_ms(det["MATURITY_DATE"])
    mat_des = maturity.strftime("%m/%d/%y")
    if floater:
        coupon = round(base + final / 100, 3)
        security_des = f"{det['ISSUER_TICKER']} Float {mat_des}"
        benchmark = reset_idx
    else:
        coupon = round((base + final / 100) * 8) / 8
        # The priced form; before FINAL TERMS stage_payload prints the coupon as 0.
        security_des = f"{det['ISSUER_TICKER']} {_frac(coupon)} {mat_des}"
        govt_cpn = round(random.uniform(base - 0.5, base + 0.5) * 8) / 8
        benchmark = f"{govt} {_frac(govt_cpn)} {maturity.strftime('%m')}/15/{maturity.strftime('%y')}"

    piece, increment = random.choice(PIECE_INCREMENT)
    calc_code, calc_des = _wchoice(ref.calc[coupon_type if coupon_type in ref.calc else "Fixed"])
    callable_ = random.random() < 0.7
    is_144a = "144A" in reg
    is_regs = "Reg S" in reg
    # The flat identifiers are the single security's, or the 144A leg's (§22.5.3 T1).
    leg = "SEC_144A" if is_144a else "SEC_REGS"
    bank = issuer["BICS_LEVEL_2_INDUSTRY_GROUP_CODE"] == "1410"

    out: Dict[str, str] = {
        # Bonds keys LGIM overrides
        "TRANCHE_STATUS": deal["status"],
        "ISSUER_RATING": issuer["ISSUER_RATING"],
        "ISSUER_SECTOR": issuer["BICS_LEVEL_1_SECTOR_NAME"],
        "EMERGING_MKT_IND": "FALSE",                     # US/GB issuers only
        "BOND_CLASS": "Investment Grade" if idx < IG_LAST_RANK else "High Yield",
        "DAY_COUNT": DAY_COUNT["Float" if floater else "Fixed", ccy],
        "IPTS": f"{bm}+{ipt} area",
        "CURRENT_LEVEL": f"{bm}+{final}",
        "MINIMUM_PIECE": piece,
        "MINIMUM_INCREMENT": increment,
        # issuer-level (§22.6) — read off the row, never drawn
        "CNTRY_OF_DOMICILE": issuer["COUNTRY"],
        "CNTRY_OF_INCORPORATION": issuer["COUNTRY"],
        "RTG_MDY_ISSUER": issuer["RTG_MDY_ISSUER"],
        "NACE_CLASS_NAME": issuer["NACE_CLASS_NAME"],
        "ID_BB_COMPANY": issuer["ID_BB_COMPANY"],
        "ERISA": deal["erisa"],
        # tranche
        "AMT_OUTSTANDING": det["TOTAL_ISSUED_AMOUNT"],   # at issue, outstanding = issued
        "CALC_TYP": calc_code,
        "CALC_TYP_DES": calc_des,
        "CAPITAL_CONTINGENT_SECURITY":
            "TRUE" if bank and deal["seniority"] == "Junior Subordinated" else "FALSE",
        "INFLATION_LINKED_INDICATOR": "FALSE",
        "RTG_MOODY": moody, "RTG_SP": sp, "RTG_FITCH": fitch,
        "COUPON": _num(coupon),
        "SECURITY_DES": security_des,
        "GUIDANCE": f"{bm}+{guidance} (+/-5)",
        "REVISED_GUIDANCE": f"{bm}+{revised} (+/-2)",
        "FINAL_GUIDANCE": f"{bm}+{final}",
        "CALL_INDICATOR": "TRUE" if callable_ else "FALSE",
        "BENCHMARK_FOR_PRICING": benchmark,
        "EXPECTED_PRICING_DATE": deal["insert_date"],
        # security (§22.5.3 T1)
        "IS_144A": "TRUE" if is_144a else "FALSE",
        "IS_REG_S": "TRUE" if is_regs else "FALSE",
        "SEC_REGISTERED_SECURITY": "FALSE",               # 144A and Reg S are exemptions
        "REG_RIGHTS": "TRUE" if random.random() < 0.2 else "FALSE",
        "FIGI": det[f"{leg}_FIGI"],
        "ISIN": det[f"{leg}_ISIN"],
        "CUSIP": det[f"{leg}_CUSIP"],
    }
    for lvl, name in ((1, "SECTOR"), (2, "INDUSTRY_GROUP"), (3, "INDUSTRY"), (4, "SUB_INDUSTRY")):
        for part in ("CODE", "NAME"):
            k = f"BICS_LEVEL_{lvl}_{name}_{part}"
            out[k] = issuer[k]
    for lvl in range(1, 5):
        for part in ("CODE", "NAME"):
            k = f"CLASSIFICATION_LEVEL_{lvl}_{part}"
            out[k] = issuer[k]

    if floater:
        out["RESET_IDX"] = reset_idx
        out["REFIX_FREQ"] = refix
    # Every key is sent (S2): a bullet carries a null FIRST_CALL_DATE — never "", which the
    # server parses as a number and NACKs `For input string: ""` (live S6, 2026-12-17). Null
    # is also how the platform's own lookup reports "no call date". Otherwise a par call
    # 1/3/6 months before maturity, by tenor — the usual IG shape.
    months = 1 if tenor <= 3 else 3 if tenor <= 10 else 6
    out["FIRST_CALL_DATE"] = (_epoch_ms(maturity - timedelta(days=round(30.4 * months)))
                              if callable_ else None)

    # §22.18 — the fields the event carries beyond the §22.5 list. Each is read off the
    # deal / issuer or derived from the values above, never drawn on its own.
    settle = _from_ms(det["TRANCHE_SETTLEMENT_DATE"])
    yld = base + final / 100                          # the re-offer yield the coupon is built on
    price = 100.0 if floater else round(
        _price(coupon, yld, tenor, FREQ_PER_YEAR.get(det["COUPON_FREQUENCY"], 2)), 3)
    ig = idx < IG_LAST_RANK
    out.update({
        "DEAL_CREATED_ON": deal["insert_date"],
        "ANNOUNCEMENT_DT": deal["insert_date"],
        "TRADE_DESK": "IG" if ig else "HY",
        "RATING_CLASSIFICATION": "Investment Grade" if ig else "High Yield",
        "CORPRED_CLASSIFICATION": "Corporate",
        "DEAL_DOCUMENT": DEAL_DOCUMENT[reg],
        "ISSUER_LEI": deal["lei"],
        "LEAD_MANAGER": deal["bookrunners"].split("/")[0],
        "MANDATE_TEXT": deal["mandate_text"],
        "MARKETING_LINK": deal["marketing_link"],
        "USE_OF_PROCEEDS": deal["use_of_proceeds"],
        "TRANCHE_ISSUER_BUSINESS_DESCRIPTION": (
            f"{issuer['BICS_LEVEL_3_INDUSTRY_NAME'] or issuer['INDUSTRY']} issuer in the "
            f"{issuer['BICS_LEVEL_1_SECTOR_NAME']} sector, domiciled in {issuer['COUNTRY']}."),
        "OUTLOOK_MOODYS": deal["outlooks"][0], "OUTLOOK_SP": deal["outlooks"][1],
        "OUTLOOK_FITCH": deal["outlooks"][2],
        "ISSUE_EXPECTED_MOODYS": moody, "ISSUE_EXPECTED_SP": sp, "ISSUE_EXPECTED_FITCH": fitch,
        "IS_ESG": deal["is_esg"],
        "TRANCHE_SETTLEMENT_PERIOD": f"T+{_business_days(_from_ms(deal['insert_date']), settle)}",
        "TRANCHE_PRICING_DATE": deal["insert_date"],
        "ISSUE_DT": det["TRANCHE_SETTLEMENT_DATE"],
        "YEARS_TO_MATURITY": _num(tenor),
        "NC_TILL": (_num(round((_from_ms(out["FIRST_CALL_DATE"]) - settle).days / 365.25, 1))
                    if callable_ else None),
        "IS_CONVERTIBLE": "FALSE", "PUT_INDICATOR": "FALSE",
        "TAPPED_INDICATOR": "FALSE",                  # a new issue, never a tap
        "WILL_NOT_GROW": "TRUE",                      # complete = priced; staged, see stage_payload
        "INVESTOR_STATUS": "CLOSED",                  # ditto
        "LEVEL_TYPE": "Spread",
        "SPREAD": str(final),
        "FINAL_TERMS": f"{bm}+{final}",
        "NIP": f"{random.randint(-3, 10)}bp",
        "RE_OFFER_PRICE": f"{price:.3f}", "LAUNCH_PRICE": f"{price:.3f}",
        "ORIGINAL_ISSUE_DISCOUNT": _num(max(0.0, round(100 - price, 3))),
        "TRANCHE_NAME": (f"{det['ISSUER_TICKER']} FRN {maturity.year}" if floater else
                         f"{det['ISSUER_TICKER']} {_num(coupon)}% {maturity.year}"),
    })
    if deal["esg_types"]:
        out["ESG_TYPE"] = ",".join(deal["esg_types"])  # stored only when IS_ESG is "true"
    if floater:
        out["COUPON_INDEX"] = reset_idx
    else:
        out["RE_OFFER_YIELD"] = _num(round(yld, 3))
        out["YIELD_TO_WORST"] = _num(round(yld, 3))
    return out


def build_insert(ref: LgimRef, bonds_ref: BondsRefData, minter: _TickerMinter, n: int,
                 status: str, currency: Optional[str], coupon_type: Optional[str],
                 registration: Optional[str],
                 avoid_issuers: frozenset = frozenset()) -> List[Dict[str, Any]]:
    """One deal of `n` tranches at source status `status` — the **complete** tranches,
    every field populated, which is what the store keeps; what is sent is
    `stage_payload` of each (§22.7, S7). `avoid_issuers` are names that already have a
    live deal in this environment (`lgim_store`)."""
    pool = [r for r in ref.issuers if r["NAME"] not in avoid_issuers] or ref.issuers
    issuer = random.choice(pool)
    name, iso = issuer["NAME"], issuer["COUNTRY"]
    ticker = minter.mint(name, preferred=issuer["TICKER"] or None)
    ccy = currency or random.choice([c for c in bonds_ref.currencies if c in CCY_CONVENTIONS]
                                    or list(CCY_CONVENTIONS))
    today = _utc_midnight(datetime.now(timezone.utc))
    deal = {
        "status": status,
        "seniority": random.choice(BOND_SENIORITY),
        "bookrunners": random.choice(BOOKRUNNERS),
        # UTC midnight, so the Bonds dates built on it are whole business dates (the
        # Munis lesson: a time-of-day can shift the stored date).
        "settle": today + timedelta(days=random.randint(7, 30)),
        "insert_date": _epoch_ms(today),                 # §22.5.3 T3
        "erisa": _erisa(name),
    }
    reg = registration or random.choice(REGISTRATION_TYPES)
    exchange = random.choice(bonds_ref.exchanges)
    country = (iso, iso, iso, iso, ccy)
    tenors, coupons = _plan_coupons(coupon_type, n)
    esg = random.random() < 0.2
    deal.update({
        "lei": _lei(name),
        "is_esg": "TRUE" if esg else "FALSE",
        "esg_types": random.choice(ESG_TYPES) if esg else [],
        "use_of_proceeds": ("Eligible green and social projects" if esg
                            else random.choice(USE_OF_PROCEEDS)),
        "outlooks": [_wchoice(OUTLOOKS) for _ in range(3)],
        "marketing_link": f"https://example.com/{ticker.lower()}-{deal['insert_date']}",
        "mandate_text": (f"{name} mandates {deal['bookrunners'].replace('/', ', ')} for a "
                         f"{ccy} {'/'.join(dict.fromkeys(_num(t) + 'Y' for t in tenors))} "
                         f"{deal['seniority'].lower()} offering."),
    })

    out = []
    for tenor, ct in zip(tenors, coupons):
        refix = _wchoice(ref.refix) if ct == "Float" else None
        freq = FREQ_BY_REFIX.get(refix) or random.choice(["Annual", "Semi-Annual"])
        payload = _build_tranche(bonds_ref, name, ticker, country, issuer["BICS_LEVEL_1_SECTOR_NAME"],
                                 issuer["ISSUER_RATING"], exchange, tenor, reg, freq, ct,
                                 force_currency=ccy, deal=deal)
        det = payload["DETAILS"]
        for k in [k for k in det if k.startswith("SEC_") and k.endswith("_FIGI")]:
            det[k] = _gen_figi()
        leg = "SEC_144A" if "144A" in reg else "SEC_REGS"
        det["ISSUANCE_DATA_KEY"] = f"BBG:{det[f'{leg}_FIGI']}-F"
        if refix:
            # Bonds' first-coupon offset has no monthly case; 365 // n matches its
            # quarterly / semi / annual offsets exactly.
            det["FIRST_COUPON_DATE"] = _epoch_ms(
                _from_ms(det["TRANCHE_SETTLEMENT_DATE"]) + timedelta(days=365 // int(refix)))
        det.update(_lgim_fields(det, ref, issuer, deal, tenor, ct, refix))
        bad = NEVER_SENT.intersection(det) | {k for k in det if k.startswith("DER_")}
        if bad:
            raise AssertionError(f"never-sent keys in payload: {sorted(bad)}")
        out.append(payload)
    return out


def stage_payload(complete: Dict[str, Any]) -> Dict[str, Any]:
    """The record sent for a complete tranche at the status it carries (§22.7, S7).

    A pure function of the complete tranche — no draws — so a status always gives the
    same record, whether reached by an insert, an update, a skip or a re-send (decisions
    1a and 2). Issuer-level and structural values pass through untouched."""
    out = copy.deepcopy(complete)
    det, full = out["DETAILS"], complete["DETAILS"]
    status = det["TRANCHE_STATUS"]
    pos = POSITION[status]
    for k, first in FIRST_POSITION.items():
        # A tranche stored before §22.18 lacks the newer fields: leave them out, don't add.
        if pos < first and k in det:
            det[k] = None if k in STAGED_NUMERIC else ""

    # Evolving rather than appearing (§22.18): the book grows until the final level, is
    # open to investors until it closes, and the tranche is named by its coupon once set.
    if "WILL_NOT_GROW" in det:
        det["WILL_NOT_GROW"] = "TRUE" if pos >= WILL_NOT_GROW_FROM else "FALSE"
    if "INVESTOR_STATUS" in det:
        det["INVESTOR_STATUS"] = "CLOSED" if status in BOOK_CLOSED else "OPEN"
    if "TRANCHE_NAME" in det and pos < FIRST_POSITION["COUPON"]:
        det["TRANCHE_NAME"] = (f"{full['ISSUER_TICKER']} {full['TRANCHE_CURRENCY']} "
                               f"{full['PRELIMINARY_SECURITY_TENOR']}"
                               + (" FRN" if full.get("COUPON_TYPE") == "Float" else ""))

    # CURRENT_LEVEL is the latest level communicated: none at MANDATE, then talk (wider
    # than IPT), IPT, each guidance in turn, and the final level from FINAL GUIDANCE on.
    m = _LEVEL_RE.fullmatch(full.get("IPTS") or "")
    if pos == 1:
        det["CURRENT_LEVEL"] = ""
    elif pos in TALK_OVER_IPT:
        det["CURRENT_LEVEL"] = (f"{m['bm']}+{int(m['bps']) + TALK_OVER_IPT[pos]} area"
                                if m else "")
    elif pos < 7:
        det["CURRENT_LEVEL"] = full[{4: "IPTS", 5: "GUIDANCE", 6: "REVISED_GUIDANCE"}[pos]]

    # A fixed coupon is set at FINAL TERMS; until then Bloomberg prints it as 0. A
    # floater's description carries no coupon ("TICKER Float mm/dd/yy").
    if pos < FIRST_POSITION["COUPON"] and full.get("COUPON_TYPE") != "Float":
        mat = _from_ms(full["MATURITY_DATE"]).strftime("%m/%d/%y")
        det["SECURITY_DES"] = f"{full['ISSUER_TICKER']} 0 {mat}"
    return out


# ── the wire: EVENT_CREATE_NEW_ISSUANCE_DATA (§22.18) ─────────────────────────
#
# LGIM posts to its own event, not the Bonds feed handler: `event_new_issuance_data`
# ACKed the 33 LGIM-only fields and dropped them. This event's schema is closed
# (`additionalProperties: false`) and typed from the platform's
# `CreateNewIssuanceDataParams` (dev, 2026-12-17), so the record is converted at send
# time — the store keeps the internal shape, which the staging and lookup read.
#
# (wire key, internal key, type). An allow-list: anything not here is not sent. Keys
# are the data class's camelCase in UPPER_SNAKE, as on the Loans / ABS create events.
_S, _NUM, _INT, _MS, _BOOL, _FLAG, _LIST = "str", "num", "int", "ms", "bool", "flag", "list"
WIRE_FIELDS: List[Tuple[str, str, str]] = [
    ("ISSUER_NAME", "ISSUER_NAME", _S), ("ISSUER_TICKER", "ISSUER_TICKER", _S),
    ("ISSUER_COUNTRY", "ISSUER_COUNTRY", _S), ("ISSUER_SECTOR", "ISSUER_SECTOR", _S),
    ("RISK_COUNTRY", "RISK_COUNTRY", _S), ("TRANCHE_CURRENCY", "TRANCHE_CURRENCY", _S),
    ("TRANCHE_STATUS", "TRANCHE_STATUS", _S), ("ASSET_CLASS_TYPE", "ASSET_CLASS_TYPE", _S),
    ("BOND_CLASS", "BOND_CLASS", _S), ("BOND_SENIORITY", "BOND_SENIORITY", _S),
    ("COUPON_TYPE", "COUPON_TYPE", _S), ("COUPON_FREQUENCY", "COUPON_FREQUENCY", _S),
    ("DAY_COUNT", "DAY_COUNT", _S), ("EXCH_NAMES", "EXCH_NAMES", _S),
    ("BND_BANK", "BND_BANK", _S), ("BOOKRUNNERS", "BOOKRUNNERS", _S),
    ("BENCHMARK_FOR_PRICING", "BENCHMARK_FOR_PRICING", _S),
    ("IPTS", "IPTS", _S), ("GUIDANCE", "GUIDANCE", _S), ("CURRENT_LEVEL", "CURRENT_LEVEL", _S),
    ("REVISED_GUIDANCE", "REVISED_GUIDANCE", _S), ("FINAL_GUIDANCE", "FINAL_GUIDANCE", _S),
    # renamed: the data class has no PRELIMINARY_SECURITY_TENOR / FIRST_COUPON_DATE /
    # RTG_* — these are its names for the same values. Registration travels per
    # security, in SECURITIES (below), not as a tranche field.
    ("TENOR", "PRELIMINARY_SECURITY_TENOR", _S),
    ("FIRST_COUPON_DT", "FIRST_COUPON_DATE", _MS),
    ("TRANCHE_MOODYS", "RTG_MOODY", _S), ("TRANCHE_SP", "RTG_SP", _S),
    ("TRANCHE_FITCH", "RTG_FITCH", _S),
    # numbers and dates (NACK: "string found, integer expected")
    ("MATURITY_DATE", "MATURITY_DATE", _MS),
    ("TRANCHE_SETTLEMENT_DATE", "TRANCHE_SETTLEMENT_DATE", _MS),
    ("EXPECTED_PRICING_DATE", "EXPECTED_PRICING_DATE", _MS),
    ("FIRST_CALL_DATE", "FIRST_CALL_DATE", _MS),
    ("TOTAL_ISSUED_AMOUNT", "TOTAL_ISSUED_AMOUNT", _INT),
    ("AMT_OUTSTANDING", "AMT_OUTSTANDING", _NUM), ("COUPON", "COUPON", _NUM),
    ("MINIMUM_PIECE", "MINIMUM_PIECE", _NUM), ("MINIMUM_INCREMENT", "MINIMUM_INCREMENT", _NUM),
    # Boolean in the data class -> JSON true/false
    ("EMERGING_MKT_IND", "EMERGING_MKT_IND", _BOOL), ("IS_ROADSHOW", "IS_ROADSHOW", _BOOL),
    # String flags -> "true"/"false" (NACK: "boolean found, string expected"; the data
    # class comment: they arrive as "true" / "false" strings, like isPerpetual)
    ("IS_PERPETUAL", "IS_PERPETUAL", _FLAG), ("ERISA", "ERISA", _FLAG),
    ("CAPITAL_CONTINGENT_SECURITY", "CAPITAL_CONTINGENT_SECURITY", _FLAG),
    ("INFLATION_LINKED_INDICATOR", "INFLATION_LINKED_INDICATOR", _FLAG),
    # the LP-23 text fields, same names
    ("CALC_TYP", "CALC_TYP", _S), ("CALC_TYP_DES", "CALC_TYP_DES", _S),
    ("CNTRY_OF_DOMICILE", "CNTRY_OF_DOMICILE", _S),
    ("CNTRY_OF_INCORPORATION", "CNTRY_OF_INCORPORATION", _S),
    ("NACE_CLASS_NAME", "NACE_CLASS_NAME", _S),
    ("REFIX_FREQ", "REFIX_FREQ", _S), ("RESET_IDX", "RESET_IDX", _S),       # floaters only
    # §22.18 — the fields of the dev's insert sample (2026-12-17), types as it shows them.
    ("DEAL_CREATED_ON", "DEAL_CREATED_ON", _MS), ("ANNOUNCEMENT_DT", "ANNOUNCEMENT_DT", _MS),
    ("TRANCHE_PRICING_DATE", "TRANCHE_PRICING_DATE", _MS), ("ISSUE_DT", "ISSUE_DT", _MS),
    ("TRADE_DESK", "TRADE_DESK", _S), ("RATING_CLASSIFICATION", "RATING_CLASSIFICATION", _S),
    ("CORPRED_CLASSIFICATION", "CORPRED_CLASSIFICATION", _S),
    ("DEAL_DOCUMENT", "DEAL_DOCUMENT", _S), ("ISSUER_LEI", "ISSUER_LEI", _S),
    ("LEAD_MANAGER", "LEAD_MANAGER", _S), ("MANDATE_TEXT", "MANDATE_TEXT", _S),
    ("MARKETING_LINK", "MARKETING_LINK", _S), ("USE_OF_PROCEEDS", "USE_OF_PROCEEDS", _S),
    ("TRANCHE_ISSUER_BUSINESS_DESCRIPTION", "TRANCHE_ISSUER_BUSINESS_DESCRIPTION", _S),
    ("TRANCHE_NAME", "TRANCHE_NAME", _S),
    ("TRANCHE_SETTLEMENT_PERIOD", "TRANCHE_SETTLEMENT_PERIOD", _S),
    ("OUTLOOK_MOODYS", "OUTLOOK_MOODYS", _S), ("OUTLOOK_SP", "OUTLOOK_SP", _S),
    ("OUTLOOK_FITCH", "OUTLOOK_FITCH", _S),
    ("ISSUE_EXPECTED_MOODYS", "ISSUE_EXPECTED_MOODYS", _S),
    ("ISSUE_EXPECTED_SP", "ISSUE_EXPECTED_SP", _S),
    ("ISSUE_EXPECTED_FITCH", "ISSUE_EXPECTED_FITCH", _S),
    ("INVESTOR_STATUS", "INVESTOR_STATUS", _S), ("LEVEL_TYPE", "LEVEL_TYPE", _S),
    ("COUPON_INDEX", "COUPON_INDEX", _S), ("FINAL_TERMS", "FINAL_TERMS", _S),
    ("NIP", "NIP", _S), ("LAUNCH_PRICE", "LAUNCH_PRICE", _S),
    ("RE_OFFER_PRICE", "RE_OFFER_PRICE", _S), ("RE_OFFER_YIELD", "RE_OFFER_YIELD", _S),
    ("YEARS_TO_MATURITY", "YEARS_TO_MATURITY", _NUM), ("NC_TILL", "NC_TILL", _NUM),
    ("SPREAD", "SPREAD", _NUM), ("ORIGINAL_ISSUE_DISCOUNT", "ORIGINAL_ISSUE_DISCOUNT", _NUM),
    ("YIELD_TO_WORST", "YIELD_TO_WORST", _NUM),
    ("IS_CONVERTIBLE", "IS_CONVERTIBLE", _BOOL), ("PUT_INDICATOR", "PUT_INDICATOR", _BOOL),
    ("TAPPED_INDICATOR", "TAPPED_INDICATOR", _BOOL), ("WILL_NOT_GROW", "WILL_NOT_GROW", _BOOL),
    ("IS_ESG", "IS_ESG", _FLAG),
    ("ESG_TYPE", "ESG_TYPE", _LIST),               # present only when IS_ESG is "true"
] + [(k, k, _S) for k in
     [f"BICS_LEVEL_{i}_{n}_{p}" for i, n in ((1, "SECTOR"), (2, "INDUSTRY_GROUP"),
                                              (3, "INDUSTRY"), (4, "SUB_INDUSTRY"))
      for p in ("CODE", "NAME")]
     + [f"CLASSIFICATION_LEVEL_{i}_{p}" for i in range(1, 5) for p in ("CODE", "NAME")]]
# The issuer rating "Moody's/S&P/Fitch" (ISSUER_RATING) goes out as three fields.
ISSUER_RATING_PARTS = ("ISSUER_MOODYS", "ISSUER_SP", "ISSUER_FITCH")
WIRE_MESSAGE_TYPE = "EVENT_CREATE_NEW_ISSUANCE_DATA"
WIRE_PATH = "/gwf//EVENT_CREATE_NEW_ISSUANCE_DATA"


def _wire_value(v: Any, typ: str) -> Any:
    """One value in the event's type. None stays null; "" on a number/date is null (S6)."""
    if v is None or (v == "" and typ != _S):
        return None
    if typ == _S:
        return str(v)
    if typ == _LIST:
        return [s for s in str(v).split(",") if s]
    if typ in (_MS, _INT):
        return int(v)
    if typ == _NUM:
        f = float(v)
        return int(f) if f.is_integer() else f
    flag = str(v).strip().lower() == "true"
    return flag if typ == _BOOL else ("true" if flag else "false")


def wire_securities(det: Dict[str, Any], security_ids: Optional[Dict[str, str]] = None
                    ) -> List[Dict[str, Any]]:
    """The event's SECURITIES list (§22.18): one entry per registration leg, from the
    internal SEC_* bundle. ISSUANCE_SECURITY_ID is the platform's (UUID + "ISLO1",
    §22.4.2), so an insert sends none and an update sends the one the lookup returned
    for the security's FIGI (`security_ids`) — an id of our own would match nothing. Reg S sub-category: 1 for a non-US issuer, 2 for a US one
    (Reg S puts a US reporting issuer's debt in Category 2); a 144A security has no Reg S
    category, so none is sent — the sample's "Category 1" on its 144A leg is not copied."""
    out = []
    for leg, sec_type, reg in (("SEC_REGS", "REGS", "Reg S"), ("SEC_144A", "144A", "144A")):
        figi = det.get(f"{leg}_FIGI")
        if not figi:
            continue
        sec = {"SECURITY_STATUS": "ACTIVE", "SECURITY_TYPE": sec_type, "REGISTRATION_TYPE": reg,
               # Registration rights belong to a 144A resale, never to Reg S paper.
               "REG_RIGHTS": leg == "SEC_144A" and str(det.get("REG_RIGHTS")).upper() == "TRUE",
               "ISIN": det[f"{leg}_ISIN"], "CUSIP": det[f"{leg}_CUSIP"], "FIGI": figi}
        if (security_ids or {}).get(figi):
            sec = {"ISSUANCE_SECURITY_ID": security_ids[figi], **sec}
        if leg == "SEC_REGS":
            sec["REGULATION_SUBCATEGORY"] = ("Category 2" if det.get("ISSUER_COUNTRY") == "US"
                                             else "Category 1")
        out.append(sec)
    return out


def to_wire(staged: Dict[str, Any], identity: Optional[Dict[str, Any]] = None
            ) -> Dict[str, Any]:
    """The staged internal record as an EVENT_CREATE_NEW_ISSUANCE_DATA message (§22.18).

    ``identity`` comes from the platform lookup. ``{"ISSUANCE_KEY", "DEAL_ID",
    "SECURITY_IDS"}`` makes the message an update of that tranche and its securities;
    ``{"DEAL_ID"}`` alone inserts a new tranche into that deal (an insert's tranches 2…N);
    none inserts a new deal. TRANCHE_STATUS goes out as
    the platform's own status (WIRE_STATUS); BOOK_STATUS is derived by the handler and
    not sent.

    Not sent, having no field in the event: the ISSUANCE_DATA_KEY, the flat FIGI / ISIN /
    CUSIP and the SEC_* bundle (sent as SECURITIES instead), IS_144A / IS_REG_S /
    SEC_REGISTERED_SECURITY (what SECURITIES says), SECURITY_DES, CALL_INDICATOR
    (FIRST_CALL_DATE / NC_TILL say it), ID_BB_COMPANY, DATASOURCE_ID, CURRENCY_CODE,
    COUNTRY_OF_ISSUE."""
    det = staged["DETAILS"]
    out: Dict[str, Any] = {}
    for k in ("ISSUANCE_KEY", "DEAL_ID"):
        if (identity or {}).get(k):
            out[k] = identity[k]
    for wire, internal, typ in WIRE_FIELDS:
        if internal in det:                       # conditional keys are absent, not null
            out[wire] = _wire_value(det[internal], typ)
    out["TRANCHE_STATUS"] = WIRE_STATUS.get(det["TRANCHE_STATUS"], det["TRANCHE_STATUS"])
    parts = (det.get("ISSUER_RATING") or "").split("/")
    for i, wire in enumerate(ISSUER_RATING_PARTS):
        out[wire] = parts[i] if i < len(parts) and parts[i] else None
    securities = wire_securities(det, (identity or {}).get("SECURITY_IDS"))
    if securities:
        out["SECURITIES"] = securities
    return {"MESSAGE_TYPE": WIRE_MESSAGE_TYPE, "SERVICE_NAME": "ISSUANCE_EVENT_HANDLER",
            "DETAILS": out}


# ── entry point ───────────────────────────────────────────────────────────────

def _interruptible_sleep(seconds: float, stop_event: threading.Event) -> bool:
    """Sleep in 100ms slices; False if the run was stopped (CLAUDE.md engine contract)."""
    remaining = seconds
    while remaining > 0:
        if stop_event.is_set():
            return False
        slice_s = min(0.1, remaining)
        threading.Event().wait(slice_s)
        remaining -= slice_s
    return not stop_event.is_set()


def _post(sess: requests.Session, url: str, headers: Dict[str, str],
          payload: Dict[str, Any], verify: bool) -> Optional[List[str]]:
    """None on ACK, else the failure lines. A 2xx can still be a NACK: the handler
    answers EVENT_NACK / a non-empty ERROR array with 200 (csv_engine, loans_engine)."""
    try:
        r = sess.post(url, headers=headers, json=payload, timeout=30, verify=verify)
    except requests.RequestException as exc:
        return [f"connection error: {exc}"]
    try:
        data = r.json()
    except ValueError:
        data = None
    errors = data.get("ERROR") or [] if isinstance(data, dict) else []
    if not isinstance(errors, list):
        errors = [errors]
    if 200 <= r.status_code < 300 and not errors and not (
            isinstance(data, dict) and data.get("MESSAGE_TYPE") == "EVENT_NACK"):
        return None
    lines = [str(e.get("TEXT", e)) if isinstance(e, dict) else str(e) for e in errors]
    return [f"HTTP {r.status_code}: {lines[0] if lines else r.text[:300]}"] + lines[1:]


def run_lgim(params: Dict[str, Any], env: Dict[str, Any],
             stop_event: threading.Event, log_queue: queue.Queue) -> None:
    try:
        _run(params, env, stop_event, log_queue)
    except Exception as exc:
        log_queue.put({"type": "log", "level": "error", "msg": f"Fatal error: {exc}"})
        # The engine contract: a summary before the sentinel, even on a fatal error.
        log_queue.put({"type": "summary", "success": 0, "failed": 0, "total": 0})
    finally:
        log_queue.put(None)


def _choice_param(params: Dict[str, Any], key: str, allowed: List[str], log,
                  normalise=lambda s: s) -> Optional[str]:
    """A pinned value, or None (= draw). Unrecognised values warn and draw, as Bonds does."""
    raw = normalise(str(params.get(key) or "").strip())
    if not raw:
        return None
    if raw not in allowed:
        log(f"Unsupported {key} '{raw}' — drawing one instead", "warn")
        return None
    return raw


def _authenticate(env: Dict[str, Any], log) -> str:
    """`/sm/event-login-auth` as `credentials.lgim` (§22.10). Live runs only."""
    host = env.get("host_name", "")
    creds = env.get("credentials", {}).get("lgim", {})
    username, password = creds.get("username", ""), creds.get("password", "")
    if not username:
        # Settings has no field for it yet (§22.10; the tab lands in S5).
        raise RuntimeError("No 'lgim' credential set in this environment — add "
                           "credentials.lgim {username, password} to it in environments.json")
    log(f"Authenticating as {username} ...")
    try:
        resp = requests.post(
            join_url(host, "/sm/event-login-auth"),
            headers={"Content-Type": "application/json", "SOURCE_REF": "12345"},
            json={"MESSAGE_TYPE": "TXN_LOGIN_AUTH", "SERVICE_NAME": "AUTH_MANAGER",
                  "DETAILS": {"USER_NAME": username, "PASSWORD": password}},
            timeout=30, verify=env.get("verify_ssl", True))
    except requests.RequestException as exc:
        raise RuntimeError(f"Auth connection error: {exc}")
    if resp.status_code >= 400:
        raise RuntimeError(f"Auth failed (HTTP {resp.status_code}): {resp.text[:300]}")
    try:
        body = resp.json()
        token = body.get("SESSION_AUTH_TOKEN") or body.get("DETAILS", {}).get("SESSION_AUTH_TOKEN")
    except Exception:
        token = None
    if not token:
        raise RuntimeError("No SESSION_AUTH_TOKEN in auth response")
    log("Authenticated.")
    return token


class _Sender:
    """Posts (or, in a dry run, dumps) one deal's tranches in order, stopping cleanly.
    Each tranche given is **complete**; what goes on the wire is its `stage_payload`
    (S7). `on_ack(complete)` runs after each ACK — and after each dumped tranche of a
    dry run that is to be stored — which is where the store is written (§22.8): the
    store keeps the complete tranche, so a later update can fill fields in."""

    def __init__(self, env: Dict[str, Any], token: Optional[str], dry_run: bool,
                 sleep_s: float, stop_event: threading.Event, log) -> None:
        self.env, self.dry_run, self.sleep_s, self.stop, self.log = (
            env, dry_run, sleep_s, stop_event, log)
        # As given, doubled slash kept (join_url passes it through; Loans / ABS post the
        # same way). The Bonds feed path was collapsed by _normalize_url; this one is not.
        self.url = "" if dry_run else join_url(env.get("host_name", ""), WIRE_PATH)
        # Bonds' headers, plus the constant SOURCE_REF that Loans / ABS send to their own
        # /gwf//EVENT_CREATE_* events — this is one of those (§22.18).
        self.headers = {"Content-Type": "application/json", "Accept": "*/*",
                        "Cache-Control": "no-cache", "User-Agent": "PostmanRuntime/7.48.0",
                        "SESSION_AUTH_TOKEN": token, "SOURCE_REF": "12345",
                        "Connection": "keep-alive"}
        self.sess = None if dry_run else requests.Session()
        self.ok = self.err = self.total = 0
        self.first_acked: Optional[Dict[str, Any]] = None

    def send(self, tranches: List[Dict[str, Any]], on_ack, identity_fn=None) -> None:
        """`identity_fn(i, tranche)` -> (identity, skip): the platform identity tranche i
        is sent under (§22.18, see `to_wire`), or a reason not to send it at all — a
        tranche that would otherwise land in the wrong place. No function: plain inserts."""
        n = len(tranches)
        for k, t in enumerate(tranches, 1):
            if self.stop.is_set():
                self.log("Stopped.", "warn")
                return
            det = t["DETAILS"]
            ident, skip = identity_fn(k - 1, t) if identity_fn else (None, None)
            if self.stop.is_set():                    # the identity may have taken a lookup
                self.log("Stopped.", "warn")
                return
            tag = (f"  [T{k}/{n}] {det['PRELIMINARY_SECURITY_TENOR']} {det['COUPON_TYPE']} "
                   f"{det['ISSUANCE_DATA_KEY']} → {det['TRANCHE_STATUS']} "
                   f"({WIRE_STATUS.get(det['TRANCHE_STATUS'], '?')})"
                   + "".join(f" · {k_} {ident[k_]}" for k_ in ("DEAL_ID", "ISSUANCE_KEY")
                             if (ident or {}).get(k_)))
            self.total += 1
            if skip:
                self.err += 1
                self.log(f"{tag} NOT SENT — {skip}", "error")
                continue
            wire = to_wire(stage_payload(t), ident)
            if self.dry_run:
                self.ok += 1
                self.log(f"{tag} DRY RUN")
                self.log(json.dumps(wire, indent=2))
                on_ack(t)
            else:
                nack = _post(self.sess, self.url, self.headers, wire,
                             self.env.get("verify_ssl", True))
                if nack is None:
                    self.ok += 1
                    self.first_acked = self.first_acked or t
                    self.log(f"{tag} ACK", "success")
                    on_ack(t)
                else:
                    self.err += 1
                    self.log(f"{tag} FAILED — {nack[0]}", "error")
                    for extra in nack[1:]:          # every ERROR entry (CLAUDE.md, NACK logging)
                        self.log(f"  also — {extra}", "error")
            if k < n and not self.dry_run and not _interruptible_sleep(self.sleep_s, self.stop):
                self.log("Stopped.", "warn")
                return


def _run(params: Dict[str, Any], env: Dict[str, Any],
         stop_event: threading.Event, log_queue: queue.Queue) -> None:

    def log(msg: str, level: str = "info") -> None:
        log_queue.put({"type": "log", "level": level, "msg": msg})

    def summary(ok: int = 0, err: int = 0, total: int = 0) -> None:
        log_queue.put({"type": "summary", "success": ok, "failed": err, "total": total})

    action = str(params.get("action") or "insert").strip().lower()
    if action not in ("insert", "update"):
        raise RuntimeError(f"Unsupported action '{action}' — 'insert' or 'update'")
    dry_run = bool(params.get("dry_run", False))
    env_name = str(params.get("env_name") or "")
    try:
        raw = params.get("sleep_ms")
        sleep_s = (100 if raw in (None, "") else int(raw)) / 1000
    except (TypeError, ValueError):
        log(f"sleep_ms must be an integer (got {params.get('sleep_ms')!r}) — using 100", "warn")
        sleep_s = 0.1
    run_id = uuid.uuid4().hex[:8]

    if action == "update":
        _update(params, env, env_name, dry_run, sleep_s, run_id, stop_event, log, summary)
    else:
        _insert(params, env, env_name, dry_run, sleep_s, run_id, stop_event, log, summary)


def _require_env_name(env_name: str) -> None:
    """The store is per environment (§22.10): a live deal stored under no name could
    later be "updated" against another environment's host. The router injects it."""
    if not env_name:
        raise RuntimeError("No env_name for a live run — the LGIM router must pass the "
                           "active environment's name")


def _platform_identities(deal: Dict[str, Any], env: Dict[str, Any], token: str,
                         log) -> List[Optional[Dict[str, Any]]]:
    """Per stored tranche, in order: ``{"ISSUANCE_KEY", "DEAL_ID"}`` from the platform
    lookup (§22.4, matched by FIGI first), or None when it was not found."""
    from engines import lgim_lookup               # lazy: lgim_lookup imports this module
    log("Looking up the deal on the platform for each tranche's ISSUANCE_KEY ...")
    try:
        view = lgim_lookup.lookup(deal, env, lgim_lookup.fetch, token=token)
    except lgim_lookup.LookupFailed as exc:
        raise RuntimeError(f"{exc} — nothing sent: an update needs each tranche's "
                           f"ISSUANCE_KEY from the lookup")
    for w in view["warnings"]:
        log(f"  lookup: {w}", "warn")
    return [{"ISSUANCE_KEY": r["issuance_key"], "DEAL_ID": r["deal_id"],
             "SECURITY_IDS": r.get("security_ids") or {}}
            if r["issuance_key"] and r["deal_id"] else None for r in view["tranches"]]


# Seconds to wait before each further try at reading a new deal's DEAL_ID: the platform
# may not list the deal the instant it ACKs. About 7.5 s in all.
DEAL_ID_LOOKUP_WAITS = (0.5, 1, 2, 4)


def _new_deal_id(anchor: Dict[str, Any], env: Dict[str, Any], token: str,
                 stop_event: threading.Event, log) -> Optional[str]:
    """The DEAL_ID the platform gave the deal whose first tranche is `anchor`: the
    issuer-name lookup (§22.4), matched to that tranche by its FIGIs (lgim_lookup.match).
    None if it never shows, the lookup keeps failing, or the run is stopped."""
    from engines import lgim_lookup               # lazy: lgim_lookup imports this module
    det = anchor["DETAILS"]
    stored = [{"key": det["ISSUANCE_DATA_KEY"], "payload": anchor}]
    log(f"Looking up {det['ISSUER_NAME']!r} for the new deal's DEAL_ID ...")
    for wait in (0,) + DEAL_ID_LOOKUP_WAITS:
        if wait and not _interruptible_sleep(wait, stop_event):
            return None
        try:
            _, platform = lgim_lookup.parse_response(
                lgim_lookup.fetch(env, det["ISSUER_NAME"], token))
        except lgim_lookup.LookupFailed as exc:
            log(f"  lookup: {exc}", "warn")
            continue
        pairs, _ = lgim_lookup.match(stored, platform)
        if 0 in pairs and platform[pairs[0][0]]["deal_id"]:
            deal_id = platform[pairs[0][0]]["deal_id"]
            log(f"  DEAL_ID {deal_id} — tranches 2…N go into it")
            return deal_id
    log("  The new deal was not found on the platform — the remaining tranches are not "
        "sent", "error")
    return None


def _report_unstored(keys: List[str], log) -> None:
    if keys:
        log(f"  ⚠ {len(keys)} sent tranche(s) are NOT recorded in the deal store, which is "
            f"now behind the platform for: {', '.join(keys)}", "error")


def _insert(params, env, env_name, dry_run, sleep_s, run_id, stop_event, log, summary) -> None:
    if not dry_run:
        _require_env_name(env_name)
    raw = params.get("tranches")
    try:
        n = 1 if raw in (None, "") else int(raw)
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= 30:
        log(f"tranches must be 1–30 (got {params.get('tranches')!r}) — using 1", "warn")
        n = 1
    status = _choice_param(params, "status", STATUSES, log, str.upper) or random.choice(STATUSES)
    coupon_type = _choice_param(params, "coupon_type", COUPON_TYPES, log, str.title)
    registration = _choice_param(params, "registration_type", REGISTRATION_TYPES, log,
                                 lambda s: {"144A": "144A", "REG S": "Reg S",
                                            "144A/REG S": "144A/Reg S"}.get(s.upper(), s))
    currency = _choice_param(params, "currency", list(CCY_CONVENTIONS), log, str.upper)

    # An environments.json seeded before S1 has no reference_dirs.lgim — fall back.
    ref_dir = Path(params.get("ref_dir") or DEFAULT_REF_DIR)
    bonds_ref_dir = Path(params.get("bonds_ref_dir") or DEFAULT_BONDS_REF_DIR)
    log(f"Loading LGIM reference data from {ref_dir} ...")
    ref = LgimRef(ref_dir)
    bonds_ref = BondsRefData(bonds_ref_dir)
    log(f"Reference data ready — {len(ref.issuers)} issuers.")
    # Read before auth, so an unreadable store fails a live run before anything is sent.
    # A dry run carries on without it (CLAUDE.md: a dry run must always work).
    try:
        tickers, issuers = lgim_store.live_tickers_and_issuers(env_name)
    except RuntimeError as exc:
        if not dry_run:
            raise
        log(f"⚠ {exc} — the deal will not be stored", "warn")
        tickers, issuers = set(), set()
        store_ok = False
    else:
        store_ok = True
    if issuers and all(r["NAME"] in issuers for r in ref.issuers):
        log("⚠ Every issuer already has a live deal here — reusing one, so the issuer-name "
            "lookup (§22.4) will match more than one deal", "warn")

    if stop_event.is_set():
        log("Stopped.", "warn")
        return summary()
    token = None
    if dry_run:
        log("DRY RUN — generating payloads only, nothing will be sent.", "warn")
    else:
        token = _authenticate(env, log)
    if stop_event.is_set():
        log("Stopped.", "warn")
        return summary()

    tranches = build_insert(ref, bonds_ref, _TickerMinter(tickers), n, status, currency,
                            coupon_type, registration, frozenset(issuers))
    d0 = tranches[0]["DETAILS"]
    log(f"[INSERT] {d0['ISSUER_NAME']} ({d0['ISSUER_TICKER']}) — {n} tranche(s) · "
        f"{status} · {d0['REGISTRATION_TYPE']} · {d0['TRANCHE_CURRENCY']}")

    stored: Dict[str, Any] = {"id": None, "broken": False, "unstored": []}

    def on_ack(payload: Dict[str, Any]) -> None:
        if not store_ok:
            return
        key = payload["DETAILS"]["ISSUANCE_DATA_KEY"]
        if stored["broken"]:
            # Once the deal could not be created, later tranches are not stored either:
            # a second create would split one platform deal into two store records.
            stored["unstored"].append(key)
            return
        try:
            if stored["id"] is None:
                stored["id"] = lgim_store.create_deal(env_name, dry_run, payload, run_id)
                log(f"  ⊞ Stored as deal {stored['id']}"
                    + (" (dry run — updates of it stay dry runs)" if dry_run else ""))
            else:
                lgim_store.record_sent(stored["id"], payload, run_id, "insert")
        except Exception as exc:
            log(f"  ⚠ Deal store write failed — {exc}", "error")
            stored["unstored"].append(key)
            if stored["id"] is None:
                stored["broken"] = True

    sender = _Sender(env, token, dry_run, sleep_s, stop_event, log)
    # §22.18: the first ACKed tranche creates the platform deal; every later tranche must
    # carry its DEAL_ID, or it lands as a deal of its own. The id is read once, by issuer
    # name (REQ_DEAL_INFORMATION, §22.4), right after that first ACK.
    found: Dict[str, Any] = {"deal_id": None, "tried": False}

    def identity(_i: int, _t: Dict[str, Any]):
        if dry_run or sender.ok == 0:             # nothing on the platform yet: a new deal
            return None, None
        if not found["tried"]:
            found["tried"] = True
            found["deal_id"] = _new_deal_id(sender.first_acked, env, token, stop_event, log)
        if found["deal_id"]:
            return {"DEAL_ID": found["deal_id"]}, None
        return None, ("the new deal's DEAL_ID could not be read, and without it this "
                      "tranche would land as a separate deal")

    if dry_run and n > 1:
        log("A live insert sends tranches 2…N with the DEAL_ID the platform gives tranche 1 "
            "(read by issuer name after its ACK); this dry run shows them without it.")
    sender.send(tranches, on_ack, identity)
    if stored["unstored"]:
        _report_unstored(stored["unstored"], log)
    elif sender.ok == 0 and not dry_run:
        log("  Nothing was ACKed — the deal was not stored.", "warn")
    log(f"Done — Success={sender.ok}  Failed={sender.err}  Total={sender.total}",
        "success" if sender.err == 0 else "warn")
    summary(sender.ok, sender.err, sender.total)


def _update(params, env, env_name, dry_run, sleep_s, run_id, stop_event, log, summary) -> None:
    store_id = str(params.get("store_id") or "").strip()
    target = str(params.get("target_status") or "").strip().upper()
    if not store_id:
        raise RuntimeError("update needs a store_id — pick a deal from the store")
    if target not in POSITION:
        raise RuntimeError(f"target_status {params.get('target_status')!r} is not one of "
                           f"the 13 statuses")
    deal = lgim_store.get_deal(store_id)
    if deal is None:
        raise RuntimeError(f"No stored LGIM deal {store_id!r}")
    if deal.get("env") != env_name:
        raise RuntimeError(f"Deal {store_id} belongs to environment {deal.get('env')!r}, "
                           f"not {env_name!r} — switch environment to update it")

    # §22.8 (S3): a dry-run deal never reached the platform, so its updates are dry runs
    # too, recorded in the store; a dry-run update of a live deal is a preview only.
    if deal["dry_run"] and not dry_run:
        log("Deal was inserted as a dry run — this update is forced to dry run.", "warn")
        dry_run = True
    write_store = deal["dry_run"] or not dry_run
    if not dry_run:
        _require_env_name(env_name)
    if dry_run:
        log("DRY RUN — " + ("updating the dry-run deal in the store, nothing will be sent."
                            if write_store else
                            "preview only: nothing sent, the store is left untouched."), "warn")

    # One status per deal (R4); tranches left apart by a NACK or Stop are judged per
    # tranche — see deal_warning.
    statuses = [t["status"] for t in deal["tranches"]]
    if len(set(statuses)) > 1:
        log(f"⚠ Tranches disagree after an incomplete earlier run: {', '.join(statuses)}",
            "warn")
    warning = deal_warning(statuses, target)
    log(f"[UPDATE] {deal['issuer']} ({deal['ticker']}) deal {store_id} — "
        f"{len(deal['tranches'])} tranche(s) · {'/'.join(dict.fromkeys(statuses))} → {target}")
    if warning:
        log(f"⚠ {warning}", "warn")
    # §22.18: the event takes the platform's 8 statuses, and the handler derives the book
    # status from them (a BOOK_STATUS sent is ignored). Moves inside one of them — e.g.
    # GUIDANCE → REVISED GUIDANCE, or FINAL TERMS → LAUNCH — change the data sent, not
    # the platform status, so say so rather than let the move look like it did nothing.
    if set(statuses) != {target} and {WIRE_STATUS.get(s) for s in statuses} == {WIRE_STATUS[target]}:
        log(f"The platform status stays '{WIRE_STATUS[target]}' — {target} differs from "
            f"{'/'.join(dict.fromkeys(statuses))} only in the fields it carries")
    # A deal inserted as Prelim before S7 still carries it, and carries no pricing to stage
    # in. Warn, never block (the R5 convention); the platform's own NACK is the verdict.
    prelim = [t["key"] for t in deal["tranches"]
              if t["payload"]["DETAILS"].get("COUPON_TYPE") == "Prelim"]
    if prelim:
        log(f"⚠ {len(prelim)} tranche(s) were inserted as Prelim before S7 — the LGIM app "
            f"rejects Prelim, and they carry no pricing for later statuses (sent anyway): "
            f"{', '.join(prelim)}", "warn")

    if stop_event.is_set():
        log("Stopped.", "warn")
        return summary()
    token = None if dry_run else _authenticate(env, log)

    # The complete stored tranche at the new status; the sender stages it (S7, §22.7).
    # Only TRANCHE_STATUS changes in what is stored, so issuer-level values never move.
    tranches = []
    for t in deal["tranches"]:
        payload = copy.deepcopy(t["payload"])
        payload["DETAILS"]["TRANCHE_STATUS"] = target
        tranches.append(payload)

    # §22.18: the event updates the tranche named by ISSUANCE_KEY + DEAL_ID, which only
    # the platform knows. A tranche the lookup cannot find is not sent — without them the
    # message would insert a second tranche rather than update this one.
    identities: List[Optional[Dict[str, Any]]] = [None] * len(tranches)
    missing: List[str] = []
    if dry_run:
        log("A live update adds each tranche's ISSUANCE_KEY + DEAL_ID from the platform "
            "lookup; this dry run shows the payload without them.")
    else:
        if stop_event.is_set():
            log("Stopped.", "warn")
            return summary()
        found = _platform_identities(deal, env, token, log)
        keep = [i for i, ident in enumerate(found) if ident]
        missing = [deal["tranches"][i]["key"] for i, ident in enumerate(found) if not ident]
        for key in missing:
            log(f"  ✗ {key} — not matched on the platform (see the lookup line above), so "
                f"there is no ISSUANCE_KEY to update; not sent", "error")
        tranches = [tranches[i] for i in keep]
        identities = [found[i] for i in keep]

    unstored: List[str] = []

    def on_ack(payload: Dict[str, Any]) -> None:
        if not write_store:
            return
        try:
            lgim_store.record_sent(store_id, payload, run_id, "update")
        except Exception as exc:
            log(f"  ⚠ Deal store write failed — {exc}", "error")
            unstored.append(payload["DETAILS"]["ISSUANCE_DATA_KEY"])

    sender = _Sender(env, token, dry_run, sleep_s, stop_event, log)
    sender.send(tranches, on_ack, lambda i, _t: (identities[i], None))
    sender.err += len(missing)                    # not sent, but not done either
    sender.total += len(missing)
    _report_unstored(unstored, log)
    log(f"Done — Success={sender.ok}  Failed={sender.err}  Total={sender.total}",
        "success" if sender.err == 0 else "warn")
    summary(sender.ok, sender.err, sender.total)
