"""`clearcare tic`: discover, fetch+filter (one matrix job per file), combine.

discover  insurer TOCs -> tic/tic_files.parquet (this month's file URLs for the selected
          networks, D-021) + tic/hospital_ids.parquet (NPIs/EINs that identify our hospitals)
fetch     stream one or more in-network files through the filter; nothing raw is stored
          -> tic/shards/tic_file_<k>.parquet, tic_rates_<k>.parquet, tic_groups_<k>.parquet
combine   -> tic/fct_tic_rates.parquet (one row per negotiated price x hospital),
             tic/tic_availability.parquet, reports/tic_availability.md
"""

from __future__ import annotations

import json
import logging
import time
import zlib
from typing import Any
from urllib.parse import urlsplit

import polars as pl

from clearcare.config import Insurer
from clearcare.hospitals.mrf import PanelMatcher
from clearcare.http import FetchError, PoliteClient
from clearcare.provenance import PARSER_VERSIONS, write_parquet
from clearcare.runctx import RunContext
from clearcare.tic import sources
from clearcare.tic.innetwork import HospitalIds, decompressed, group_rows, scan_in_network

log = logging.getLogger(__name__)

PARSER = "tic.in_network"
RATE_SCHEMA: dict[str, Any] = {
    "file_url": pl.Utf8,
    "panel_code_type": pl.Utf8,
    "panel_code": pl.Utf8,
    "billing_code_type": pl.Utf8,
    "billing_code": pl.Utf8,
    "billing_code_type_version": pl.Utf8,
    "negotiation_arrangement": pl.Utf8,
    "severity_of_illness": pl.Utf8,
    "negotiated_type": pl.Utf8,
    "negotiated_rate": pl.Float64,
    "negotiated_rate_raw": pl.Utf8,
    "billing_class": pl.Utf8,
    "setting": pl.Utf8,
    "service_code": pl.Utf8,
    "billing_code_modifier": pl.Utf8,
    "expiration_date": pl.Utf8,
    "additional_information": pl.Utf8,
    "provider_group_ids": pl.List(pl.Int64),
}
GROUP_SCHEMA: dict[str, Any] = {
    "file_url": pl.Utf8,
    "provider_group_id": pl.Int64,
    "group_index": pl.Int64,
    "network_name": pl.Utf8,
    "tin_type": pl.Utf8,
    "tin_value": pl.Utf8,
    "business_name": pl.Utf8,
    "n_npi": pl.Int64,
    "matched_npis": pl.Utf8,
    "tin_matched": pl.Boolean,
    "remote": pl.Boolean,
}
HOSPITAL_GROUP_SCHEMA = {
    "insurer_id": pl.Utf8,
    "network_id": pl.Utf8,
    "part": pl.Int64,
    "file_url": pl.Utf8,
    "provider_group_id": pl.Int64,
    "ccn": pl.Utf8,
    "match_basis": pl.Utf8,
    "tin_value": pl.Utf8,
    "business_name": pl.Utf8,
    "network_name": pl.Utf8,
}
REMOTE_REF_CAP = 2000  # v1.x remote provider references fetched per file, at most


