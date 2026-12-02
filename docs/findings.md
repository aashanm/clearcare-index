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
