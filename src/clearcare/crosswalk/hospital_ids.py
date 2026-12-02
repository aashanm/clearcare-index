"""CCN -> NPI links, each with a method and a confidence flag (D-014).

Methods (one row per ccn × npi × method):

    enrollment        Hospital Enrollments row with this CCN and NPI           -> high
    nppes_oscar       NPPES "Other Provider Identifier" type 06 (Medicare
                      OSCAR/certification number) equals the CCN               -> medium
    nppes_address     NPPES practice (or secondary) location has the same
                      house number + street + ZIP5 as the POS or enrollment
                      address, and the names share distinctive tokens          -> medium
    nppes_address_only same address, names do not match (often a hospital
                      unit, outpatient department or affiliated entity)        -> low
    nppes_name_city   same city, Dice name similarity >= 0.8 after removing the
                      city's own words, general acute taxonomy, no address
                      match                                                    -> low

The link's confidence is the best of its methods. Nothing here is a TIN: NPPES withholds
EINs (F-007); TINs come from MRF file names (M2) and TiC files (M3).
"""

from __future__ import annotations

import polars as pl

from clearcare.normalize.text import name_similarity, norm_city

CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}
NAME_MATCH = 0.5
NAME_CITY_MATCH = 0.8

LINK_SCHEMA = {
    "ccn": pl.Utf8,
    "npi": pl.Utf8,
    "method": pl.Utf8,
    "confidence": pl.Utf8,
    "name_similarity": pl.Float64,
    "evidence": pl.Utf8,
}


def _names(org: pl.DataFrame, othername: pl.DataFrame) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for npi, legal, other in org.select("npi", "legal_name", "other_org_name").iter_rows():
        out.setdefault(npi, []).extend(n for n in (legal, other) if n)
    if othername.height:
        for npi, other in othername.select("npi", "other_org_name").iter_rows():
            if other:
                out.setdefault(npi, []).append(other)
    return out


def _best_similarity(
    hospital_names: list[str],
    npi_names: list[str],
    ignore: frozenset[str] = frozenset(),
    dice: bool = False,
) -> float:
    return max(
        (
            name_similarity(a, b, ignore, dice=dice)
            for a in hospital_names
            if a
            for b in npi_names
            if b
        ),
        default=0.0,
    )


