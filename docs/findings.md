# Findings log

Problems in the public data that affect the audit. These are part of the product.
Each entry: what, where, evidence, impact, status.

## F-001 POS ownership code says "Federal" for non-federal hospitals

* **Where:** CMS POS Hospital & other extract, Q3 2026, `GNRL_CNTL_TYPE_CD`.
* **Evidence:** Only two active CA short-term hospitals are coded `05` (FEDERAL): CCN
  050125 "Regional Medical Center of San Jose" and CCN 050133 "Adventist Health and
  Rideout". Neither name suggests federal ownership. (Our understanding is that the first
  is county-owned and the second is a nonprofit system hospital. That is not verified
  against a primary source, so treat it as a lead.)
* **Impact:** Anyone applying the 45 CFR 180.30(b) federal exemption from POS ownership
  codes would wrongly exempt these hospitals. We don't use the code (D-008).
* **Status:** open; report to CMS.

## F-002 Hospital Enrollments lists one NPI even when a hospital has several

* **Where:** data.cms.gov Hospital Enrollments (2026-11-01).
* **Evidence:** 41 CA enrollments have `MULTIPLE NPI FLAG = Y`, but each row carries a
  single NPI. The others are not in the file.
* **Impact:** CCN→NPI links from enrollment alone are incomplete. Insurer TiC files key
  providers by NPI, so a missing NPI means missed matches. We add NPPES matching and the
  MRF's `type_2_npi` (v3.0.0+).
* **Status:** structural; mitigated.

## F-003 data.cms.gov Crawl-delay sits outside any user-agent group

* **Where:** https://data.cms.gov/robots.txt (2026-12-01).
* **Evidence:** `crawl-delay: 10` appears before the first `User-agent:` line. Standard
  parsers (Python `urllib.robotparser`) ignore it.
* **Impact:** Polite clients that rely on standard parsers would not honor CMS's request.
  We do (D-004).
* **Status:** handled.

## F-004 Medicare outpatient payment rates are gated behind a click-through license

* **Where:** cms.gov quarterly OPPS addenda. Addendum B downloads go through
  `/apps/ama/license.asp`, the AMA CPT "End User Point and Click Agreement".
* **Impact:** There is no unauthenticated, license-free, machine-readable source of
  Medicare's per-CPT outpatient rates. That complicates reproducible public benchmarks
  for exactly the codes price transparency is about.
* **Status:** license accepted for this project (D-010); still a finding, because a reproducible public benchmark should not need a click-through.

## F-005 California's open data portal was unreachable during the build

* **Where:** data.chhs.ca.gov (CKAN API). On 2026-12-01 every request returned a
  Cloudflare 302 to status.opengov.com.
* **Impact:** We couldn't use the state's licensed-facility listing (a cross-check for
  CCN, NPI and contact domain). We'll retry. This is not counted against any hospital.
* **Status:** transient; retry.

## F-006 The CMS shoppable-services list uses ranges in its code column

* **Where:** CMS Shoppable Services Voluntary Sample File: rows "81000 or 81001",
  "81002 or 81003", "84153–84154", "62322–62323".
* **Impact:** Minor. Tools that load the official list as one code per row will mis-parse
  four of the 70 services. We expand these explicitly if any are added to the panel.
* **Status:** noted.

## F-007 NPPES withholds every organization's EIN

* **Where:** NPPES Data Dissemination V.2, November 2026, column
  `Employer Identification Number (EIN)` (also `Parent Organization TIN`).
* **Evidence:** All 1,990,237 organization rows read; every one of the 3,290 CA hospital
  organizations we kept has the literal value `<UNAVAIL>`.
* **Impact:** The public NPI registry cannot link an NPI to a TIN, yet insurer TiC files
  identify providers by TIN + NPI. TINs have to come from the hospitals' own MRF file names
  (45 CFR 180.50(d)(5) requires the EIN there) and from the TiC files themselves.
