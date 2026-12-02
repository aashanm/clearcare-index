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
