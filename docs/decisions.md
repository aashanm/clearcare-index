# Decisions log

Judgment calls that change outputs. Newest at the bottom. Each entry: context, decision,
alternatives, and how to revisit.

## D-001 Hospital universe source (2026-12-01)

**Decision.** The universe comes from the CMS Provider of Services "Hospital & other"
(QIES) extract: `STATE_CD = CA`, `PRVDR_CTGRY_CD = 01` (Hospital),
`PRVDR_CTGRY_SBTYP_CD ∈ {01, 11}`, `PGM_TRMNTN_CD = 00` (active). Code values come from
the POS record layout PDF that the catalog links to.
**Why.** POS is the authoritative CMS certification record and carries the CCN, which
every other CMS dataset keys on.
**Revisit** if CMS changes the extract or the layout.

## D-002 Reference vintages chosen by audit month (2026-12-01)

**Decision.** Reference files are found through the data.cms.gov DCAT catalog by dataset
title. For audit month M we use the latest vintage whose temporal start is on or before
the end of M. The chosen URL and SHA-256 go in `data/M/manifest.json`, and a replay reads
the manifest instead of re-resolving.
**Why.** No hard-coded URLs (they change every release), and past months stay reproducible.

## D-003 Critical access hospitals included and flagged (2026-12-01, approved 2026-12-02)

**Decision.** Include POS subtype 11 (CAH) alongside subtype 01 (short term), with a
`hospital_type` column. Scorecards can filter them out.
**Why.** CAHs are short-stay acute care hospitals subject to 45 CFR 180, and in rural
California they are often the only hospital. **Alternative:** subtype 01 only (277 hospitals).

## D-004 robots.txt semantics (2026-12-01)

**Decision.** Follow RFC 9309. A 2xx robots.txt is obeyed for the token `ClearCareIndex`
(else `*`). A 4xx robots.txt means no restrictions. A 5xx or unreachable robots.txt,
after retries, means the whole site is disallowed. That is recorded as availability
status `robots_unreachable`, not silently skipped. Crawl-delay is always honored,
including a Crawl-delay written outside any group (data.cms.gov does this). Delays above
30 s are logged.
**Why.** It is the published standard, and CMS requires MRFs to be accessible to
automated access, so robots blocks are themselves a finding.

## D-005 Services panel review against the CMS-specified shoppable services (2026-12-01)

**Source.** The 70 CMS-specified shoppable services as listed in CMS's Shoppable Services
Voluntary Sample File (CMS HPT repo @ `6855f04`).

**Finding.** 18 of the 24 panel codes are CMS-specified. These are not: MS-DRGs 807, 788,
871 and 392, and CPTs 99283 and 99284. That is fine for the MRF audit, because the MRF
must list *all* items and services (45 CFR 180.50). It matters only if we later audit
the consumer-friendly display.

**Suggestions (in `panel_codes.yaml: proposed`, not active):**

* Add **93005** (ECG tracing only). Hospitals bill the technical component; 93000 is the
  global code and is mostly billed by physicians, so hospital-side completeness on 93000
  may undercount. Consider keeping both and reporting which one each side uses.
* Add CMS-specified **MS-DRG 460** (spinal fusion) and **743** (uterine/adnexa
  procedures). These are high-volume elective commercial DRGs.
* Add **45385** (colonoscopy with polypectomy) and **70450** (CT head), both CMS-specified
  and high volume.
* Keep 807/788. Childbirth is the largest commercial inpatient category, but the
  Medicare benchmark for OB DRGs is unreliable (Medicare covers few births, and
  CMS suppresses cells with fewer than 11 discharges). Plausibility for OB DRGs will often
  be "no benchmark".

**Benchmark per code.** DRGs: IPPS provider-level average Medicare payment, falling back
to CA-wide, then national. Imaging, GI, procedures, ED: OPPS Addendum B national
unadjusted payment rate (labeled approximate; no wage-index adjustment in v1). Labs
(80053, 85025): the Clinical Laboratory Fee Schedule, because labs are not separately paid
under OPPS. Addendum B and CLFS sit behind the AMA CPT license (see plan, "Needs").

## D-006 Draft composite weights (2026-12-01)

Concordance 0.25, completeness 0.20, availability 0.15, overlap 0.15, plausibility 0.10,
conflicts 0.10, ghost rates 0.05. Concordance gets the most weight because agreement
between the two disclosures is the core question. Weights are config, not code; revisit
in M4 with real distributions.

## D-007 What the SHA-256 covers (2026-12-01)

