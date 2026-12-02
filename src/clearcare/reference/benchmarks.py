"""Approximate Medicare benchmarks for the services panel.

* DRGs: "Medicare Inpatient Hospitals - by Provider and Service" (per CCN × DRG) and
  "- by Geography and Service" (state and national × DRG). We use ``Avg_Tot_Pymt_Amt``:
  Medicare's payment plus beneficiary cost sharing and other primary payers, i.e. what the
  hospital is paid in total, the closest Medicare analogue of a negotiated rate (D-013).
* Outpatient CPTs: OPPS Addendum B "Payment Rate" (national, unadjusted for wage index),
  with the status indicator and APC kept so packaged/not-OPPS codes are explained.
* Labs: Clinical Laboratory Fee Schedule (CLFS) national rate (unmodified row).

Addendum B and CLFS sit behind CMS's AMA CPT click-through license, accepted for this
project (D-010). We follow the license page's own "Accept" form rather than hard-coding the
file URL. Descriptor columns are never read into our tables (D-009).
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from urllib.parse import urlencode, urljoin

import polars as pl

BENCHMARK_SCHEMA = {
    "code_type": pl.Utf8,
    "code": pl.Utf8,
    "benchmark_source": pl.Utf8,
    "geo_level": pl.Utf8,  # ccn | state | national
    "geo_code": pl.Utf8,  # CCN, state abbreviation, or "US"
    "measure": pl.Utf8,
    "amount_usd": pl.Float64,
    "discharges": pl.Int64,
    "status_indicator": pl.Utf8,
    "apc": pl.Utf8,
    "vintage": pl.Utf8,
}

# --------------------------------------------------------------------------- IPPS (DRG)

IPPS_PROVIDER_REQUIRED = ["Rndrng_Prvdr_CCN", "DRG_Cd", "Tot_Dschrgs", "Avg_Tot_Pymt_Amt"]
IPPS_GEO_REQUIRED = [
    "Rndrng_Prvdr_Geo_Lvl",
    "Rndrng_Prvdr_Geo_Cd",
    "DRG_Cd",
    "Tot_Dschrgs",
    "Avg_Tot_Pymt_Amt",
]


def _read_all_str(path: Path) -> pl.DataFrame:
    return pl.read_csv(path, encoding="utf8-lossy", infer_schema=False)


def _need(df: pl.DataFrame, cols: list[str], what: str) -> None:
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise ValueError(f"{what} is missing expected columns {missing}; have {df.columns}")


def _drg(col: str) -> pl.Expr:
    return pl.col(col).str.strip_chars().str.zfill(3)


def parse_ipps_provider(path: Path, drgs: list[str], vintage: str) -> pl.DataFrame:
    df = _read_all_str(path)
    _need(df, IPPS_PROVIDER_REQUIRED, "IPPS by Provider and Service")
    return (
        df.filter(_drg("DRG_Cd").is_in(drgs))
        .select(
            pl.lit("MS-DRG").alias("code_type"),
            _drg("DRG_Cd").alias("code"),
            pl.lit("ipps_provider").alias("benchmark_source"),
            pl.lit("ccn").alias("geo_level"),
            pl.col("Rndrng_Prvdr_CCN").str.strip_chars().str.zfill(6).alias("geo_code"),
            pl.lit("avg_total_payment").alias("measure"),
            pl.col("Avg_Tot_Pymt_Amt").cast(pl.Float64, strict=False).alias("amount_usd"),
            pl.col("Tot_Dschrgs").cast(pl.Int64, strict=False).alias("discharges"),
            pl.lit(None, pl.Utf8).alias("status_indicator"),
            pl.lit(None, pl.Utf8).alias("apc"),
            pl.lit(vintage).alias("vintage"),
        )
        .cast(BENCHMARK_SCHEMA)  # type: ignore[arg-type]
        .sort(["code", "geo_code"])
    )


def parse_ipps_geo(path: Path, drgs: list[str], state: str, vintage: str) -> pl.DataFrame:
    df = _read_all_str(path)
    _need(df, IPPS_GEO_REQUIRED, "IPPS by Geography and Service")
    lvl = pl.col("Rndrng_Prvdr_Geo_Lvl").str.strip_chars().str.to_lowercase()
    # State rows carry the state's FIPS code in Geo_Cd and the name in Geo_Desc; we match
    # on the description's abbreviation when present, else on the FIPS code.
    df = df.with_columns(lvl.alias("_lvl"))
    state_rows = df.filter(
        (pl.col("_lvl") == "state")
        & (
            (pl.col("Rndrng_Prvdr_Geo_Cd").str.strip_chars() == state)
            | (
                pl.col("Rndrng_Prvdr_Geo_Desc").str.strip_chars().str.to_uppercase()
                == STATE_NAMES.get(state, state).upper()
            )
        )
    )
    nat_rows = df.filter(pl.col("_lvl") == "national")
    parts = []
    for rows, level, code in ((state_rows, "state", state), (nat_rows, "national", "US")):
        parts.append(
            rows.filter(_drg("DRG_Cd").is_in(drgs)).select(
                pl.lit("MS-DRG").alias("code_type"),
                _drg("DRG_Cd").alias("code"),
                pl.lit(f"ipps_{level}").alias("benchmark_source"),
                pl.lit(level).alias("geo_level"),
                pl.lit(code).alias("geo_code"),
                pl.lit("avg_total_payment").alias("measure"),
                pl.col("Avg_Tot_Pymt_Amt").cast(pl.Float64, strict=False).alias("amount_usd"),
                pl.col("Tot_Dschrgs").cast(pl.Int64, strict=False).alias("discharges"),
                pl.lit(None, pl.Utf8).alias("status_indicator"),
                pl.lit(None, pl.Utf8).alias("apc"),
                pl.lit(vintage).alias("vintage"),
            )
        )
    return pl.concat(parts).cast(BENCHMARK_SCHEMA).sort(["geo_level", "code"])  # type: ignore[arg-type]


STATE_NAMES = {"CA": "California"}

# ---------------------------------------------------------------- cms.gov discovery

QUARTER_MONTHS = {1: "january", 2: "april", 3: "july", 4: "october"}
ADDENDA_INDEX = (
    "https://www.cms.gov/medicare/payment/prospective-payment-systems/"
    "hospital-outpatient-pps/quarterly-addenda-updates"
)
CLFS_INDEX = (
    "https://www.cms.gov/medicare/payment/fee-schedules/clinical-laboratory-fee-schedule-clfs/files"
)


def quarter_of(month: str) -> tuple[int, int]:
    y, m = (int(x) for x in month.split("-"))
    return y, (m - 1) // 3 + 1


def quarters_back(month: str, n: int = 4) -> list[tuple[int, int]]:
    """The audit month's quarter and the n-1 before it, newest first."""
    y, q = quarter_of(month)
    out = []
    for _ in range(n):
        out.append((y, q))
        y, q = (y, q - 1) if q > 1 else (y - 1, 4)
    return out


