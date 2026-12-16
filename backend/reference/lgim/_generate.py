"""One-off builder for `backend/reference/lgim/` — spec §22.6 (build slice S1).

    cd backend
    .\\.venv\\Scripts\\python.exe reference\\lgim\\_generate.py [OUT_DIR]

Deterministic, idempotent, **checked-in output**, **never called at runtime** — the
LGIM engine only reads the CSVs. ``OUT_DIR`` defaults to this folder; the test passes
a temp dir to prove two runs are byte-identical without touching the repo.

Sources
-------
* ``master/US_UK_Listed_Companies.csv`` — real US/UK listings (``NAME,TICKER,COUNTRY,
  INDUSTRY``). The bulk of the pool, and the only rows with a known industry.
* ``reference/bonds/issuers.csv`` — the existing Bonds list, filtered to names that end
  in a US/UK legal form (``INC``, ``CORP``, ``CORPORATION``, ``LLC``, ``LP``, ``PLC``).
* the **Enum Values** tab of ``master/Bloomberg Field Reference.xlsx`` — every code and
  description written here is looked up in it, so a value the enum does not carry
  stops the build instead of reaching the wire.

Authored inputs (hand-maintained, beside the outputs, read here and never written)
-------------------------------------------------------------------------------------
* ``map_industry_bics.csv``       — listed ``INDUSTRY`` -> Equity BICS level 1 (§22.5.5)
* ``map_bics_classification.csv`` — Equity BICS L3/L4 -> Classification L4, Corporate branch
* ``map_bics_nace.csv``           — Equity BICS L3/L4 -> NACE Rev 2.1 class code

  The two BICS maps are keyed by an L3 (6-digit) or L4 (8-digit) code; the **longest
  match wins**, so an L3 row is the default and an L4 row overrides it.

Outputs
-------
* ``issuers.csv``    — one row per issuer, every issuer-level value (§22.6): name,
  ticker, country, the BICS / Classification / NACE chains, ``ID_BB_COMPANY`` and the
  issuer rating. Drawn here **once**, so the engine reads them off and never re-draws.
* ``ratings.csv``    — the aligned long-term ladder (Moody's / S&P / Fitch) plus the
  issuer-rating weights; the engine notches tranche ratings off it.
* ``calc_types.csv`` — ``CALC_TYP`` code + ``CALC_TYP_DES`` pairs per ``COUPON_TYPE``.
* ``refix_freq.csv`` — ``REFIX_FREQ`` codes (sent on floaters only, §22.5.3 T2).

Randomness is a SHA-256 of ``SEED`` + the issuer's normalised name, not ``random``, so
output is stable across Python versions. It is *not* stable under a change of source:
the drawn-L1 weights come from the pool's own INDUSTRY counts, and ID_BB_COMPANY
collisions are resolved in name order, so adding issuers can move other rows too.
"""
from __future__ import annotations

import csv
import hashlib
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
MASTER = HERE.parent.parent.parent / "master"
LISTED = MASTER / "US_UK_Listed_Companies.csv"
EXISTING = HERE.parent / "bonds" / "issuers.csv"
WORKBOOK = MASTER / "Bloomberg Field Reference.xlsx"

SEED = "lgim-s1"
MAX_NAME = 100                       # the app's issuer_name is varchar(100) (§22.11)

# -- pool rules (§22.6, S1 decisions) -----------------------------------------------

# A name whose last token is one of these is US/UK-incorporated-looking and always kept,
# even if a foreign-form token appears earlier ("HF SINCLAIR CORPORATION",
# "BARR (A.G.) PLC", "GULF RESOURCES INC. (NV)" — NV is Nevada there).
US_UK_FORMS = {"INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY",
               "LLC", "LP", "LTD", "LIMITED", "PLC"}

# Non-US/UK legal forms, matched on punctuation-stripped tokens (S.A.B. -> SAB,
# A/S -> AS) in the last three tokens or the first ("PJSC TATNEFT", "AB IGNITIS").
FOREIGN_FORMS = {
    "SA", "SAB", "SAPI", "SAA", "SAE", "CV", "NV", "BV", "AG", "SE", "LD", "AS", "ASA",
    "AB", "SPA", "SRL", "OYJ", "GMBH", "KGAA", "BHD", "TBK", "PCL", "LTDA", "SAS", "SCA",
    "SARL", "BSC", "SAOG", "QSC", "PSC", "JSC", "PJSC", "OJSC", "OAO", "PAO", "DD",
    "NYRT", "SGPS", "ANONYME", "ANONIMA",
}

