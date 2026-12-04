"""M4: normalize, match and score with dbt (D-023).

The Python side only prepares inputs dbt cannot read from YAML (the panel, the selected
networks and how many of their files were read), runs `dbt build`, rewrites each mart in a
stable row order (determinism) and writes reports/scorecard.md.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import polars as pl

from clearcare.config import METRICS, REPO_ROOT, Config
from clearcare.hospitals.payers import ProductClassifier, load_payer_rules
from clearcare.provenance import PARSER_VERSIONS, write_parquet
from clearcare.runctx import RunContext
from clearcare.tic.stage import HOSPITAL_GROUP_SCHEMA

DBT_DIR = REPO_ROOT / "dbt"
TRANSFORM = "transform.dbt"

# Columns stg_tic_rates reads; used for an empty table when no TiC side exists yet.
TIC_RATES_SCHEMA = {
    "ccn": pl.Utf8,
    "insurer_id": pl.Utf8,
    "network_id": pl.Utf8,
    "product": pl.Utf8,
    "panel_code_type": pl.Utf8,
    "panel_code": pl.Utf8,
    "billing_class": pl.Utf8,
    "setting": pl.Utf8,
    "negotiated_type": pl.Utf8,
    "match_basis": pl.Utf8,
    "billing_code_modifier": pl.Utf8,
    "service_code": pl.Utf8,
    "provider_group_id": pl.Int64,
    "tin_value": pl.Utf8,
    "negotiated_rate": pl.Float64,
    "file_url": pl.Utf8,
    "source_sha256": pl.Utf8,
}

MART_KEYS = {
    "mart_key_comparison": ["ccn", "network_id", "code_type", "code", "rate_class"],
    "mart_pair_scores": ["ccn", "network_id"],
}


def dbt_vars(cfg: Config, month: str, data_dir: Path) -> dict[str, Any]:
    """Every threshold dbt uses, from config/scoring.yaml (nothing hard-coded in SQL)."""
    b = cfg.scoring.bands
    v: dict[str, Any] = {
        "month": month,
        "data_dir": str(data_dir),
        "exact_abs_usd": b.concordance.exact_abs_usd,
        "near_lo": b.concordance.near_ratio[0],
        "near_hi": b.concordance.near_ratio[1],
        "div_lo": b.concordance.divergent_outside[0],
        "div_hi": b.concordance.divergent_outside[1],
        "plaus_lo": b.plausibility_pct_of_medicare.low,
        "plaus_hi": b.plausibility_pct_of_medicare.high,
        # 0 tolerance would divide by zero; a hundredth of a cent is "the same rate"
        "distinct_tol": max(b.conflicts.distinct_rate_tolerance_usd, 1e-4),
    }
    for m in METRICS:
        v[f"w_{m}"] = cfg.scoring.weights[m]
    return v


def panel_frame(cfg: Config) -> pl.DataFrame:
    return pl.DataFrame(
        [
            {"code_type": c.code_type, "code": c.code, "group": c.group, "benchmark": c.benchmark}
            for c in cfg.panel.codes
        ],
        schema={"code_type": pl.Utf8, "code": pl.Utf8, "group": pl.Utf8, "benchmark": pl.Utf8},
    )


def networks_frame(cfg: Config, tic_avail: pl.DataFrame | None) -> pl.DataFrame:
    """Selected networks; the first network listed for an insurer is its primary one (D-023).

    files_ok counts parts read completely with status ok; a network is scored for insurer
    availability only when every part was.
    """
    ok: dict[str, tuple[int, int]] = {}
    if tic_avail is not None and tic_avail.height:
        agg = tic_avail.group_by("network_id").agg(
            pl.len().alias("total"),
            ((pl.col("status") == "ok") & pl.col("complete").fill_null(False)).sum().alias("ok"),
        )
        ok = {r["network_id"]: (int(r["ok"]), int(r["total"])) for r in agg.iter_rows(named=True)}
    rows = []
    for ins in cfg.insurers.insurers:
        for i, net in enumerate(ins.networks):
            n_ok, n_total = ok.get(net.id, (0, 0))
            rows.append(
                {
                    "insurer_id": ins.id,
                    "insurer_name": ins.name,
                    "network_id": net.id,
                    "network_label": net.label,
                    "product": net.product,
                    "is_primary": i == 0,
                    "files_ok": n_ok,
                    "files_total": n_total,
                }
            )
    return pl.DataFrame(
        rows,
        schema={
            "insurer_id": pl.Utf8,
            "insurer_name": pl.Utf8,
            "network_id": pl.Utf8,
            "network_label": pl.Utf8,
            "product": pl.Utf8,
            "is_primary": pl.Boolean,
            "files_ok": pl.Int64,
            "files_total": pl.Int64,
        },
    )


def plan_products(rates: pl.DataFrame, classifier: ProductClassifier) -> pl.DataFrame:
    """Product family for every distinct commercial (payer_name, plan_name) of our insurers,
    with how many rows and hospitals use it (evidence for extending the rules)."""
    names = (
        rates.filter(
            pl.col("insurer_id").is_not_null() & (pl.col("line_of_business") == "commercial")
        )
        .group_by("insurer_id", "payer_name", "plan_name")
        .agg(pl.len().alias("n_rows"), pl.col("ccn").n_unique().alias("n_hospitals"))
    )
    pairs = zip(names["payer_name"], names["plan_name"], strict=True)
    fam = [classifier.family(a, b) for a, b in pairs]
    return names.with_columns(
        pl.Series("product_family", fam, dtype=pl.Utf8),
        pl.lit(classifier.version).alias("payer_rules_version"),
    )


class TransformStage:
    def __init__(self, ctx: RunContext) -> None:
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.month = ctx.month
        self.run_dir = ctx.paths.run_dir
        self.marts = ctx.paths.stage("marts")
        self.reports = ctx.paths.stage("reports")

    # ---------------------------------------------------------------------- inputs

    def prepare(self) -> dict[str, Any]:
        need = [
            "reference/dim_hospital.parquet",
            "reference/benchmarks.parquet",
            "hospitals/fct_hospital_rates.parquet",
            "hospitals/hospital_availability.parquet",
        ]
        missing = [p for p in need if not (self.run_dir / p).exists()]
        if missing:
            raise FileNotFoundError(f"transform needs earlier stages first: {missing}")
        tic_rates = self.run_dir / "tic/fct_tic_rates.parquet"
        tic_avail_p = self.run_dir / "tic/tic_availability.parquet"
        tic_present = tic_rates.exists()
        if not tic_present:
            write_parquet(pl.DataFrame(schema=TIC_RATES_SCHEMA), tic_rates)
        groups = self.run_dir / "tic/tic_hospital_groups.parquet"
        if not groups.exists():
            write_parquet(pl.DataFrame(schema=HOSPITAL_GROUP_SCHEMA), groups)
        tic_avail = pl.read_parquet(tic_avail_p) if tic_avail_p.exists() else None
        write_parquet(panel_frame(self.cfg), self.marts / "_panel.parquet", ["code_type", "code"])
        rates = pl.read_parquet(
            self.run_dir / "hospitals/fct_hospital_rates.parquet",
            columns=["ccn", "insurer_id", "line_of_business", "payer_name", "plan_name"],
        )
        pp = plan_products(rates, ProductClassifier(load_payer_rules(self.cfg.config_dir)))
        keys = ["insurer_id", "payer_name", "plan_name"]
        write_parquet(pp, self.marts / "_plan_products.parquet", keys)
        pp.sort(
            ["insurer_id", "n_rows", "payer_name", "plan_name"],
            descending=[False, True, False, False],
            nulls_last=True,
        ).write_csv(self.reports / "plan_products.csv")
        nets = networks_frame(self.cfg, tic_avail)
        write_parquet(nets, self.marts / "_networks.parquet", ["insurer_id", "network_id"])
        fams = dict(pp.group_by("product_family").agg(pl.col("n_rows").sum()).iter_rows())
        return {"tic_side_present": tic_present, "networks": nets.height, "plan_rows": fams}

    # ------------------------------------------------------------------------- dbt

    def run_dbt(self, command: str = "build") -> None:
        from dbt.cli.main import dbtRunner

        data_dir = self.ctx.paths.root.resolve()
        os.environ["CLEARCARE_MONTH"] = self.month
        os.environ["CLEARCARE_DATA_DIR"] = str(data_dir)
        os.environ["CLEARCARE_DUCKDB"] = str(self.ctx.paths.cache / f"dbt_{self.month}.duckdb")
        args = [
            command,
            "--project-dir",
            str(DBT_DIR),
            "--profiles-dir",
            str(DBT_DIR),
            "--target-path",
            str(self.ctx.paths.cache / "dbt_target"),
            "--log-path",
            str(self.ctx.paths.cache / "dbt_logs"),
            "--vars",
            json.dumps(dbt_vars(self.cfg, self.month, data_dir)),
        ]
        res = dbtRunner().invoke(args)
        if not res.success:
            raise RuntimeError(f"dbt {command} failed: {res.exception or 'see dbt output'}")

    def finalize(self) -> dict[str, Any]:
        """Stable row order and a version stamp on every mart, then the scorecard."""
        out: dict[str, Any] = {}
        for name, keys in MART_KEYS.items():
            p = self.marts / f"{name}.parquet"
            df = pl.read_parquet(p).with_columns(
                pl.lit(self.month).alias("run_month"),
                pl.lit(PARSER_VERSIONS[TRANSFORM]).alias("transform_version"),
                pl.lit(self.cfg.scoring.version).alias("scoring_version"),
            )
            write_parquet(df, p, keys)
            out[name] = df.height
        scores = pl.read_parquet(self.marts / "mart_pair_scores.parquet")
        self.reports.joinpath("scorecard.md").write_text(scorecard_md(scores, self.month))
        return out

    def run(self) -> dict[str, Any]:
        prep = self.prepare()
        self.run_dbt("build")
        return {"prepare": prep, "marts": self.finalize()}


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{100 * x:.0f}%"


def scorecard_md(scores: pl.DataFrame, month: str) -> str:
    """Primary-network scorecard summary, per insurer and the lowest-scoring pairs."""
    prim = scores.filter(pl.col("is_primary"))
    lines = [
        f"# Scorecard, {month}",
        "",
        "One row per hospital × insurer primary network. Components are shares in [0, 1];",
        "the composite is the weighted mean of the components that could be computed",
        "(`n_components`). Definitions: docs/decisions.md D-006 and D-023.",
        "",
        "## By insurer (primary network)",
        "",
        "| insurer | network | pairs | scored | hospitals in insurer file | keys in both | "
        "median overlap | median concordance | median composite |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    by = (
        prim.group_by("insurer_id", "network_id")
        .agg(
            pl.len().alias("pairs"),
            pl.col("insurer_lists_hospital").sum().alias("in_file"),
            pl.col("scored").sum().alias("scored"),
            pl.col("keys_both").sum().alias("both"),
            pl.col("overlap").median().alias("ov"),
            pl.col("concordance").median().alias("co"),
            pl.col("composite").median().alias("cmp"),
        )
        .sort("insurer_id")
    )
    for r in by.iter_rows(named=True):
        lines.append(
            f"| {r['insurer_id']} | {r['network_id']} | {r['pairs']} | {r['scored']} | "
            f"{r['in_file']} | {r['both']} | {_pct(r['ov'])} | {_pct(r['co'])} | {_pct(r['cmp'])} |"
        )
    cmp = prim.filter(pl.col("keys_compared") > 0).sort(["composite", "ccn"])
    lines += [
        "",
        "## Pairs with rates on both sides",
        "",
        f"{cmp.height} pairs have at least one dollar rate published by both the hospital and",
        "the insurer for the same code and rate class.",
        "",
        "| ccn | hospital | network | compared | concordant | divergent | composite |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for r in cmp.head(40).iter_rows(named=True):
        lines.append(
            f"| {r['ccn']} | {r['hospital_name']} | {r['network_id']} | {r['keys_compared']} | "
            f"{r['keys_concordant']} | {r['keys_divergent']} | {_pct(r['composite'])} |"
        )
    return "\n".join(lines) + "\n"
