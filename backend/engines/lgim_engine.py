"""LGIM engine — spec §22. Slices S2 (insert) and S3 (deal store + update).

Two actions, both posting one tranche per request to the Bonds endpoint (§5.1, §22.3):

* ``insert`` — one deal of N tranches at a chosen source status (§22.2), remembered in
  the deal store (`lgim_store`, §22.8).
* ``update`` — one stored deal re-sent at a target status: every tranche, its stored
  payload with only ``TRANCHE_STATUS`` changed (until S7), same ``ISSUANCE_DATA_KEY``.
  A backward or repeated status warns and is never blocked (R5, S6).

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
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

import lgim_store
from engines.bonds_engine import (
    BOND_SENIORITY, BOOKRUNNERS, RefData as BondsRefData, _TickerMinter, _build_tranche,
    _epoch_ms, _figi_check, _normalize_url,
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
COUPON_TYPES = ["Fixed", "Float", "Prelim", "Mixed"]

# Keys that must never reach the wire (§22.5.2, §22.5.4, §22.11).
NEVER_SENT = {"ISSUANCE_SECURITY_ID", "ISSUANCE_KEY", "DEAL_ID"}
FLOAT_ONLY = ("RESET_IDX", "REFIX_FREQ")          # §22.5.5: a fixed tranche has neither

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

# Market day-count convention by (coupon type, currency), in Bonds' vocabulary
# (§22.5.3). SOFR / €STR floaters accrue ACT/360; SONIA is ACT/365F, which Bonds'
# three values cannot say, so GBP takes Actual/Actual. Prelim prices as Fixed.
DAY_COUNT = {("Float", "USD"): "ACT/360", ("Float", "EUR"): "ACT/360",
             ("Float", "GBP"): "Actual/Actual", ("Fixed", "USD"): "30/360",
             ("Fixed", "EUR"): "Actual/Actual", ("Fixed", "GBP"): "Actual/Actual"}

# A floater's coupon frequency is its reset frequency. "Quarterly" / "Monthly" are
# outside the two values Bonds sends — unverified on the Bonds handler until S6.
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
        for ct in ("Fixed", "Float", "Prelim"):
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


# ── deal construction ─────────────────────────────────────────────────────────

def _plan_coupons(coupon_type: Optional[str], n: int) -> Tuple[List[float], List[str]]:
    """Tenors and coupon types, the Bonds way (§5.2.1): blank = one Fixed/Float draw per
    deal; Fixed/Float/Prelim pin; Mixed = a Fixed ladder plus one Float twin of the
    shortest tenor (a single tranche cannot be mixed, so it draws)."""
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
    prelim = coupon_type == "Prelim"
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
        # Prelim: no coupon yet, which Bloomberg prints as 0 until pricing.
        security_des = f"{det['ISSUER_TICKER']} {'0' if prelim else _frac(coupon)} {mat_des}"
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
    if prelim:
        # Prelim carries no pricing (§5.2.1) — the keys stay, so the shape is the same.
        # BENCHMARK_FOR_PRICING stays: the govt bond a deal prices off is named before
        # pricing, and it is drawn independently of the coupon.
        # Text fields blank to "" (Bonds blanks IPTS the same way, ACKed live); the
        # numeric COUPON goes null — see FIRST_CALL_DATE below.
        for k in ("IPTS", "CURRENT_LEVEL", "GUIDANCE", "REVISED_GUIDANCE", "FINAL_GUIDANCE"):
            out[k] = ""
        out["COUPON"] = None
    # Every key is sent (S2): a bullet carries a null FIRST_CALL_DATE — never "", which the
    # server parses as a number and NACKs `For input string: ""` (live S6, 2026-12-17). Null
    # is also how the platform's own lookup reports "no call date". Otherwise a par call
    # 1/3/6 months before maturity, by tenor — the usual IG shape.
    months = 1 if tenor <= 3 else 3 if tenor <= 10 else 6
    out["FIRST_CALL_DATE"] = (_epoch_ms(maturity - timedelta(days=round(30.4 * months)))
                              if callable_ else None)
    return out


def build_insert(ref: LgimRef, bonds_ref: BondsRefData, minter: _TickerMinter, n: int,
                 status: str, currency: Optional[str], coupon_type: Optional[str],
                 registration: Optional[str],
                 avoid_issuers: frozenset = frozenset()) -> List[Dict[str, Any]]:
    """One deal of `n` tranches at source status `status`, every field populated (until
    S7 decides which arrive at which status, §22.7). `avoid_issuers` are names that
    already have a live deal in this environment (`lgim_store`)."""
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
    `on_ack(payload)` runs after each ACK — and after each dumped tranche of a dry run
    that is to be stored — which is where the store is written (§22.8)."""

    def __init__(self, env: Dict[str, Any], token: Optional[str], dry_run: bool,
                 sleep_s: float, stop_event: threading.Event, log) -> None:
        self.env, self.dry_run, self.sleep_s, self.stop, self.log = (
            env, dry_run, sleep_s, stop_event, log)
        self.url = "" if dry_run else _normalize_url(
            join_url(env.get("host_name", ""), "/gwf//event_new_issuance_data"))
        # Bonds' headers verbatim (bonds_engine._run), so S6 changes one thing at a time.
        self.headers = {"Content-Type": "application/json", "Accept": "*/*",
                        "Cache-Control": "no-cache", "User-Agent": "PostmanRuntime/7.48.0",
                        "SESSION_AUTH_TOKEN": token, "Connection": "keep-alive"}
        self.sess = None if dry_run else requests.Session()
        self.ok = self.err = self.total = 0

    def send(self, tranches: List[Dict[str, Any]], on_ack) -> None:
        n = len(tranches)
        for k, t in enumerate(tranches, 1):
            if self.stop.is_set():
                self.log("Stopped.", "warn")
                return
            det = t["DETAILS"]
            tag = (f"  [T{k}/{n}] {det['PRELIMINARY_SECURITY_TENOR']} {det['COUPON_TYPE']} "
                   f"{det['ISSUANCE_DATA_KEY']} → {det['TRANCHE_STATUS']}")
            self.total += 1
            if self.dry_run:
                self.ok += 1
                self.log(f"{tag} DRY RUN")
                self.log(json.dumps(t, indent=2))
                on_ack(t)
            else:
                nack = _post(self.sess, self.url, self.headers, t, self.env.get("verify_ssl", True))
                if nack is None:
                    self.ok += 1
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
    sender.send(tranches, on_ack)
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

    if stop_event.is_set():
        log("Stopped.", "warn")
        return summary()
    token = None if dry_run else _authenticate(env, log)

    # The full stored tranche, with only the status changed (S3; S7 will vary fields
    # by status). Same ISSUANCE_DATA_KEY, so the platform updates rather than inserts.
    tranches = []
    for t in deal["tranches"]:
        payload = copy.deepcopy(t["payload"])
        payload["DETAILS"]["TRANCHE_STATUS"] = target
        tranches.append(payload)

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
    sender.send(tranches, on_ack)
    _report_unstored(unstored, log)
    log(f"Done — Success={sender.ok}  Failed={sender.err}  Total={sender.total}",
        "success" if sender.err == 0 else "warn")
    summary(sender.ok, sender.err, sender.total)
