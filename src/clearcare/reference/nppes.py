"""NPPES monthly Data Dissemination file (V.2) -> CA hospital organization NPIs.

The zip (≈1.1 GB) holds ``npidata_pfile_<range>.csv`` (≈12 GB, 330 columns) plus
``othername_pfile``, ``pl_pfile`` (secondary practice locations) and ``endpoint_pfile``.
Column names below were read from the November 2026 ``*_fileheader.csv`` members.

We stream the main member out of the zip (never extracting it) and keep rows that are:
entity type 2 (organization), with a practice location in the configured state, and at
least one taxonomy starting with a configured prefix (28* hospitals, 27* hospital units).
A cheap byte-level test rejects individual (type 1) rows before CSV parsing.

Notes recorded as findings: the public file's EIN column is ``<UNAVAIL>`` for every
organization (F-007), so NPPES gives no TINs.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import IO, Any, cast
from urllib.parse import urlsplit

import polars as pl

from clearcare.normalize.text import address_key, zip5

MAIN = "npidata_pfile_"
OTHERNAME = "othername_pfile_"
LOCATION = "pl_pfile_"
ENDPOINT = "endpoint_pfile_"

C_NPI = "NPI"
C_ENTITY = "Entity Type Code"
C_REPLACEMENT = "Replacement NPI"
C_EIN = "Employer Identification Number (EIN)"
C_LBN = "Provider Organization Name (Legal Business Name)"
C_OTHER_ORG = "Provider Other Organization Name"
C_OTHER_ORG_TYPE = "Provider Other Organization Name Type Code"
C_ADDR1 = "Provider First Line Business Practice Location Address"
C_ADDR2 = "Provider Second Line Business Practice Location Address"
C_CITY = "Provider Business Practice Location Address City Name"
C_STATE = "Provider Business Practice Location Address State Name"
C_ZIP = "Provider Business Practice Location Address Postal Code"
C_PHONE = "Provider Business Practice Location Address Telephone Number"
C_ENUM = "Provider Enumeration Date"
C_UPDATED = "Last Update Date"
C_DEACT_REASON = "NPI Deactivation Reason Code"
C_DEACT = "NPI Deactivation Date"
C_REACT = "NPI Reactivation Date"
C_SUBPART = "Is Organization Subpart"
C_PARENT_LBN = "Parent Organization LBN"
C_PARENT_TIN = "Parent Organization TIN"
N_TAXONOMY = 15
N_OTHER_ID = 50
# Other Provider Identifier Type Code 06 = "MEDICARE OSCAR/CERTIFICATION" (NPPES code values
# PDF). The OSCAR/certification number is the CCN.
OSCAR_TYPE_CODE = "06"

ORG_SCHEMA: dict[str, Any] = {
    **{
        k: pl.Utf8
        for k in (
            "npi replacement_npi ein_raw legal_name other_org_name other_org_name_type address "
            "address2 city state zip5 phone enumeration_date last_update_date "
            "deactivation_reason deactivation_date reactivation_date is_subpart "
            "parent_legal_name parent_tin_raw primary_taxonomy"
        ).split()
    },
    "taxonomies": pl.List(pl.Utf8),
    "oscar_ids": pl.List(pl.Utf8),
}

_ORG_PREFIX = re.compile(rb'^"\d{10}","2"')


def _member(z: zipfile.ZipFile, prefix: str) -> str:
    names = [
        n
        for n in z.namelist()
        if n.startswith(prefix) and n.endswith(".csv") and "fileheader" not in n
    ]
    if len(names) != 1:
        raise ValueError(f"expected one {prefix}*.csv in the NPPES zip, found {names}")
    return names[0]


def iter_records(fh: IO[bytes]) -> Iterator[bytes]:
    """Yield CSV records as raw bytes, joining physical lines inside quoted fields."""
    pending = b""
    for line in fh:
        rec = pending + line if pending else line
        if rec.count(b'"') % 2:
            pending = rec
            continue
        pending = b""
        yield rec
    if pending:
        yield pending


def _parse(rec: bytes) -> list[str]:
    return next(csv.reader([rec.decode("utf-8", errors="replace")]))


def _domain(endpoint: str) -> str | None:
    e = endpoint.strip()
    if not e:
        return None
    if "@" in e and "://" not in e:
        return e.rsplit("@", 1)[1].lower().strip(" .>") or None
    host = urlsplit(e if "://" in e else f"https://{e}").hostname
    return host.lower() if host else None


def parse_main(
    fh: IO[bytes], state: str, taxonomy_prefixes: Iterable[str]
) -> tuple[pl.DataFrame, dict[str, Any]]:
    prefixes = tuple(taxonomy_prefixes)
    records = iter_records(fh)
    header = _parse(next(records))
    ix = {name: i for i, name in enumerate(header)}
    tax_ix = [ix[f"Healthcare Provider Taxonomy Code_{k}"] for k in range(1, N_TAXONOMY + 1)]
    sw_ix = [
        ix[f"Healthcare Provider Primary Taxonomy Switch_{k}"] for k in range(1, N_TAXONOMY + 1)
    ]
    oid_ix = [
        (
            ix[f"Other Provider Identifier_{k}"],
            ix[f"Other Provider Identifier Type Code_{k}"],
        )
        for k in range(1, N_OTHER_ID + 1)
    ]
    i_state, i_entity = ix[C_STATE], ix[C_ENTITY]
    stats: dict[str, Any] = {"records": 0, "organizations": 0, "in_state": 0, "kept": 0}
    rows: list[dict[str, Any]] = []
    for rec in records:
        stats["records"] += 1
        # Fast reject of individuals; fall back to a real parse if the line looks unusual.
        if not _ORG_PREFIX.match(rec) and rec[:1] == b'"' and rec[12:15] == b',"1':
            continue
        row = _parse(rec)
        if len(row) < len(header) or row[i_entity] != "2":
            continue
        stats["organizations"] += 1
        if row[i_state].strip().upper() != state:
            continue
        stats["in_state"] += 1
        taxonomies = [row[i].strip() for i in tax_ix if row[i].strip()]
        if not any(t.startswith(prefixes) for t in taxonomies):
            continue
        stats["kept"] += 1
        primary = next(
            (row[t].strip() for t, s in zip(tax_ix, sw_ix, strict=True) if row[s] == "Y"), None
        )
        oscar = sorted(
            {row[v].strip() for v, t in oid_ix if row[t].strip() == OSCAR_TYPE_CODE and row[v]}
        )
        rows.append(
            {
                "npi": row[ix[C_NPI]],
                "replacement_npi": row[ix[C_REPLACEMENT]] or None,
                "ein_raw": row[ix[C_EIN]] or None,
                "legal_name": row[ix[C_LBN]] or None,
                "other_org_name": row[ix[C_OTHER_ORG]] or None,
                "other_org_name_type": row[ix[C_OTHER_ORG_TYPE]] or None,
                "address": row[ix[C_ADDR1]] or None,
                "address2": row[ix[C_ADDR2]] or None,
                "city": row[ix[C_CITY]] or None,
                "state": row[i_state] or None,
                "zip5": zip5(row[ix[C_ZIP]]) or None,
                "phone": row[ix[C_PHONE]] or None,
                "enumeration_date": row[ix[C_ENUM]] or None,
                "last_update_date": row[ix[C_UPDATED]] or None,
                "deactivation_reason": row[ix[C_DEACT_REASON]] or None,
                "deactivation_date": row[ix[C_DEACT]] or None,
                "reactivation_date": row[ix[C_REACT]] or None,
                "is_subpart": row[ix[C_SUBPART]] or None,
                "parent_legal_name": row[ix[C_PARENT_LBN]] or None,
                "parent_tin_raw": row[ix[C_PARENT_TIN]] or None,
                "primary_taxonomy": primary,
                "taxonomies": taxonomies,
                "oscar_ids": oscar,
            }
        )
    df = pl.DataFrame(rows, schema=ORG_SCHEMA)
    df = df.with_columns(
        pl.col("address").map_elements(address_key, return_dtype=pl.Utf8).alias("address_key"),
        (
            pl.col("deactivation_date").is_null()
            | (
                pl.col("reactivation_date").is_not_null()
                & (
                    pl.col("reactivation_date").str.to_date("%m/%d/%Y", strict=False)
                    >= pl.col("deactivation_date").str.to_date("%m/%d/%Y", strict=False)
                )
            )
        ).alias("is_active"),
    ).sort("npi")
    return df, stats


def _parse_side(fh: IO[bytes], keep: set[str]) -> tuple[list[str], list[list[str]]]:
    records = iter_records(fh)
    header = _parse(next(records))
    out: list[list[str]] = []
    for rec in records:
        # NPI is the first quoted field; skip parsing rows we will not keep.
        if rec[1:11].decode("ascii", errors="replace") not in keep:
            continue
        out.append(_parse(rec))
    return header, out


def parse_othernames(fh: IO[bytes], keep: set[str]) -> pl.DataFrame:
    header, rows = _parse_side(fh, keep)
    ix = {n: i for i, n in enumerate(header)}
    return pl.DataFrame(
        {
            "npi": [r[ix["NPI"]] for r in rows],
            "other_org_name": [r[ix["Provider Other Organization Name"]] for r in rows],
            "other_org_name_type": [
                r[ix["Provider Other Organization Name Type Code"]] for r in rows
            ],
        },
        schema={"npi": pl.Utf8, "other_org_name": pl.Utf8, "other_org_name_type": pl.Utf8},
    ).sort(["npi", "other_org_name"])


def parse_locations(fh: IO[bytes], keep: set[str]) -> pl.DataFrame:
    header, rows = _parse_side(fh, keep)

    # Header spellings are irregular ("Address-  Address Line 2"); match by suffix.
    def col(suffix: str) -> int:
        hits = [i for i, n in enumerate(header) if n.replace(" ", "").endswith(suffix)]
        if not hits:
            raise ValueError(f"pl_pfile has no column ending {suffix!r}: {header}")
        return hits[0]

    i_a1, i_city, i_state, i_zip = (
        col("AddressLine1"),
        col("CityName"),
        col("StateName"),
        col("PostalCode"),
    )
    df = pl.DataFrame(
        {
            "npi": [r[0] for r in rows],
            "address": [r[i_a1] for r in rows],
            "city": [r[i_city] for r in rows],
            "state": [r[i_state] for r in rows],
            "zip5": [zip5(r[i_zip]) for r in rows],
        },
        schema={k: pl.Utf8 for k in ("npi", "address", "city", "state", "zip5")},
    )
    return df.with_columns(
        pl.col("address").map_elements(address_key, return_dtype=pl.Utf8).alias("address_key")
    ).sort(["npi", "address", "zip5"])


def parse_endpoints(fh: IO[bytes], keep: set[str]) -> pl.DataFrame:
    header, rows = _parse_side(fh, keep)
    ix = {n: i for i, n in enumerate(header)}
    cols = {
        "npi": "NPI",
        "endpoint_type": "Endpoint Type",
        "endpoint": "Endpoint",
        "affiliation": "Affiliation",
        "affiliation_legal_name": "Affiliation Legal Business Name",
        "use_code": "Use Code",
        "content_type": "Content Type",
    }
    data = {k: [r[ix[v]] for r in rows] for k, v in cols.items()}
    df = pl.DataFrame(data, schema={k: pl.Utf8 for k in cols})
    return df.with_columns(
        pl.col("endpoint").map_elements(_domain, return_dtype=pl.Utf8).alias("endpoint_domain")
    ).sort(["npi", "endpoint_type", "endpoint"])


def parse_nppes_zip(
    path: Path, state: str, taxonomy_prefixes: Iterable[str]
) -> tuple[dict[str, pl.DataFrame], dict[str, Any]]:
    with zipfile.ZipFile(path) as z:
        main_name = _member(z, MAIN)
        with z.open(main_name) as fh:
            orgs, stats = parse_main(
                io.BufferedReader(cast(Any, fh), 1 << 20), state, taxonomy_prefixes
            )
        keep = set(orgs["npi"].to_list()) if orgs.height else set()
        out = {"nppes_org": orgs}
        for key, prefix, fn in (
            ("nppes_othername", OTHERNAME, parse_othernames),
            ("nppes_location", LOCATION, parse_locations),
            ("nppes_endpoint", ENDPOINT, parse_endpoints),
        ):
            with z.open(_member(z, prefix)) as fh:
                out[key] = fn(io.BufferedReader(cast(Any, fh), 1 << 20), keep)
        stats["members"] = {
            "main": main_name,
            **{k: _member(z, p) for k, p in (("othername", OTHERNAME), ("pl", LOCATION))},
            "endpoint": _member(z, ENDPOINT),
        }
    return out, stats
