# ClearCare Index

An open-source, reproducible, monthly audit of how accurate and complete U.S. federally
mandated healthcare price disclosures are.

Hospitals must publish their negotiated rates under the Hospital Price Transparency rule
(45 CFR Part 180). Insurers must publish theirs under the Transparency in Coverage rule
(TiC). For the same hospital, insurer and service, both files describe the same contract,
so they should agree. ClearCare Index compares them and scores every hospital × insurer
pair on availability, completeness, overlap, concordance, plausibility, conflicts and
"ghost" rates.

**Status:** v1 is under construction (California only). See [docs/plan.md](docs/plan.md).

| Milestone | Scope | Status |
|---|---|---|
| M0 | Repo skeleton, polite HTTP client with provenance, config, CI | done |
| M1 | Reference data and the California hospital universe (`dim_hospital`) | done |
| M2 | Hospital price files (`fct_hospital_rates`, availability and completeness) | done; 2026-12: 167 of 315 files usable |
| M3 | Insurer TiC files (`fct_tic_rates`) | UHC, Cigna, Anthem done; Blue Shield CA and Aetna pending (F-022) |
| M4 | dbt models: normalize, match, score (`mart_key_comparison`, `mart_pair_scores`) | built; scored on the 2026-12 full run |
| M5 | Publish: Hugging Face dataset, scorecard site, methodology | built; Pages enabled, Hugging Face waiting on account |
| M6 | Monthly automation | built; cron on the 3rd of each month (first run 2027-01-03) |

## What it measures

For each hospital × insurer pair, each month:

| Metric | Definition |
|---|---|
| Availability | Both sides' files are reachable, parseable and valid against the schema |
| Completeness | Share of panel codes with a dollar rate, separately for the hospital and the insurer |
| Overlap | Share of match keys present in both sources |
| Concordance | Hospital rate ÷ insurer rate on overlapping keys; bands: exact (±$1), near (0.9–1.1×), divergent (outside 0.5–1.5×) |
| Plausibility | Rate as % of an approximate Medicare benchmark; flagged below 50% or above 800% |
| Conflicts | More than one distinct rate for the same match key |
| Ghost rates | Insurer rates for services the hospital's own file doesn't list, or that don't fit the facility type |

A composite 0–100 score is a weighted sum of the normalized components; the weights are in
[config/scoring.yaml](config/scoring.yaml) and every component is published with the score.

## Principles

* **$0 budget.** Free tiers only: public GitHub repo, standard GitHub Actions runners,
  Hugging Face public datasets, GitHub Pages.
* **Never store raw insurer files.** Stream, filter, discard. Only derived data is kept.
* **Public data only.** No credentials, PHI or proprietary data.
* **Provenance on every record:** source URL, fetch timestamp, file SHA-256, parser version.
* **Polite to source servers:** identifying User-Agent, robots.txt, per-host rate limits,
  retries with backoff.
* **Deterministic and versioned:** the same source bytes and parser version give the same output.
* **Findings are the product.** Broken or ambiguous public data is recorded in
  [docs/findings.md](docs/findings.md), not just fixed.

## Running it

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12.

```bash
uv sync                                   # install
uv run clearcare config-check             # validate config/*.yaml
uv run clearcare reference --month 2026-12
uv run clearcare universe  --month 2026-12
uv run clearcare hospitals --month 2026-12
```

Outputs land in `data/<YYYY-MM>/` as Parquet, with a `manifest.json` (inputs and their
SHA-256) and a `fetch_log.jsonl` (every request, success or failure).

Development:

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest                 # synthetic fixtures only; no network
uv run pytest -m network      # optional live checks against public endpoints
```

## Repository layout

```
config/            scope, services panel, insurers, scoring weights, payer-name rules
src/clearcare/     Python package (CLI, HTTP client, reference, hospitals, tic, ...)
dbt/               dbt-duckdb project: staging -> intermediate -> marts (from M4)
tests/fixtures/    tiny synthetic files; never real large files
docs/              plan, methodology, decisions log, findings log
```

## Data sources

All public. Discovery is from official indexes, never hard-coded guesses:

* CMS Provider of Services file and Hospital Enrollments (data.cms.gov DCAT catalog)
* NPPES monthly data dissemination file (download.cms.gov)
* Medicare Inpatient Hospitals by Provider and Service; OPPS Addendum B (approximate benchmarks)
* Hospital `cms-hpt.txt` files and the machine-readable files they list
* Insurer TiC table-of-contents files and the in-network files they list (M3)

## How to cite

> ClearCare Index contributors. *ClearCare Index: a reproducible audit of U.S. healthcare
> price transparency disclosures.* Version 0.1.0, 2026. Code: Apache-2.0. Data: CC BY 4.0.

A `CITATION.cff` and dataset DOI will be added at the first public data release (M5).

## License

Code: [Apache-2.0](LICENSE). Derived data: [CC BY 4.0](DATA_LICENSE).
CPT® codes are © American Medical Association. This project publishes codes and rates only,
never CPT descriptors.