* **Status:** structural; TINs filled in M2/M3.

## F-008 One NPI, several hospitals (CCNs)

* **Where:** Hospital Enrollments + NPPES, 2026-11.
* **Evidence:** NPI 1811946734 "SUTTER VALLEY HOSPITALS" is linked to three CCNs in three
  cities: 050014 (Jackson), 050108 (Sacramento), 050498 (Auburn). Loma Linda University
  Medical Center (050327) and Loma Linda University Children's Hospital (050778) share one
  street address and at least 20 NPIs.
* **Impact:** Insurer files key rates by NPI/TIN, not CCN. Where one NPI bills for several
  licensed hospitals, an insurer rate cannot be attributed to one hospital, and the two
  disclosures cannot be compared hospital by hospital. Scored pairs carry an
  `npi_shared_across_ccns` flag (M4).
* **Status:** structural; flagged.

## F-009 CMS-specified shoppable service 93000 has no hospital outpatient payment

* **Where:** OPPS Addendum B, October 2026: CPT 93000 (ECG with interpretation) has status
  indicator `M` (not paid under OPPS); 93005 (tracing only) has SI `Q1`, APC 5733, $60.27.
  77067 (screening mammography) has SI `A` (paid under a different fee schedule).
* **Impact:** 93000 is on CMS's list of 70 shoppable services that hospitals must display,
  but under Medicare hospitals bill the technical component (93005), not the global code.
  Expect hospital MRFs to list 93005 and insurer files to carry 93000 for physicians, so a
  93000-only comparison will show low overlap for reasons unrelated to transparency.
* **Status:** supports adding 93005 to the panel (D-005 suggestion).

## F-010 Five active hospitals have no Medicare enrollment record

* **Where:** POS Q3 2026 vs Hospital Enrollments 2026-11.
* **Evidence:** CCNs 050125 (Regional Medical Center of San Jose; also F-001), 050369
  (Emanate Health Queen of the Valley), 050587 (Loma Linda University Medical Center
  campus), 050616 (St. John's Hospital Camarillo) and 051306 (Glenn Medical Center, CAH)
  are active in POS with no enrollment row. Glenn Medical Center's CAH status was publicly
  reported as lost in 2025; a stale POS record is likely (not verified).
* **Impact:** These five hospitals' NPIs come from NPPES matching only (medium confidence).
  If POS is stale, they may not belong in the universe.
* **Status:** open; kept in the universe and flagged by `npi_link_confidence = medium`.

## F-011 OB DRGs have no hospital-level Medicare data in California

* **Where:** Medicare Inpatient Hospitals by Provider and Service, DY2024.
* **Evidence:** No CA hospital has a row for MS-DRG 807 or 788 (cells under 11 discharges
  are suppressed); the CA state rows have only 107 and 47 discharges.
* **Impact:** Plausibility checks for childbirth use the state-level average or none.
  As predicted in D-005.
* **Status:** handled (fallback to state, then national).

## F-012 Hospital websites block identified research crawlers

* **Where:** cms-hpt.txt discovery, 2026-12 run, 140 candidate domains.
* **Evidence:** HTTP 403 for `/cms-hpt.txt` (and often `/robots.txt`) on 13 domains:
  adventisthealth.org, avhospital.org, bannerhealth.com, bartonhealth.org, cchealth.org,
  cottagehealth.org, emanatehealth.org, enloe.org, henrymayo.com, mammothhospital.com,
  montagehealth.org, pihhealth.org, torrancememorial.org. HTTP 429 (after back-off and
  retries, at ≤1 request/s) on 4 HCA domains: hcahealthcare.com, goodsamsanjose.com,
  losrobleshospital.com, riversidecommunityhospital.com. Our User-Agent names the project
  and links to the public repo.
* **Impact:** 45 CFR 180.50(d)(6) requires the cms-hpt.txt file so that automated tools
  can find MRFs. A web-application firewall that rejects automated clients defeats that
  purpose. These hospitals appear as `not_found_by_discovery`, which is *our* status, not
  a compliance finding: a browser may see the file.
* **Status:** open; recorded per domain in `discovery_domains.parquet`. We do not spoof
  browser User-Agents.

## F-013 An MRF file name carries another hospital's NPI

* **Where:** `https://coastplazahospital.com/cms-hpt.txt`, entry "Coast Plaza Hospital".
* **Evidence:** the linked file is
  `760594558-1063412005_pipeline-health-system-holdings,-llc_standardcharges.csv`. NPI
  1063412005 belongs (per NPPES) to Memorial Hospital of Gardena (CCN 050468), another
  hospital of the same former owner, not to Coast Plaza (CCN 050771).
* **Impact:** a matcher that trusts file-name NPIs would assign Coast Plaza's prices to
  Gardena. We trust a file-name NPI only when the names do not contradict it (D-017).
  Gardena is `not_found_by_discovery`.
* **Status:** handled in code; report drafted 2026-12-03.

## F-014 cms-hpt.txt files that do not follow the format

* **Where / evidence** (2026-12, 81 domains with a parseable file, plus 7 that served HTML):
  * sutterhealth.org: UTF-16 LE with byte-order mark (28 entries). Plain UTF-8 tools
    see no `location-name:` keys at all.
  * health.ucsd.edu: UTF-8 byte-order mark (harmless to most parsers).
  * kp.org, eladh.com, madera.org, patientshospital.org, stjoe.org, vchca.org,
    whittierhospital.com: `/cms-hpt.txt` returns an HTML page (HTTP 200), typically the
    site's 404 page or home page. (Kaiser's real file is on
    healthy.kaiserpermanente.org.)
  * southwesthealthcare.com: the first entry's source page URL is on a line with no
    `source-page-url:` key.
  * dhs.lacounty.gov: a free-text banner precedes the first entry.
  * lompocvmc.com: the whole block (all five keys) on one line, separated by spaces, as
    if a web form turned newlines into spaces. A line-based parser sees one
    `location-name` whose value contains the other four keys, and no `mrf-url`.
    Parser 1.2.0 splits known keys that start mid-line (`multiple_keys_on_one_line`).
