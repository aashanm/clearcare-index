"""Command-line entry point: ``clearcare <stage> --month YYYY-MM``.

Stages run in order; each reads the previous stage's Parquet outputs from data/<month>/.

    reference   download + stage POS, Hospital Enrollments, NPPES, Medicare benchmarks   (M1)
    universe    build dim_hospital (CCN -> NPIs/TINs with confidence) + QA report       (M1)
    hospitals   cms-hpt.txt discovery, MRF parsing, fct_hospital_rates + reports         (M2)
    tic         insurer TOC discovery and streaming in-network filter                    (M3)
    transform   dbt build: normalize, match, metrics                                    (M4)
    publish     dataset bundle + scorecard site; Hugging Face upload                    (M5)
"""

from __future__ import annotations

import json
import logging
from typing import Annotated

import typer

from clearcare import __version__
from clearcare.config import load_config, validate_month

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="ClearCare Index: audit hospital vs insurer price transparency disclosures.",
)


def _month(value: str) -> str:
    try:
        return validate_month(value)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e


MonthOpt = Annotated[
    str, typer.Option("--month", "-m", help="Audit month, YYYY-MM.", callback=_month)
]
ConfigOpt = Annotated[
    str | None,
    typer.Option("--config-dir", help="Directory with scope/panel/insurers/scoring YAML."),
]


@app.callback()
def main(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)


@app.command()
def version() -> None:
    """Print the package version."""
    typer.echo(__version__)


@app.command("config-check")
def config_check(config_dir: ConfigOpt = None) -> None:
    """Validate config/*.yaml and print a summary."""
    cfg = load_config(config_dir)
    summary = {
        "state": cfg.scope.state,
        "panel_codes": len(cfg.panel.codes),
        "panel_cms_shoppable": sum(c.cms_shoppable for c in cfg.panel.codes),
        "insurers": cfg.insurers.ids(),
        "weights": cfg.scoring.weights,
        "user_agent": cfg.scope.http.rendered_user_agent(),
    }
    typer.echo(json.dumps(summary, indent=2))


RefreshOpt = Annotated[
    bool,
    typer.Option(
        "--refresh",
        help="Re-resolve inputs and accept changed source bytes (default: replay manifest).",
    ),
]


@app.command()
def reference(
    month: MonthOpt,
    config_dir: ConfigOpt = None,
    refresh: RefreshOpt = False,
    skip_nppes: Annotated[
        bool, typer.Option("--skip-nppes", help="Skip the 1 GB NPPES file (dev only).")
    ] = False,
) -> None:
    """Download and stage reference data (POS, enrollments, NPPES, Medicare benchmarks)."""
    from clearcare.reference.stage import ReferenceStage
    from clearcare.runctx import RunContext

    cfg = load_config(config_dir)
    with RunContext(cfg, month, refresh=refresh) as ctx:
        stats = ReferenceStage(ctx).run(skip_nppes=skip_nppes)
    typer.echo(json.dumps(stats, indent=2, sort_keys=True, default=str))


@app.command()
def universe(month: MonthOpt, config_dir: ConfigOpt = None) -> None:
    """Build dim_hospital for the configured state and write the QA report."""
    from clearcare.crosswalk.universe import build_universe
    from clearcare.runctx import RunContext

    cfg = load_config(config_dir)
    with RunContext(cfg, month) as ctx:
        qa = build_universe(ctx)
    typer.echo(
        json.dumps(
            {k: qa[k] for k in ("universe", "ipps")}
            | {"links": {k: qa["links"][k] for k in ("by_method", "ccn_best_confidence")}},
            indent=2,
            default=str,
        )
    )