# Existing-list rows qualify only with a US/UK suffix, which also gives their country.
EXISTING_SUFFIX = re.compile(r"\b(INC|CORP|CORPORATION|LLC|LP|PLC)\.?$")

# ...but a suffix alone does not make a name US/UK-looking: "KOREA NATIONAL OIL CORP"
# would otherwise be posted with a US domicile. Country / city names only — regional
# words (PACIFIC, EUROPEAN, ASIA) hit GEORGIA-PACIFIC LLC and COCA COLA EUROPEAN
# PARTNERS PLC. Existing-list rows only: the listed file's COUNTRY is decided (§22.6).
FOREIGN_NAME = re.compile(
    r"\b(CHINA|CHINESE|JAPAN|JAPANESE|NIPPON|TOKYO|OSAKA|KOREA|KOREAN|SEOUL|PHILIPPINE|"
    r"PHILIPPINES|CANADA|CANADIAN|INDIA|INDIAN|BRASIL|BRAZIL|MEXICO|MEXICANA|TAIWAN|"
    r"HONG KONG|SINGAPORE|MALAYSIA|INDONESIA|THAILAND|VIETNAM|AUSTRALIA|AUSTRALIAN|ARAB|"
    r"SAUDI|EMIRATES|QATAR|KUWAIT|ABU DHABI|DUBAI|TURKIYE|TURKEY|ISRAEL|CHILE|PERU|"
    r"COLOMBIA|ARGENTINA|NIGERIA|EGYPT|KAZAKHSTAN|BEIJING|SHANGHAI|SHENZHEN|DEUTSCHE)\b")

# Depositary receipts are foreign issuers by definition, and their listed NAME is a
# security description ("NOKIA CORPORATION SPONSORED"). ADS only as the last word:
# ADS-TEC ENERGY PLC is a company.
DEPOSITARY = re.compile(r"\b(DEPOSITARY|SPONSORED|ADRS?)\b|\bADSS?$")

# Never drawn for a corporate issuer, although they sit in the Equity tree.
UNDRAWABLE_BICS = {"11111013",        # Non-Profit Organization
                   "11111016"}        # Political Committees

# A name that says what it is narrows the BICS draw — but only within the L1 its
# INDUSTRY already gives (a hint that contradicts the row is ignored). For issuers with
# no usable INDUSTRY the first matching hint also sets L1, so an existing-list
# "... BANCORP INC" gets a bank's chain instead of a random sector.
NAME_HINTS: List[Tuple[re.Pattern, str]] = [(re.compile(p), prefix) for p, prefix in [
    (r"\b(BANK|BANKS|BANC|BANCORP|BANCORPORATION|BANCSHARES|BANKSHARES)\b", "141010"),
    (r"\b(INSURANCE|ASSURANCE|REINSURANCE)\b", "141210"),
    (r"\b(INVESTMENT TRUST|INCOME TRUST|VCT|FUND)\b", "14111010"),
    (r"\b(REIT|REALTY)\b", "151011"),
    (r"\b(PROPERTIES|PROPERTY)\b", "15"),
    (r"\b(THERAPEUTICS|PHARMA|PHARMACEUTICAL|PHARMACEUTICALS|BIOPHARMA|BIOSCIENCES)\b", "161010"),
    (r"\b(SEMICONDUCTOR|SEMICONDUCTORS)\b", "191011"),
    (r"\bSOFTWARE\b", "191110"),
    (r"\b(OIL AND GAS|PETROLEUM)\b", "1310"),          # not bare OIL: J-OIL MILLS is food
    (r"\b(GOLD|SILVER)\b", "18101512"),                # Precious Metals
    (r"\b(MINING|MINERALS|METALS)\b", "181015"),
    (r"\bELECTRIC\b", "201010"),                       # Electric Utilities
    (r"\bUTILITIES\b", "20"),
    (r"\b(AIRLINES|AIRWAYS)\b", "17111210"),
]]