* **Impact:** strict parsers lose these hospitals. Ours is tolerant and records each
  deviation (`discovery_domains.deviations`), which the scorecard can show.
* **Status:** handled; deviations published.

## F-015 robots.txt unreachable on hospital domains

* **Where:** 14 domains: alamedahealthsystem.org, coalingaregional.com,
  colusamedicalcenter.com, dameron.org, hhs.sccgov.org, hidesertmedicalcenter.org,
  kdhcd.org, lacommunityhospital.com, laguna-honda.org, meememorial.org, ovhd.com,
  regionalmedicalsanjose.com, scvmc.org (Cloudflare 522), sjgh.org.
* **Evidence:** `/robots.txt` timed out, failed TLS/DNS, or returned 5xx after retries.
* **Impact:** our client does not fetch a site whose robots.txt it cannot read (RFC 9309
  treats 5xx as "disallow all"). Some may be transient; others are wrong candidate
  domains (we have no authoritative list of hospital websites, D-017).
* **Status:** open; retried every month.

## F-016 MRF file names: 30% do not follow the required pattern

* **Where:** 356 cms-hpt.txt entries with an `mrf-url`, 2026-12.
* **Evidence:** 249 (70%) match `<EIN>[-<NPI>]_<name>_standardcharges.<csv|json>`;
  106 include an NPI. Non-conforming examples: AHMC
  (`PricingTransparency-Seton_Medical_Center-3332-20260331190057.csv`), 24 links to a
  vendor `Reports.aspx` endpoint, 4 `.php` endpoints, 4 `.zip` archives, and a doubled
  extension (`..._standardcharges.csv.csv`, Community Memorial).
