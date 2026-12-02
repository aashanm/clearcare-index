"""`clearcare universe`: dim_hospital + CCN->NPI bridge + QA report.

Outputs:
    data/<month>/reference/xwalk_hospital_npi_links.parquet   one row per ccn × npi × method
    data/<month>/reference/bridge_hospital_npi.parquet        one row per ccn × npi
    data/<month>/reference/dim_hospital.parquet               one row per CCN
    data/<month>/reports/universe_qa.{md,json}
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import polars as pl

from clearcare.crosswalk.hospital_ids import build_links, summarize_links
from clearcare.normalize.text import name_similarity
from clearcare.provenance import PARSER_VERSIONS, PROVENANCE_COLUMNS, Provenance, write_parquet
from clearcare.runctx import RunContext

log = logging.getLogger(__name__)


def _read(dirpath: Path, name: str) -> pl.DataFrame:
    path = dirpath / f"{name}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"{path} is missing; run `clearcare reference` first")
    return pl.read_parquet(path)


def table_provenance(df: pl.DataFrame) -> dict[str, str]:
    if not df.height:
        return {}
    return {k: df[k][0] for k in PROVENANCE_COLUMNS if k in df.columns}


def derived_provenance(sources: list[dict[str, str]], parser_name: str) -> Provenance:
    """Provenance for a table built from several staged inputs.

    source_url lists every input URL; source_sha256 is the SHA-256 of the inputs' SHA-256s
    (sorted), so it changes whenever any input changes.
    """
    srcs = [s for s in sources if s]
    shas = sorted(s["source_sha256"] for s in srcs)
    return Provenance(
        source_url=" ; ".join(sorted({s["source_url"] for s in srcs})),
        fetched_at=max((s["fetched_at"] for s in srcs), default=""),
        source_sha256=hashlib.sha256("\n".join(shas).encode()).hexdigest(),
        parser_name=parser_name,
        parser_version=PARSER_VERSIONS[parser_name],
    )


def _stamp(df: pl.DataFrame, prov: Provenance) -> pl.DataFrame:
    return df.with_columns([pl.lit(v, dtype=pl.Utf8).alias(k) for k, v in prov.as_dict().items()])


def build_universe(ctx: RunContext) -> dict[str, Any]:
    ref = ctx.paths.stage("reference")
    reports = ctx.paths.stage("reports")
    cfg = ctx.cfg
    pos = _read(ref, "pos_universe")
    enr = _read(ref, "enrollments")
    org = _read(ref, "nppes_org")
    other = _read(ref, "nppes_othername")
    locs = _read(ref, "nppes_location")
    bench = _read(ref, "benchmarks")
    prov_cols = list(PROVENANCE_COLUMNS)

    def strip(df: pl.DataFrame) -> pl.DataFrame:
        return df.drop([c for c in prov_cols if c in df.columns])

    acute_prefix = cfg.scope.hospital_universe.general_acute_taxonomy_prefix
    links = build_links(strip(pos), strip(enr), strip(org), strip(other), strip(locs), acute_prefix)
    src = {
        "pos": table_provenance(pos),
        "enrollments": table_provenance(enr),
        "nppes": table_provenance(org),
        "benchmarks": table_provenance(bench),
    }

    # Per-method links carry their own source's provenance.
    links_prov = links.with_columns(
        pl.when(pl.col("method") == "enrollment")
        .then(pl.lit(src["enrollments"].get("source_url")))
        .otherwise(pl.lit(src["nppes"].get("source_url")))
        .alias("source_url"),
        pl.when(pl.col("method") == "enrollment")
        .then(pl.lit(src["enrollments"].get("fetched_at")))
        .otherwise(pl.lit(src["nppes"].get("fetched_at")))
        .alias("fetched_at"),
        pl.when(pl.col("method") == "enrollment")
        .then(pl.lit(src["enrollments"].get("source_sha256")))
        .otherwise(pl.lit(src["nppes"].get("source_sha256")))
        .alias("source_sha256"),
        pl.lit("crosswalk.hospital_ids").alias("parser_name"),
        pl.lit(PARSER_VERSIONS["crosswalk.hospital_ids"]).alias("parser_version"),
    )
    write_parquet(links_prov, ref / "xwalk_hospital_npi_links.parquet", ["ccn", "npi", "method"])

    bridge = summarize_links(links, strip(org))
    xprov = derived_provenance([src["enrollments"], src["nppes"]], "crosswalk.hospital_ids")
    write_parquet(_stamp(bridge, xprov), ref / "bridge_hospital_npi.parquet", ["ccn", "npi"])

    dim = build_dim(strip(pos), bridge, strip(enr), strip(bench))
    dprov = derived_provenance(
        [src["pos"], src["enrollments"], src["nppes"], src["benchmarks"]], "universe.dim_hospital"
    )
    write_parquet(_stamp(dim, dprov), ref / "dim_hospital.parquet", ["ccn"])

    qa = qa_summary(strip(pos), strip(enr), strip(org), links, bridge, dim)
    (reports / "universe_qa.json").write_text(
        json.dumps(qa, indent=2, sort_keys=True, default=str) + "\n"
    )
    (reports / "universe_qa.md").write_text(render_qa(qa, ctx.month, src))
    log.info("dim_hospital: %d hospitals", dim.height)
    return qa


def build_dim(
    pos: pl.DataFrame, bridge: pl.DataFrame, enr: pl.DataFrame, bench: pl.DataFrame
) -> pl.DataFrame:
    rank = {"high": 3, "medium": 2, "low": 1}
    b = bridge.with_columns(
        pl.col("confidence").replace_strict(rank, return_dtype=pl.Int8).alias("_r")
    )
    agg = b.group_by("ccn").agg(
        pl.col("npi").filter(pl.col("_r") >= 2).sort().alias("npis"),
        pl.col("npi").sort().alias("npis_all"),
        (pl.col("_r") == 3).sum().cast(pl.Int32).alias("n_npi_high"),
        (pl.col("_r") == 2).sum().cast(pl.Int32).alias("n_npi_medium"),
        (pl.col("_r") == 1).sum().cast(pl.Int32).alias("n_npi_low"),
        pl.col("_r").max().alias("_best"),
    )
    enr_npi = (
        enr.filter(pl.col("npi").is_not_null())
        .group_by("ccn")
        .agg(
            pl.col("npi").sort().first().alias("enrollment_npi"),
            pl.col("multiple_npi_flag").any().alias("enrollment_multiple_npi_flag"),
            pl.col("organization_name").sort().first().alias("enrollment_legal_name"),
            pl.col("dba_name").drop_nulls().sort().first().alias("enrollment_dba_name"),
        )
    )
    ipps = (
        bench.filter((pl.col("geo_level") == "ccn") & pl.col("amount_usd").is_not_null())
        .group_by("geo_code")
        .agg(pl.col("code").n_unique().cast(pl.Int32).alias("n_panel_drgs_with_ipps_benchmark"))
        .rename({"geo_code": "ccn"})
    )
    inv = {v: k for k, v in rank.items()}
    dim = (
        pos.join(agg, on="ccn", how="left")
        .join(enr_npi, on="ccn", how="left")
        .join(ipps, on="ccn", how="left")
        .with_columns(
            pl.col("_best")
            .replace_strict(inv, default="none", return_dtype=pl.Utf8)
            .fill_null("none")
            .alias("npi_link_confidence"),
            pl.col("npis").fill_null(pl.lit([], pl.List(pl.Utf8))),
            pl.col("npis_all").fill_null(pl.lit([], pl.List(pl.Utf8))),
            pl.col("n_npi_high").fill_null(0),
            pl.col("n_npi_medium").fill_null(0),
            pl.col("n_npi_low").fill_null(0),
            pl.col("n_panel_drgs_with_ipps_benchmark").fill_null(0),
            # TINs: none from M1 sources (NPPES withholds EINs, F-007). Filled in M2/M3.
            pl.lit([], pl.List(pl.Utf8)).alias("tins"),
            pl.lit(None, pl.Utf8).alias("tin_source"),
        )
        .drop("_best", "address_key")
    )
    return dim.sort("ccn")


def qa_summary(
    pos: pl.DataFrame,
    enr: pl.DataFrame,
    org: pl.DataFrame,
    links: pl.DataFrame,
    bridge: pl.DataFrame,
    dim: pl.DataFrame,
) -> dict[str, Any]:
    ccns = set(pos["ccn"].to_list())
    enr_u = enr.filter(pl.col("ccn").is_in(list(ccns)))
    no_enr = sorted(ccns - set(enr_u["ccn"].to_list()))
    dup_ccn = pos.group_by("ccn").len().filter(pl.col("len") > 1)["ccn"].to_list()

    # NPIs linked (medium+) to more than one CCN
    strong = bridge.filter(pl.col("confidence").is_in(["high", "medium"]))
    multi = (
        strong.group_by("npi")
        .agg(pl.col("ccn").sort().alias("ccns"), pl.col("npi_legal_name").first())
        .filter(pl.col("ccns").list.len() > 1)
        .sort("npi")
    )
    enr_npis = set(enr_u["npi"].drop_nulls().to_list())
    org_npis = set(org["npi"].to_list()) if org.height else set()
    enr_not_in_nppes = sorted(enr_npis - org_npis)

    # POS vs enrollment disagreements (per CCN, best over that CCN's enrollments)
    pos_rows = {r["ccn"]: r for r in pos.iter_rows(named=True)}
    disagree = []
    for ccn, rows in enr_u.group_by("ccn"):
        p = pos_rows[ccn[0]]
        e_rows = rows.to_dicts()
        sim = max(
            max(
                name_similarity(p["hospital_name"], e["organization_name"]),
                name_similarity(p["hospital_name"], e["dba_name"]),
            )
            for e in e_rows
        )
        same_addr = any(
            e["address_key"] == p["address_key"] and e["zip5"] == p["zip5"] for e in e_rows
        )
        if sim < 0.5 or not same_addr:
            e = e_rows[0]
            disagree.append(
                {
                    "ccn": ccn[0],
                    "pos_name": p["hospital_name"],
                    "enrollment_name": e["organization_name"],
                    "enrollment_dba": e["dba_name"],
                    "name_similarity": round(sim, 2),
                    "pos_address": f"{p['address']}, {p['city']} {p['zip5']}",
                    "enrollment_address": f"{e['address']}, {e['city']} {e['zip5']}",
                    "same_address": same_addr,
                }
            )
    disagree.sort(key=lambda d: d["ccn"])
    inactive = (
        bridge.filter(pl.col("npi_active") == False)  # noqa: E712
        .select("ccn", "npi", "confidence", "npi_legal_name")
        .to_dicts()
    )
    method_counts = dict(links.group_by("method").len().sort("method").iter_rows())
    conf = dict(dim.group_by("npi_link_confidence").len().sort("npi_link_confidence").iter_rows())
    no_link = dim.filter(pl.col("npi_link_confidence") == "none").select(
        "ccn", "hospital_name", "city", "hospital_type"
    )
    return {
        "universe": {
            "hospitals": pos.height,
            "by_type": dict(pos.group_by("hospital_type").len().sort("hospital_type").iter_rows()),
            "duplicate_ccns": dup_ccn,
        },
        "enrollments": {
            "rows_in_state": enr.height,
            "rows_for_universe": enr_u.height,
            "ccns_without_enrollment": no_enr,
            "multiple_npi_flag_rows": int(enr_u["multiple_npi_flag"].sum()),
            "enrollment_npis_not_in_nppes_extract": enr_not_in_nppes,
        },
        "nppes": {"organizations_kept": org.height},
        "links": {
            "by_method": method_counts,
            "ccn_best_confidence": conf,
            "ccns_without_any_npi": no_link.to_dicts(),
            "npis_linked_to_multiple_ccns": multi.to_dicts(),
            "linked_npis_deactivated": inactive,
            "npis_per_ccn_strong": dim["npis"].list.len().describe().to_dicts(),
        },
        "pos_vs_enrollment_disagreements": disagree,
        "ipps": {
            "ccns_with_any_panel_drg_benchmark": int(
                (dim["n_panel_drgs_with_ipps_benchmark"] > 0).sum()
            ),
        },
    }


def _tbl(rows: list[dict[str, Any]], cols: list[str], limit: int = 50) -> str:
    if not rows:
        return "_none_\n"
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows[:limit]:
        out.append("| " + " | ".join(str(r.get(c, "")) for c in cols) + " |")
    if len(rows) > limit:
        out.append(f"\n… {len(rows) - limit} more in universe_qa.json")
    return "\n".join(out) + "\n"


def render_qa(qa: dict[str, Any], month: str, src: dict[str, dict[str, str]]) -> str:
    u, e, lk = qa["universe"], qa["enrollments"], qa["links"]
    lines = [
        f"# Universe QA — {month}",
        "",
        "Generated by `clearcare universe`. Inputs:",
        "",
        *[
            f"* {k}: {v.get('source_url', '?')} (sha256 `{v.get('source_sha256', '?')[:12]}…`)"
            for k, v in src.items()
        ],
        "",
        "## Counts",
        "",
        f"* Hospitals in universe: **{u['hospitals']}** ({u['by_type']})",
        f"* Duplicate CCNs in POS: {u['duplicate_ccns'] or 'none'}",
        f"* Enrollment rows (state): {e['rows_in_state']}; "
        f"for universe CCNs: {e['rows_for_universe']}",
        f"* Enrollment rows with MULTIPLE NPI FLAG = Y: {e['multiple_npi_flag_rows']}",
        "* NPPES organizations kept (28*/27* taxonomy, in state): "
        f"{qa['nppes']['organizations_kept']}",
        f"* Links by method: {lk['by_method']}",
        f"* Best NPI-link confidence per hospital: {lk['ccn_best_confidence']}",
        "* Hospitals with ≥1 panel-DRG IPPS benchmark: "
        f"{qa['ipps']['ccns_with_any_panel_drg_benchmark']}",
        "",
        "## Hospitals without any NPI link",
        "",
        _tbl(lk["ccns_without_any_npi"], ["ccn", "hospital_name", "city", "hospital_type"]),
        "## Universe CCNs without a Hospital Enrollments row",
        "",
        ", ".join(e["ccns_without_enrollment"]) or "_none_",
        "",
        "## Enrollment NPIs not in the NPPES extract",
        "",
        "Enrollment NPIs whose NPPES record is not a CA organization with a 28*/27* taxonomy "
        "(different practice state, different taxonomy, or deactivated).",
        "",
        ", ".join(e["enrollment_npis_not_in_nppes_extract"]) or "_none_",
        "",
        "## NPIs linked (medium or high) to more than one CCN",
        "",
        _tbl(lk["npis_linked_to_multiple_ccns"], ["npi", "npi_legal_name", "ccns"]),
        "## Linked NPIs that are deactivated in NPPES",
        "",
        _tbl(lk["linked_npis_deactivated"], ["ccn", "npi", "confidence", "npi_legal_name"]),
        "## POS vs enrollment disagreements",
        "",
        "Name similarity < 0.5 or no matching street address + ZIP between POS and any "
        "enrollment row for the CCN.",
        "",
        _tbl(
            qa["pos_vs_enrollment_disagreements"],
            [
                "ccn",
                "pos_name",
                "enrollment_name",
                "name_similarity",
                "same_address",
                "pos_address",
                "enrollment_address",
            ],
        ),
    ]
    return "\n".join(lines) + "\n"
