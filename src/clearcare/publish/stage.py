"""M5: build the monthly dataset bundle and the static scorecard site; upload the bundle
to Hugging Face when a token and repo are configured.

Only allow-listed columns are published (D-026): no CPT descriptor text (hospital MRF
`description`, D-009/D-010), no staff contact fields from cms-hpt.txt, no signed URLs.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import polars as pl

from clearcare import __version__
from clearcare.provenance import write_parquet
from clearcare.publish.site import render_site
from clearcare.runctx import RunContext

# (source path under data/<month>/, published name, columns, sort keys)
TABLES: list[tuple[str, str, list[str], list[str]]] = [
    (
        "marts/mart_pair_scores.parquet",
        "hospital_scores",
        [
            "run_month",
            "ccn",
            "hospital_name",
            "city",
            "hospital_type",
            "insurer_id",
            "network_id",
            "product",
            "is_primary",
            "relationship",
            "hospital_lists_insurer",
            "insurer_lists_hospital",
            "scored",
            "hospital_mrf_status",
            "hospital_file_ok",
            "insurer_file_ok",
            "availability",
            "completeness",
            "overlap",
            "concordance",
            "plausibility",
            "conflicts",
            "ghost_rates",
            "composite",
            "n_components",
            "h_codes_dollar",
            "t_codes_dollar",
            "keys_either",
            "keys_both",
            "keys_compared",
            "keys_concordant",
            "keys_divergent",
            "keys_conflict",
            "t_keys_unlisted",
            "transform_version",
            "scoring_version",
        ],
        ["ccn", "network_id"],
    ),
    (
        "marts/mart_key_comparison.parquet",
        "rate_comparison",
        [
            "run_month",
            "ccn",
            "insurer_id",
            "network_id",
            "code_type",
            "code",
            "rate_class",
            "dollar_class",
            "band",
            "ratio",
            "h_value",
            "t_value",
            "h_product_specific",
            "h_median",
            "h_min",
            "h_max",
            "h_n_plans",
            "h_n_conflicting",
            "t_median",
            "t_min",
            "t_max",
            "t_n_provider_groups",
            "t_n_conflicting",
            "t_max_group_hospitals",
            "ratio_of_medians",
            "any_npi_match",
            "transform_version",
        ],
        ["ccn", "network_id", "code_type", "code", "rate_class"],
    ),
    (
        "hospitals/fct_hospital_rates.parquet",
        "hospital_rates",
        [
            "ccn",
            "insurer_id",
            "other_payer_id",
            "line_of_business",
            "payer_name",
            "plan_name",
            "code_type",
            "code",
            "modifiers",
            "setting",
            "rate_type",
            "negotiated_dollar",
            "negotiated_percentage",
            "negotiated_algorithm",
            "estimated_amount",
            "gross_charge",
            "discounted_cash",
            "min_charge",
            "max_charge",
            "methodology",
            "mrf_template_version",
            "mrf_last_updated_on",
            "mrf_row",
            "source_url",
            "fetched_at",
            "source_sha256",
            "parser_name",
            "parser_version",
        ],
        ["ccn", "code_type", "code", "payer_name", "plan_name", "mrf_row"],
    ),
    (
        "tic/fct_tic_rates.parquet",
        "insurer_rates",
        [
            "ccn",
            "insurer_id",
            "network_id",
            "network_label",
            "product",
            "panel_code_type",
            "panel_code",
            "billing_code_type",
            "billing_code",
            "negotiation_arrangement",
            "negotiated_type",
            "negotiated_rate",
            "billing_class",
            "service_code",
            "billing_code_modifier",
            "expiration_date",
            "provider_group_id",
            "match_basis",
            "tin_value",
            "business_name",
            "reporting_entity_name",
            "schema_version",
            "last_updated_on",
            "part",
            "source_url",
            "fetched_at",
            "source_sha256",
            "parser_name",
            "parser_version",
        ],
        ["insurer_id", "network_id", "ccn", "panel_code_type", "panel_code", "negotiated_rate"],
    ),
    (
        "hospitals/hospital_availability.parquet",
        "hospital_files",
        [
            "ccn",
            "hospital_name",
            "city",
            "hospital_type",
            "availability_status",
            "identity_check",
            "domain",
            "txt_url",
            "mrf_url",
            "mrf_status",
            "mrf_message",
            "http_status",
            "n_bytes",
            "sha256",
            "fetched_at",
            "layout",
            "version",
            "last_updated_on",
            "attestation",
            "panel_rows",
            "hospitals_sharing_mrf",
            "mrf_filename_ein",
            "filename_conforms",
        ],
        ["ccn"],
    ),
    (
        "tic/tic_availability.parquet",
        "insurer_files",
        [
            "insurer_id",
            "network_id",
            "network_label",
            "product",
            "part",
            "n_parts",
            "file_url",
            "status",
            "message",
            "complete",
            "http_status",
            "n_bytes",
            "sha256",
            "fetched_at",
            "reporting_entity_name",
            "schema_version",
            "last_updated_on",
            "decompressed_bytes",
            "n_items",
            "n_panel_items",
            "n_price_rows",
            "n_groups_kept",
            "parser_name",
            "parser_version",
        ],
        ["insurer_id", "network_id", "part"],
    ),
]


def select_published(df: pl.DataFrame, columns: list[str]) -> pl.DataFrame:
    """Allow-listed columns that exist (older months may lack newer ones), in list order."""
    return df.select([c for c in columns if c in df.columns])


class PublishStage:
    def __init__(self, ctx: RunContext) -> None:
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.month = ctx.month
        self.run_dir = ctx.paths.run_dir
        self.out = ctx.paths.stage("publish")

    def build(self) -> dict[str, Any]:
        ds = self.out / "dataset"
        site = self.out / "site"
        for d in (ds, site):
            if d.exists():
                shutil.rmtree(d)
        month_dir = ds / self.month
        month_dir.mkdir(parents=True)
        counts: dict[str, int] = {}
        frames: dict[str, pl.DataFrame] = {}
        for src, name, cols, keys in TABLES:
            p = self.run_dir / src
            if not p.exists():
                counts[name] = 0
                continue
            df = select_published(pl.read_parquet(p), cols)
            write_parquet(df, month_dir / f"{name}.parquet", [k for k in keys if k in df.columns])
            counts[name] = df.height
            frames[name] = df
        pub = self.cfg.scope.publish
        (ds / "README.md").write_text(dataset_card(self.month, counts, pub.repo_url))
        meta = {
            "month": self.month,
            "tables": counts,
            "clearcare_version": __version__,
            "repo": pub.repo_url,
        }
        (month_dir / "manifest.json").write_text(json.dumps(meta, indent=2, sort_keys=True))
        render_site(
            site,
            self.month,
            frames,
            self.cfg,
            findings_md=_read(self.ctx.cfg.config_dir.parent / "docs" / "findings.md"),
        )
        # small downloads next to the page (the full bundle lives on Hugging Face)
        dl = site / "data" / self.month
        dl.mkdir(parents=True, exist_ok=True)
        for name in ("hospital_scores", "rate_comparison"):
            if name in frames:
                frames[name].write_csv(dl / f"{name}.csv")
                shutil.copy(month_dir / f"{name}.parquet", dl / f"{name}.parquet")
        return {"dataset_dir": str(ds), "site_dir": str(site), "tables": counts}

    def upload_hf(self) -> dict[str, Any]:
        """Upload the bundle to the configured dataset repo. Skipped (not failed) without a
        repo or token, so forks and local runs work."""
        repo = self.cfg.scope.publish.hf_repo
        token = os.environ.get("HF_TOKEN")
        if not repo or not token:
            return {"status": "skipped", "reason": "hf_repo or HF_TOKEN not set"}
        from huggingface_hub import HfApi

        api = HfApi(token=token)
        api.create_repo(repo, repo_type="dataset", exist_ok=True, private=False)
        ds = self.out / "dataset"
        api.upload_folder(
            repo_id=repo,
            repo_type="dataset",
            folder_path=str(ds),
            commit_message=f"ClearCare Index {self.month}",
        )
        return {"status": "uploaded", "repo": repo, "month": self.month}


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8") if p.exists() else ""


def dataset_card(month: str, counts: dict[str, int], repo_url: str) -> str:
    """Hugging Face dataset card. One folder per month; configs glob across months."""
    configs = "\n".join(
        f'  - config_name: {name}\n    data_files: "*/{name}.parquet"' for name in counts
    )
    rows = "\n".join(f"| `{n}` | {c:,} |" for n, c in counts.items())
    return f"""---
