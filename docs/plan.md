# Plan: M0–M6

Status as of 2026-12-01. Each milestone ends with a checkpoint: what was built, test
results, sample output, open questions.

## Sources verified so far (fetched 2026-12-01)

| Need | Official source | How we find it | Verified |
|---|---|---|---|
| MRF specs | github.com/CMSgov/hospital-price-transparency @ `6855f04` | Git tree | v3.0.0 (current; CSV tall/wide + JSON schema) and v2.0.0, v2.1.0, v2.2.0, v2.2.1 (archive) |
| `cms-hpt.txt` spec | github.com/CMSgov/hpt-tool `src/pages/txt-generator.jsx` | Source | Keys: `location-name`, `source-page-url`, `mrf-url`, `contact-name`, `contact-email`; file at site root |
| MRF file naming | hpt-tool `src/pages/wizard.jsx` (45 CFR 180.50(d)(5)) | Source | `<EIN>[-<NPI>]_<name>_standardcharges.<csv/json>` |
| Hospital universe | POS "Hospital & other" (QIES) extract, Q3 2026 | data.cms.gov `data.json` catalog by title | 277 active CA short-term + 38 active CA critical access hospitals |
| CCN → NPI | Hospital Enrollments (2026-11-01) | Same catalog | 310 of those 315 CCNs have an enrollment NPI |
| NPI cross-check | NPPES V.2 monthly (Nov 2026, 1.08 GB zip / 11.8 GB CSV) | download.cms.gov NPI_Files.html | Streamed from the zip, never extracted |
| DRG benchmark | Medicare Inpatient Hospitals by Provider and Service (DY2024) | Same catalog | Columns `Rndrng_Prvdr_CCN`, `DRG_Cd`, `Avg_Mdcr_Pymt_Amt`, … |
| CPT benchmark | OPPS Addendum B, October 2026 | cms.gov quarterly addenda page | Behind the AMA CPT click-through license (accepted, D-010) |
| Shoppable list | CMS Shoppable Services Voluntary Sample File (70 services) | CMS HPT repo | 18 of our 24 panel codes are on it |

## M0: Repo skeleton (done, pending CI on GitHub)

* uv project (Python 3.12), ruff, mypy (lenient), pytest.
* `clearcare.http.PoliteClient`: User-Agent, robots.txt (RFC 9309), per-host interval and
  single connection, Crawl-delay, retries with backoff and Retry-After, manual redirects
  with robots checked per hop, streaming SHA-256, a 2 GiB guard.
* `clearcare.provenance`: provenance columns, parser-version registry, deterministic Parquet.
* `clearcare.config`: pydantic models for all four YAML files.
* CLI stub with every stage, CI workflow, monthly workflow skeleton, dbt skeleton.

## M1: Reference data and the California hospital universe

1. `reference.catalog`: read data.cms.gov `data.json`; pick, per dataset title, the latest
   vintage on or before the audit month; record URL + SHA-256 in `manifest.json`.
2. `reference.pos`: filter to CA, category 01, subtype 01/11, termination code 00.
3. `reference.enrollments`: CA rows of Hospital Enrollments (CCN, NPI, names, address, flags).
4. `reference.nppes`: stream the NPPES zip; keep type-2 NPIs with a 28*/27* taxonomy and a
   CA practice location (plus other-name and secondary-location reference files).
5. `crosswalk.hospital_ids`: CCN → NPI links with a confidence flag:
   `high` (CMS enrollment), `medium` (NPPES address + name match), `low` (NPPES name-only
   in the same city). TINs: left empty in M1; filled from MRF filenames (M2) and TiC (M3).
6. `reference.benchmarks`: DRG benchmarks per CCN (with CA-wide and national fallbacks)
   for the 5 panel DRGs; OPPS Addendum B rates for the panel CPTs once the license is OK'd.
7. `dim_hospital.parquet` + `reports/universe_qa.md`: counts, unmatched records,
   duplicates, POS vs enrollment disagreements.

## M2: Hospital price files

1. **Website discovery.** No federal dataset lists hospital websites. Candidate domains,
   in order: (a) domains in NPPES endpoint records for the hospital's NPIs (excluding
   vendor domains shared across unrelated organizations), (b) the CA state facility
   listing's contact-email domain, if the state portal comes back up, (c) a reviewed seed
   file `config/hospital_domains.yaml`. Every candidate is verified only by fetching
   `https://<domain>/cms-hpt.txt` and matching its entries to the hospital.
