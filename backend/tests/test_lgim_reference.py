"""Assertions on `backend/reference/lgim/` — LGIM build slice S1, spec §22.5.5 / §22.6.

    cd backend
    .\\.venv\\Scripts\\python.exe tests\\test_lgim_reference.py

No pytest, no server, no network — matching the other files in this directory.

The checked-in CSVs are read as the engine will read them, and every code and
description is checked against the **Enum Values** tab of the Bloomberg workbook,
loaded here independently of `_generate.py`'s own loader. The generator is then run
twice into temp dirs: both runs, and the checked-in files, must be byte-identical.
"""
from __future__ import annotations

import csv
import filecmp
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
REF = BACKEND / "reference" / "lgim"
WORKBOOK = BACKEND.parent / "master" / "Bloomberg Field Reference.xlsx"
OUTPUTS = ("issuers.csv", "ratings.csv", "calc_types.csv", "refix_freq.csv")

sys.path.insert(0, str(REF))
from _generate import norm_key  # noqa: E402  (the dedupe rule under test)

POOL_MIN, POOL_MAX = 7_500, 8_500   # §22.6 measured ≈8,200 with a draft rule set

FAILURES: list = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAILURES.append(msg)


def rows(name: str) -> list:
    with (REF / name).open(newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def load_enum() -> dict:
    """{mnemonic: {(enum type, code, description), ...}} straight from the workbook."""
    import openpyxl
    wb = openpyxl.load_workbook(WORKBOOK, read_only=True, data_only=True)
    out: dict = {}
    for r in list(wb["Enum Values"].iter_rows(values_only=True))[1:]:
        if r[0]:
            out.setdefault(r[0], set()).add((r[2], str(r[5]), str(r[6])))
    wb.close()
    return out


def in_enum(enum: dict, mnemonic: str, code: str, desc: str, enum_type: str = None) -> bool:
    return any(c == code and d == desc and (enum_type is None or t == enum_type)
               for t, c, d in enum.get(mnemonic, ()))


def codes(enum: dict, mnemonic: str, enum_type: str) -> set:
    return {c for t, c, _ in enum.get(mnemonic, ()) if t == enum_type}


BICS = [("BICS_LEVEL_1_SECTOR", 2), ("BICS_LEVEL_2_INDUSTRY_GROUP", 4),
        ("BICS_LEVEL_3_INDUSTRY", 6), ("BICS_LEVEL_4_SUB_INDUSTRY", 8)]


def check_issuers(enum: dict) -> int:
    issuers = rows("issuers.csv")
    n = len(issuers)
    check(POOL_MIN <= n <= POOL_MAX, f"pool size {n} outside {POOL_MIN}-{POOL_MAX}")

    # Names: varchar(100), upper case, one row per company.
    simple = Counter(" ".join(re.sub(r"[^\w ]|_", " ", r["NAME"].replace("&", " AND ")).split())
                     for r in issuers)
    check(not [k for k, c in simple.items() if c > 1],
          f"names repeat after case/punctuation/& normalising: "
          f"{[k for k, c in simple.items() if c > 1][:5]}")
    # The rule itself, on fixed cases, so a regression in norm_key cannot hide behind
    # the uniqueness check below (which uses the same function).
    for a, b in [("W. P. CAREY INC", "W.P. CAREY"), ("THE HOME DEPOT INC", "HOME DEPOT INC THE"),
                 ("ABC CORP", "ABC CORPORATION"), ("MEDTRONIC INC", "MEDTRONIC PLC"),
                 ("A & B LTD", "A AND B LIMITED")]:
        check(norm_key(a) == norm_key(b), f"norm_key: {a!r} and {b!r} should collapse")
    check(norm_key("ABC") != norm_key("ABD"), "norm_key collapses distinct names")
    keyed = Counter(norm_key(r["NAME"]) for r in issuers)
    check(not [k for k, c in keyed.items() if c > 1],
          f"names repeat after legal-form normalising: {[k for k, c in keyed.items() if c > 1][:5]}")

    industry_l1 = {r["INDUSTRY"]: r["BICS_LEVEL_1_SECTOR_CODE"] for r in rows("map_industry_bics.csv")}
    countries = (codes(enum, "CNTRY_OF_DOMICILE", "CountryIsoCode")
                 & codes(enum, "CNTRY_OF_INCORPORATION", "CountryIsoCode")
                 & codes(enum, "COUNTRY", "Country"))
    moodys = codes(enum, "RTG_MDY_ISSUER", "MoodysRatingLong")
    sp = codes(enum, "RTG_SP", "StandardAndPoorsLongRating")
    fitch = codes(enum, "RTG_FITCH", "MmktLongFitchRating")
    ids = Counter()

    for r in issuers:
        name = r["NAME"]
        check(0 < len(name) <= 100, f"{name!r}: length {len(name)}")
        check(name == name.upper(), f"{name!r}: not upper case")
        check(name == " ".join(name.split()), f"{name!r}: stray whitespace")
        check(r["COUNTRY"] in ("US", "GB"), f"{name}: COUNTRY {r['COUNTRY']!r}")
        check(r["COUNTRY"] in countries, f"{name}: COUNTRY {r['COUNTRY']} not a country enum code")

        # BICS: Equity tree (L1 10-20, §22.5.5 S4), nests by prefix, every pair in the enum.
        chain = [r[f"{lvl}_CODE"] for lvl, _ in BICS]
        check(chain[0].isdigit() and 10 <= int(chain[0]) <= 20,
              f"{name}: BICS L1 {chain[0]} is not the Equity tree")
        for (lvl, width), code in zip(BICS, chain):
            check(len(code) == width and code.startswith(chain[0]), f"{name}: {lvl} {code} bad width/prefix")
            desc = r[f"{lvl}_NAME"]
            check(in_enum(enum, f"{lvl}_CODE", code, desc) and in_enum(enum, f"{lvl}_NAME", code, desc),
                  f"{name}: {lvl} {code}/{desc!r} not in the enum")
        for a, b in zip(chain, chain[1:]):
            check(b.startswith(a), f"{name}: BICS {b} does not nest under {a}")

        # INDUSTRY picks L1 whenever the row has a mapped one (§22.5.5).
        if r["INDUSTRY"] in industry_l1:
            check(chain[0] == industry_l1[r["INDUSTRY"]],
                  f"{name}: INDUSTRY {r['INDUSTRY']} but BICS L1 {chain[0]}")
            check(r["BICS_L1_FROM"] == "industry", f"{name}: L1 not read off INDUSTRY")

        # Classification: Corporate branch, nests once the *** leaf marker is stripped.
        cls = [r[f"CLASSIFICATION_LEVEL_{i}_CODE"] for i in range(1, 5)]
        check(cls[0] == "C", f"{name}: Classification L1 {cls[0]} is not Corporate")
        check(cls[1] in ("CA", "CB", "CC"), f"{name}: Classification L2 {cls[1]} outside C")
        check(cls[2].rstrip("*").startswith(cls[1]), f"{name}: Classification L3 {cls[2]} not under {cls[1]}")
        check(cls[3].startswith(cls[2].rstrip("*")), f"{name}: Classification L4 {cls[3]} not under {cls[2]}")
        for i, code in enumerate(cls, 1):
            desc = r[f"CLASSIFICATION_LEVEL_{i}_NAME"]
            check(in_enum(enum, f"CLASSIFICATION_LEVEL_{i}_CODE", code, desc)
                  and in_enum(enum, f"CLASSIFICATION_LEVEL_{i}_NAME", code, desc),
                  f"{name}: Classification L{i} {code}/{desc!r} not in the enum")

        check(any(d == r["NACE_CLASS_NAME"] for _, _, d in enum["NACE_CLASS_NAME"]),
              f"{name}: NACE {r['NACE_CLASS_NAME']!r} not in the enum")

        check(re.fullmatch(r"[1-9]\d{0,8}", r["ID_BB_COMPANY"]) is not None,
              f"{name}: ID_BB_COMPANY {r['ID_BB_COMPANY']!r} breaks \\d{{1,9}}")
        ids[r["ID_BB_COMPANY"]] += 1

        # RTG_MDY_ISSUER is the Moody's part of ISSUER_RATING (§22.5.5).
        parts = r["ISSUER_RATING"].split("/")
        check(len(parts) == 3 and parts[0] == r["RTG_MDY_ISSUER"],
              f"{name}: RTG_MDY_ISSUER {r['RTG_MDY_ISSUER']} vs ISSUER_RATING {r['ISSUER_RATING']}")
        if len(parts) == 3:
            check(parts[0] in moodys and parts[1] in sp and parts[2] in fitch,
                  f"{name}: ISSUER_RATING {r['ISSUER_RATING']} not on the long-term enums")

    check(not [i for i, c in ids.items() if c > 1], "ID_BB_COMPANY is not unique")
    by_source = Counter(r["SOURCE"] for r in issuers)
    print(f"lgim reference: pool {n} issuers "
          f"({by_source['listed']} listed, {by_source['existing']} existing; "
          f"{Counter(r['COUNTRY'] for r in issuers)['GB']} GB)")
    print(f"                BICS L1 from {dict(Counter(r['BICS_L1_FROM'] for r in issuers))}")
    return n


def check_vocabularies(enum: dict) -> None:
    calc = rows("calc_types.csv")
    check({r["COUPON_TYPE"] for r in calc} == {"Fixed", "Float", "Prelim"},
          "calc_types.csv must cover Fixed, Float and Prelim")
    for r in calc:
        pair = (r["CALC_TYP"], r["CALC_TYP_DES"])
        check(in_enum(enum, "CALC_TYP", *pair) and in_enum(enum, "CALC_TYP_DES", *pair),
              f"CALC_TYP pair {pair} not in the enum")
        check(int(r["WEIGHT"]) > 0, f"calc_types {pair}: weight")

    for r in rows("refix_freq.csv"):
        check(in_enum(enum, "REFIX_FREQ", r["REFIX_FREQ"], r["DESCRIPTION"], "ResetFrequency"),
              f"REFIX_FREQ {r['REFIX_FREQ']}/{r['DESCRIPTION']} not in the enum")

    ladder = rows("ratings.csv")
    check([int(r["RANK"]) for r in ladder] == list(range(1, len(ladder) + 1)), "ratings.csv RANK gaps")
    for r in ladder:
        check(r["RTG_MOODY"] in codes(enum, "RTG_MOODY", "MoodysRatingLong")
              and r["RTG_MOODY"] in codes(enum, "RTG_MDY_ISSUER", "MoodysRatingLong"),
              f"Moody's {r['RTG_MOODY']} not on the long scale")
        check(r["RTG_SP"] in codes(enum, "RTG_SP", "StandardAndPoorsLongRating"),
              f"S&P {r['RTG_SP']} not on the long scale")
        check(r["RTG_FITCH"] in codes(enum, "RTG_FITCH", "MmktLongFitchRating"),
              f"Fitch {r['RTG_FITCH']} not on the long scale")
    issuer_ratings = {r["ISSUER_RATING"] for r in rows("issuers.csv")}
    ladder_ratings = {f"{r['RTG_MOODY']}/{r['RTG_SP']}/{r['RTG_FITCH']}" for r in ladder}
    check(issuer_ratings <= ladder_ratings, "an issuer rating is not a ratings.csv rung")


def check_determinism() -> None:
    with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
        for out in (a, b):
            subprocess.run([sys.executable, str(REF / "_generate.py"), out], check=True,
                           stdout=subprocess.DEVNULL)
        for name in OUTPUTS:
            check(filecmp.cmp(Path(a) / name, Path(b) / name, shallow=False),
                  f"{name}: two generator runs differ")
            check(filecmp.cmp(Path(a) / name, REF / name, shallow=False),
                  f"{name}: checked-in file differs from a fresh run — an input changed "
                  f"(master/US_UK_Listed_Companies.csv, reference/bonds/issuers.csv, the "
                  f"workbook or a map_*.csv) or the generator did; re-run _generate.py")
    print("                generator ran twice: byte-identical, and equal to the checked-in files")


def main() -> int:
    enum = load_enum()
    check_issuers(enum)
    check_vocabularies(enum)
    check_determinism()
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for f in list(dict.fromkeys(FAILURES))[:40]:
            print("  -", f)
        return 1
    print("                all §22.5.5 / §22.6 reference checks hold.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