* **Impact:** the naming rule (45 CFR 180.50(d)(5)) is how users find a hospital's EIN
  without opening the file. Non-conforming names are recorded
  (`hospital_availability.filename_conforms`); the file is still parsed if usable.
* **Status:** recorded.

## F-017 A system price file with no entry for one of its hospitals

* **Where:** southwesthealthcare.com: the entry "Southwest Healthcare Inland Valley
  Hospital" links to `233059262_southwest-healthcare-system_standardcharges.csv` (a
  system-named file); the cms-hpt.txt has no entry for Southwest Healthcare Rancho Springs
  Hospital (CCN 050701), which the same system operates.
* **Impact:** Rancho Springs is reported `ambiguous` (its best candidates are sister
  campuses) and is not scored. Whether the system file covers Rancho Springs can only be
  checked from the file's own `location_name`/`hospital_address` header. TODO(M2 full
  run): check and update.
* **Status:** open.

## F-018 One item, several gross charges, told apart only in free text

* **Where:** Providence Santa Rosa Memorial Hospital JSON MRF (v3.0.0), 2026-12 sample.
* **Evidence:** item "HC CBC WITH DIFF AUTO" (HCPCS 85025, CDM Px00030014514) has two
  `standard_charges` objects with the same setting and payers: gross $3.78 with note
  "Gross Charge Type: CA SJH SENDOUT LAB …" and gross $416.00 with note "Gross Charge
  Type: NSM LOCATION (Unit Pr…". The same pattern appears for 80053.
* **Impact:** a 110× spread in the "gross charge" for one code at one hospital, with the
  distinguishing fact (which location or lab) only in `additional_generic_notes`. Any tool
  that keeps one row per code silently picks one. We keep both rows (no deduplication) and
  M4 metrics must treat them as separate charges.
* **Status:** handled (rows kept); M4 to report spread per hospital × code.

## F-019 A hospital system's robots.txt blocks its own price files

* **Where:** `https://www.ahmchealth.com/robots.txt` (AHMC Healthcare: Parkview, San
  Gabriel Valley, Greater El Monte, Seton, Seton Coastside and others).
* **Evidence:** `User-agent: *` / `Crawl-delay: 120` / `Disallow: /docs/`. All AHMC MRF
  URLs listed in its cms-hpt.txt are under `/docs/`
  (e.g. `/docs/PricingTransparency-Parkview_Community_Hospital_Medical_Center-…csv`).
  The robots.txt header says it was generated in 2013 for "temp sites".
* **Impact:** CMS requires MRFs to be accessible to automated searches (45 CFR
  180.50(d)(3)); this file tells every compliant crawler not to fetch them. ClearCare obeys
  robots.txt, so these hospitals are `mrf_unreachable` (`robots_disallowed`).
* **Status:** open; report drafted 2026-12-03.

## F-020 cms-hpt.txt points to MRF URLs that return 404

* **Where:** three Tenet hospitals whose cms-hpt.txt entries point to
  `mrfs.hyvehealthcare.com/TenetHealth/`:
  * dmc-modesto.com → `752918774_DoctorsMedicalCenterofModesto_standardcharges.json`
  * emanuelmedicalcenter.org → `752918774_EmanuelMedicalCenter_standardcharges.json`
  * doctorsmanteca.com → `752918966_DoctorsHospitalofManteca_standardcharges.json`
* **Evidence:** HTTP 404 on 2026-12-02 (sample run) and again on 2026-12-03 (HEAD). The
  four other Tenet URLs on the same host (Desert Regional, Hi-Desert, JFK Memorial,
  San Ramon) return 200; all four use lower-case hyphenated names
  (`752918809_san-ramon-regional-medical-center%2C-llc_standardcharges.json`), while all
  three broken ones use CamelCase names, which suggests the files were renamed on the host
  and the cms-hpt.txt entries were not updated (inference, not verified). Emanuel's and
  Modesto's file names share EIN 752918774. The three source pages
  (`/patients/pricing-info-estimates/hospital-pricing-information`) return 403 to our
  identified client, so we cannot check whether they link to a working file.
* **Impact:** the machine-readable path to these hospitals' prices is broken even though
  the cms-hpt.txt is in place; they are `mrf_unreachable` (`http_404`).
* **Status:** open; report to the hospitals drafted 2026-12-03.

## F-021 cms-hpt.txt contact email on a misspelled, non-existent domain

* **Where:** `https://ahmchealth.com/cms-hpt.txt`, entries "Seton Medical Center" and
  "Seton Medical Center Coastside".
* **Evidence:** `contact-email` is on `ahmcheatlh.com` (letters transposed); the other
  AHMC entries use `ahmchealth.com`. On 2026-12-03 `ahmcheatlh.com` had no MX and no A
  record, so mail to it cannot be delivered.
* **Impact:** the contact field exists so that people (and CMS) can report problems with
  the file; for these two hospitals it leads nowhere. We store only the contact email's
  domain (`txt_entries.contact_email_domain`), which is enough to detect this.
* **Status:** open; report drafted 2026-12-03 (to the AHMC contacts on the correct domain).

## F-022 Two insurers' files are reachable only through a bot-blocked JavaScript app

* **Where:** Blue Shield of California
  (`https://www.blueshieldca.com/en/home/help-and-resources/machine-readable-files` links to
  `web.healthsparq.com/healthsparq/public/#/one/insurerCode=BSCA_I&brandCode=BSCA/...`)
  and Aetna (`health1.aetna.com/app/public/#/one/insurerCode=AETNACVS_I...`), both on the
  HealthSparq platform.
* **Evidence (2026-12-03):** `web.healthsparq.com` answers our identified client with an
  Imperva/Incapsula challenge and HTTP 403 (its robots.txt URL returns the same challenge
  page). The Aetna page loads, but it is a JavaScript application whose file list comes
  from an API call, not from links in the page.
* **Impact:** no plain URL to the table of contents for automated, repeatable download.
  Other insurers (UHC, Cigna, Anthem) expose the TOC as a fetchable file. ClearCare does
  not bypass bot protection, so these two insurers are `pending` (D-021).
* **Status:** open; asked the project owner for the TOC URLs.

## F-023 UHC California TOC files: a future date and a placeholder plan ID

* **Where:** `2026-12-01_UnitedHealthcare-Benefits-Plan-of-California_index.json` and
  `2026-12-01_UnitedHealthcare-of-California_index.json` (UHC blob listing, 2026-12-03).
* **Evidence:** both files, posted for 2026-12-01, state `"last_updated_on": "2027-01-01"`.
  In the UnitedHealthcare of California file, reporting plans carry
  `"plan_id_type": "EIN", "plan_id": "EIN"`: the literal word, not an EIN. One in-network
  file name in it contains a Unicode replacement character
  (`..._INSURER_OPH-�-Optum-Physical-Health_OPH-193_...`).
* **Impact:** `last_updated_on` is how users judge freshness; a date in the future cannot be
  right. Without a real plan ID a plan sponsor or researcher cannot find "their" plan's files.
* **Status:** recorded.

## F-024 Anthem describes its own network files only as "In-Network Negotiated Rates Files"

* **Where:** `{month}-01_anthem_index.json.gz` (2026-12 index, first 16 MB read).
* **Evidence:** entries for Anthem Blue Cross California's own files
  (`2026-12_040_05C0_in-network-rates_N_of_10.json.gz` and others) have the description
  "In-Network Negotiated Rates Files", while out-of-area Blue plans' files in the same
  index are described as "<plan> : <network>" (e.g. "BS California : PPO Network").
* **Impact:** the description field is the only place a TOC names the network. Users must
  infer which file is which network from opaque codes (here, BCBS plan code 040, network
  05C0) and from the names of the plans that point to it (D-021).
* **Status:** recorded.

## F-025 UHC's California "Select Plus" file omits hospitals that bill UHC commercial plans

* **Where:** `2026-12-01_UnitedHealthcare-Benefits-Plan-of-California_Insurer_Select-Plus_657_in-network-rates.json.gz`
  (8.7 GiB gzip, 186 GB uncompressed; streamed in full on Actions run 47240997098).
* **Evidence:** the file lists 112 of the 315 California hospitals in its provider groups
  (by NPI or EIN). 75 hospitals whose own MRFs list UHC commercial rates, and that UHC's
  California HMO file does list, are absent. An independent check confirmed it: a
  bounded read of the file's first 200 MB compressed (all of `provider_references`, which
  ends at byte 31.7 M uncompressed, plus 5.5 GB of rates) found none of eight sampled
  hospitals' NPIs or EINs, while a control on three hospitals the pipeline did find
  matched all of them.