2. `hospitals.txtfile`: tolerant `cms-hpt.txt` parser that records every deviation from the
   spec as a finding.
3. Availability rows for every hospital: domain found, robots, txt status, MRF URL status,
   format, template version, schema validity, size, SHA-256.
4. Parsers for every CMS template version in the repo (v2.0.0–v2.2.1, v3.0.0) and all three
   layouts (CSV tall, CSV wide, JSON). They stream, keep only panel codes, and keep payer
   and plan rows. JSON uses ijson events, so header fields are captured wherever they appear.
5. `config/payer_rules.yaml`: regex rules map payer/plan names to our five insurers plus a
   line of business; unmapped names are logged with counts.
6. Run 10 sampled hospitals → checkpoint → run the rest → `fct_hospital_rates.parquet`,
   `reports/hospital_availability.md`, `reports/hospital_completeness.md`.

## Answers from the project owner (2026-12-02)

1. Public repo `aashanm/clearcare-index`: yes.
2. User-Agent contact: the repo URL only.
3. AMA CPT license: accepted (D-010).
4. Hospital MRFs over 2 GB: blanket approval (D-011).
5. Full M2 run: GitHub Actions (D-012).
6. CAHs: included and flagged (D-003).

## M3: Insurer Transparency in Coverage files (2026-12-03)

Schema: CMSgov/price-transparency-guide; tags up to v2.2.1 (files seen: v1.0.0 synthetic,
UHC 2.0.0, Cigna 2.2.1).

1. TOC sources, found on each insurer's own page and verified by fetching
   (`config/insurers.yaml`): UHC blob listing API (from the site's own JS), Cigna
   `static/mrf/latest.json` → TOC zip, Anthem monthly index (template from the site's JS;
   11.6 GB, read only until the selected parts are found). Blue Shield CA and Aetna:
   HealthSparq, blocked to automated clients (F-022), pending the owner.
2. Network selection (D-021): the most-referenced commercial network per insurer plus the
   most-referenced CA HMO file.
3. `tic.innetwork` streaming filter (D-022): element-start scanning, decodes only panel
   items, relevant rates and hospital provider groups; v1 inline groups and remote
   references; any section order; multi-member gzip.
4. `clearcare tic --step discover|matrix|fetch|combine`; Actions: one matrix job per host.
5. Outputs: `tic/tic_files.parquet`, `tic/hospital_ids.parquet`, `tic/fct_tic_rates.parquet`
   (negotiated price × hospital, with `match_basis`), `tic/tic_availability.parquet`,
   `reports/tic_availability.md`.

## M4: Normalize, match, score (2026-12-03)

`clearcare transform` writes `marts/_panel.parquet` and `marts/_networks.parquet` (selected
networks, primary flag, files read), runs `dbt build` (18 models, 5 data tests) and rewrites each
mart in a stable order with `run_month`, `transform_version` and `scoring_version`.

* `mart_key_comparison`: one row per hospital × network × code × rate class seen on either
  side, with each side's median/min/max, distinct counts, conflicts, ratio and band.
* `mart_pair_scores`: one row per hospital × selected network, with `relationship`, every
  component, the reweighted composite and `n_components`.
* `reports/scorecard.md`: per-insurer summary of primary networks and the pairs with rates
  on both sides.

Definitions are in D-023. The monthly workflow runs `transform` after both sides combine.
An end-to-end dbt test on a synthetic three-hospital month runs in CI.

## M5: Publish (2026-12-04)

`clearcare publish --step build|upload|all` builds `data/<month>/publish/dataset/` (six
allow-listed Parquet tables, a manifest and a Hugging Face dataset card) and
`data/<month>/publish/site/` (static scorecard page + mart downloads). The monthly
workflow's `publish` job uploads to Hugging Face when configured and hands the site to the
`pages` job (`actions/deploy-pages`). GitHub Pages is enabled with workflow builds:
https://aashanm.github.io/clearcare-index/. What is and is not published: D-026.
Waiting on the project owner: a Hugging Face account/org, then `publish.hf_repo` and the
`HF_TOKEN` secret.

## M6: Monthly automation (2026-12-04)

Cron `0 9 3 * *` on `.github/workflows/monthly.yml` (D-027): prepare → hospital MRF matrix
(16 shards) and insurer matrix (one job per host) in parallel → combine both sides →
transform (dbt) → publish (bundle, Hugging Face if configured) → pages. First scheduled run:
2027-01-03.
