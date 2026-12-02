"""data.cms.gov "Hospital Enrollments": Medicare (PECOS) enrollment records with CCN + NPI.

Column names verified against Hospital_Enrollments_2026.11.12.csv. Each row is one
enrollment; ``MULTIPLE NPI FLAG = Y`` means the enrollment has more NPIs than the one shown
(finding F-002).
"""

from __future__ import annotations

from pathlib import Path

import polars as pl

from clearcare.normalize.text import address_key, zip5

REQUIRED = [
    "ENROLLMENT ID",
    "ENROLLMENT STATE",
    "NPI",
    "MULTIPLE NPI FLAG",
    "CCN",
    "ORGANIZATION NAME",
    "DOING BUSINESS AS NAME",
    "ADDRESS LINE 1",
    "CITY",
    "STATE",
    "ZIP CODE",
    "PROPRIETARY NONPROFIT",
    "INCORPORATION STATE",
    "CAH OR HOSPITAL CCN",
]


def read_enrollments(path: Path, state: str) -> pl.DataFrame:
    df = pl.read_csv(path, encoding="utf8-lossy", infer_schema=False)
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"Hospital Enrollments file is missing expected columns {missing}")
    df = df.filter(
        (pl.col("STATE").str.strip_chars() == state)
        | (pl.col("ENROLLMENT STATE").str.strip_chars() == state)
    )
    return (
        df.select(
            pl.col("ENROLLMENT ID").str.strip_chars().alias("enrollment_id"),
            pl.col("CCN").str.strip_chars().str.zfill(6).alias("ccn"),
            pl.col("NPI").str.strip_chars().alias("npi"),
            (pl.col("MULTIPLE NPI FLAG").str.strip_chars() == "Y").alias("multiple_npi_flag"),
            pl.col("ORGANIZATION NAME").str.strip_chars().alias("organization_name"),
            pl.col("DOING BUSINESS AS NAME").str.strip_chars().alias("dba_name"),
            pl.col("ADDRESS LINE 1").str.strip_chars().alias("address"),
            pl.col("CITY").str.strip_chars().alias("city"),
            pl.col("STATE").str.strip_chars().alias("state"),
            pl.col("ZIP CODE").map_elements(zip5, return_dtype=pl.Utf8).alias("zip5"),
            pl.col("PROPRIETARY NONPROFIT").str.strip_chars().alias("proprietary_nonprofit"),
            pl.col("INCORPORATION STATE").str.strip_chars().alias("incorporation_state"),
            pl.col("CAH OR HOSPITAL CCN").str.strip_chars().alias("cah_or_hospital_ccn"),
        )
        .with_columns(
            pl.col("address").map_elements(address_key, return_dtype=pl.Utf8).alias("address_key")
        )
        .sort(["ccn", "npi", "enrollment_id"])
    )