class TicStage:
    def __init__(self, ctx: RunContext) -> None:
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.out = ctx.paths.stage("tic")
        self.shards = ctx.paths.stage("tic/shards")
        self.month = ctx.month

    # ------------------------------------------------------------------ hospital ids

    def build_hospital_ids(self) -> pl.DataFrame:
        """NPIs and EINs that identify each CA hospital, with their source.

        NPIs: dim_hospital.npis (high/medium CCN->NPI links, M1). EINs: the EIN in the file
        name of the hospital's own MRF (45 CFR 180.50(d)(5)), when discovery matched one
        (M2). A system EIN maps to every hospital whose MRF carries it; M4 prefers NPIs.
        """
        ref = self.ctx.paths.stage("reference")
        hosp = self.ctx.paths.stage("hospitals")
        dim = pl.read_parquet(ref / "dim_hospital.parquet", columns=["ccn", "npis"])
        npi = (
            dim.explode("npis")
            .drop_nulls("npis")
            .select("ccn", pl.col("npis").alias("id"))
            .with_columns(id_type=pl.lit("npi"), source=pl.lit("dim_hospital.npis"))
        )
        parts = [npi]
        mm, te = hosp / "mrf_match.parquet", hosp / "txt_entries.parquet"
        if mm.exists() and te.exists():
            m = pl.read_parquet(mm).filter(
                (pl.col("match_status") == "matched")
                & pl.col("match_confidence").is_in(["high", "medium"])
            )
            t = pl.read_parquet(te, columns=["domain", "entry_position", "filename_ein"])
            ein = (
                m.join(t, on=["domain", "entry_position"], how="inner")
                .drop_nulls("filename_ein")
                .select("ccn", pl.col("filename_ein").alias("id"))
                .with_columns(id_type=pl.lit("ein"), source=pl.lit("mrf_filename"))
            )
            parts.append(ein)
        ids = pl.concat(parts).unique().sort(["id_type", "id", "ccn"])
        return ids

    @staticmethod
    def ids_from(df: pl.DataFrame) -> HospitalIds:
        return HospitalIds(
            npis=frozenset(df.filter(pl.col("id_type") == "npi")["id"].to_list()),
            eins=frozenset(df.filter(pl.col("id_type") == "ein")["id"].to_list()),
        )

    def matcher(self) -> PanelMatcher:
        return PanelMatcher(self.cfg.panel.code_keys())

    # ---------------------------------------------------------------------- discover

    def discover(self, insurers: list[str] | None = None) -> dict[str, Any]:
        ids = self.build_hospital_ids()
        write_parquet(ids, self.out / "hospital_ids.parquet", ["id_type", "id", "ccn"])
        rows: list[dict[str, Any]] = []
        summary: dict[str, Any] = {}
        for ins in self.cfg.insurers.insurers:
            if insurers and ins.id not in insurers:
                continue
            try:
                res = sources.discover(self.ctx.client, ins, self.month)
            except FetchError as e:
                res = {
                    "status": f"toc_{e.kind}",
                    "files": [],
                    "missing": [n.id for n in ins.networks],
                }
            summary[ins.id] = {k: v for k, v in res.items() if k != "files"} | {
                "n_files": len(res["files"])
            }
            rows += [f.as_dict() for f in res["files"]]
            for nid in res.get("missing", []):
                rows.append(self._missing_row(ins, nid, res["status"]))
        df = pl.DataFrame(rows, infer_schema_length=None) if rows else pl.DataFrame()
        if df.height:
            df = df.with_columns(
                discovered_status=pl.when(pl.col("url").is_null())
                .then(pl.lit("not_found_in_toc"))
                .otherwise(pl.lit("ok"))
            )
            write_parquet(df, self.out / "tic_files.parquet", ["insurer_id", "network_id", "part"])
        summary["hospital_ids"] = {
            "npi": int((ids["id_type"] == "npi").sum()),
            "ein": int((ids["id_type"] == "ein").sum()),
        }
        (self.out / "discover_summary.json").write_text(json.dumps(summary, indent=2, default=str))
        return summary

    @staticmethod
    def _missing_row(ins: Insurer, nid: str, status: str) -> dict[str, Any]:
        net = next((n for n in ins.networks if n.id == nid), None)
        return {
            "insurer_id": ins.id,
            "network_id": nid,
            "network_label": net.label if net else None,
            "product": net.product if net else None,
            "part": 0,
            "n_parts": 0,
            "url": None,
            "toc_status": status,
        }

    def matrix(self) -> list[dict[str, Any]]:
        """GitHub Actions matrix: one job per host (files on a host run one after another,
        so we never hold more than one connection to an insurer's server), biggest first."""
        df = pl.read_parquet(self.out / "tic_files.parquet").with_row_index("idx")
        df = df.filter(pl.col("url").is_not_null()).with_columns(
            host=pl.col("url").map_elements(
                lambda u: (urlsplit(u).hostname or "").lower(), return_dtype=pl.Utf8
            ),
            size=pl.col("size_bytes").fill_null(0),
        )
        groups = (
            df.group_by("host")
            .agg(pl.col("idx").sort(), pl.col("size").sum())
            .sort(["size", "host"], descending=[True, False])
        )
        return [
            {"host": h, "files": " ".join(str(i) for i in idx)} for h, idx, _ in groups.iter_rows()
        ]

    # ------------------------------------------------------------------------- fetch

    def fetch(self, file_indexes: list[int] | None = None) -> dict[str, Any]:
        files = pl.read_parquet(self.out / "tic_files.parquet").with_row_index("idx")
        files = files.filter(pl.col("url").is_not_null())
        if file_indexes is not None:
            files = files.filter(pl.col("idx").is_in(file_indexes))
        ids = self.ids_from(pl.read_parquet(self.out / "hospital_ids.parquet"))
        matcher = self.matcher()
        out = {}
        for f in files.iter_rows(named=True):
            name = f"{f['idx']:04d}"
            rec, rates, groups = process_file(self.ctx.client, f, matcher, ids)
            write_parquet(
                pl.DataFrame([rec], infer_schema_length=None),
                self.shards / f"tic_file_{name}.parquet",
            )
            write_parquet(
                pl.DataFrame(rates, schema=RATE_SCHEMA),
                self.shards / f"tic_rates_{name}.parquet",
            )
            write_parquet(
                pl.DataFrame(groups, schema=GROUP_SCHEMA),
                self.shards / f"tic_groups_{name}.parquet",
            )
            out[name] = {
                k: rec[k]
                for k in (
                    "network_id",
                    "part",
                    "status",
                    "n_price_rows",
                    "n_groups_kept",
                    "seconds",
                )
            }
        return out

    # ----------------------------------------------------------------------- combine

    def combine(self) -> dict[str, Any]:
        recs = sorted(self.shards.glob("tic_file_*.parquet"))
        if not recs:
            return {"status": "no_shards"}
        files = pl.concat([pl.read_parquet(p) for p in recs], how="diagonal_relaxed")
        rates = pl.concat(
            [pl.read_parquet(p) for p in sorted(self.shards.glob("tic_rates_*.parquet"))],
            how="diagonal_relaxed",
        )
        groups = pl.concat(
            [pl.read_parquet(p) for p in sorted(self.shards.glob("tic_groups_*.parquet"))],
            how="diagonal_relaxed",
        )
        ids = pl.read_parquet(self.out / "hospital_ids.parquet")
        fct = self._facts(files, rates, groups, ids)
        write_parquet(
            fct,
            self.out / "fct_tic_rates.parquet",
            ["insurer_id", "network_id", "ccn", "panel_code_type", "panel_code", "negotiated_rate"],
        )
        hg = self._hospital_groups(files, groups, ids)
        write_parquet(
            hg,
            self.out / "tic_hospital_groups.parquet",
            ["insurer_id", "network_id", "ccn", "provider_group_id", "file_url"],
        )
        avail = self._availability(files)
        write_parquet(
            avail, self.out / "tic_availability.parquet", ["insurer_id", "network_id", "part"]
        )
        self._report(avail, fct)
        return {
            "files": files.height,
            "fct_rows": fct.height,
            "hospitals_with_rates": fct["ccn"].n_unique() if fct.height else 0,
            "by_insurer": dict(fct.group_by("insurer_id").len().iter_rows()) if fct.height else {},
        }

    def _facts(
        self, files: pl.DataFrame, rates: pl.DataFrame, groups: pl.DataFrame, ids: pl.DataFrame
    ) -> pl.DataFrame:
        if not rates.height or not groups.height:
            return pl.DataFrame()
        labels = self._listing().select("file_url", "network_label", "product", "n_parts")
        meta = files.select(
            "file_url",
            "insurer_id",
            "network_id",
            "part",
            "reporting_entity_name",
            "schema_version",
            "last_updated_on",
            "fetched_at",
            pl.col("sha256").alias("source_sha256"),
            "parser_version",
        ).join(labels, on="file_url", how="left")
        r = (
            rates.with_row_index("price_row")
            .explode("provider_group_ids")
            .rename({"provider_group_ids": "provider_group_id"})
        )
        gmap = self._group_map(groups, ids)
        fct = (
            r.join(gmap, on=["file_url", "provider_group_id"], how="inner")
            .unique(["file_url", "price_row", "ccn"], keep="first")
            .join(meta, on="file_url", how="left")
            .with_columns(
                source_url=pl.col("file_url"),
                parser_name=pl.lit(PARSER),
            )
            .drop("price_row")
        )
        return fct

    @staticmethod
    def _group_map(groups: pl.DataFrame, ids: pl.DataFrame) -> pl.DataFrame:
        """(file_url, provider_group_id) -> ccn, NPI matches preferred over EIN matches."""
        g = groups.with_columns(
            pl.col("matched_npis").str.split("|").alias("npi_list"),
        )
        # NPI matches first; a group matched only by EIN maps to every hospital with that EIN
        g_npi = (
            g.explode("npi_list")
            .drop_nulls("npi_list")
            .join(
                ids.filter(pl.col("id_type") == "npi").select(
                    pl.col("id").alias("npi_list"), "ccn"
                ),
                on="npi_list",
            )
            .with_columns(match_basis=pl.lit("npi"))
        )
        g_tin = (
            g.filter(pl.col("tin_matched"))
            .join(
                ids.filter(pl.col("id_type") == "ein").select(
                    pl.col("id").alias("tin_value"), "ccn"
                ),
                on="tin_value",
            )
            .with_columns(match_basis=pl.lit("ein"))
        )
        keep = [
            "file_url",
            "provider_group_id",
            "ccn",
            "match_basis",
            "tin_value",
            "business_name",
            "network_name",
        ]
        return (
            pl.concat([g_npi.select(keep), g_tin.select(keep)])
            .sort("match_basis", descending=True)  # "npi" before "ein"
            .unique(["file_url", "provider_group_id", "ccn"], keep="first")
        )

    def _hospital_groups(
        self, files: pl.DataFrame, groups: pl.DataFrame, ids: pl.DataFrame
    ) -> pl.DataFrame:
        """Every hospital a network file lists in a provider group, with or without panel
        rates: evidence that the hospital is in the network (D-023 `relationship`)."""
        if not groups.height:
            return pl.DataFrame(schema=HOSPITAL_GROUP_SCHEMA)
        meta = files.select("file_url", "insurer_id", "network_id", "part")
        return (
            self._group_map(groups, ids)
            .join(meta, on="file_url", how="inner")
            .select(list(HOSPITAL_GROUP_SCHEMA))
            .cast(HOSPITAL_GROUP_SCHEMA)  # type: ignore[arg-type]
        )

    def _listing(self) -> pl.DataFrame:
        """Discovered files (tic_files.parquet) keyed by the published (unsigned) URL."""
        listed = pl.read_parquet(self.out / "tic_files.parquet")
        return listed.select(
            "insurer_id",
            "network_id",
            "network_label",
            "product",
            "part",
            "n_parts",
            pl.col("url")
            .map_elements(sources.strip_query, return_dtype=pl.Utf8, skip_nulls=True)
            .alias("file_url"),
        )

    def _availability(self, files: pl.DataFrame) -> pl.DataFrame:
        drop = {"insurer_id", "network_id", "part"}
        return self._listing().join(
            files.select([c for c in files.columns if c not in drop]), on="file_url", how="left"
        )

    def _report(self, avail: pl.DataFrame, fct: pl.DataFrame) -> None:
        rep = self.ctx.paths.stage("reports")
        lines = [
            f"# Insurer in-network files ({self.month})",
            "",
            "One row per file (or file part) of each selected network (D-021). Files are",
            "streamed and filtered; nothing raw is stored.",
            "",
            "| insurer | network | part | status | GB read (gzip) | panel items "
            "| price rows kept | hospital groups |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for r in avail.sort(["insurer_id", "network_id", "part"]).iter_rows(named=True):
            gb = (r.get("n_bytes") or 0) / 1e9
            lines.append(
                f"| {r['insurer_id']} | {r['network_id']} | {r['part']}/{r['n_parts']} | "
                f"{r.get('status') or 'not_fetched'} | {gb:.2f} | {r.get('n_panel_items') or 0} | "
                f"{r.get('n_price_rows') or 0} | {r.get('n_groups_kept') or 0} |"
            )
        if fct.height:
            lines += ["", "## Hospitals with at least one rate, by network", ""]
            per = (
                fct.group_by(["insurer_id", "network_id"])
                .agg(pl.col("ccn").n_unique().alias("n"))
                .sort(["insurer_id", "network_id"])
            )
            for ins, net, n in per.iter_rows():
                lines.append(f"* {ins} / {net}: {n} hospitals")
        (rep / "tic_availability.md").write_text("\n".join(lines) + "\n")


# ------------------------------------------------------------------------------ per file


def process_file(
    client: PoliteClient, f: dict[str, Any], matcher: PanelMatcher, ids: HospitalIds
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Stream one in-network file through the filter. Failures become a status, not an error."""
    file_url = sources.strip_query(f["url"])
    rates: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    t0 = time.monotonic()
    rec: dict[str, Any] = {
        "file_url": file_url,
        "insurer_id": f["insurer_id"],
        "network_id": f["network_id"],
        "part": f["part"],
        "parser_name": PARSER,
        "parser_version": PARSER_VERSIONS[PARSER],
    }
    st = None
    try:
        with client.stream(f["url"], allow_large=True) as dl:
            try:
                st = scan_in_network(
                    decompressed(dl.iter_bytes()), matcher, ids, rates.append, groups.append
                )
            except zlib.error as e:
                rec["status"], rec["message"] = "decompress_error", str(e)[:300]
            final = dl.record
        rec.update(
            http_status=final.status_code,
            fetched_at=final.fetched_at,
            n_bytes=final.n_bytes,
            sha256=final.sha256,
            complete=final.complete,
            content_length=final.content_length,
        )
    except FetchError as e:
        rec.update(
            status=f"http_{e.status_code}" if e.status_code else e.kind,
            message=str(e)[:300],
            http_status=e.status_code,
        )
    if st is not None:
        rec.update(
            status=st.status if rec.get("complete") else f"{st.status}_incomplete",
            message=st.message,
            reporting_entity_name=st.header.get("reporting_entity_name"),
            reporting_entity_type=st.header.get("reporting_entity_type"),
            schema_version=st.header.get("version"),
            last_updated_on=st.header.get("last_updated_on"),
            section_order="|".join(st.order),
            item_first_key=st.item_first_key,
            rate_first_key=st.rate_first_key,
            decompressed_bytes=st.decompressed_bytes,
            n_items=st.n_items,
            n_panel_items=st.n_panel_items,
            n_rates_seen=st.n_rates_seen,
            n_rates_kept=st.n_rates_kept,
            n_price_rows=st.n_price_rows,
            n_ref_entries=st.n_ref_entries,
            n_groups_kept=st.n_groups_kept,
            n_bad_elements=st.n_bad_elements,
            n_code_after_rates=st.n_code_after_rates,
            n_remote_refs=len(st.remote_refs),
            codes_seen=json.dumps(st.codes_seen, sort_keys=True),
        )
        groups += _remote_groups(client, st.remote_refs, rates, ids)
        # rates whose groups turned out not to be hospitals are dropped here
        kept = {g["provider_group_id"] for g in groups}
        rates = [
            {**r, "provider_group_ids": [g for g in r["provider_group_ids"] if g in kept]}
            for r in rates
        ]
        rates = [r for r in rates if r["provider_group_ids"]]
        rec["n_price_rows_hospital"] = len(rates)
    rec["seconds"] = round(time.monotonic() - t0, 1)
    for r in rates:
        r["file_url"] = file_url
    for g in groups:
        g["file_url"] = file_url
        g.setdefault("remote", False)
    return rec, rates, groups


def _remote_groups(
    client: PoliteClient,
    remote: dict[int, str],
    rates: list[dict[str, Any]],
    ids: HospitalIds,
) -> list[dict[str, Any]]:
    """Fetch v1.x remote provider references that panel rates actually use (capped)."""
    if not remote:
        return []
    used = {g for r in rates for g in r["provider_group_ids"]} & remote.keys()
    out: list[dict[str, Any]] = []
    for gid in sorted(used)[:REMOTE_REF_CAP]:
        try:
            body, _ = client.get_bytes(remote[gid], max_bytes=64 * 1024**2)
            obj = json.loads(b"".join(decompressed([body])))
        except (FetchError, ValueError, zlib.error):
            continue
        if isinstance(obj, dict):
            for row in group_rows({"provider_group_id": gid, **obj}, ids):
                row["remote"] = True
                out.append(row)
    return out
