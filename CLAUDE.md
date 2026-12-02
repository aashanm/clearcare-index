# CLAUDE.md — conventions for Claude Code sessions on ClearCare Index

Read this first. Then read `docs/plan.md` (milestones and status), `docs/decisions.md`
(judgment calls already made) and `docs/findings.md` (data problems already found).

## Hard rules

1. **$0 budget.** Public GitHub repo, standard GitHub-hosted runners (6 h job, ~14 GB disk,
   <8 GB RAM), Hugging Face public datasets, GitHub Pages. No paid services, larger or
   self-hosted runners. Split big work into matrix jobs.
2. **Never store raw insurer (TiC) files**, not even in `cache/`. Stream, filter, discard.
   Hospital MRFs are also streamed; a temp file is allowed only when the format requires
   seeking (zip), and is deleted immediately after parsing.
3. **Public data only.** No credentials, PHI or proprietary data.
4. **Never invent URLs, schemas or field names.** Discover them from official sources
   (CMS GitHub specs, data.cms.gov catalog, `cms-hpt.txt`, insurer TOC files) and verify by
   fetching. If you cannot verify, leave a `TODO` and say so.
5. **Provenance on every record:** `source_url`, `fetched_at`, `source_sha256`,
   `parser_name`, `parser_version` (see `src/clearcare/provenance.py`).
6. **All network access goes through `clearcare.http.PoliteClient`** (User-Agent, robots.txt,
   per-host rate limit and single connection, retries/backoff, SHA-256, size guard).
   Never call `httpx`/`requests`/`curl` directly from pipeline code.
7. **Ask the user before any single download over 2 GB** (`large_download_bytes`), and
   before anything that could cost money. Exception: hospital MRFs have blanket approval
   (D-011); they are streamed with `allow_large=True`. Insurer files need a separate OK.
8. **Determinism.** Same source bytes + same parser version ⇒ byte-identical output. Sort
   before writing (`provenance.write_parquet(sort_by=...)`), no wall-clock values in rows
   except `fetched_at`, no unseeded randomness. Bump the parser's entry in
   `PARSER_VERSIONS` whenever its output can change.
9. **Failures are data.** Unreachable files, robots blocks, bad schemas → rows in an
   availability table, not exceptions that stop the run.
10. **Findings are the product.** When public data is broken or ambiguous, add an entry to
    `docs/findings.md` (what, where, evidence, impact) in addition to handling it in code.
11. **Judgment calls go in `docs/decisions.md`** (plan selection, name mapping, thresholds).

## Tooling

```bash
uv sync                          # Python 3.12 env from uv.lock
uv run ruff check . && uv run ruff format .
uv run mypy                      # lenient config in pyproject.toml
uv run pytest                    # offline; synthetic fixtures only
uv run pytest -m network         # optional live checks
uv run clearcare --help
```

## Code conventions

* Small, pure, composable functions; I/O at the edges. Parsers take a binary stream and
  yield plain dicts/rows; they do not fetch.
* Every parser has tests on synthetic fixtures in `tests/fixtures/` (tiny, hand-written,
  based on the official CMS templates/examples). Never commit real large files.
* Polars for tables, DuckDB/dbt for SQL transforms, Parquet (zstd) for all data.
* Config is pydantic-validated (`src/clearcare/config.py`); add new knobs there and in
  `config/*.yaml`, not as constants buried in code.
* Codes are strings. Never cast CPT/DRG/NPI/CCN/TIN to integers (leading zeros matter).
* CPT descriptors are AMA-copyrighted: store and publish codes and our own labels only.

## Data layout

`data/<YYYY-MM>/{reference,hospitals,tic,marts,reports}/*.parquet`, plus `manifest.json`
and `fetch_log.jsonl`. `data/` and `cache/` are git-ignored. See `src/clearcare/paths.py`.
