"""`clearcare reference`: resolve, download and stage every reference input for a month.

Outputs (data/<month>/reference/):
    pos_universe.parquet        CA short-term + critical access hospitals from POS
    enrollments.parquet         CA Hospital Enrollments rows
    nppes_org.parquet           CA hospital organization NPIs (28*/27* taxonomies)
    nppes_othername.parquet     other organization names for those NPIs
    nppes_location.parquet      secondary practice locations for those NPIs
    nppes_endpoint.parquet      electronic endpoints (Direct / FHIR) for those NPIs
    benchmarks.parquet          Medicare benchmarks for the panel (DRG, OPPS, CLFS)
    reference_stats.json        counts per step
"""

from __future__ import annotations

import calendar
import json
import logging
import re
from datetime import date
from typing import Any
from urllib.parse import urljoin

import polars as pl

from clearcare.provenance import stamp, write_parquet
from clearcare.reference import benchmarks as bm
from clearcare.reference import catalog as cat
from clearcare.reference.enrollments import read_enrollments
from clearcare.reference.nppes import parse_nppes_zip
from clearcare.reference.pos import filter_universe, read_pos
from clearcare.runctx import InputFile, RunContext

log = logging.getLogger(__name__)

MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}


class ReferenceStage:
    def __init__(self, ctx: RunContext) -> None:
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.out = ctx.paths.stage("reference")
        self._catalog: list[dict[str, Any]] | None = None
        self.stats: dict[str, Any] = {}

    # ---------------------------------------------------------------- resolution

    def catalog(self) -> list[dict[str, Any]]:
        if self._catalog is None:
            url = self.cfg.scope.reference.catalog_url
            inp = self.ctx.input("catalog", lambda: (url, {}), suffix=".json")
            self._catalog = cat.load_catalog(inp.path.read_bytes())
        return self._catalog

    def catalog_input(self, key: str) -> InputFile:
        title = self.cfg.scope.reference.datasets[key]

        def resolve() -> tuple[str, dict[str, Any]]:
            pick = cat.resolve(self.catalog(), title, self.ctx.month)
            return pick.download_url, pick.meta()

        return self.ctx.input(key, resolve, suffix=".csv")

    def nppes_input(self) -> InputFile:
        index = self.cfg.scope.reference.nppes_index_url

        def resolve() -> tuple[str, dict[str, Any]]:
            html = self.ctx.client.get_bytes(index)[0].decode("utf-8", "replace")
            return pick_nppes_monthly(html, index, self.ctx.month)

        return self.ctx.input("nppes", resolve, suffix=".zip")

    def license_gated_input(self, name: str, index_url: str, page_paths: Any) -> InputFile:
        def resolve() -> tuple[str, dict[str, Any]]:
            client = self.ctx.client
            index_html = client.get_bytes(index_url)[0].decode("utf-8", "replace")
            pages = page_paths(index_html)
            for y, q in bm.quarters_back(self.ctx.month):
                if (y, q) not in pages:
                    continue
                page_url = urljoin(index_url, pages[(y, q)])
                page_html = client.get_bytes(page_url)[0].decode("utf-8", "replace")
                links = bm.license_links(page_html)
                if not links:
                    continue
                lic_url = urljoin(page_url, links[0])
                lic_body, lic_rec = client.get_bytes(lic_url)
                form = bm.accept_form(lic_body.decode("utf-8", "replace"))
                return form.url(lic_rec.final_url), {
                    "resolved_by": "cms.gov index -> quarter page -> AMA license accept form",
                    "quarter": f"{y}Q{q}",
                    "index_url": index_url,
                    "page_url": page_url,
                    "license_url": lic_url,
                    "license": "AMA CPT End User Point and Click Agreement (accepted, D-010)",
                }
            raise LookupError(f"{name}: no license-gated file found for {self.ctx.month}")

        return self.ctx.input(name, resolve, suffix=".zip")

    # ---------------------------------------------------------------------- run

    def run(self, *, skip_nppes: bool = False) -> dict[str, Any]:
        state = self.cfg.scope.state
        u = self.cfg.scope.hospital_universe

        pos = self.catalog_input("pos")
        universe = filter_universe(read_pos(pos.path), state, u)
        self._write("pos_universe", stamp(universe, pos.provenance("reference.pos")), ["ccn"])
        self.stats["pos_universe"] = {
            "rows": universe.height,
            "by_type": dict(
                universe.group_by("hospital_type").len().sort("hospital_type").iter_rows()
            ),
            "vintage": pos.meta.get("vintage_title"),
        }

        enr = self.catalog_input("hospital_enrollments")
        enrollments = read_enrollments(enr.path, state)
        self._write(
            "enrollments",
            stamp(enrollments, enr.provenance("reference.enrollments")),
            ["ccn", "npi", "enrollment_id"],
        )
        self.stats["enrollments"] = {
            "rows": enrollments.height,
            "vintage": enr.meta.get("vintage_title"),
        }

        if not skip_nppes:
            self.stage_nppes()
        self.stage_benchmarks()

        (self.out / "reference_stats.json").write_text(
            json.dumps(self.stats, indent=2, sort_keys=True, default=str) + "\n"
        )
        return self.stats

    def stage_nppes(self) -> None:
        state = self.cfg.scope.state
        u = self.cfg.scope.hospital_universe
        npp = self.nppes_input()
        tables, stats = parse_nppes_zip(npp.path, state, u.nppes_taxonomy_prefixes)
        prov = npp.provenance("reference.nppes")
        sort_keys = {
            "nppes_org": ["npi"],
            "nppes_othername": ["npi", "other_org_name"],
            "nppes_location": ["npi", "address", "zip5"],
            "nppes_endpoint": ["npi", "endpoint_type", "endpoint"],
        }
        for name, df in tables.items():
            self._write(name, stamp(df, prov), sort_keys[name])
        org = tables["nppes_org"]
        ein_values = org["ein_raw"].unique().to_list() if org.height else []
        stats["ein_values_sample"] = sorted(str(v) for v in ein_values)[:5]
        stats["rows"] = {k: v.height for k, v in tables.items()}
        stats["file"] = npp.url
        self.stats["nppes"] = stats

    def stage_benchmarks(self) -> None:
        state = self.cfg.scope.state
        panel = self.cfg.panel.codes
        drgs = sorted(c.code for c in panel if c.code_type == "MS-DRG")
        opps = sorted(c.code for c in panel if c.benchmark == "opps_addendum_b")
        clfs = sorted(c.code for c in panel if c.benchmark == "clfs")
        parts: list[pl.DataFrame] = []

        prv = self.catalog_input("inpatient_by_provider_service")
        vintage = str(prv.meta.get("temporal_start", ""))[:4]
        parts.append(
            stamp(
                bm.parse_ipps_provider(prv.path, drgs, vintage),
                prv.provenance("reference.ipps_benchmark"),
            )
        )
        geo = self.catalog_input("inpatient_by_geography_service")
        parts.append(
            stamp(
                bm.parse_ipps_geo(geo.path, drgs, state, str(geo.meta.get("temporal_start"))[:4]),
                geo.provenance("reference.ipps_benchmark"),
            )
        )
        addb = self.license_gated_input(
            "opps_addendum_b", bm.ADDENDA_INDEX, bm.addendum_b_page_paths
        )
        parts.append(
            stamp(
                bm.parse_addendum_b(addb.path.read_bytes(), opps, addb.meta.get("quarter", "")),
                addb.provenance("reference.opps_benchmark"),
            )
        )
        clfs_in = self.license_gated_input("clfs", bm.CLFS_INDEX, bm.clfs_page_paths)
        parts.append(
            stamp(
                bm.parse_clfs(clfs_in.path.read_bytes(), clfs, clfs_in.meta.get("quarter", "")),
                clfs_in.provenance("reference.clfs_benchmark"),
            )
        )
        df = pl.concat(parts)
        self._write(
            "benchmarks", df, ["code_type", "code", "benchmark_source", "geo_level", "geo_code"]
        )
        self.stats["benchmarks"] = {
            "rows": df.height,
            "by_source": dict(
                df.group_by("benchmark_source").len().sort("benchmark_source").iter_rows()
            ),
            "panel_codes_without_any_amount": sorted(
                {f"{c.code_type}:{c.code}" for c in panel}
                - {
                    f"{t}:{c}"
                    for t, c in df.filter(pl.col("amount_usd").is_not_null())
                    .select("code_type", "code")
                    .iter_rows()
                }
            ),
        }

    def _write(self, name: str, df: pl.DataFrame, sort_by: list[str]) -> None:
        path = write_parquet(df, self.out / f"{name}.parquet", sort_by=sort_by)
        log.info("wrote %s (%d rows)", path.relative_to(self.ctx.paths.root.parent), df.height)


def pick_nppes_monthly(html: str, index_url: str, month: str) -> tuple[str, dict[str, Any]]:
    """Latest full monthly V.2 file whose month is on or before the audit month."""
    y, m = (int(x) for x in month.split("-"))
    cutoff = date(y, m, 1)
    found: list[tuple[date, str]] = []
    for href, mon, year in re.findall(
        r"""href\s*=\s*["']?([^"'> ]*NPPES_Data_Dissemination_([A-Za-z]+)_(\d{4})_V2\.zip)""",
        html,
    ):
        mi = MONTHS.get(mon.lower())
        if mi:
            d = date(int(year), mi, 1)
            if d <= cutoff:
                found.append((d, href))
    if not found:
        raise LookupError(f"no monthly NPPES V.2 file on or before {month} at {index_url}")
    d, href = max(found)
    return urljoin(index_url, href), {
        "resolved_by": "NPI_Files.html",
        "release_month": d.strftime("%Y-%m"),
    }
