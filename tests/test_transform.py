"""M4 transform: pure helpers, plus one end-to-end dbt build on a tiny synthetic month."""

from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest

from clearcare.config import METRICS, load_config
from clearcare.transform import TIC_RATES_SCHEMA, dbt_vars, networks_frame, panel_frame

CFG = load_config()


def test_dbt_vars_come_from_scoring_yaml() -> None:
    v = dbt_vars(CFG, "2026-12", Path("/d"))
    b = CFG.scoring.bands
    assert (v["near_lo"], v["near_hi"]) == tuple(b.concordance.near_ratio)
    assert v["plaus_hi"] == b.plausibility_pct_of_medicare.high
    assert {f"w_{m}" for m in METRICS} <= set(v)
    assert abs(sum(v[f"w_{m}"] for m in METRICS) - 1) < 1e-9
    assert v["distinct_tol"] > 0


def test_panel_and_networks_frames() -> None:
    assert panel_frame(CFG).height == len(CFG.panel.codes)
    avail = pl.DataFrame(
        {
            "network_id": ["cigna_socal_hmo", "anthem_ca_05c0", "anthem_ca_05c0"],
            "status": ["ok", "ok", "http_403"],
            "complete": [True, True, None],
        }
    )
    n = networks_frame(CFG, avail)
    row = {r["network_id"]: r for r in n.iter_rows(named=True)}
    assert (row["cigna_socal_hmo"]["files_ok"], row["cigna_socal_hmo"]["files_total"]) == (1, 1)
    assert (row["anthem_ca_05c0"]["files_ok"], row["anthem_ca_05c0"]["files_total"]) == (1, 2)
    assert row["cigna_pathwell_oap"]["files_total"] == 0
    # first network listed per insurer is primary
    assert row["cigna_pathwell_oap"]["is_primary"] and not row["cigna_socal_hmo"]["is_primary"]
    assert {r["insurer_id"] for r in n.iter_rows(named=True)} == {"anthem_bc_ca", "uhc", "cigna"}


# ----------------------------------------------------------------- end-to-end (dbt)

SHA = "0" * 64


def _hosp_row(ccn: str, plan: str, code_type: str, code: str, rate_type: str, usd: float) -> dict:
    return {
        "ccn": ccn,
        "insurer_id": "cigna",
        "line_of_business": "commercial",
        "code_type": code_type,
        "code": code,
        "setting": "outpatient" if code_type == "CPT" else "inpatient",
        "payer_name": "Cigna",
        "plan_name": plan,
        "modifiers": None,
        "rate_type": rate_type,
        "negotiated_dollar": usd,
        "negotiated_percentage": None,
        "mrf_url": f"https://h{ccn}.example/mrf.csv",
        "source_sha256": SHA,
    }


def _tic_row(ccn: str, code_type: str, code: str, usd: float, group: int = 1) -> dict:
    return {
        "ccn": ccn,
        "insurer_id": "cigna",
        "network_id": "cigna_socal_hmo",
        "product": "hmo",
        "panel_code_type": code_type,
        "panel_code": code,
        "billing_class": "institutional",
        "setting": None,
        "negotiated_type": "negotiated",
        "match_basis": "npi",
        "billing_code_modifier": None,
        "service_code": None,
        "provider_group_id": group,
        "tin_value": "123456789",
        "negotiated_rate": usd,
        "file_url": "https://insurer.example/socal.json.gz",
        "source_sha256": SHA,
    }


def _write(root: Path, rel: str, df: pl.DataFrame) -> None:
    p = root / "2026-12" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(p)


@pytest.fixture
def synthetic_month(tmp_path: Path) -> Path:
    """Hospitals A (MRF ok, in the Cigna SoCal HMO file), B (MRF ok, no Cigna anywhere),
    C (MRF unreachable)."""
    root = tmp_path / "data"
    _write(
        root,
        "reference/dim_hospital.parquet",
        pl.DataFrame(
            {
                "ccn": ["050001", "050002", "050003"],
                "hospital_name": ["A", "B", "C"],
                "city": ["X"] * 3,
                "hospital_type": ["short_term"] * 3,
            }
        ),
    )
    _write(
        root,
        "hospitals/hospital_availability.parquet",
        pl.DataFrame(
            {
                "ccn": ["050001", "050002", "050003"],
                "availability_status": ["ok", "ok", "mrf_unreachable"],
                "identity_check": ["npi_match", "npi_match", None],
            }
        ),
    )
    _write(
        root,
        "reference/benchmarks.parquet",
        pl.DataFrame(
            {
                "code_type": ["MS-DRG", "CPT"],
                "code": ["470", "70553"],
                "benchmark_source": ["ipps_national", "opps_addendum_b"],
                "geo_level": ["national", "national"],
                "geo_code": [None, None],
                "amount_usd": [15000.0, 500.0],
            }
        ),
    )
    hosp = [
        _hosp_row("050001", "P1", "MS-DRG", "470", "case_rate", 30000.0),
        _hosp_row("050001", "P2", "MS-DRG", "470", "fee_schedule", 30000.0),
        _hosp_row("050001", "P1", "CPT", "70553", "fee_schedule", 1000.0),
        # a second plan at 1400: the median (1200) would read as "apart"; the closest
        # pair (1000 vs 950) is "near"
        _hosp_row("050001", "P2", "CPT", "70553", "fee_schedule", 1400.0),
        # one plan, two prices for the same code: a conflict
        _hosp_row("050001", "P1", "CPT", "74177", "fee_schedule", 500.0),
        _hosp_row("050001", "P1", "CPT", "74177", "fee_schedule", 700.0),
        # a PPO-only rate: compared with the Pathwell OAP network, never with the HMO one
        _hosp_row("050001", "Cigna PPO", "CPT", "77067", "fee_schedule", 300.0),
        # B lists another payer only
        {**_hosp_row("050002", "Q", "CPT", "70553", "fee_schedule", 800.0), "insurer_id": None},
    ]
    _write(root, "hospitals/fct_hospital_rates.parquet", pl.DataFrame(hosp))
    tic = [
        _tic_row("050001", "MS-DRG", "470", 30000.5),  # exact (within $1)
        _tic_row("050001", "CPT", "70553", 950.0),  # ratio 1.05: near
        _tic_row("050001", "CPT", "72148", 400.0),  # hospital does not list 72148: ghost
        _tic_row("050001", "CPT", "77067", 300.0),  # only the hospital's PPO row has 77067
    ]
    _write(root, "tic/fct_tic_rates.parquet", pl.DataFrame(tic, schema=TIC_RATES_SCHEMA))
    _write(
        root,
        "tic/tic_hospital_groups.parquet",
        pl.DataFrame(
            {
                "insurer_id": ["cigna"],
                "network_id": ["cigna_socal_hmo"],
                "part": [1],
                "file_url": ["https://insurer.example/socal.json.gz"],
                "provider_group_id": [1],
                "ccn": ["050001"],
                "match_basis": ["npi"],
                "tin_value": ["123456789"],
                "business_name": ["A"],
                "network_name": [None],
            }
        ),
    )
    _write(
        root,
        "tic/tic_availability.parquet",
        pl.DataFrame({"network_id": ["cigna_socal_hmo"], "status": ["ok"], "complete": [True]}),
    )
    return root


