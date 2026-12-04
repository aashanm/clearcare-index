"""Provenance: every derived record carries where it came from.

Each output row has five provenance columns:

    source_url       the URL we requested (redirect chain is in the run's fetch log)
    fetched_at       UTC timestamp of the response (ISO 8601, second precision)
    source_sha256    SHA-256 of the full response body as served (after HTTP
                     content-encoding is removed; a .gz file is hashed compressed)
    parser_name      which parser produced the row
    parser_version   that parser's version; bump it whenever its output can change

Determinism rule: given the same source bytes (same SHA-256) and the same parser version,
a parser must produce byte-identical output. Outputs are sorted on a stable key before
being written, and nothing time-dependent other than ``fetched_at`` enters a row.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import polars as pl

from clearcare.http import FetchRecord

PROVENANCE_COLUMNS = ("source_url", "fetched_at", "source_sha256", "parser_name", "parser_version")

# Registry of parser versions. Bump the version string when a parser's output changes.
PARSER_VERSIONS: dict[str, str] = {
    "reference.catalog": "1.0.0",
    "reference.pos": "1.0.0",
    "reference.enrollments": "1.0.0",
    "reference.nppes": "1.0.0",
    "reference.ipps_benchmark": "1.0.0",
    "reference.opps_benchmark": "1.0.0",
    "reference.clfs_benchmark": "1.0.0",
    "crosswalk.hospital_ids": "1.1.0",
    "universe.dim_hospital": "1.0.0",
    "hospitals.cms_hpt_txt": "1.2.0",
    "hospitals.mrf_csv_tall": "1.0.0",
    "hospitals.mrf_csv_wide": "1.0.0",
    "hospitals.mrf_json": "1.0.0",
    "tic.toc": "1.0.0",
    "tic.in_network": "1.0.0",
    "transform.dbt": "1.0.0",
}


@dataclass(frozen=True)
class Provenance:
    source_url: str
    fetched_at: str
    source_sha256: str
    parser_name: str
    parser_version: str

    @classmethod
    def from_fetch(cls, record: FetchRecord, parser_name: str) -> Provenance:
        if not record.complete or record.sha256 is None:
            raise ValueError(f"fetch of {record.url} is incomplete; cannot stamp provenance")
        return cls(
            source_url=record.url,
            fetched_at=record.fetched_at,
            source_sha256=record.sha256,
            parser_name=parser_name,
            parser_version=PARSER_VERSIONS[parser_name],
        )

    def as_dict(self) -> dict[str, str]:
        return {k: getattr(self, k) for k in PROVENANCE_COLUMNS}


def stamp(df: pl.DataFrame, prov: Provenance) -> pl.DataFrame:
    """Append the provenance columns to every row of `df`."""
    return df.with_columns([pl.lit(v, dtype=pl.Utf8).alias(k) for k, v in prov.as_dict().items()])


def write_parquet(df: pl.DataFrame, path: Path, sort_by: list[str] | None = None) -> Path:
    """Write `df` deterministically: stable row order, fixed compression."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if sort_by:
        df = df.sort(sort_by, nulls_last=True, maintain_order=True)
    df.write_parquet(path, compression="zstd", compression_level=9, statistics=True)
    return path


class FetchLog:
    """Append-only JSON-lines log of every fetch in a run (successes and failures)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, entry: dict) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
