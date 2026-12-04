"""Map MRF payer/plan names to our insurers and a line of business (config/payer_rules.yaml)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

from clearcare.config import DEFAULT_CONFIG_DIR


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    patterns: list[str]

    @field_validator("patterns")
    @classmethod
    def _compiles(cls, v: list[str]) -> list[str]:
        for p in v:
            re.compile(p, re.I)
        return v


class PayerRules(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: int
    insurers: list[_Rule]
    other_known: list[_Rule] = []
    lines_of_business: list[_Rule]
    products: list[_Rule] = []


def load_payer_rules(config_dir: str | Path | None = None) -> PayerRules:
    d = Path(config_dir) if config_dir else DEFAULT_CONFIG_DIR
    return PayerRules.model_validate(yaml.safe_load((d / "payer_rules.yaml").read_text()))


@dataclass(frozen=True)
class PayerMatch:
    insurer_id: str | None  # one of our five, else None
    other_payer_id: str | None  # recognised but out of scope (kaiser, medicare_ffs, ...)
    line_of_business: str


_FFS_LOB = {"medicare_ffs": "medicare_ffs", "medi_cal_ffs": "medicaid_ffs"}


class PayerMapper:
    def __init__(self, rules: PayerRules) -> None:
        def comp(rs: list[_Rule]) -> list[tuple[str, list[re.Pattern[str]]]]:
            return [(r.id, [re.compile(p, re.I) for p in r.patterns]) for r in rs]

        self._ins = comp(rules.insurers)
        self._other = comp(rules.other_known)
        self._lob = comp(rules.lines_of_business)
        self.version = rules.version
        self.match = lru_cache(maxsize=100_000)(self._match)

    @staticmethod
    def _first(rules: list[tuple[str, list[re.Pattern[str]]]], text: str) -> str | None:
        for rid, pats in rules:
            if any(p.search(text) for p in pats):
                return rid
        return None

    def _match(self, payer_name: str | None, plan_name: str | None) -> PayerMatch:
        text = f"{payer_name or ''} | {plan_name or ''}"
        ins = self._first(self._ins, text)
        other = None if ins else self._first(self._other, text)
        # Government fee-for-service is its own line of business, not "Medicare Advantage"
        # because the text contains "Medicare".
        lob = _FFS_LOB.get(other or "") or self._first(self._lob, text) or "commercial"
        return PayerMatch(ins, other, lob)


class ProductClassifier:
    """Product family of a payer/plan name (D-024): "hmo", "ppo" or "unspecified"."""

    def __init__(self, rules: PayerRules) -> None:
        self._rules = [(r.id, [re.compile(p, re.I) for p in r.patterns]) for r in rules.products]
        self.version = rules.version

    def family(self, payer_name: str | None, plan_name: str | None) -> str:
        text = f"{payer_name or ''} | {plan_name or ''}"
        hits = {rid for rid, pats in self._rules if any(p.search(text) for p in pats)}
        return hits.pop() if len(hits) == 1 else "unspecified"