def test_transform_end_to_end(synthetic_month: Path) -> None:
    pytest.importorskip("dbt.cli.main")
    from clearcare.runctx import RunContext
    from clearcare.transform import TransformStage

    with RunContext(CFG, "2026-12", data_dir=synthetic_month) as ctx:
        out = TransformStage(ctx).run()
    marts = synthetic_month / "2026-12" / "marts"
    n_nets = sum(len(i.networks) for i in CFG.insurers.insurers)
    assert out["marts"]["mart_pair_scores"] == 3 * n_nets

    k = pl.read_parquet(marts / "mart_key_comparison.parquet").filter(
        (pl.col("ccn") == "050001") & (pl.col("network_id") == "cigna_socal_hmo")
    )
    band = {r["code"]: r["band"] for r in k.iter_rows(named=True)}
    assert band == {"470": "exact", "70553": "near", "72148": None, "74177": None, "77067": None}
    mammo = k.filter(pl.col("code") == "77067").row(0, named=True)
    assert mammo["h_value"] is None and mammo["t_value"] is None and mammo["t_median"] == 300.0
    drg = k.filter(pl.col("code") == "470").row(0, named=True)
    assert drg["rate_class"] == "case_rate" and drg["h_n_plans"] == 2  # "fee schedule" DRG too
    assert k.filter(pl.col("code") == "74177")["h_n_conflicting"][0] == 1
    mri = k.filter(pl.col("code") == "70553").row(0, named=True)
    assert (mri["h_value"], mri["t_value"], mri["h_median"]) == (1000.0, 950.0, 1200.0)

    s = pl.read_parquet(marts / "mart_pair_scores.parquet")
    row = {(r["ccn"], r["network_id"]): r for r in s.iter_rows(named=True)}
    a = row[("050001", "cigna_socal_hmo")]
    assert a["relationship"] == "both" and a["scored"]
    assert a["availability"] == 1.0
    assert a["overlap"] == pytest.approx(2 / 5)
    assert a["concordance"] == 1.0
    assert a["conflicts"] == pytest.approx(1 - 1 / 5)
    assert a["ghost_rates"] == pytest.approx(1 - 1 / 4)  # 77067 is listed (for PPO): no ghost
    w = CFG.scoring.weights
    comps = {m: a[m] for m in METRICS if a[m] is not None}
    expect = sum(w[m] * v for m, v in comps.items()) / sum(w[m] for m in comps)
    assert a["composite"] == pytest.approx(expect) and a["n_components"] == len(comps)

    # B: both files read, neither shows a Cigna contract -> kept, not scored
    b = row[("050002", "cigna_socal_hmo")]
    assert b["relationship"] == "none" and not b["scored"] and b["composite"] is None
    # A x Pathwell OAP: no Pathwell file was read -> unknown, scored, cross-source null
    ap = row[("050001", "cigna_pathwell_oap")]
    assert ap["relationship"] == "unknown" and ap["availability"] == 0.5
    assert ap["overlap"] is None and ap["concordance"] is None
    oap = pl.read_parquet(marts / "mart_key_comparison.parquet").filter(
        (pl.col("ccn") == "050001") & (pl.col("network_id") == "cigna_pathwell_oap")
    )
    assert "77067" in oap["code"].to_list()  # the PPO row does describe the OAP network
    pp = pl.read_parquet(marts / "_plan_products.parquet")
    fam = {r["plan_name"]: r["product_family"] for r in pp.iter_rows(named=True)}
    assert fam["Cigna PPO"] == "ppo" and fam["P1"] == "unspecified"
    # C: hospital MRF unreachable
    c = row[("050003", "cigna_socal_hmo")]
    assert c["relationship"] == "unknown" and c["availability"] == 0.5
    assert (synthetic_month / "2026-12" / "reports" / "scorecard.md").exists()
    # deterministic: a second run writes identical bytes
    first = (marts / "mart_pair_scores.parquet").read_bytes()
    with RunContext(CFG, "2026-12", data_dir=synthetic_month) as ctx:
        TransformStage(ctx).run()
    assert (marts / "mart_pair_scores.parquet").read_bytes() == first