# -- vocabularies (each value is checked against the enum below) --------------------

# Aligned long-term ladder: one notch = the same step on all three agencies. WEIGHT is
# the issuer-rating distribution (S1 decision): investment-grade heavy, peaking at
# Baa2, with a high-yield tail down to Caa3 and nothing in default territory.
RATINGS = [  # (Moody's, S&P, Fitch, issuer weight) — weights sum to 100
    ("Aaa", "AAA", "AAA", 1), ("Aa1", "AA+", "AA+", 1), ("Aa2", "AA", "AA", 2),
    ("Aa3", "AA-", "AA-", 3), ("A1", "A+", "A+", 5), ("A2", "A", "A", 7),
    ("A3", "A-", "A-", 9), ("Baa1", "BBB+", "BBB+", 11), ("Baa2", "BBB", "BBB", 13),
    ("Baa3", "BBB-", "BBB-", 11), ("Ba1", "BB+", "BB+", 7), ("Ba2", "BB", "BB", 6),
    ("Ba3", "BB-", "BB-", 6), ("B1", "B+", "B+", 5), ("B2", "B", "B", 5),
    ("B3", "B-", "B-", 4), ("Caa1", "CCC+", "CCC+", 2), ("Caa2", "CCC", "CCC", 1),
    ("Caa3", "CCC-", "CCC-", 1),
]

# CALC_TYP per Bonds COUPON_TYPE (§22.5.3 formats). The codes are the workbook's own
# sample (1; 21; 13). Prelim is a fixed coupon not yet set, so it reads the Fixed rows.
CALC_TYPES = [  # (COUPON_TYPE, CALC_TYP code, weight)
    ("Fixed", "1", 3), ("Fixed", "13", 1),
    ("Prelim", "1", 3), ("Prelim", "13", 1),
    ("Float", "21", 1),
]

# Corp-applicable reset frequencies; the workbook sample is 4; 2; 12.
REFIX_FREQS = [("4", 6), ("12", 2), ("2", 1), ("1", 1)]   # (code, weight)

# -- helpers -----------------------------------------------------------------------

def _h(*parts: str) -> int:
    return int.from_bytes(hashlib.sha256("\x1f".join((SEED,) + parts).encode()).digest()[:8], "big")


def _pick(items: list, *key: str):
    return items[_h(*key) % len(items)]


def _wpick(items: List[Tuple[object, int]], *key: str):
    x = _h(*key) % sum(w for _, w in items)
    for item, w in items:
        if x < w:
            return item
        x -= w
    raise AssertionError("unreachable")


def tokens(name: str) -> List[str]:
    """Upper-case word tokens with dots and slashes closed up (S.A.B. -> SAB, A/S -> AS)."""
    s = name.upper().replace("&", " AND ").replace(".", "").replace("/", "")
    return re.sub(r"[^\w ]|_", " ", s).split()


def norm_key(name: str) -> str:
    """Dedupe key (§22.6): case, punctuation and '&' normalised, plus trailing US/UK
    legal forms and a leading/trailing THE — so CORP / CORPORATION / CORPORATION THE
    and INC / PLC listings of one company collapse to one issuer (S1 decision). Joined
    without spaces, so W. P. CAREY and W.P. CAREY are one key."""
    t = tokens(name)
    while len(t) > 1 and (t[-1] in US_UK_FORMS or t[-1] == "THE"):
        t.pop()
    if len(t) > 1 and t[0] == "THE":
        t = t[1:]
    return "".join(t)


def is_foreign(name: str) -> bool:
    core = tokens(re.sub(r"\([^)]*\)\s*$", "", name.strip()))
    if core and core[-1] in US_UK_FORMS:
        return False
    t = tokens(name)
    return any(x in FOREIGN_FORMS for x in t[-3:] + t[:1])


def read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return [{k: (v or "").strip() for k, v in r.items()} for r in csv.DictReader(fh)]


def write(out: Path, name: str, header: list, body: list) -> None:
    with (out / name).open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(header)
        w.writerows(body)
    print("  %-18s %5d rows" % (name, len(body)))


# -- the enum ----------------------------------------------------------------------

