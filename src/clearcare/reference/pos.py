"""CMS Provider of Services (POS) "Hospital & other" extract -> the hospital universe.

Columns and code values are from the POS record layout (P.QWB.POSQ.OTHER.LAYOUT.MAR23.pdf,
linked from the catalog entry): PRVDR_CTGRY_CD 01 = Hospital; PRVDR_CTGRY_SBTYP_CD 01 =
short term, 11 = critical access; PGM_TRMNTN_CD 00 = active provider; GNRL_CNTL_TYPE_CD =
type of control (01 church ... 10 tribal).
"""

from __future__ import annotations

from pathlib import Path

import polars as pl

from clearcare.config import HospitalUniverse
from clearcare.normalize.text import address_key, zip5

REQUIRED = [
    "PRVDR_NUM",
    "FAC_NAME",
    "ST_ADR",
    "CITY_NAME",
    "ZIP_CD",
    "STATE_CD",
    "PRVDR_CTGRY_CD",
    "PRVDR_CTGRY_SBTYP_CD",
    "PGM_TRMNTN_CD",
    "GNRL_CNTL_TYPE_CD",
    "BED_CNT",
    "CRTFD_BED_CNT",
    "PHNE_NUM",
    "FIPS_CNTY_CD",
    "CBSA_URBN_RRL_IND",
]

CONTROL_LABELS = {
    "01": "church",
    "02": "private_nonprofit",
    "03": "other",
    "04": "for_profit",
    "05": "federal",
    "06": "state",
    "07": "local",
    "08": "hospital_district",
    "09": "physician_owned",
    "10": "tribal",
}


def read_pos(path: Path) -> pl.DataFrame:
    """All rows, all columns as strings (codes keep their leading zeros)."""
    df = pl.read_csv(path, encoding="utf8-lossy", infer_schema=False)
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"POS file is missing expected columns {missing}")
    return df


def _code(col: str, width: int = 2) -> pl.Expr:
    """POS codes are sometimes written without the leading zero (1 vs 01)."""
    return pl.col(col).str.strip_chars().str.zfill(width)


def filter_universe(df: pl.DataFrame, state: str, u: HospitalUniverse) -> pl.DataFrame:
    sub = df.filter(
        (pl.col("STATE_CD").str.strip_chars() == state)
        & (_code("PRVDR_CTGRY_CD") == u.pos_category_code)
        & (_code("PRVDR_CTGRY_SBTYP_CD").is_in(list(u.pos_subtype_codes)))
        & (_code("PGM_TRMNTN_CD") == u.pos_active_termination_code)
    )
    out = sub.select(
        pl.col("PRVDR_NUM").str.strip_chars().alias("ccn"),
        pl.col("FAC_NAME").str.strip_chars().alias("hospital_name"),
        pl.col("ST_ADR").str.strip_chars().alias("address"),
        pl.col("CITY_NAME").str.strip_chars().alias("city"),
        pl.col("STATE_CD").str.strip_chars().alias("state"),
        pl.col("ZIP_CD").map_elements(zip5, return_dtype=pl.Utf8).alias("zip5"),
        pl.col("PHNE_NUM").str.strip_chars().alias("phone"),
        _code("PRVDR_CTGRY_SBTYP_CD").alias("pos_subtype_code"),
        _code("PRVDR_CTGRY_SBTYP_CD")
        .replace_strict(u.pos_subtype_codes, default=None)
        .alias("hospital_type"),
        _code("GNRL_CNTL_TYPE_CD").alias("control_type_code"),
        _code("GNRL_CNTL_TYPE_CD")
        .replace_strict(CONTROL_LABELS, default=None)
        .alias("control_type"),
        pl.col("BED_CNT").cast(pl.Int64, strict=False).alias("bed_count"),
        pl.col("CRTFD_BED_CNT").cast(pl.Int64, strict=False).alias("certified_bed_count"),
        pl.col("FIPS_CNTY_CD").str.strip_chars().alias("county_fips"),
        pl.col("CBSA_URBN_RRL_IND").str.strip_chars().alias("cbsa_urban_rural"),
    ).with_columns(
        pl.col("address").map_elements(address_key, return_dtype=pl.Utf8).alias("address_key")
    )
    return out.sort("ccn")


def duplicate_ccns(universe: pl.DataFrame) -> pl.DataFrame:
    return universe.group_by("ccn").len().filter(pl.col("len") > 1).sort("ccn")