license: cc-by-4.0
pretty_name: ClearCare Index
language: [en]
tags: [healthcare, price-transparency, hospitals, insurance]
configs:
{configs}
---

# ClearCare Index

A monthly, reproducible audit of US healthcare price transparency: what each California
hospital publishes in its machine-readable file (45 CFR 180) compared with what insurers
publish in their Transparency in Coverage files, for a fixed panel of services.

Code, methodology, decisions and data findings: {repo_url}
(`docs/decisions.md`, `docs/findings.md`).

## Latest month: {month}

| table | rows |
|---|---:|
{rows}

* `hospital_scores`: one row per hospital × insurer network: seven components and the
  composite score.
* `rate_comparison`: one row per hospital × network × code × rate class, with the rates
  each side publishes and how far apart they are.
* `hospital_rates`, `insurer_rates`: the filtered rows behind the comparison, with source
  URL, fetch time, SHA-256 and parser version on every row.
* `hospital_files`, `insurer_files`: whether each source file could be found and read.

Every month lives in its own folder (`YYYY-MM/`) and carries `run_month`.

## Caveats

* Matching is by public identifiers (NPI, EIN); divergence is a finding to investigate,
  not proof of an error. See the methodology for what each component measures.
* CPT® codes are published without descriptors (CPT is a registered trademark of the
  American Medical Association). Medicare benchmarks come from CMS public files.
* Derived data: CC BY 4.0. Source files remain the property of their publishers.
"""