class Enum:
    """The Enum Values tab as {(mnemonic, enum type): {code: description}}."""

    def __init__(self, path: Path) -> None:
        import openpyxl  # build-time only; already in requirements.txt
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        rows = wb["Enum Values"].iter_rows(values_only=True)
        head = next(rows)
        if head[0] != "Mnemonic" or head[5] != "Code" or head[6] != "Description":
            raise SystemExit("unexpected Enum Values header: %r" % (head,))
        self.by: Dict[Tuple[str, str], Dict[str, str]] = {}
        for r in rows:
            if r[0]:
                self.by.setdefault((r[0], r[2]), {}).setdefault(str(r[5]), str(r[6]))
        wb.close()

    def table(self, mnemonic: str, enum_type: Optional[str] = None) -> Dict[str, str]:
        hits = [v for (m, t), v in self.by.items()
                if m == mnemonic and (enum_type is None or t == enum_type)]
        if len(hits) != 1:
            raise SystemExit("enum %s/%s: %d tables" % (mnemonic, enum_type, len(hits)))
        return hits[0]

    def desc(self, mnemonic: str, code: str, enum_type: Optional[str] = None) -> str:
        t = self.table(mnemonic, enum_type)
        if code not in t:
            raise SystemExit("%s code %r is not in the enum" % (mnemonic, code))
        return t[code]


# -- classification chains ---------------------------------------------------------

class Chains:
    """Equity BICS and Classification (Corporate branch) lookups, all enum-checked."""

    def __init__(self, enum: Enum) -> None:
        self.b = [enum.table("BICS_LEVEL_%d_%s_CODE" % (i, n))
                  for i, n in ((1, "SECTOR"), (2, "INDUSTRY_GROUP"), (3, "INDUSTRY"),
                               (4, "SUB_INDUSTRY"))]
        self.c = [enum.table("CLASSIFICATION_LEVEL_%d_CODE" % i) for i in range(1, 5)]
        self.nace = enum.table("NACE_CLASS_NAME")

        # Drawable L4 codes: the Equity tree (L1 10-20, §22.5.5 S4), whole chain present.
        equity = [str(i) for i in range(10, 21)]
        self.l4 = sorted(c for c in self.b[3]
                         if c[:2] in equity and c not in UNDRAWABLE_BICS)
        for c in self.l4:
            for lvl, n in ((0, 2), (1, 4), (2, 6)):
                if c[:n] not in self.b[lvl]:
                    raise SystemExit("BICS %s has no level-%d parent %s" % (c, lvl + 1, c[:n]))

        self.to_class = self._map("map_bics_classification.csv", "CLASSIFICATION_LEVEL_4_CODE")
        self.to_nace = self._map("map_bics_nace.csv", "NACE_CODE")
        for c in self.l4:
            self.class_chain(c)
            self.nace_name(c)

    def _map(self, fname: str, col: str) -> Dict[str, str]:
        out = {}
        for r in read_csv(HERE / fname):
            code = r["BICS_CODE"]
            table = self.b[2] if len(code) == 6 else self.b[3]
            if table.get(code) != r["BICS_NAME"]:
                raise SystemExit("%s: BICS %s is %r in the enum, not %r"
                                 % (fname, code, table.get(code), r["BICS_NAME"]))
            out[code] = r[col]
        return out

    @staticmethod
    def _lookup(m: Dict[str, str], l4: str, what: str) -> str:
        v = m.get(l4) or m.get(l4[:6])
        if not v:
            raise SystemExit("no %s mapping for BICS %s" % (what, l4))
        return v

    def bics_chain(self, l4: str) -> List[Tuple[str, str]]:
        return [(l4[:n], self.b[i][l4[:n]]) for i, n in enumerate((2, 4, 6, 8))]

    def class_chain(self, l4: str) -> List[Tuple[str, str]]:
        """C > CA/CB/CC > L3 > L4. An L3 ending '***' is a leaf whose L4 is the code
        without the marker (CCA*** > CCA); some leaves also have children (CBB*** > CBBA)."""
        c4 = self._lookup(self.to_class, l4, "Classification")
        if c4 not in self.c[3] or not c4.startswith("C"):
            raise SystemExit("Classification %s is not a Corporate L4 code" % c4)
        l3 = [c for c in self.c[2] if c.rstrip("*") == c4[:3]]
        if len(l3) != 1:
            raise SystemExit("Classification %s: %d level-3 parents" % (c4, len(l3)))
        codes = ["C", c4[:2], l3[0], c4]
        return [(c, self.c[i][c]) for i, c in enumerate(codes)]

    def nace_name(self, l4: str) -> str:
        code = self._lookup(self.to_nace, l4, "NACE")
        if code not in self.nace:
            raise SystemExit("NACE %s is not in the enum" % code)
        return self.nace[code]