* **Impact:** "Select Plus 657" was chosen because it is the network most plans reference in
  the California entity's index (D-021), but it is not the network most of these
  hospitals contract under. Their UHC PPO rates are probably in another entity's file
  (e.g. a national UnitedHealthcare Insurance Company network). UHC Select Plus overlap is
  therefore near zero for reasons of network choice, not of data quality. The scorecard
  says so rather than scoring those pairs as disagreement (`relationship = hospital_only`).
* **Follow-up (2026-12-04):** UHC's product-wide files `UHIC_Insurer_Choice-Plus_C2` and
  `UHIC_Insurer_Options-PPO_P3` do list all eight sampled hospitals; UHIC's
  `Choice-Plus_8` and `Options-PPO_665` do not. 32 of the 75 hospitals name a UHC PPO plan
  in their own MRF (one names "Select Plus"). Which file a California employer's plan
  uses is only visible in that employer's own TOC.
* **Status:** addressed by D-025 (Choice Plus C2 added as UHC's primary network).

## F-026 One hospital system's UHC rates are uniformly ~24 % above UHC's own file

* **Where:** Community Regional Medical Center (050060), Clovis Community Medical Center
  (050492) and Fresno Surgical Hospital (050708) MRFs vs the UHC Select Plus file, 2026-12.
* **Evidence:** for each of nine panel codes the hospitals' UHC commercial rate (the same
  for their "PPO" and "HMO" plans, e.g. CPT 70553 at $4,525.75) is 1.17–1.25 × the UHC
  file's institutional rate for the same NPI; median 1.24, consistent across codes and
  across the three hospitals.
