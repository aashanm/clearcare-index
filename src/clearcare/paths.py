"""Where a run's files live. All paths are derived from (data_dir, month).

data/
  <YYYY-MM>/
    manifest.json            inputs chosen for this month (URLs, SHA-256, vintages)
    fetch_log.jsonl          every request made, success or failure
    reference/               staged reference tables (Parquet)
    hospitals/               cms-hpt.txt discovery + MRF-derived tables (Parquet)
    tic/                     insurer-derived tables (Parquet; never raw files)
    marts/                   dbt outputs
    reports/                 QA and availability reports (Markdown + JSON)
cache/                       transient downloads; safe to delete; never published
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from clearcare.config import REPO_ROOT, validate_month


@dataclass(frozen=True)
class RunPaths:
    root: Path
    month: str

    @classmethod
    def for_month(cls, month: str, data_dir: str | Path = "data") -> RunPaths:
        validate_month(month)
        base = Path(data_dir)
        if not base.is_absolute():
            base = REPO_ROOT / base
        return cls(root=base, month=month)

    @property
    def run_dir(self) -> Path:
        return self.root / self.month

    def stage(self, name: str) -> Path:
        p = self.run_dir / name
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def manifest(self) -> Path:
        return self.run_dir / "manifest.json"

    @property
    def fetch_log(self) -> Path:
        return self.run_dir / "fetch_log.jsonl"

    @property
    def cache(self) -> Path:
        p = self.root.parent / "cache" if self.root.name == "data" else self.root / "_cache"
        p.mkdir(parents=True, exist_ok=True)
        return p