# -- the issuer pool ---------------------------------------------------------------

def build_pool() -> List[Dict[str, str]]:
    """Listed companies first, then the filtered existing list; first row per key wins."""
    pool: Dict[str, Dict[str, str]] = {}
    drops = Counter()

    def add(name: str, row: Dict[str, str]) -> None:
        name = re.sub(r"\s+", " ", name).strip().upper()
        if len(name) > MAX_NAME:
            drops["over %d chars" % MAX_NAME] += 1
            return
        if is_foreign(name):
            drops["non-US/UK form"] += 1
            return
        if DEPOSITARY.search(name):
            drops["depositary receipt"] += 1
            return
        if row["SOURCE"] == "existing" and FOREIGN_NAME.search(name):
            drops["foreign name"] += 1
            return
        key = norm_key(name)
        if key in pool:
            drops["repeat name"] += 1
            return
        pool[key] = dict(row, NAME=name, KEY=key)

    for r in read_csv(LISTED):
        add(r["NAME"], {"TICKER": r["TICKER"], "COUNTRY": r["COUNTRY"],
                        "INDUSTRY": r["INDUSTRY"], "SOURCE": "listed"})
    listed = len(pool)
    print("  listed:   %d kept  (%s)" % (listed, ", ".join(
        "%d %s" % (n, k) for k, n in sorted(drops.items()))))
    drops.clear()

    for r in read_csv(EXISTING):
        name = r["NAME"].strip().upper()
        m = EXISTING_SUFFIX.search(name)
        if not m:
            continue
        ticker = "" if r["TICKER"].upper() == "TBD" else r["TICKER"]   # minter derives one
        add(name, {"TICKER": ticker, "COUNTRY": "GB" if m.group(1) == "PLC" else "US",
                   "INDUSTRY": "", "SOURCE": "existing"})
    print("  existing: %d added (%s)" % (len(pool) - listed, ", ".join(
        "%d %s" % (n, k) for k, n in sorted(drops.items()))))

    return sorted(pool.values(), key=lambda r: (r["NAME"], r["KEY"]))