def addendum_b_page_paths(html: str) -> dict[tuple[int, int], str]:
    """Map (year, quarter) -> page path from the quarterly addenda index page."""
    out: dict[tuple[int, int], str] = {}
    pat = r'href="([^"]*quarterly-addenda-updates/(january|april|july|october)-(\d{4})-addendum-b)"'
    for path, mon, year in re.findall(pat, html):
        q = {v: k for k, v in QUARTER_MONTHS.items()}[mon]
        out[(int(year), q)] = path
    return out


def clfs_page_paths(html: str) -> dict[tuple[int, int], str]:
    out: dict[tuple[int, int], str] = {}
    for path, yy, q in re.findall(r'href="([^"]*/files/(\d\d)clabq(\d))"', html):
        out[(2000 + int(yy), int(q))] = path
    return out


def license_links(html: str) -> list[str]:
    """AMA license-gated links on a cms.gov page (``/apps/ama/license.asp?file=...``)."""
    pat = r"""href=["']([^"']*(?:/apps/ama/license\.asp|/license/ama)\?file=[^"']+)["']"""
    return sorted({unescape(u).strip() for u in re.findall(pat, html)})


@dataclass(frozen=True)
class AcceptForm:
    action: str
    params: dict[str, str]

    def url(self, base: str) -> str:
        return urljoin(base, self.action) + "?" + urlencode(self.params)