@app.command()
def hospitals(
    month: MonthOpt,
    config_dir: ConfigOpt = None,
    step: Annotated[str, typer.Option(help="discover | fetch | combine | all")] = "all",
    sample: Annotated[
        bool, typer.Option("--sample", help="Only the seeded sample of hospitals (scope.yaml).")
    ] = False,
    ccn: Annotated[list[str] | None, typer.Option(help="Only these CCNs (repeatable).")] = None,
    shard: Annotated[
        str | None, typer.Option(help="k/n: fetch only shard k of n (0-based).")
    ] = None,
) -> None:
    """Discover cms-hpt.txt files, parse hospital MRFs, build fct_hospital_rates."""
    from clearcare.hospitals.discovery import sample_ccns
    from clearcare.hospitals.stage import HospitalsStage
    from clearcare.runctx import RunContext

    if step not in ("discover", "fetch", "combine", "all"):
        raise typer.BadParameter("step must be discover, fetch, combine or all")
    shard_t: tuple[int, int] | None = None
    if shard:
        k, n = (int(x) for x in shard.split("/"))
        if not 0 <= k < n:
            raise typer.BadParameter("--shard must be k/n with 0 <= k < n")
        shard_t = (k, n)
    cfg = load_config(config_dir)
    out: dict = {}
    with RunContext(cfg, month) as ctx:
        st = HospitalsStage(ctx, config_dir)
        if step in ("discover", "all"):
            out["discover"] = st.discover()
        ccns = list(ccn) if ccn else None
        if sample:
            import polars as pl

            matches = pl.read_parquet(ctx.paths.stage("hospitals") / "mrf_match.parquet")
            ccns = sample_ccns(matches, cfg.scope.sample.hospitals, cfg.scope.sample.seed)
            out["sample_ccns"] = ccns
        if step in ("fetch", "all"):
            urls = st.urls_for(ccns, shard_t)
            name = (
                f"{shard_t[0]:03d}of{shard_t[1]:03d}"
                if shard_t
                else ("sample" if sample else "all")
            )
            out["fetch"] = st.fetch(urls, name)
        if step in ("combine", "all") and not shard_t:
            out["combine"] = st.combine(ccns)
    typer.echo(json.dumps(out, indent=2, default=str))


@app.command()
def tic(
    month: MonthOpt,
    config_dir: ConfigOpt = None,
    step: Annotated[str, typer.Option(help="discover | matrix | fetch | combine | all")] = "all",
    insurer: Annotated[list[str] | None, typer.Option(help="Only these insurer ids.")] = None,
    file: Annotated[
        list[int] | None, typer.Option(help="fetch: only these rows of tic_files (repeatable).")
    ] = None,
) -> None:
    """Discover insurer TOC files and stream-filter in-network rate files (raw never stored)."""
    from clearcare.runctx import RunContext
    from clearcare.tic.stage import TicStage

    if step not in ("discover", "matrix", "fetch", "combine", "all"):
        raise typer.BadParameter("step must be discover, matrix, fetch, combine or all")
    cfg = load_config(config_dir)
    out: dict = {}
    with RunContext(cfg, month) as ctx:
        st = TicStage(ctx)
        if step in ("discover", "all"):
            out["discover"] = st.discover(list(insurer) if insurer else None)
        if step == "matrix":
            typer.echo(json.dumps({"include": st.matrix()}))
            return
        if step in ("fetch", "all"):
            out["fetch"] = st.fetch(list(file) if file else None)
        if step in ("combine", "all"):
            out["combine"] = st.combine()
    typer.echo(json.dumps(out, indent=2, default=str))


@app.command()
def transform(month: MonthOpt, config_dir: ConfigOpt = None) -> None:
    """Run dbt (normalize, match, metrics) and write the scorecard."""
    from clearcare.runctx import RunContext
    from clearcare.transform import TransformStage

    cfg = load_config(config_dir)
    with RunContext(cfg, month) as ctx:
        out = TransformStage(ctx).run()
    typer.echo(json.dumps(out, indent=2, default=str))


@app.command()
def publish(
    month: MonthOpt,
    config_dir: ConfigOpt = None,
    step: Annotated[str, typer.Option(help="build | upload | all")] = "build",
) -> None:
    """Build the dataset bundle and scorecard site; upload to Hugging Face if configured."""
    from clearcare.publish.stage import PublishStage
    from clearcare.runctx import RunContext

    if step not in ("build", "upload", "all"):
        raise typer.BadParameter("step must be build, upload or all")
    cfg = load_config(config_dir)
    out: dict = {}
    with RunContext(cfg, month) as ctx:
        st = PublishStage(ctx)
        if step in ("build", "all"):
            out["build"] = st.build()
        if step in ("upload", "all"):
            out["upload"] = st.upload_hf()
    typer.echo(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":  # pragma: no cover
    app()