The SHA-256 is of the response body as served, after removing HTTP `Content-Encoding`
(the file a browser would save). A `.gz` or `.zip` file is hashed in its compressed form.

## D-008 No exclusion by POS ownership code (2026-12-01)

45 CFR 180.30(b) exempts federally owned or operated hospitals. We do **not** exclude on
POS `GNRL_CNTL_TYPE_CD = 05` (Federal), because that code is wrong for at least two CA
hospitals (F-001). Federal facilities (e.g. Air Force hospitals) have a blank subtype in
POS and drop out under D-001 anyway.

## D-009 CPT descriptors are never stored (2026-12-01)

Panel labels in `panel_codes.yaml` are our own plain-language summaries. Hospital MRF
`description` text is kept only in the row-level fact (it is the hospital's own text) and
is never replaced with AMA descriptors.

## D-010 AMA CPT license accepted (2026-12-02)

The project owner accepted the AMA CPT "End User Point and Click Agreement" on CMS's site for
this project. The pipeline fetches OPPS Addendum B and the CLFS through the license URL, and
derived files keep **codes and payment rates only**, never CPT descriptors (D-009). Anyone
re-running the pipeline is accepting the same license; the README says so.

## D-011 Hospital MRFs over 2 GB: blanket approval (2026-12-02)

Hospital MRFs are streamed with `allow_large=True`: filtered as they arrive, never written
to disk whole (zip members are spooled to a temp file and deleted right after parsing). The
2 GiB guard still applies to every other download. Insurer (TiC) files are a separate
decision for M3.

## D-012 Full runs happen on GitHub Actions (2026-12-02)

Local runs are for development and the 10-hospital sample only. The full M2 run (and every
monthly run after it) runs on standard `ubuntu-latest` runners in the public repo,
`aashanm/clearcare-index`. The User-Agent contact is that repo URL (no email).

## D-013 DRG benchmark measure: average total payment (2026-12-02)

**Decision.** Use `Avg_Tot_Pymt_Amt` (Medicare payment + beneficiary cost sharing + other
primary payers), not `Avg_Mdcr_Pymt_Amt`. Order of preference per hospital: the hospital's
own CCN row when it has ≥ 11 discharges (always true, because smaller cells are
suppressed), then the CA row, then national.
**Why.** A commercial negotiated rate is the hospital's total payment for the case, so the
closest Medicare analogue is the total, not Medicare's share.
**Caveat.** IPPS amounts include outlier and IME/DSH add-ons; commercial DRG rates may not.
Plausibility bands (50–800%) are wide for this reason.

## D-014 CCN → NPI link methods and confidence (2026-12-02)

See `src/clearcare/crosswalk/hospital_ids.py`. High: Hospital Enrollments. Medium: NPPES
OSCAR identifier = CCN, or the same street address and ZIP plus a name match (containment
≥ 0.5 on distinctive tokens). Low: same address, different name; or same city with Dice
name similarity ≥ 0.8 after removing the city's own words. `dim_hospital.npis` holds
high + medium; `npis_all` adds low. Matching in M4 uses `npis` by default and reports
low-only matches separately.
**Why.** Hospitals bill under many NPIs (departments, labs, units); enrollment shows only
one (F-002). Address matching recovers most of them; name+city is kept only as a lead.

## D-015 NPPES vintage (2026-12-02)

Latest full monthly V.2 file whose release month is on or before the audit month (for
2026-12: November 2026). Weekly incremental files are not used.

## D-016 Benchmarks for 93000 and 77067 (2026-12-02)

None in v1. 93000 is not paid under OPPS (F-009) and 77067 is paid under the Physician Fee
Schedule (status indicator A). Plausibility for these two codes is reported as
`no_benchmark`. Adding the PFS would need its own (also AMA-licensed) RVU file. Revisit
if the panel changes.

## D-017 Finding hospital MRFs: candidate domains + cms-hpt.txt matching (2026-12-02)

No federal or reachable state dataset lists hospital websites. Candidates are
`config/hospital_domains.yaml` (hand-drafted, labelled *candidates, not facts*) plus the
registrable domains of NPPES Direct-messaging endpoints for each hospital's high/medium
NPIs, minus known EHR/HIE vendor domains (`scope.hospitals.vendor_domains`). For each
domain we fetch `https://<domain>/cms-hpt.txt`, then `https://www.<domain>/cms-hpt.txt`.
A domain is used only if a fetched file has an entry that matches a hospital.

Matching (`hospitals/discovery.py::match_entries`): IDF-weighted Dice between the
hospital's POS name (enrollment names at ×0.9) and the entry's `location-name`, best of
with and without the city's words; +0.25 if the domain starts with one of the hospital's
organization words (stoplist for generic words like "valley", "community"); +0.15 if the
city is in the location name. Accept when the MRF file-name NPI is one of the hospital's
NPIs (and Dice ≥ 0.3, see F-013), or domain affinity and Dice ≥ 0.45, or score ≥ 0.8
without affinity; an entry on another system's domain needs Dice ≥ 0.85. One entry per
hospital and one hospital per entry, assigned greedily best-first; a runner-up within
0.05 marks the match `ambiguous` (confidence low). Confidence: high = file-name NPI or
score ≥ 1.0; medium ≥ 0.9; else low.
**Why.** Manual review of every medium/low match and a sample of high matches in the
2026-12 run found no false positives after these rules; earlier, simpler rules matched
"Valley Presbyterian" to many hospitals and Sutter campuses to Kaiser entries.
**Consequence.** Hospitals not matched are `not_found_by_discovery`: a ClearCare gap,
never reported as hospital non-compliance.

## D-018 Code-type equivalence in hospital MRFs (2026-12-02)

A hospital row matches a panel CPT code when its code type is `CPT` or `HCPCS` (Level I
CPT codes are a subset of HCPCS and the templates allow either), and a panel MS-DRG when
its type is `MS-DRG` or `DRG`. `APR-DRG` and other groupers are never matched: the same
number means a different case in APR-DRG. DRG codes are normalised to three digits
(`0871` → `871`); CPT codes lose a trailing `.0` only when they are otherwise 5 characters.

## D-019 Payer names → insurers (2026-12-02)

`config/payer_rules.yaml`, versioned. Regex rules on `"<payer_name> | <plan_name>"`,
first match wins, in the order Blue Shield of California, Anthem Blue Cross, UHC, Aetna,
Cigna. "Blue Shield" maps to Blue Shield of California only if "Blue Cross" appears
nowhere in the text; "Blue Cross Blue Shield"/BCBS/BlueCard are recorded as out-of-area
BCBS plans, not either California Blue. Line of business from plan text (Medicare
Advantage, Medi-Cal/Medicaid, Covered California/exchange, workers' comp), default
commercial. Every unmapped payer string is written to `reports/payer_names_unmapped.csv`
with row counts so the rules grow from evidence.
**Caveat.** Hospitals use inconsistent payer labels (Health Net, IPAs, TPAs renting a
network). Rows not attributed to one of the five insurers are kept but not scored.

## D-020 Hospital MRF sharding on GitHub Actions (2026-12-02)

16 matrix jobs. The unit of sharding is the host: all URLs on one host go to one shard
(greedy balance by URL count), so parallel jobs never open more than one connection to a
hospital's server. Each shard stops starting downloads after 17,000 s (under the 6-hour
limit) and records the rest as `not_fetched_time_budget`.

## D-021 Which insurer files are audited (2026-12-03)

An insurer publishes thousands of in-network files (UHC: 8,309 on 2026-12-01). v1 audits
a small, documented set per insurer, listed with evidence in `config/insurers.yaml`:

1. Use the insurer's own TOC, found from its public Transparency in Coverage page and
   verified by fetching. Never a URL from memory or a third party.
2. Prefer the large-group commercial network that the most plans in the insurer's
   California TOC point to ("most-referenced" stands in for "representative"). Add the
   most-referenced California HMO network when it is a separate file.
3. Match networks by exact file name or TOC description (minus the date prefix), so a
   renamed file shows up as `not_found_in_toc` instead of being silently swapped.

Selected for 2026-12: UHC Select Plus 657 and UHC of California Full HMO (FL); Cigna
Pathwell OAP and Southern California HMO; Anthem Blue Cross CA network 05C0 (10 parts).
Plan counts and sizes are in the config. Blue Shield of California and Aetna are
`pending` (F-022).
**Caveat.** One network per product is not every plan. Scores are for "this network's
file", never "all of insurer X".

## D-022 Filtering insurer files without storing or fully parsing them (2026-12-03)

Files run to ~500 GB uncompressed (UHC, ~32:1 gzip). A token-by-token JSON parser in
Python is far too slow for a 6-hour runner, and storing the files is not allowed.
`tic.innetwork` scans the decompressed byte stream for the *start of each array element*
(`{"<first key>":`, read from the array's first element) and JSON-decodes only:
the head of each `in_network` item (to read its billing code), the negotiated-rate objects
of panel items, and the `provider_references` entries holding one of our hospital IDs.
A file whose first key could also open a nested object is reported `unsupported_layout`
rather than guessed at. Measured on synthetic data: ~200 MB/s overall and ~1 GB/s while
skipping items. Real December files: Cigna SoCal HMO (755 MB uncompressed) in 3.4 s.

**Hospital identity.** A provider group is a hospital's when it lists one of the
hospital's NPIs (high/medium CCN→NPI links, M1) or its EIN (the EIN in the file name of
the hospital's own MRF, M2). NPI matches win; an EIN match maps to every hospital whose
MRF carries that EIN (system EINs), and is labelled `match_basis = ein` so M4 can weigh
it. A rate that references a group applies to every provider in the group (TiC schema), so
one insurer rate can attach to many hospitals.
**Politeness.** One matrix job per host; files on a host run one after another.

## D-023 Matching and scoring definitions (2026-12-03)

Implemented in `dbt/` (staging → intermediate → marts), thresholds and weights from
`config/scoring.yaml` passed in as dbt vars. Every component is published next to the
composite.

**Match key:** hospital × network × code type × code × rate class.
* **Rate class.** A DRG dollar amount is a per-case payment however it is labelled, so on
  the hospital side DRG `fee_schedule`/`case_rate` → `case_rate`, CPT ones → `fee_schedule`.
  On the TiC side `per diem` → `per_diem`, `percentage` → `percent_of_charges`, and
  `negotiated`/`derived`/`fee schedule` → `case_rate` (DRG) or `fee_schedule` (CPT). Only
  dollar classes (`fee_schedule`, `case_rate`, `per_diem`) enter concordance.
* **Facility rates only.** Hospital standard charges are facility charges, so TiC rates
  with `billing_class = professional` are dropped.
* **Hospital side is per insurer, not per network.** Hospital MRFs name plans in free text
  that rarely identify a TiC network; every commercial row mapped to the insurer (D-019) is
  compared with each of that insurer's selected networks.
* **Compared values: the closest pair.** A hospital lists one rate per plan and the insurer
  one per provider group, and nothing public says which hospital plan is which network.
  The compared pair is the closest pair of distinct rates, one from each side (smallest
  relative difference; ties broken by value). The question is "does the hospital publish
  this network's rate under some plan?" Comparing medians was tried first and was wrong: on
  the full 2026-12 data a hospital listing two Anthem plans, one equal to Anthem's rate and
  one 1.4 × it, read as "apart". Each side's median, min and max and `ratio_of_medians`
  are published for context, and plausibility uses the medians.

**Components (pair = hospital × network):**
* availability = mean of (hospital MRF ok, every part of the network file read).
* completeness = (panel codes with a dollar rate on the hospital side + on the insurer
  side) / (2 × panel size).
* overlap = keys on both sides / keys on either side.
* concordance = keys in the exact or near band / keys compared (both sides, dollar class).
* plausibility = per-case/per-service dollar medians within 50–800 % of the Medicare
  benchmark / medians with a benchmark (both sides pooled).
* conflicts = 1 − keys with a within-plan (hospital) or within-provider-group (insurer)
  disagreement / keys on either side. Several rates under one insurer are normal (plans,
  TINs, modifiers); two rates for the *same* plan or group, code, class, setting and
  modifiers are not.
* ghost_rates = 1 − insurer dollar keys for codes the hospital's MRF does not list at all
  (any payer) / insurer dollar keys.
* overlap, concordance and ghost_rates need both files read. A missing file is scored once,
  under availability (and as zero coverage under completeness), not again as zero overlap.

**Relationship and composite.** `relationship` records the public evidence of a contract:
`both`, `hospital_only` (the hospital lists commercial rates for the insurer),
`insurer_only` (the network file lists the hospital in a provider group), `none` (both
files read, neither shows it), `unknown` (a file could not be read). Pairs with `none` are
published but not scored. The composite is the weighted mean of the components that could
be computed, reweighted over non-null ones; `n_components` says how many.

**Primary network.** The first network listed for an insurer in `config/insurers.yaml` is
its primary one (the most-referenced PPO/OAP file); headline tables use it, and HMO
networks are reported alongside.

**Caveats.** The hospital and insurer may publish different plans' rates for the same key,
so divergence is a finding to investigate, not proof of an error. EIN-only matches
(`match_basis = ein`) attach a system-wide rate to every hospital sharing the EIN.

## D-024 Pairing hospital plans with insurer network products (2026-12-04)

Owner decision (2026-12-04): map hospital plan names to a product so HMO comparisons are
fair. `config/payer_rules.yaml` `products` classifies each commercial
"<payer_name> | <plan_name>" as `hmo` or `ppo` (PPO, EPO, POS, open access/OAP,
Cigna "Pathwell"), from product words that appear literally in plan names. Text naming
both ("Hmo/Ppo") or neither ("All Commercial Plans", "Select") is `unspecified`. Brand
names whose product type was not verified stay unspecified.

* A hospital row is compared only with networks of a compatible family: HMO rows with HMO
  networks, PPO-family rows with PPO/EPO/POS/OAP networks, unspecified rows with all of
  the insurer's networks.
* Exclusion, not preference. Preferring product-specific rows was tried and was wrong:
  hospitals list several PPO-family plans for one insurer (e.g. Anthem "Select PPO", a
  narrower network), and a specific but different PPO plan then beat an exact match on
  "All Other Plans" (Anthem agreement fell from 86 % to 58 %). Specificity only breaks
  ties; `h_product_specific` says whether the matched hospital rate named the product.
* `reports/plan_products.csv` lists every name with its family and row counts, so the
  rules can be extended from evidence. In 2026-12: 12.7k HMO rows, 11.8k PPO-family rows,
  35.2k unspecified.

Effect on 2026-12: removing PPO rows from HMO comparisons did not change the UHC HMO
result (77 % divergent), which led to F-027.

## D-025 UHC: Choice Plus C2 added and made primary (2026-12-04)

Owner approval (2026-12-04) to add a second UHC PPO file. F-025 showed the California
entity's "Select Plus 657" file omits most hospitals that bill UHC PPO plans. Bounded
reads of each candidate's `provider_references` were checked against eight of those
hospitals' NPIs and TINs (plus three hospitals known to be present as controls):

| file | gzip | hospitals found (of 8) |
|---|---:|---:|
| `UnitedHealthcare-Benefits-Plan-of-California_Insurer_Select-Plus_657` | 8.7 GiB | 0 |
| `UnitedHealthcare-Insurance-Company_Insurer_Choice-Plus_8` (most referenced in UHIC's TOC) | 8.7 GiB | 0 |
| `UnitedHealthcare-Insurance-Company_Insurer_Options-PPO_665` | 8.9 GiB | 0 |
| `UHIC_Insurer_Options-PPO_P3` | 14.5 GiB | 8 |
| `UHIC_Insurer_Choice-Plus_C2` | 14.2 GiB | 8 |

`2026-12-01_UHIC_index.json` maps one "Choice-Plus" plan to C2 and one "Options-PPO" plan
to P3: product-wide files. C2 is added and listed first, so it is UHC's primary network;
Select Plus stays as a secondary. The "most-referenced network in the entity's TOC" rule
of D-021 picked files whose provider lists are about half the size of C2's (32 vs 72 MB
of `provider_references`), so for UHC coverage evidence overrides plan counts. Options
PPO P3 is a candidate for a later addition (hospitals name "Options PPO" plans too).

## D-026 What is published (2026-12-04)

`clearcare publish` writes allow-listed columns only (`src/clearcare/publish/stage.py`
`TABLES`), never whole tables:

* `hospital_scores`, `rate_comparison` (the marts), `hospital_rates`, `insurer_rates`
  (filtered facts with full provenance), `hospital_files`, `insurer_files`
  (availability).
* Not published: hospital MRF `description` text, which is often a verbatim CPT
  descriptor (D-009/D-010); `txt_entries` and any cms-hpt.txt contact field (staff
  names); internal match diagnostics; signed URLs (file URLs are stored without their
  query string since M3).
* Hugging Face: one folder per month (`YYYY-MM/`), a dataset card whose configs glob
  across months, CC BY 4.0. Uploads run only when `scope.yaml publish.hf_repo` is set and
  the `HF_TOKEN` secret exists (owner to create the account; Claude cannot sign up on
  someone's behalf).
* GitHub Pages: one static page (no external assets, works without JavaScript) plus CSV
  and Parquet downloads of the two marts. Sample runs never deploy.

## D-027 Monthly schedule (2026-12-04)

The monthly workflow runs at 09:00 UTC on the 3rd of each month and audits the current
month. Insurers post TiC files dated the 1st (UHC, Cigna) or keyed to the month (Anthem);
the 3rd leaves two days for late posting. A `setup` job resolves the month once (the
`month` input on manual runs, else the current UTC month) and every job reads it, so
artifact names agree across the run. Manual runs still accept any month and the
10-hospital sample flag; sample runs never deploy the site or upload to Hugging Face.
Everything stays on free GitHub-hosted runners in a public repository.
