"""M5 publish: allow-listed columns only, dataset card, static site."""

from __future__ import annotations

from pathlib import Path

import polars as pl

from clearcare.config import load_config
from clearcare.publish.site import gh_anchor, parse_findings, render_site
from clearcare.publish.stage import PublishStage, dataset_card, select_published

CFG = load_config()


def test_select_published_keeps_allow_list_order_and_skips_missing() -> None:
    df = pl.DataFrame({"b": [1], "description": ["CPT descriptor text"], "a": [2]})
    assert select_published(df, ["a", "b", "not_there"]).columns == ["a", "b"]


def test_findings_parse_and_anchor() -> None:
    md = (
        '# Findings\n\n## F-001 POS says "Federal" (x)\n\n* **Status:** open.\n\n'
        "## F-002 Second one\n\n* **Where:** here\n* **Status:** recorded.\n"
    )
    f = parse_findings(md)
    assert [x["id"] for x in f] == ["F-002", "F-001"]  # newest first
    assert f[1]["status"] == "open." and f[1]["anchor"] == "f-001-pos-says-federal-x"
    assert gh_anchor('F-025 UHC\'s California "Select Plus" file') == (
        "f-025-uhcs-california-select-plus-file"
    )


def test_dataset_card_has_configs_per_table() -> None:
    card = dataset_card("2026-12", {"hospital_scores": 3, "rate_comparison": 5}, "https://x")
    assert card.startswith("---\nlicense: cc-by-4.0")
    assert 'data_files: "*/hospital_scores.parquet"' in card and "| `rate_comparison` | 5 |" in card


def _scores() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "run_month": ["2026-12"] * 2,
            "ccn": ["050001", "050002"],
            "hospital_name": ["A <script>", "B"],
            "city": ["X", "Y"],
            "insurer_id": ["cigna", "cigna"],
            "network_id": ["cigna_pathwell_oap", "cigna_pathwell_oap"],
            "is_primary": [True, True],
            "relationship": ["both", "none"],
            "insurer_lists_hospital": [True, False],
            "scored": [True, False],
            "composite": [0.8, None],
            **{
                m: [0.5, None]
                for m in [
                    "availability",
                    "completeness",
                    "overlap",
                    "concordance",
                    "plausibility",
                    "conflicts",
                    "ghost_rates",
                ]
            },
        }
    )


def test_render_site_escapes_and_lists_scored_pairs_only(tmp_path: Path) -> None:
    comp = pl.DataFrame({"network_id": ["cigna_pathwell_oap"] * 2, "band": ["exact", "divergent"]})
    out = render_site(
        tmp_path,
        "2026-12",
        {"hospital_scores": _scores(), "rate_comparison": comp},
        CFG,
        findings_md="## F-001 Something broke\n* **Status:** open.\n",
    )
    page = out.read_text()
    assert "A &lt;script&gt;" in page and "<script>" in page  # data escaped, our script kept
    assert "050001" in page and "050002" not in page  # unscored pair not in the table
    assert "50%" in page  # 1 of 2 compared rates agree
    assert "docs/findings.md#f-001-something-broke" in page
    assert (tmp_path / ".nojekyll").exists()


def test_build_drops_unlisted_columns(tmp_path: Path) -> None:
    from clearcare.runctx import RunContext

    root = tmp_path / "data"
    run = root / "2026-12"
    (run / "hospitals").mkdir(parents=True)
    (run / "marts").mkdir()
    pl.DataFrame(
        {
            "ccn": ["050001"],
            "code": ["70553"],
            "code_type": ["CPT"],
            "description": ["AMA descriptor text"],
            "negotiated_dollar": [1.0],
            "mrf_row": [1],
        }
    ).write_parquet(run / "hospitals/fct_hospital_rates.parquet")
    _scores().with_columns(pl.lit("secret").alias("contact_name")).write_parquet(
        run / "marts/mart_pair_scores.parquet"
    )
    with RunContext(CFG, "2026-12", data_dir=root) as ctx:
        st = PublishStage(ctx)
        res = st.build()
        assert st.upload_hf()["status"] == "skipped"  # no repo / token configured
    ds = Path(res["dataset_dir"]) / "2026-12"
    rates = pl.read_parquet(ds / "hospital_rates.parquet")
    assert "description" not in rates.columns and rates["code"][0] == "70553"
    assert "contact_name" not in pl.read_parquet(ds / "hospital_scores.parquet").columns
    assert res["tables"]["insurer_rates"] == 0  # missing inputs are skipped, not fatal
    assert (Path(res["site_dir"]) / "data/2026-12/hospital_scores.csv").exists()
