"""Resolve data.cms.gov datasets through its DCAT-US catalog (``data.json``).

In the catalog every vintage of a dataset is its own ``Dataset`` entry, titled
"<series> : <start date>", whose ``landingPage.title`` is the series title and whose
``temporal`` gives the period covered. Each has a CSV ``Distribution`` with a
``downloadURL``. (Verified against https://data.cms.gov/data.json on 2026-12-01.)

Rule (D-002): for audit month M, use the latest vintage whose temporal start date is on or
before the last day of M.
"""

from __future__ import annotations

import calendar
import json
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class CatalogPick:
    series_title: str
    vintage_title: str
    temporal_start: str
    temporal_end: str | None
    download_url: str
    modified: str | None
    dictionary_url: str | None

    def meta(self) -> dict[str, Any]:
        return {"resolved_by": "data.cms.gov/data.json", **asdict(self)}


class CatalogError(LookupError):
    pass


def month_end(month: str) -> str:
    y, m = (int(x) for x in month.split("-"))
    return f"{month}-{calendar.monthrange(y, m)[1]:02d}"


def load_catalog(raw: bytes) -> list[dict[str, Any]]:
    doc = json.loads(raw)
    datasets = doc.get("dataset")
    if not isinstance(datasets, list):
        raise CatalogError("catalog has no 'dataset' list")
    return datasets


def _csv_url(ds: dict[str, Any]) -> str | None:
    for dist in ds.get("distribution") or []:
        url = dist.get("downloadURL")
        if not url:
            continue
        if dist.get("mediaType") == "text/csv" or str(dist.get("format", "")).upper() == "CSV":
            return str(url)
    return None


def resolve(datasets: list[dict[str, Any]], series_title: str, month: str) -> CatalogPick:
    cutoff = month_end(month)
    candidates: list[tuple[str, dict[str, Any]]] = []
    for ds in datasets:
        landing = ds.get("landingPage") or {}
        if landing.get("title") != series_title:
            continue
        temporal = ds.get("temporal") or []
        start = temporal[0].get("startDate") if temporal else None
        if not start or start > cutoff:
            continue
        if _csv_url(ds):
            candidates.append((start, ds))
    if not candidates:
        raise CatalogError(f"no CSV vintage of {series_title!r} starting on or before {cutoff}")
    # Latest start wins; ties broken by 'modified' then title, so the choice is stable.
    candidates.sort(key=lambda c: (c[0], c[1].get("modified") or "", c[1].get("title") or ""))
    start, ds = candidates[-1]
    temporal = ds["temporal"][0]
    described = ds.get("describedBy") or {}
    url = _csv_url(ds)
    assert url is not None
    return CatalogPick(
        series_title=series_title,
        vintage_title=ds.get("title", ""),
        temporal_start=start,
        temporal_end=temporal.get("endDate"),
        download_url=url,
        modified=ds.get("modified"),
        dictionary_url=described.get("downloadURL"),
    )
