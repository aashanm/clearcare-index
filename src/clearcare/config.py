"""Load and validate the YAML files in config/.

Every judgment call that changes outputs lives in config/ so it is versioned with the code.
This module turns those files into typed objects and fails loudly on anything malformed.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from clearcare import __version__

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_DIR = REPO_ROOT / "config"

MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")

CodeType = Literal["CPT", "HCPCS", "MS-DRG"]
Setting = Literal["inpatient", "outpatient"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- scope.yaml


class HospitalUniverse(_Strict):
    pos_category_code: str
    pos_subtype_codes: dict[str, str]
    pos_active_termination_code: str
    nppes_taxonomy_prefixes: list[str]
    general_acute_taxonomy_prefix: str


class Sample(_Strict):
    hospitals: int = Field(ge=1)
    seed: int


class Reference(_Strict):
    catalog_url: str
    datasets: dict[str, str]
    nppes_index_url: str


class HttpSettings(_Strict):
    user_agent: str
    contact_url: str | None = None
    min_interval_s: float = Field(ge=0.0)
    max_crawl_delay_s: float = Field(ge=0.0)
    timeout_s: float = Field(gt=0.0)
    max_retries: int = Field(ge=0)
    backoff_base_s: float = Field(ge=0.0)
    backoff_max_s: float = Field(ge=0.0)
    large_download_bytes: int = Field(gt=0)

    def rendered_user_agent(self) -> str:
        contact = f"; +{self.contact_url}" if self.contact_url else ""
        return self.user_agent.format(version=__version__, contact=contact)


class HospitalMatch(_Strict):
    min_score: float = Field(ge=0.0, le=2.0)
    high_score: float = Field(ge=0.0, le=2.0)


class HospitalDiscovery(_Strict):
    seed_domains_file: str
    vendor_domains: list[str]
    match: HospitalMatch
    shards: int = Field(ge=1, le=256)
    shard_time_budget_s: int = Field(ge=60, le=21000)
    max_mrf_bytes_note: str | None = None


class PublishSettings(_Strict):
    hf_repo: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    site_url: str
    repo_url: str


class Scope(_Strict):
    state: str = Field(min_length=2, max_length=2)
    hospital_universe: HospitalUniverse
    sample: Sample
    reference: Reference
    http: HttpSettings
    data_dir: str
    hospitals: HospitalDiscovery
    publish: PublishSettings


# --------------------------------------------------------------------- panel_codes.yaml


class PanelCode(_Strict):
    code: str
    code_type: CodeType
    setting: Setting
    group: str
    cms_shoppable: bool
    label: str
    benchmark: Literal["ipps_provider", "opps_addendum_b", "clfs"]

    @field_validator("code")
    @classmethod
    def _code_is_clean(cls, v: str) -> str:
        if v != v.strip() or not v:
            raise ValueError(f"panel code {v!r} has surrounding whitespace or is empty")
        return v

    @model_validator(mode="after")
    def _code_matches_type(self) -> PanelCode:
        if self.code_type == "MS-DRG" and not re.fullmatch(r"\d{3}", self.code):
            raise ValueError(f"MS-DRG {self.code!r} must be 3 digits")
        if self.code_type == "CPT" and not re.fullmatch(r"\d{4}[0-9A-Z]", self.code):
            raise ValueError(f"CPT {self.code!r} must be 5 characters")
        return self


class ProposedCode(_Strict):
    code: str
    code_type: CodeType
    reason: str


class Panel(_Strict):
    version: int
    codes: list[PanelCode]
    proposed: list[ProposedCode] = []

    @model_validator(mode="after")
    def _unique(self) -> Panel:
        keys = [(c.code_type, c.code) for c in self.codes]
        dupes = {k for k in keys if keys.count(k) > 1}
        if dupes:
            raise ValueError(f"duplicate panel codes: {sorted(dupes)}")
        return self

    def code_keys(self) -> set[tuple[str, str]]:
        return {(c.code_type, c.code) for c in self.codes}


# ------------------------------------------------------------------------ insurers.yaml


class TicNetwork(_Strict):
    """One in-network rate file (or a set of `_N_of_M` parts) chosen for the audit (D-021)."""

    id: str = Field(pattern=r"^[a-z0-9_]+$")
    label: str
    product: Literal["ppo", "epo", "pos", "hmo", "oap", "other"]
    # Matched against the file name (UHC blob name, Anthem file name) or the TOC description
    # (Cigna), with the "<YYYY-MM-01>_" prefix removed.
    match: str
    evidence: str


class TicSource(_Strict):
    """Where an insurer's table of contents is found. Every URL was read from the insurer's
    own public page or its JavaScript and verified by fetching (see `evidence`)."""

    kind: Literal["uhc_blob_listing", "cigna_toc_zip", "anthem_index", "pending"]
    url: str | None = None  # listing / lookup URL, or a template with {month}
    toc_member: str | None = None  # file inside the TOC zip (Cigna)
    evidence: str


class Insurer(_Strict):
    id: str = Field(pattern=r"^[a-z0-9_]+$")
    name: str
    source: TicSource
    networks: list[TicNetwork] = []


class OutOfScopeInsurer(_Strict):
    id: str
    name: str
    reason: str


class Insurers(_Strict):
    version: int
    insurers: list[Insurer]
    out_of_scope: list[OutOfScopeInsurer] = []

    def ids(self) -> list[str]:
        return [i.id for i in self.insurers]


# ------------------------------------------------------------------------- scoring.yaml

METRICS = (
    "availability",
    "completeness",
    "overlap",
    "concordance",
    "plausibility",
    "conflicts",
    "ghost_rates",
)


class ConcordanceBands(_Strict):
    exact_abs_usd: float = Field(ge=0)
    near_ratio: tuple[float, float]
    divergent_outside: tuple[float, float]

    @model_validator(mode="after")
    def _ordered(self) -> ConcordanceBands:
        lo_n, hi_n = self.near_ratio
        lo_d, hi_d = self.divergent_outside
        if not (0 < lo_d <= lo_n < 1 < hi_n <= hi_d):
            raise ValueError(
                "bands must satisfy 0 < divergent_lo <= near_lo < 1 < near_hi <= divergent_hi"
            )
        return self


class PlausibilityBands(_Strict):
    low: float = Field(gt=0)
    high: float = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> PlausibilityBands:
        if self.low >= self.high:
            raise ValueError("plausibility low must be < high")
        return self


class ConflictSettings(_Strict):
    distinct_rate_tolerance_usd: float = Field(ge=0)


class Bands(_Strict):
    concordance: ConcordanceBands
    plausibility_pct_of_medicare: PlausibilityBands
    conflicts: ConflictSettings


class RateTypes(_Strict):
    classes: list[str]
    dollar_comparable: list[str]
    reported_separately: list[str]


class Scoring(_Strict):
    version: int
    weights: dict[str, float]
    bands: Bands
    rate_types: RateTypes

    @field_validator("weights")
    @classmethod
    def _weights_valid(cls, w: dict[str, float]) -> dict[str, float]:
        if set(w) != set(METRICS):
            missing, extra = set(METRICS) - set(w), set(w) - set(METRICS)
            raise ValueError(
                f"weights must cover exactly {METRICS}; missing={missing} extra={extra}"
            )
        if any(v < 0 for v in w.values()):
            raise ValueError("weights must be non-negative")
        if not math.isclose(sum(w.values()), 1.0, abs_tol=1e-9):
            raise ValueError(f"weights must sum to 1.0, got {sum(w.values())}")
        return w


# ------------------------------------------------------------------------------ loading


class Config(_Strict):
    scope: Scope
    panel: Panel
    insurers: Insurers
    scoring: Scoring
    config_dir: Path


def _read_yaml(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return data


def load_config(config_dir: Path | str | None = None) -> Config:
    """Load every config file from `config_dir` (default: the repo's config/)."""
    d = Path(config_dir) if config_dir else DEFAULT_CONFIG_DIR
    return Config(
        scope=Scope.model_validate(_read_yaml(d / "scope.yaml")),
        panel=Panel.model_validate(_read_yaml(d / "panel_codes.yaml")),
        insurers=Insurers.model_validate(_read_yaml(d / "insurers.yaml")),
        scoring=Scoring.model_validate(_read_yaml(d / "scoring.yaml")),
        config_dir=d,
    )


def validate_month(month: str) -> str:
    """Return `month` if it is YYYY-MM, else raise ValueError."""
    if not MONTH_RE.fullmatch(month):
        raise ValueError(f"month must be YYYY-MM, got {month!r}")
    return month
