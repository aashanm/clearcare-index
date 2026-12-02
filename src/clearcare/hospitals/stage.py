"""`clearcare hospitals`: discover, fetch+parse (shardable), combine.

    discover  candidate domains -> cms-hpt.txt -> entry matched to each CCN
              -> hospitals/discovery_domains.parquet, txt_entries.parquet, mrf_match.parquet
    fetch     stream each matched MRF URL once, keep panel rows
              -> hospitals/shards/mrf_files_<k>.parquet, mrf_rows_<k>.parquet
    combine   -> hospitals/fct_hospital_rates.parquet, hospitals/hospital_availability.parquet,
                 reports/hospital_availability.md, reports/hospital_completeness.md,
                 reports/payer_names_unmapped.csv

Shards split the unique MRF URLs (sorted) by position modulo n, so a GitHub Actions matrix
can run them in parallel and `combine` can merge whatever shards exist.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import polars as pl

from clearcare.hospitals import discovery as disc
from clearcare.hospitals.fetch import FILE_FIELDS, assign_shards, process_mrf
from clearcare.hospitals.mrf import RATE_FIELDS, PanelMatcher, classify_rate_type
from clearcare.hospitals.payers import PayerMapper, load_payer_rules
from clearcare.normalize.text import address_key, zip5
from clearcare.provenance import PARSER_VERSIONS, write_parquet
from clearcare.runctx import RunContext

log = logging.getLogger(__name__)

FILE_SCHEMA: dict[str, Any] = {
    **{k: pl.Utf8 for k in FILE_FIELDS},
    "http_status": pl.Int64,
    "content_length": pl.Int64,
    "n_bytes": pl.Int64,
    "complete": pl.Boolean,
    "location_names": pl.List(pl.Utf8),
    "hospital_addresses": pl.List(pl.Utf8),
    "type_2_npis": pl.List(pl.Utf8),
    "source_rows": pl.Int64,
    "panel_rows": pl.Int64,
    "seconds": pl.Float64,
}
ROW_SCHEMA: dict[str, Any] = {
    **{k: pl.Utf8 for k in RATE_FIELDS},
    "mrf_row": pl.Int64,
    **{
        k: pl.Float64
        for k in (
            "gross_charge",
            "discounted_cash",
            "negotiated_dollar",
            "negotiated_percentage",
            "estimated_amount",
            "median_amount",
            "p10_amount",
            "p90_amount",
            "min_charge",
            "max_charge",
        )
    },
    "mrf_url": pl.Utf8,
}


def _fmt(v: object) -> str:
    return str(v)


class HospitalsStage:
    def __init__(self, ctx: RunContext, config_dir: str | Path | None = None) -> None:
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.config_dir = config_dir
        self.ref = ctx.paths.stage("reference")
        self.out = ctx.paths.stage("hospitals")
        self.reports = ctx.paths.stage("reports")

    # ------------------------------------------------------------------ discover

    def discover(self) -> dict[str, Any]:
        h = self.cfg.scope.hospitals
        dim = pl.read_parquet(self.ref / "dim_hospital.parquet")
        bridge = pl.read_parquet(self.ref / "bridge_hospital_npi.parquet")
        endpoints = pl.read_parquet(self.ref / "nppes_endpoint.parquet")
        seed = disc.load_seed_domains(self.cfg, self.config_dir)
        domains = disc.candidate_domains(seed, endpoints, bridge, h.vendor_domains)
        log.info("trying %d candidate domains for cms-hpt.txt", len(domains))
        doms, ents = disc.fetch_all_txt(self.ctx.client, domains)
        txt_parser = ("hospitals.cms_hpt_txt", PARSER_VERSIONS["hospitals.cms_hpt_txt"])
        doms = doms.with_columns(
            pl.lit(txt_parser[0]).alias("parser_name"),
            pl.lit(txt_parser[1]).alias("parser_version"),
        )
        # entries carry the provenance of the txt file they came from
        ents = (
            ents.join(
                doms.select(
                    "txt_url",
                    pl.col("final_url").alias("_f"),
                    pl.col("fetched_at"),
                    pl.col("sha256").alias("source_sha256"),
                ),
                on="txt_url",
                how="left",
            )
            .with_columns(
                pl.col("txt_url").alias("source_url"),
                pl.lit(txt_parser[0]).alias("parser_name"),
                pl.lit(txt_parser[1]).alias("parser_version"),
            )
            .drop("_f")
        )
        write_parquet(doms, self.out / "discovery_domains.parquet", ["domain"])
        write_parquet(ents, self.out / "txt_entries.parquet", ["domain", "entry_position"])
        matches = disc.match_entries(dim, ents, h.match.min_score, h.match.high_score)
        write_parquet(matches, self.out / "mrf_match.parquet", ["ccn"])
        summary = {
            "domains_tried": doms.height,
            "domains_by_status": dict(doms.group_by("status").len().sort("status").iter_rows()),
            "txt_entries": ents.height,
            "hospitals_by_match_status": dict(
                matches.group_by("match_status").len().sort("match_status").iter_rows()
            ),
            "matched_by_confidence": dict(
                matches.filter(pl.col("match_status") == "matched")
                .group_by("match_confidence")
                .len()
                .sort("match_confidence")
                .iter_rows()
            ),
            "unique_mrf_urls": matches["mrf_url"].drop_nulls().n_unique(),
        }
        (self.out / "discovery_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        return summary

    # --------------------------------------------------------------------- fetch

    def urls_for(self, ccns: list[str] | None, shard: tuple[int, int] | None) -> list[str]:
        m = pl.read_parquet(self.out / "mrf_match.parquet").filter(pl.col("mrf_url").is_not_null())
        if ccns:
            m = m.filter(pl.col("ccn").is_in(ccns))
        urls = sorted(set(m["mrf_url"].to_list()))
        if shard:
            k, n = shard
            urls = assign_shards(urls, n)[k]
        return urls

    def fetch(
        self,
        urls: list[str],
        shard_name: str,
        *,
        timing_log: bool = True,
        time_budget_s: float | None = None,
    ) -> dict[str, Any]:
        matcher = PanelMatcher(self.cfg.panel.code_keys())
        shard_dir = self.ctx.paths.stage("hospitals/shards")
        tmp = self.ctx.paths.cache / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        files: list[dict[str, Any]] = []
        all_rows: list[dict[str, Any]] = []
        budget = (
            self.cfg.scope.hospitals.shard_time_budget_s if time_budget_s is None else time_budget_s
        )
        t0 = time.monotonic()
        for i, url in enumerate(urls, 1):
            if time.monotonic() - t0 > budget:
                # Failures are data (rule 9): out of time is a status, not a lost job.
                rec: dict[str, Any] = {k: None for k in FILE_FIELDS}
                rows: list[dict[str, Any]] = []
                rec.update(mrf_url=url, status="not_fetched_time_budget")
                files.append(rec)
                continue
            log.info("[%d/%d] %s", i, len(urls), url)
            rec, rows = process_mrf(self.ctx.client, url, matcher, tmp)
            log.info(
                "    -> %s %s rows=%s bytes=%s in %ss",
                rec["status"],
                rec.get("layout") or "",
                rec.get("panel_rows"),
                rec.get("n_bytes"),
                rec["seconds"],
            )
            if timing_log:
                with (shard_dir / f"timings_{shard_name}.jsonl").open("a") as fh:
                    fh.write(
                        json.dumps(
                            {
                                "url": url,
                                "seconds": rec["seconds"],
                                "status": rec["status"],
                                "n_bytes": rec["n_bytes"],
                            }
                        )
                        + "\n"
                    )
            files.append(rec)
            for r in rows:
                r["mrf_url"] = url
            all_rows.extend(rows)
        fdf = pl.DataFrame(files, schema=FILE_SCHEMA).drop("seconds")
        rdf = pl.DataFrame(all_rows, schema=ROW_SCHEMA)
        write_parquet(fdf, shard_dir / f"mrf_files_{shard_name}.parquet", ["mrf_url"])
        write_parquet(
            rdf,
            shard_dir / f"mrf_rows_{shard_name}.parquet",
            ["mrf_url", "mrf_row", "code", "payer_name", "plan_name", "setting"],
        )
        return {
            "files": fdf.height,
            "by_status": dict(fdf.group_by("status").len().sort("status").iter_rows()),
            "panel_rows": rdf.height,
        }

    # ------------------------------------------------------------------- combine

    def combine(self, ccns: list[str] | None = None) -> dict[str, Any]:
        shard_dir = self.ctx.paths.stage("hospitals/shards")
        fparts = sorted(shard_dir.glob("mrf_files_*.parquet"))
        rparts = sorted(shard_dir.glob("mrf_rows_*.parquet"))

        # A URL fetched by more than one shard (re-runs) is taken from the last shard file
        # only, so its rows are never mixed or double counted. Rows are not deduplicated:
        # one item can legitimately carry several identical-looking charges (F-018).
        def tagged(paths: list[Path]) -> list[pl.DataFrame]:
            return [
                pl.read_parquet(p).with_columns(pl.lit(i).alias("_part"))
                for i, p in enumerate(paths)
            ]

        if fparts:
            files = pl.concat(tagged(fparts)).unique("mrf_url", keep="last", maintain_order=True)
        else:
            files = pl.DataFrame(
                schema={k: v for k, v in FILE_SCHEMA.items() if k != "seconds"}
                | {"_part": pl.Int32}
            )
        part_of = {p.name.replace("mrf_files_", "mrf_rows_"): i for i, p in enumerate(fparts)}
        rparts_ok = [p for p in rparts if p.name in part_of]
        rows = (
            pl.concat(
                [
                    pl.read_parquet(p).with_columns(pl.lit(part_of[p.name]).alias("_part"))
                    for p in rparts_ok
                ]
            )
            if rparts_ok
            else pl.DataFrame(schema=ROW_SCHEMA | {"_part": pl.Int32})
        )
        rows = rows.join(
            files.select("mrf_url", "_part"), on=["mrf_url", "_part"], how="semi"
        ).drop("_part")
        files = files.drop("_part")
        dim = pl.read_parquet(self.ref / "dim_hospital.parquet")
        matches = pl.read_parquet(self.out / "mrf_match.parquet")
        if ccns:
            dim = dim.filter(pl.col("ccn").is_in(ccns))
            matches = matches.filter(pl.col("ccn").is_in(ccns))

        avail = self._availability(dim, matches, files)
        write_parquet(avail, self.out / "hospital_availability.parquet", ["ccn"])

        fct = self._facts(avail, files, rows)
        write_parquet(
            fct,
            self.out / "fct_hospital_rates.parquet",
            ["ccn", "code_type", "code", "payer_name", "plan_name", "setting", "mrf_row"],
        )
        unmapped = (
            fct.filter(
                pl.col("insurer_id").is_null()
                & pl.col("other_payer_id").is_null()
                & pl.col("payer_name").is_not_null()
            )
            .group_by("payer_name")
            .agg(
                pl.len().alias("rows"),
                pl.col("ccn").n_unique().alias("hospitals"),
                pl.col("plan_name").unique().sort().head(5).alias("example_plans"),
            )
            .sort(["rows", "payer_name"], descending=[True, False])
        )
        unmapped.with_columns(pl.col("example_plans").list.join(" ; ")).write_csv(
            self.reports / "payer_names_unmapped.csv"
        )
        stats = self._reports(avail, fct, unmapped)
        return stats

    def _availability(
        self, dim: pl.DataFrame, matches: pl.DataFrame, files: pl.DataFrame
    ) -> pl.DataFrame:
        f = files.select(
            "mrf_url",
            pl.col("status").alias("mrf_status"),
            pl.col("message").alias("mrf_message"),
            "http_status",
            "n_bytes",
            "sha256",
            "fetched_at",
            "container",
            "kind",
            "layout",
            "version",
            pl.col("hospital_name").alias("mrf_hospital_name"),
            "location_names",
            "hospital_addresses",
            "type_2_npis",
            "license_number",
            "attestation",
            "last_updated_on",
            "panel_rows",
        )
        a = (
            dim.select(
                "ccn", "hospital_name", "city", "hospital_type", "address", "zip5", "npis_all"
            )
            .join(matches.drop("n_candidates"), on="ccn", how="left")
            .join(f, on="mrf_url", how="left")
        )
        shared = (
            matches.filter(pl.col("mrf_url").is_not_null())
            .group_by("mrf_url")
            .agg(pl.col("ccn").n_unique().alias("hospitals_sharing_mrf"))
        )
        a = a.join(shared, on="mrf_url", how="left")

        def identity(r: dict[str, Any]) -> str | None:
            if r["mrf_status"] != "ok":
                return None
            npis = set(r["npis_all"] or [])
            if npis & set(r["type_2_npis"] or []):
                return "npi_match"
            key, z = address_key(r["address"]), r["zip5"]
            for addr in r["hospital_addresses"] or []:
                if (
                    key
                    and key == address_key(addr)
                    and (z in addr or zip5(addr) == z or not re.search(r"\d{5}", addr))
                ):
                    return "address_match"
            for addr in r["hospital_addresses"] or []:
                if key and key in address_key(addr):
                    return "address_match"
            return "unconfirmed"

        def status(r: dict[str, Any]) -> str:
            if r["match_status"] in (None, "no_entry", "entry_taken_by_better_match"):
                return "not_found_by_discovery"
            if not r["mrf_url"]:
                return "txt_entry_without_mrf_url"
            if r["mrf_status"] is None or r["mrf_status"] == "not_fetched_time_budget":
                return "not_fetched"
            if r["mrf_status"] == "ok":
                return "ok"
            if r["mrf_status"] in (
                "nonconforming",
                "served_html",
                "excel_file",
                "unsupported",
                "parse_error",
            ):
                return "mrf_unusable"
            return "mrf_unreachable"

        recs = a.to_dicts()
        for r in recs:
            r["identity_check"] = identity(r)
            r["availability_status"] = status(r)
            r["mrf_filename_ein"] = None
        out = pl.DataFrame(
            recs,
            schema=a.schema
            | {
                "identity_check": pl.Utf8,
                "availability_status": pl.Utf8,
                "mrf_filename_ein": pl.Utf8,
            },
        )
        ents = pl.read_parquet(self.out / "txt_entries.parquet").select(
            "txt_url", "entry_position", "filename_ein", "filename_conforms"
        )
        out = (
            out.drop("mrf_filename_ein")
            .join(ents, on=["txt_url", "entry_position"], how="left")
            .rename({"filename_ein": "mrf_filename_ein"})
            .drop("npis_all")
        )
        return out.sort("ccn")

    def _facts(self, avail: pl.DataFrame, files: pl.DataFrame, rows: pl.DataFrame) -> pl.DataFrame:
        mapper = PayerMapper(load_payer_rules(self.config_dir))
        link = avail.filter(pl.col("availability_status") == "ok").select(
            "ccn", "mrf_url", "identity_check", "hospitals_sharing_mrf", "match_confidence"
        )
        prov = files.select(
            "mrf_url",
            pl.col("mrf_url").alias("source_url"),
            "fetched_at",
            pl.col("sha256").alias("source_sha256"),
            "parser_name",
            "parser_version",
            "version",
            "last_updated_on",
        )
        fct = link.join(rows, on="mrf_url", how="inner").join(prov, on="mrf_url", how="left")
        pairs = fct.select("payer_name", "plan_name").unique()
        m = [mapper.match(p, q) for p, q in pairs.iter_rows()]
        pairs = pairs.with_columns(
            pl.Series("insurer_id", [x.insurer_id for x in m], pl.Utf8),
            pl.Series("other_payer_id", [x.other_payer_id for x in m], pl.Utf8),
            pl.Series("line_of_business", [x.line_of_business for x in m], pl.Utf8),
        )
        fct = fct.join(pairs, on=["payer_name", "plan_name"], how="left", nulls_equal=True)
        rate_types = [
            classify_rate_type(r)
            for r in fct.select(
                "negotiated_dollar", "negotiated_percentage", "negotiated_algorithm", "methodology"
            ).iter_rows(named=True)
        ]
        fct = fct.with_columns(
            pl.Series("rate_type", rate_types, pl.Utf8),
            pl.col("setting").str.to_lowercase().str.strip_chars().alias("setting"),
            pl.lit(mapper.version).alias("payer_rules_version"),
        ).rename({"version": "mrf_template_version", "last_updated_on": "mrf_last_updated_on"})
        cols = [
            "ccn",
            "mrf_url",
            "identity_check",
            "hospitals_sharing_mrf",
            "match_confidence",
            "insurer_id",
            "other_payer_id",
            "line_of_business",
            "rate_type",
            *[c for c in RATE_FIELDS],
            "mrf_template_version",
            "mrf_last_updated_on",
            "payer_rules_version",
            "source_url",
            "fetched_at",
            "source_sha256",
            "parser_name",
            "parser_version",
        ]
        return fct.select(cols)

    # ------------------------------------------------------------------- reports

    def _reports(self, avail: pl.DataFrame, fct: pl.DataFrame, unmapped: pl.DataFrame) -> dict:
        panel = self.cfg.panel.codes
        n_panel = len(panel)
        dollar = fct.filter(pl.col("negotiated_dollar").is_not_null())
        comp_all = dollar.group_by("ccn").agg(
            pl.struct("code_type", "code").n_unique().alias("panel_codes_with_dollar_rate")
        )
        comp_ins = (
            dollar.filter(
                pl.col("insurer_id").is_not_null() & (pl.col("line_of_business") == "commercial")
            )
            .group_by("ccn", "insurer_id")
            .agg(pl.struct("code_type", "code").n_unique().alias("codes"))
            .pivot(on="insurer_id", index="ccn", values="codes")
        )
        comp = (
            avail.select("ccn", "hospital_name", "hospital_type", "availability_status")
            .join(comp_all, on="ccn", how="left")
            .join(comp_ins, on="ccn", how="left")
            .with_columns(pl.col("panel_codes_with_dollar_rate").fill_null(0))
            .sort("ccn")
        )
        write_parquet(comp, self.out / "hospital_completeness.parquet", ["ccn"])
        by_status = dict(
            avail.group_by("availability_status").len().sort("availability_status").iter_rows()
        )
        ok = avail.filter(pl.col("availability_status") == "ok")
        stats = {
            "hospitals": avail.height,
            "availability": by_status,
            "identity_check": dict(
                ok.group_by("identity_check").len().sort("identity_check").iter_rows()
            ),
            "layouts": dict(ok.group_by("layout").len().sort("layout").iter_rows()),
            "versions": dict(ok.group_by("version").len().sort("version").iter_rows()),
            "fct_rows": fct.height,
            "rate_types": dict(fct.group_by("rate_type").len().sort("rate_type").iter_rows()),
            "rows_by_insurer": dict(
                fct.group_by("insurer_id").len().sort("insurer_id", nulls_last=True).iter_rows()
            ),
            "unmapped_payer_names": unmapped.height,
        }
        (self.reports / "hospital_stats.json").write_text(
            json.dumps(stats, indent=2, default=str) + "\n"
        )
        self._write_availability_md(avail, stats)
        self._write_completeness_md(comp, n_panel, fct)
        return stats

    def _write_availability_md(self, avail: pl.DataFrame, stats: dict) -> None:
        lines = [
            f"# Hospital MRF availability — {self.ctx.month}",
            "",
            "One row per hospital in `hospitals/hospital_availability.parquet`. Statuses:",
            "",
            "* `not_found_by_discovery`: no cms-hpt.txt entry from any domain ClearCare tried "
            "matched this hospital. **A gap in ClearCare's discovery, not a compliance "
            "finding**: the hospital may publish a file on a site we did not try.",
            "* `txt_entry_without_mrf_url`: matched a cms-hpt.txt entry that has no mrf-url.",
            "* `not_fetched`: matched, but not fetched in this run (shard time budget).",
            "* `mrf_unreachable`: the listed MRF URL failed (HTTP error, timeout, robots).",
            "* `mrf_unusable`: fetched, but not a CMS template (HTML page, Excel, custom layout).",
            "* `ok`: parsed. `identity_check` says whether the file's own header names this "
            "hospital (`npi_match` via type_2_npi, `address_match`, or `unconfirmed`).",
            "",
            "## Summary",
            "",
            *[f"* {k}: **{v}**" for k, v in stats["availability"].items()],
            "",
            f"* Identity check (ok files): {stats['identity_check']}",
            f"* Layouts: {stats['layouts']}",
            f"* Template versions: {stats['versions']}",
            "",
            "## Hospitals",
            "",
            "| CCN | Hospital | Status | MRF status | Layout | Version | Identity | Panel rows |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for r in avail.sort("ccn").iter_rows(named=True):
            lines.append(
                f"| {r['ccn']} | {r['hospital_name']} | {r['availability_status']} | "
                f"{r['mrf_status'] or ''} | {r['layout'] or ''} | {r['version'] or ''} | "
                f"{r['identity_check'] or ''} | "
                f"{'' if r['panel_rows'] is None else r['panel_rows']} |"
            )
        (self.reports / "hospital_availability.md").write_text("\n".join(lines) + "\n")

    def _write_completeness_md(self, comp: pl.DataFrame, n_panel: int, fct: pl.DataFrame) -> None:
        ins = [c for c in self.cfg.insurers.ids() if c in comp.columns]
        ok = comp.filter(pl.col("availability_status") == "ok")
        lines = [
            f"# Hospital MRF completeness — {self.ctx.month}",
            "",
            f"Panel: {n_panel} codes. Completeness = panel codes with at least one negotiated "
            "**dollar** rate (any payer), and per insurer for commercial plans. Percent-of-charge, "
            "per diem and algorithm-only rates are counted separately (see `rate_type`).",
            "",
            f"* Hospitals with a parsed MRF: {ok.height}",
            f"* Median panel codes with a dollar rate: "
            f"{_fmt(ok['panel_codes_with_dollar_rate'].median()) if ok.height else 'n/a'}",
            "",
            "## Coverage by code (hospitals with a parsed MRF)",
            "",
            "| Code | Type | Hospitals listing it | …with a dollar rate |",
            "|---|---|---|---|",
        ]
        listed = fct.group_by("code_type", "code").agg(
            pl.col("ccn").n_unique().alias("listed"),
            pl.col("ccn")
            .filter(pl.col("negotiated_dollar").is_not_null())
            .n_unique()
            .alias("dollar"),
        )
        lk = {(t, c): (a, b) for t, c, a, b in listed.iter_rows()}
        for p in self.cfg.panel.codes:
            a, b = lk.get((p.code_type, p.code), (0, 0))
            lines.append(f"| {p.code} | {p.code_type} | {a} | {b} |")
        lines += [
            "",
            "## Hospitals",
            "",
            "| CCN | Hospital | Codes w/ $ | " + " | ".join(ins) + " |",
            "|---|---|---|" + "---|" * len(ins),
        ]
        for r in ok.iter_rows(named=True):
            lines.append(
                f"| {r['ccn']} | {r['hospital_name']} | {r['panel_codes_with_dollar_rate']} | "
                + " | ".join(str(r.get(i) or 0) for i in ins)
                + " |"
            )
        (self.reports / "hospital_completeness.md").write_text("\n".join(lines) + "\n")