* **Impact:** a constant multiplier looks like two different contract years (an escalator)
  rather than random error; at least one of the two public files is out of date. Consumers
  using either file would see a price that differs from the other by about a quarter.
* **Status:** recorded; candidate for outreach once confirmed in the next monthly run.

## F-027 UHC's California HMO file gives 238 hospitals one identical set of facility rates

* **Where:** `2026-12-01_UnitedHealthcare-of-California_INSURER_FULL-OR-HMO-NETWORK_FL_in-network-rates.json.gz`.
* **Evidence:** provider group 0 lists the NPIs or EINs of 238 of the 315 California
  hospitals. Every institutional negotiated rate attached to it is one number for all of
  them: e.g. CPT 43239 $830, CPT 29881 $1,870, CPT 49505 $744 and ER visit CPT 99283
  $15. Hospitals' own MRFs list UHC HMO rates (plan names containing "HMO") a median
  3.4 × higher for the same codes (for 99283, a median $3,358); 77 % of compared keys
  are "divergent".
* **Impact:** a $15 facility rate for an emergency visit, identical at 238 hospitals, is not
  a plausible negotiated facility price. It is probably a placeholder or a delegated
  (capitated) arrangement reported as fee-for-service (`negotiation_arrangement` is
  `ffs`). The file does not give a consumer a usable HMO facility price. The mart now
  carries `t_max_group_hospitals` so blanket rates are visible next to every comparison.
* **Status:** recorded.
