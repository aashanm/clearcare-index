"""Command-line entry point: ``clearcare <stage> --month YYYY-MM``.

Stages run in order; each reads the previous stage's Parquet outputs from data/<month>/.

    reference   download + stage POS, Hospital Enrollments, NPPES, Medicare benchmarks   (M1)
    universe    build dim_hospital (CCN -> NPIs/TINs with confidence) + QA report       (M1)
    hospitals   cms-hpt.txt discovery, MRF parsing, fct_hospital_rates + reports         (M2)
    tic         insurer TOC discovery and streaming in-network filter                    (M3)
    transform   dbt build: normalize, match, metrics                                    (M4)
    publish     Hugging Face snapshot + site data                                       (M5)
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


def _not_yet(stage: str, milestone: str) -> None:
    typer.echo(f"`{stage}` is implemented in milestone {milestone}; nothing to do yet.", err=True)
    raise typer.Exit(code=2)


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
def hospitals(month: MonthOpt, config_dir: ConfigOpt = None) -> None:
    """Discover cms-hpt.txt files, parse hospital MRFs, build fct_hospital_rates."""
    load_config(config_dir)
    _not_yet("hospitals", "M2")


@app.command()
def tic(month: MonthOpt, config_dir: ConfigOpt = None) -> None:
    """Discover insurer TOC files and stream-filter in-network rate files."""
    load_config(config_dir)
    _not_yet("tic", "M3")


@app.command()
def transform(month: MonthOpt, config_dir: ConfigOpt = None) -> None:
    """Run dbt (normalize, match, metrics)."""
    load_config(config_dir)
    _not_yet("transform", "M4")


@app.command()
def publish(month: MonthOpt, config_dir: ConfigOpt = None) -> None:
    """Publish the monthly snapshot and site data."""
    load_config(config_dir)
    _not_yet("publish", "M5")


if __name__ == "__main__":  # pragma: no cover
    app()