def accept_form(html: str) -> AcceptForm:
    """Find the license page's Accept form: its action and its fields (agree=yes, next)."""
    for m in re.finditer(r"<form\b([^>]*)>(.*?)</form>", html, re.S | re.I):
        attrs, body = m.group(1), m.group(2)
        if not re.search(r'name="agree"', body):
            continue
        action = re.search(r'action="([^"]+)"', attrs)
        if not action:
            continue
        params: dict[str, str] = {}
        for inp in re.finditer(r"<input\b([^>]*)>", body, re.I):
            a = inp.group(1)
            name = re.search(r'name="([^"]+)"', a)
            value = re.search(r'value="([^"]*)"', a)
            if name:
                params[name.group(1)] = value.group(1) if value else ""
        return AcceptForm(unescape(action.group(1)), params)
    raise ValueError("no AMA license Accept form found on the page")


# -------------------------------------------------------------- Addendum B / CLFS files


def _zip_member(raw: bytes, pattern: str) -> tuple[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = [n for n in z.namelist() if re.search(pattern, n, re.I)]
        if not names:
            raise ValueError(f"no member matching {pattern!r} in zip: {z.namelist()}")
        name = sorted(names)[0]
        return name, z.read(name)


def _money(s: str | None) -> float | None:
    if s is None:
        return None
    t = s.replace("$", "").replace(",", "").replace('"', "").strip()
    if not t or t == ".":
        return None
    try:
        return float(t)
    except ValueError:
        return None


def parse_addendum_b(raw_zip: bytes, codes: list[str], vintage: str) -> pl.DataFrame:
    """Addendum B tab-delimited text member (cp1252). Header row starts 'HCPCS Code'."""
    _, data = _zip_member(raw_zip, r"\.txt$")
    text = data.decode("cp1252")
    lines = text.splitlines()
    start = next(
        (i for i, ln in enumerate(lines) if ln.split("\t", 1)[0].strip() == "HCPCS Code"), None
    )
    if start is None:
        raise ValueError("Addendum B: header row 'HCPCS Code' not found")
    reader = csv.reader(io.StringIO("\n".join(lines[start:])), delimiter="\t")
    header = [h.strip() for h in next(reader)]
    need = ["HCPCS Code", "SI", "APC", "Payment Rate"]
    missing = [c for c in need if c not in header]
    if missing:
        raise ValueError(f"Addendum B missing columns {missing}: {header}")
    ix = {h: i for i, h in enumerate(header)}
    want = set(codes)
    rows = []
    for r in reader:
        if not r or r[0].strip() not in want:
            continue
        code = r[0].strip()
        rows.append(
            {
                "code_type": "CPT",
                "code": code,
                "benchmark_source": "opps_addendum_b",
                "geo_level": "national",
                "geo_code": "US",
                "measure": "opps_national_unadjusted_payment_rate",
                "amount_usd": _money(r[ix["Payment Rate"]]),
                "discharges": None,
                "status_indicator": r[ix["SI"]].strip() or None,
                "apc": r[ix["APC"]].strip() or None,
                "vintage": vintage,
            }
        )
    return pl.DataFrame(rows, schema=BENCHMARK_SCHEMA).sort("code")


def parse_clfs(raw_zip: bytes, codes: list[str], vintage: str) -> pl.DataFrame:
    """CLFS public use file, CSV member. Header row starts 'YEAR,HCPCS,MOD'."""
    _, data = _zip_member(raw_zip, r"\.csv$")
    text = data.decode("cp1252")
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("YEAR,HCPCS,MOD")), None)
    if start is None:
        raise ValueError("CLFS: header row 'YEAR,HCPCS,MOD' not found")
    reader = csv.DictReader(io.StringIO("\n".join(lines[start:])))
    want = set(codes)
    rows = []
    for r in reader:
        code = (r.get("HCPCS") or "").strip()
        if code not in want or (r.get("MOD") or "").strip():
            continue  # unmodified rows only (QW = CLIA-waived variant, same rate)
        rows.append(
            {
                "code_type": "CPT",
                "code": code,
                "benchmark_source": "clfs",
                "geo_level": "national",
                "geo_code": "US",
                "measure": "clfs_national_rate",
                "amount_usd": _money(r.get("RATE")),
                "discharges": None,
                "status_indicator": (r.get("INDICATOR") or "").strip() or None,
                "apc": None,
                "vintage": vintage,
            }
        )
    return pl.DataFrame(rows, schema=BENCHMARK_SCHEMA).sort("code")