def build_links(
    universe: pl.DataFrame,
    enrollments: pl.DataFrame,
    org: pl.DataFrame,
    othername: pl.DataFrame,
    locations: pl.DataFrame,
    general_acute_prefix: str = "282N",
) -> pl.DataFrame:
    ccns = set(universe["ccn"].to_list())
    rows: list[dict] = []

    # Hospital-side names and addresses (POS + every enrollment for the CCN).
    h_names: dict[str, list[str]] = {}
    h_addr: dict[str, set[tuple[str, str]]] = {}
    h_city: dict[str, str] = {}
    for ccn, name, akey, z, city in universe.select(
        "ccn", "hospital_name", "address_key", "zip5", "city"
    ).iter_rows():
        h_names.setdefault(ccn, []).append(name)
        if akey and z:
            h_addr.setdefault(ccn, set()).add((akey, z))
        h_city[ccn] = norm_city(city)
    for ccn, org_name, dba, akey, z in enrollments.select(
        "ccn", "organization_name", "dba_name", "address_key", "zip5"
    ).iter_rows():
        if ccn not in ccns:
            continue
        h_names[ccn].extend(n for n in (org_name, dba) if n)
        if akey and z:
            h_addr.setdefault(ccn, set()).add((akey, z))

    # 1. enrollment
    for ccn, npi, eid in enrollments.select("ccn", "npi", "enrollment_id").iter_rows():
        if ccn in ccns and npi:
            rows.append(
                {
                    "ccn": ccn,
                    "npi": npi,
                    "method": "enrollment",
                    "confidence": "high",
                    "name_similarity": None,
                    "evidence": f"enrollment_id={eid}",
                }
            )

    npi_names = _names(org, othername)

    # 2. nppes_oscar
    if org.height:
        for npi, ids in org.select("npi", "oscar_ids").iter_rows():
            for oid in ids or []:
                ccn = oid.strip().zfill(6)
                if ccn in ccns:
                    rows.append(
                        {
                            "ccn": ccn,
                            "npi": npi,
                            "method": "nppes_oscar",
                            "confidence": "medium",
                            "name_similarity": _best_similarity(
                                h_names[ccn], npi_names.get(npi, [])
                            ),
                            "evidence": f"other_provider_identifier type 06 = {oid}",
                        }
                    )

    # 3/4. address matches (primary + secondary practice locations)
    addr_index: dict[tuple[str, str], list[str]] = {}
    for ccn, keys in h_addr.items():
        for k in keys:
            addr_index.setdefault(k, []).append(ccn)
    npi_locs: list[tuple[str, str, str, str]] = []
    if org.height:
        npi_locs += [
            (npi, ak, z, "primary")
            for npi, ak, z in org.select("npi", "address_key", "zip5").iter_rows()
        ]
    if locations.height:
        npi_locs += [
            (npi, ak, z, "secondary")
            for npi, ak, z in locations.select("npi", "address_key", "zip5").iter_rows()
        ]
    addr_linked: set[tuple[str, str]] = set()
    for npi, ak, z, kind in npi_locs:
        if not ak or not z:
            continue
        for ccn in addr_index.get((ak, z), []):
            if (ccn, npi) in addr_linked:
                continue
            addr_linked.add((ccn, npi))
            sim = _best_similarity(h_names[ccn], npi_names.get(npi, []))
            ok = sim >= NAME_MATCH
            rows.append(
                {
                    "ccn": ccn,
                    "npi": npi,
                    "method": "nppes_address" if ok else "nppes_address_only",
                    "confidence": "medium" if ok else "low",
                    "name_similarity": sim,
                    "evidence": f"{kind} location {ak} {z}",
                }
            )

    # 5. name + city, general acute only, where no address link exists
    if org.height:
        acute = org.filter(
            pl.col("taxonomies")
            .list.eval(pl.element().str.starts_with(general_acute_prefix))
            .list.any()
        )
        by_city: dict[str, list[str]] = {}
        for npi, city in acute.select("npi", "city").iter_rows():
            by_city.setdefault(norm_city(city), []).append(npi)
        for ccn in sorted(ccns):
            for npi in by_city.get(h_city.get(ccn, ""), []):
                if (ccn, npi) in addr_linked:
                    continue
                city_tokens = frozenset(h_city.get(ccn, "").split())
                sim = _best_similarity(h_names[ccn], npi_names.get(npi, []), city_tokens, dice=True)
                if sim >= NAME_CITY_MATCH:
                    rows.append(
                        {
                            "ccn": ccn,
                            "npi": npi,
                            "method": "nppes_name_city",
                            "confidence": "low",
                            "name_similarity": sim,
                            "evidence": f"same city {h_city[ccn]}",
                        }
                    )

    links = pl.DataFrame(rows, schema=LINK_SCHEMA)
    return links.unique(["ccn", "npi", "method"], keep="first").sort(["ccn", "npi", "method"])


def summarize_links(links: pl.DataFrame, org: pl.DataFrame) -> pl.DataFrame:
    """One row per ccn × npi: best confidence, all methods, NPPES status."""
    rank = pl.col("confidence").replace_strict(CONFIDENCE_RANK, return_dtype=pl.Int8)
    out = (
        links.with_columns(rank.alias("_rank"))
        .group_by(["ccn", "npi"])
        .agg(
            pl.col("_rank").max().alias("_best"),
            pl.col("method").sort().alias("methods"),
            pl.col("name_similarity").max().alias("name_similarity"),
        )
        .with_columns(
            pl.col("_best")
            .replace_strict({v: k for k, v in CONFIDENCE_RANK.items()}, return_dtype=pl.Utf8)
            .alias("confidence")
        )
        .drop("_best")
    )
    if org.height:
        out = out.join(
            org.select(
                "npi",
                pl.col("legal_name").alias("npi_legal_name"),
                "primary_taxonomy",
                pl.col("is_active").alias("npi_active"),
            ),
            on="npi",
            how="left",
        )
    else:
        out = out.with_columns(
            pl.lit(None, pl.Utf8).alias("npi_legal_name"),
            pl.lit(None, pl.Utf8).alias("primary_taxonomy"),
            pl.lit(None, pl.Boolean).alias("npi_active"),
        )
    return out.with_columns(pl.col("npi_legal_name").is_not_null().alias("in_nppes_extract")).sort(
        ["ccn", "npi"]
    )