def build_issuers(out: Path, enum: Enum, chains: Chains) -> None:
    industry_l1 = {}
    for r in read_csv(HERE / "map_industry_bics.csv"):
        if enum.desc("BICS_LEVEL_1_SECTOR_CODE", r["BICS_LEVEL_1_SECTOR_CODE"]) \
                != r["BICS_LEVEL_1_SECTOR_NAME"]:
            raise SystemExit("map_industry_bics.csv: L1 %s name mismatch"
                             % r["BICS_LEVEL_1_SECTOR_CODE"])
        industry_l1[r["INDUSTRY"]] = r["BICS_LEVEL_1_SECTOR_CODE"]

    pool = build_pool()

    # Issuers without a usable INDUSTRY draw L1 in the proportions the real rows have.
    l1_weights = sorted(Counter(industry_l1[r["INDUSTRY"]] for r in pool
                                if r["INDUSTRY"] in industry_l1).items())
    rating_items = [((m, s, f), w) for m, s, f, w in RATINGS]

    header = ["NAME", "TICKER", "COUNTRY", "INDUSTRY",
              "BICS_LEVEL_1_SECTOR_CODE", "BICS_LEVEL_1_SECTOR_NAME",
              "BICS_LEVEL_2_INDUSTRY_GROUP_CODE", "BICS_LEVEL_2_INDUSTRY_GROUP_NAME",
              "BICS_LEVEL_3_INDUSTRY_CODE", "BICS_LEVEL_3_INDUSTRY_NAME",
              "BICS_LEVEL_4_SUB_INDUSTRY_CODE", "BICS_LEVEL_4_SUB_INDUSTRY_NAME",
              "CLASSIFICATION_LEVEL_1_CODE", "CLASSIFICATION_LEVEL_1_NAME",
              "CLASSIFICATION_LEVEL_2_CODE", "CLASSIFICATION_LEVEL_2_NAME",
              "CLASSIFICATION_LEVEL_3_CODE", "CLASSIFICATION_LEVEL_3_NAME",
              "CLASSIFICATION_LEVEL_4_CODE", "CLASSIFICATION_LEVEL_4_NAME",
              "NACE_CLASS_NAME", "ID_BB_COMPANY", "RTG_MDY_ISSUER", "ISSUER_RATING",
              "BICS_L1_FROM", "SOURCE"]
    body, used_ids, l1_from = [], set(), Counter()
    for r in pool:
        key = r["KEY"]
        l1 = industry_l1.get(r["INDUSTRY"])
        hint = next((p for rx, p in NAME_HINTS
                     if rx.search(" ".join(tokens(r["NAME"]))) and (l1 is None or p[:2] == l1)),
                    None)
        if l1:
            src = "industry"
        elif hint:
            l1, src = hint[:2], "hint"
        else:
            l1, src = _wpick(l1_weights, "l1", key), "drawn"
        l1_from[src] += 1
        prefix = hint or l1
        l4 = _pick([c for c in chains.l4 if c.startswith(prefix)], "bics", key)

        idbb = 100_000 + _h("idbb", key) % 99_900_000          # 6-8 digits, \d{1,9}
        while idbb in used_ids:
            idbb += 1
        used_ids.add(idbb)

        m, s, f = _wpick(rating_items, "rating", key)
        body.append([r["NAME"], r["TICKER"], r["COUNTRY"], r["INDUSTRY"]]
                    + [v for pair in chains.bics_chain(l4) for v in pair]
                    + [v for pair in chains.class_chain(l4) for v in pair]
                    + [chains.nace_name(l4), str(idbb), m, "%s/%s/%s" % (m, s, f),
                       src, r["SOURCE"]])

    write(out, "issuers.csv", header, body)
    print("  BICS L1 from: %s" % dict(sorted(l1_from.items())))


def build_vocabularies(out: Path, enum: Enum) -> None:
    mdy = enum.table("RTG_MOODY", "MoodysRatingLong")
    mdy_iss = enum.table("RTG_MDY_ISSUER", "MoodysRatingLong")
    sp = enum.table("RTG_SP", "StandardAndPoorsLongRating")
    fitch = enum.table("RTG_FITCH", "MmktLongFitchRating")
    for m, s, f, _ in RATINGS:
        if m not in mdy or m not in mdy_iss or s not in sp or f not in fitch:
            raise SystemExit("rating %s/%s/%s is not on the long-term enums" % (m, s, f))
    write(out, "ratings.csv", ["RANK", "RTG_MOODY", "RTG_SP", "RTG_FITCH", "ISSUER_WEIGHT"],
          [[i + 1, m, s, f, w] for i, (m, s, f, w) in enumerate(RATINGS)])

    write(out, "calc_types.csv", ["COUPON_TYPE", "CALC_TYP", "CALC_TYP_DES", "WEIGHT"],
          [[ct, code, enum.desc("CALC_TYP", code), w] for ct, code, w in CALC_TYPES])

    write(out, "refix_freq.csv", ["REFIX_FREQ", "DESCRIPTION", "WEIGHT"],
          [[code, enum.desc("REFIX_FREQ", code), w] for code, w in REFIX_FREQS])


def main(argv: List[str]) -> None:
    out = Path(argv[1]) if len(argv) > 1 else HERE
    out.mkdir(parents=True, exist_ok=True)
    for src in (LISTED, EXISTING, WORKBOOK):
        if not src.exists():
            raise SystemExit("missing source: %s" % src)
    print("reference/lgim/ -> %s" % out)
    enum = Enum(WORKBOOK)
    chains = Chains(enum)
    build_issuers(out, enum, chains)
    build_vocabularies(out, enum)


if __name__ == "__main__":
    main(sys.argv)
