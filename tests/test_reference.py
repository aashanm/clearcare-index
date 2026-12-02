"""M1 reference parsers, crosswalk and run context, on synthetic fixtures."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import httpx
import polars as pl
import pytest

from clearcare.config import load_config
from clearcare.crosswalk.hospital_ids import build_links, summarize_links
from clearcare.crosswalk.universe import build_dim, derived_provenance
from clearcare.normalize import text
from clearcare.reference import benchmarks as bm
from clearcare.reference import catalog as cat
from clearcare.reference import nppes
from clearcare.reference.enrollments import read_enrollments
from clearcare.reference.pos import filter_universe, read_pos
from clearcare.reference.stage import pick_nppes_monthly
from clearcare.runctx import RunContext, SourceChanged

FIX = Path(__file__).parent / "fixtures" / "reference"
CFG = load_config()

# ----------------------------------------------------------------------------- text


def test_text_normalization():
    assert text.address_key("1111 Sonoma Avenue, Suite 200") == "1111 SONOMA"
    assert text.address_key("1111 N. Sonoma Ave") == "1111 SONOMA"
    assert text.address_key("PO Box 9") == ""
    assert text.zip5("94501-1234") == "94501"
    assert text.zip5("9450") == ""
    assert (
        text.name_similarity("Kaiser Foundation Hospital - San Jose", "KAISER FDN HOSP SAN JOSE")
        > 0.6
    )
    assert text.name_similarity("Alpha Community Hospital", "Beta Community Hospital") == 0.0
    # generic-only names fall back to all tokens
    assert text.name_similarity("Community Hospital", "Community Hospital") == 1.0
    # city words alone are not evidence
    la = frozenset({"LOS", "ANGELES"})
    assert text.name_similarity("Los Angeles Community Hospital", "County of Los Angeles", la) == 0
    assert text.name_similarity("Cedars Sinai Los Angeles", "CEDARS-SINAI MED CTR", la) == 1.0
    assert text.name_similarity("County of LA", "County of LA Auditor Controller") == 1.0
    assert text.name_similarity("County", "County Auditor Controller", dice=True) == 0.5


# -------------------------------------------------------------------------- catalog


def test_catalog_picks_latest_vintage_on_or_before_month():
    ds = cat.load_catalog((FIX / "catalog.json").read_bytes())
    pick = cat.resolve(ds, "Widget File", "2026-12")
    assert pick.download_url.endswith("widget_q3.csv")
    assert pick.temporal_start == "2026-07-01"
    assert pick.dictionary_url == "https://example.test/files/layout.pdf"
    assert cat.resolve(ds, "Widget File", "2026-06").download_url.endswith("widget_q2.csv")
    assert cat.resolve(ds, "Widget File", "2027-01").download_url.endswith("widget_2027q1.csv")


def test_catalog_errors_without_csv_or_vintage():
    ds = cat.load_catalog((FIX / "catalog.json").read_bytes())
    with pytest.raises(cat.CatalogError):
        cat.resolve(ds, "Gadget File", "2026-12")  # API only, no CSV
    with pytest.raises(cat.CatalogError):
        cat.resolve(ds, "Widget File", "2025-01")
    assert cat.month_end("2028-02") == "2028-02-29"


# ---------------------------------------------------------------------- POS, enroll


def test_pos_universe_filter():
    u = filter_universe(read_pos(FIX / "pos.csv"), "CA", CFG.scope.hospital_universe)
    assert u["ccn"].to_list() == ["050001", "050002", "051301"]
    row = u.filter(pl.col("ccn") == "051301").row(0, named=True)
    assert row["hospital_type"] == "critical_access"
    assert row["control_type"] == "hospital_district"
    # codes written without the leading zero ("1") are still recognised
    g = u.filter(pl.col("ccn") == "050002").row(0, named=True)
    assert g["hospital_type"] == "short_term" and g["address_key"] == "55 OAK"
    assert u.filter(pl.col("ccn") == "050001")["zip5"][0] == "94500"


def test_pos_missing_columns(tmp_path):
    p = tmp_path / "bad.csv"
    p.write_text("PRVDR_NUM,FAC_NAME\n1,x\n")
    with pytest.raises(ValueError, match="missing expected columns"):
        read_pos(p)


def test_enrollments_state_and_padding():
    e = read_enrollments(FIX / "enrollments.csv", "CA")
    assert e["ccn"].to_list() == ["050001", "051301"]  # "51301" zero-padded
    assert e.filter(pl.col("ccn") == "051301")["multiple_npi_flag"][0] is True


# --------------------------------------------------------------------------- NPPES


def _nppes_header() -> list[str]:
    h = [
        nppes.C_NPI, nppes.C_ENTITY, nppes.C_REPLACEMENT, nppes.C_EIN, nppes.C_LBN,
        nppes.C_OTHER_ORG, nppes.C_OTHER_ORG_TYPE, nppes.C_ADDR1, nppes.C_ADDR2,
        nppes.C_CITY, nppes.C_STATE, nppes.C_ZIP, nppes.C_PHONE, nppes.C_ENUM,
        nppes.C_UPDATED, nppes.C_DEACT_REASON, nppes.C_DEACT, nppes.C_REACT,
    ]  # fmt: skip
    for k in range(1, 16):
        h += [
            f"Healthcare Provider Taxonomy Code_{k}",
            f"Provider License Number_{k}",
            f"Healthcare Provider Primary Taxonomy Switch_{k}",
        ]
    for k in range(1, 51):
        h += [
            f"Other Provider Identifier_{k}",
            f"Other Provider Identifier Type Code_{k}",
            f"Other Provider Identifier State_{k}",
        ]
    h += [nppes.C_SUBPART, nppes.C_PARENT_LBN, nppes.C_PARENT_TIN]
    return h


def _nppes_row(header: list[str], **vals: str) -> list[str]:
    row = [""] * len(header)
    for k, v in vals.items():
        row[header.index(k)] = v
    return row


def _csv_bytes(header: list[str], rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue().encode()


def _make_nppes_zip(path: Path) -> Path:
    h = _nppes_header()
    T1, S1 = "Healthcare Provider Taxonomy Code_1", "Healthcare Provider Primary Taxonomy Switch_1"
    rows = [
        _nppes_row(h, **{nppes.C_NPI: "1000000001", nppes.C_ENTITY: "2", nppes.C_EIN: "<UNAVAIL>",
            nppes.C_LBN: "ALPHA VALLEY HEALTH SYSTEM", nppes.C_ADDR1: "100 MAIN ST",
            nppes.C_CITY: "SPRINGTOWN", nppes.C_STATE: "CA", nppes.C_ZIP: "945001111",
            T1: "282N00000X", S1: "Y"}),
        # individual: rejected by the byte-level filter
        _nppes_row(h, **{nppes.C_NPI: "1000000009", nppes.C_ENTITY: "1", nppes.C_STATE: "CA",
            T1: "282N00000X"}),
        # org with OSCAR id = CCN 050002 and a multi-line quoted name
        _nppes_row(h, **{nppes.C_NPI: "1000000003", nppes.C_ENTITY: "2",
            nppes.C_LBN: "GAMMA GENERAL\nHOSPITAL", nppes.C_ADDR1: "999 FAR AWAY BLVD",
            nppes.C_CITY: "OTHERTOWN", nppes.C_STATE: "CA", nppes.C_ZIP: "90001",
            T1: "282N00000X", S1: "Y", "Other Provider Identifier_1": "050002",
            "Other Provider Identifier Type Code_1": "06"}),
        # CA org, not a hospital taxonomy: dropped
        _nppes_row(h, **{nppes.C_NPI: "1000000004", nppes.C_ENTITY: "2", nppes.C_LBN: "LAB",
            nppes.C_STATE: "CA", T1: "291U00000X"}),
        # hospital in NV: dropped
        _nppes_row(h, **{nppes.C_NPI: "1000000005", nppes.C_ENTITY: "2", nppes.C_STATE: "NV",
            T1: "282N00000X"}),
        # psych unit at Alpha's address (different name), deactivated
        _nppes_row(h, **{nppes.C_NPI: "1000000006", nppes.C_ENTITY: "2",
            nppes.C_LBN: "SPRINGTOWN BEHAVIORAL UNIT", nppes.C_ADDR1: "100 Main Street",
            nppes.C_CITY: "SPRINGTOWN", nppes.C_STATE: "CA", nppes.C_ZIP: "94500",
            nppes.C_DEACT: "01/01/2025", T1: "273R00000X"}),
    ]  # fmt: skip
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("npidata_pfile_20050523-20261102.csv", _csv_bytes(h, rows))
        z.writestr("npidata_pfile_20050523-20261102_fileheader.csv", _csv_bytes(h, []))
        z.writestr(
            "othername_pfile_20050523-20261102.csv",
            _csv_bytes(
                ["NPI", "Provider Other Organization Name",
                 "Provider Other Organization Name Type Code", "Created Date"],
                [["1000000001", "ALPHA VALLEY MEDICAL CENTER", "3", "01/01/2010"],
                 ["1999999999", "NOT KEPT", "3", "01/01/2010"]],
            ),
        )  # fmt: skip
        z.writestr(
            "pl_pfile_20050523-20261102.csv",
            _csv_bytes(
                ["NPI", "Provider Secondary Practice Location Address- Address Line 1",
                 "Provider Secondary Practice Location Address-  Address Line 2",
                 "Provider Secondary Practice Location Address - City Name",
                 "Provider Secondary Practice Location Address - State Name",
                 "Provider Secondary Practice Location Address - Postal Code"],
                [["1000000003", "55 Oak Ave", "", "SPRINGTOWN", "CA", "945010000"]],
            ),
        )  # fmt: skip
        z.writestr(
            "endpoint_pfile_20050523-20261102.csv",
            _csv_bytes(
                ["NPI", "Endpoint Type", "Endpoint Type Description", "Endpoint", "Affiliation",
                 "Endpoint Description", "Affiliation Legal Business Name", "Use Code",
                 "Content Type"],
                [["1000000001", "DIRECT", "Direct", "records@direct.alphavalley.org", "N", "",
                  "", "", ""],
                 ["1000000001", "FHIR", "FHIR", "https://fhir.alphavalley.org/r4", "N", "", "",
                  "", ""]],
            ),
        )  # fmt: skip
    return path


def test_nppes_zip_parse(tmp_path):
    tables, stats = nppes.parse_nppes_zip(_make_nppes_zip(tmp_path / "n.zip"), "CA", ["28", "27"])
    org = tables["nppes_org"]
    assert org["npi"].to_list() == ["1000000001", "1000000003", "1000000006"]
    assert stats["kept"] == 3
    a = org.filter(pl.col("npi") == "1000000001").row(0, named=True)
    assert a["ein_raw"] == "<UNAVAIL>" and a["primary_taxonomy"] == "282N00000X"
    assert a["zip5"] == "94500" and a["address_key"] == "100 MAIN" and a["is_active"]
    g = org.filter(pl.col("npi") == "1000000003").row(0, named=True)
    assert g["oscar_ids"] == ["050002"] and g["legal_name"] == "GAMMA GENERAL\nHOSPITAL"
    assert org.filter(pl.col("npi") == "1000000006")["is_active"][0] is False
    assert tables["nppes_othername"]["npi"].to_list() == ["1000000001"]
    assert tables["nppes_location"]["address_key"].to_list() == ["55 OAK"]
    assert sorted(tables["nppes_endpoint"]["endpoint_domain"].to_list()) == [
        "direct.alphavalley.org",
        "fhir.alphavalley.org",
    ]


def test_iter_records_joins_quoted_newlines():
    data = b'"a","b\nc"\n"d","e"\n'
    assert list(nppes.iter_records(io.BytesIO(data))) == [b'"a","b\nc"\n', b'"d","e"\n']


# ------------------------------------------------------------------------ crosswalk


def test_build_links_and_dim(tmp_path):
    u = filter_universe(read_pos(FIX / "pos.csv"), "CA", CFG.scope.hospital_universe)
    e = read_enrollments(FIX / "enrollments.csv", "CA")
    t, _ = nppes.parse_nppes_zip(_make_nppes_zip(tmp_path / "n.zip"), "CA", ["28", "27"])
    links = build_links(u, e, t["nppes_org"], t["nppes_othername"], t["nppes_location"])
    got = {(r["ccn"], r["npi"], r["method"]): r["confidence"] for r in links.iter_rows(named=True)}
    assert got[("050001", "1000000001", "enrollment")] == "high"
    assert got[("050001", "1000000001", "nppes_address")] == "medium"
    assert got[("050002", "1000000003", "nppes_oscar")] == "medium"
    # secondary location at Gamma's address, name matches
    assert got[("050002", "1000000003", "nppes_address")] == "medium"
    # same address, unrelated name -> low
    assert got[("050001", "1000000006", "nppes_address_only")] == "low"
    # enrollment for the CAH, NPI not in NPPES extract
    assert got[("051301", "1000000002", "enrollment")] == "high"

    bridge = summarize_links(links, t["nppes_org"])
    b = {(r["ccn"], r["npi"]): r for r in bridge.iter_rows(named=True)}
    assert b[("050001", "1000000001")]["confidence"] == "high"
    assert b[("050001", "1000000001")]["methods"] == ["enrollment", "nppes_address"]
    assert b[("050001", "1000000006")]["npi_active"] is False
    assert b[("051301", "1000000002")]["in_nppes_extract"] is False

    bench = pl.DataFrame(schema=bm.BENCHMARK_SCHEMA)
    dim = build_dim(u, bridge, e, bench)
    d = {r["ccn"]: r for r in dim.iter_rows(named=True)}
    assert d["050001"]["npis"] == ["1000000001"]
    assert d["050001"]["npis_all"] == ["1000000001", "1000000006"]
    assert d["050001"]["npi_link_confidence"] == "high"
    assert d["050002"]["npi_link_confidence"] == "medium"
    assert d["050002"]["enrollment_npi"] is None
    assert d["051301"]["tins"] == []


def test_derived_provenance_is_order_independent():
    a = {"source_url": "u1", "fetched_at": "2026-01-01T00:00:00Z", "source_sha256": "aa"}
    b = {"source_url": "u2", "fetched_at": "2026-02-01T00:00:00Z", "source_sha256": "bb"}
    p1 = derived_provenance([a, b], "universe.dim_hospital")
    p2 = derived_provenance([b, a], "universe.dim_hospital")
    assert p1 == p2 and p1.fetched_at == "2026-02-01T00:00:00Z"


# ----------------------------------------------------------------------- benchmarks


def _zip(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, data)
        z.writestr("readme.pdf", b"%PDF-")
    return buf.getvalue()


def test_parse_addendum_b():
    raw = _zip("508-version_Addendum_B.txt", (FIX / "addendum_b.txt").read_bytes())
    df = bm.parse_addendum_b(raw, ["29881", "70553", "93000", "99999"], "2026Q4")
    rows = {r["code"]: r for r in df.iter_rows(named=True)}
    assert set(rows) == {"29881", "70553", "93000"}
    assert rows["29881"]["amount_usd"] == 3342.87 and rows["29881"]["apc"] == "5113"
    assert rows["93000"]["amount_usd"] is None and rows["93000"]["status_indicator"] == "M"
    assert "Short Descriptor" not in df.columns and "synthetic" not in str(df.to_dicts())


def test_parse_clfs_unmodified_rows_only():
    raw = _zip("PUF_CLFS.csv", (FIX / "clfs.csv").read_bytes())
    df = bm.parse_clfs(raw, ["80053", "85025"], "2026Q4")
    assert df.select("code", "amount_usd").rows() == [("80053", 10.56), ("85025", 7.77)]


def test_license_accept_form_and_links():
    form = bm.accept_form((FIX / "license_page.html").read_text())
    assert form.params == {"agree": "yes", "next": "Accept"}
    assert (
        form.url("https://www.cms.gov/license/ama?file=x")
        == "https://www.cms.gov/files/zip/October-2026-OPPS-Addendum-B.zip?agree=yes&next=Accept"
    )
    links = bm.license_links((FIX / "quarter_page.html").read_text())
    assert "http://www.cms.gov/apps/ama/license.asp?file=/files/zip/26clabq4.zip" in links
    assert all(not u.startswith(" ") for u in links)


def test_quarter_discovery():
    html = (FIX / "quarter_page.html").read_text()
    assert set(bm.addendum_b_page_paths(html)) == {(2026, 4), (2027, 1)}
    assert set(bm.clfs_page_paths(html)) == {(2026, 3), (2026, 4)}
    assert bm.quarters_back("2027-02", 3) == [(2027, 1), (2026, 4), (2026, 3)]


def test_pick_nppes_monthly():
    html = (FIX / "quarter_page.html").read_text()
    url, meta = pick_nppes_monthly(html, "https://download.cms.gov/nppes/NPI_Files.html", "2026-12")
    assert url == "https://download.cms.gov/nppes/NPPES_Data_Dissemination_November_2026_V2.zip"
    assert meta["release_month"] == "2026-11"
    url, _ = pick_nppes_monthly(html, "https://download.cms.gov/nppes/NPI_Files.html", "2026-10")
    assert url.endswith("October_2026_V2.zip")


# ------------------------------------------------------------------------ run context


def test_runctx_manifest_replay_and_source_change(tmp_path, make_client):
    body = {"v": b"version-1"}
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        calls.append(str(req.url))
        return httpx.Response(200, content=body["v"])

    client = make_client(handler)
    resolves = []

    def resolve():
        resolves.append(1)
        return "https://src.test/file.csv", {"vintage": "v1"}

    with RunContext(CFG, "2026-12", data_dir=tmp_path / "data", client=client) as ctx:
        a = ctx.input("thing", resolve, suffix=".csv")
        assert a.path.read_bytes() == b"version-1" and a.meta == {"vintage": "v1"}
    assert len(calls) == 1 and len(resolves) == 1

    # replay: cached file matches -> no request, no re-resolution
    with RunContext(CFG, "2026-12", data_dir=tmp_path / "data", client=client) as ctx:
        b = ctx.input("thing", resolve, suffix=".csv")
    assert len(calls) == 1 and len(resolves) == 1 and b.sha256 == a.sha256
    assert b.fetched_at == a.fetched_at

    # cache deleted and source changed -> refuse
    b.path.unlink()
    body["v"] = b"version-2"
    with (
        RunContext(CFG, "2026-12", data_dir=tmp_path / "data", client=client) as ctx,
        pytest.raises(SourceChanged),
    ):
        ctx.input("thing", resolve, suffix=".csv")

    # --refresh accepts the new bytes
    with RunContext(CFG, "2026-12", data_dir=tmp_path / "data", client=client, refresh=True) as ctx:
        c = ctx.input("thing", resolve, suffix=".csv")
    assert c.path.read_bytes() == b"version-2" and len(resolves) == 2
    log = (tmp_path / "data" / "2026-12" / "fetch_log.jsonl").read_text().splitlines()
    assert len(log) == 3  # every request logged, including the refused one
