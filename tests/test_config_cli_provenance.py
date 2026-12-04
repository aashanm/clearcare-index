from __future__ import annotations

import shutil
from pathlib import Path

import polars as pl
import pytest
import yaml
from typer.testing import CliRunner

from clearcare.cli import app
from clearcare.config import DEFAULT_CONFIG_DIR, load_config, validate_month
from clearcare.http import FetchRecord
from clearcare.provenance import PROVENANCE_COLUMNS, Provenance, stamp, write_parquet

runner = CliRunner()


# ------------------------------------------------------------------------------ config


def test_repo_config_loads():
    cfg = load_config()
    assert cfg.scope.state == "CA"
    assert len(cfg.panel.codes) == 24
    assert ("MS-DRG", "470") in cfg.panel.code_keys()
    assert abs(sum(cfg.scoring.weights.values()) - 1.0) < 1e-9
    assert "ClearCareIndex/" in cfg.scope.http.rendered_user_agent()


def _copy_config(tmp_path: Path) -> Path:
    d = tmp_path / "config"
    shutil.copytree(DEFAULT_CONFIG_DIR, d)
    return d


def _edit(path: Path, fn) -> None:
    data = yaml.safe_load(path.read_text())
    fn(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def test_weights_must_sum_to_one(tmp_path):
    d = _copy_config(tmp_path)
    _edit(d / "scoring.yaml", lambda s: s["weights"].__setitem__("availability", 0.5))
    with pytest.raises(ValueError, match=r"sum to 1\.0"):
        load_config(d)


def test_weights_must_cover_all_metrics(tmp_path):
    d = _copy_config(tmp_path)
    _edit(d / "scoring.yaml", lambda s: s["weights"].pop("ghost_rates"))
    with pytest.raises(ValueError, match="cover exactly"):
        load_config(d)


def test_duplicate_panel_code_rejected(tmp_path):
    d = _copy_config(tmp_path)
    _edit(d / "panel_codes.yaml", lambda p: p["codes"].append(dict(p["codes"][0])))
    with pytest.raises(ValueError, match="duplicate panel codes"):
        load_config(d)


def test_bad_drg_rejected(tmp_path):
    d = _copy_config(tmp_path)
    _edit(d / "panel_codes.yaml", lambda p: p["codes"][0].__setitem__("code", "0470"))
    with pytest.raises(ValueError, match="3 digits"):
        load_config(d)


def test_concordance_bands_ordered(tmp_path):
    d = _copy_config(tmp_path)
    _edit(
        d / "scoring.yaml",
        lambda s: s["bands"]["concordance"].__setitem__("near_ratio", [0.4, 1.1]),
    )
    with pytest.raises(ValueError, match="bands must satisfy"):
        load_config(d)


def test_unknown_key_rejected(tmp_path):
    d = _copy_config(tmp_path)
    _edit(d / "scope.yaml", lambda s: s.__setitem__("surprise", 1))
    with pytest.raises(ValueError):
        load_config(d)


@pytest.mark.parametrize("m", ["2026-12", "2027-01"])
def test_validate_month_ok(m):
    assert validate_month(m) == m


@pytest.mark.parametrize("m", ["2026-13", "2026-1", "26-01", "2026/01", ""])
def test_validate_month_bad(m):
    with pytest.raises(ValueError):
        validate_month(m)


# --------------------------------------------------------------------------------- cli


def test_cli_help_lists_stages():
    r = runner.invoke(app, ["--help"])
    assert r.exit_code == 0
    for stage in ("reference", "universe", "hospitals", "tic", "transform", "publish"):
        assert stage in r.output


def test_cli_config_check():
    r = runner.invoke(app, ["config-check"])
    assert r.exit_code == 0, r.output
    assert '"panel_codes": 24' in r.output


def test_cli_rejects_bad_month():
    r = runner.invoke(app, ["tic", "--month", "2026-13", "--step", "matrix"])
    assert r.exit_code != 0


def test_cli_publish_rejects_bad_step():
    r = runner.invoke(app, ["publish", "--month", "2026-12", "--step", "nope"])
    assert r.exit_code != 0


# -------------------------------------------------------------------------- provenance


def _rec(complete=True) -> FetchRecord:
    return FetchRecord(
        url="https://h.example/f.csv",
        final_url="https://h.example/f.csv",
        status_code=200,
        fetched_at="2026-12-01T00:00:00Z",
        content_type="text/csv",
        content_length=3,
        etag=None,
        last_modified=None,
        attempts=1,
        sha256="ab" * 32 if complete else None,
        n_bytes=3,
        complete=complete,
    )


def test_provenance_requires_complete_fetch():
    with pytest.raises(ValueError):
        Provenance.from_fetch(_rec(complete=False), "reference.pos")


def test_stamp_and_deterministic_write(tmp_path):
    prov = Provenance.from_fetch(_rec(), "reference.pos")
    df = pl.DataFrame({"ccn": ["050002", "050001"], "x": [2, 1]})
    out = stamp(df, prov)
    assert set(PROVENANCE_COLUMNS) <= set(out.columns)
    assert out["parser_version"].to_list() == ["1.0.0", "1.0.0"]
    p1 = write_parquet(out, tmp_path / "a.parquet", sort_by=["ccn"])
    p2 = write_parquet(out.reverse(), tmp_path / "b.parquet", sort_by=["ccn"])
    assert p1.read_bytes() == p2.read_bytes()
    assert pl.read_parquet(p1)["ccn"].to_list() == ["050001", "050002"]
