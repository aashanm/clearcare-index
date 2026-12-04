"""M2 tests: hospital MRF parsers, cms-hpt.txt, file names, payer rules, matcher, fetch."""

from __future__ import annotations

import gzip
import io
import zipfile
from pathlib import Path

import httpx
import polars as pl
import pytest

from clearcare.hospitals import mrf
from clearcare.hospitals.discovery import ENTRY_SCHEMA, match_entries, registrable
from clearcare.hospitals.fetch import assign_shards, process_mrf
from clearcare.hospitals.payers import PayerMapper, load_payer_rules
from clearcare.hospitals.txtfile import parse_mrf_filename, parse_txt

FIX = Path(__file__).parent / "fixtures" / "mrf"
PANEL = [
    ("CPT", "70553"),
    ("CPT", "71045"),
    ("CPT", "45380"),
    ("CPT", "99213"),
    ("CPT", "99284"),
    ("CPT", "80053"),
    ("CPT", "47562"),
    ("CPT", "93005"),
    ("MS-DRG", "470"),
    ("MS-DRG", "871"),
]


@pytest.fixture
def matcher() -> mrf.PanelMatcher:
    return mrf.PanelMatcher(PANEL)


def _parse(name: str, matcher: mrf.PanelMatcher) -> mrf.ParseResult:
    with open(FIX / name, "rb") as fh:
        return mrf.parse_stream(fh, _kind(name), matcher)


def _kind(name: str) -> str:
    return "json" if name.endswith(".json") else "csv"


# ------------------------------------------------------------------ helpers


def test_norm_code_and_matcher(matcher: mrf.PanelMatcher) -> None:
    assert mrf.norm_code("MS-DRG", "0871") == "871"
    assert mrf.norm_code("MS-DRG", "71") == "071"
    assert mrf.norm_code("CPT", "70553.0") == "70553"
    assert matcher.match("hcpcs", "45380") == ("CPT", "45380")
    assert matcher.match("DRG", "0871") == ("MS-DRG", "871")
    assert matcher.match("APR-DRG", "470") is None  # D-018: APR-DRG is a different grouper
    assert matcher.match("RC", "611") is None
    assert matcher.match("CPT", "12345") is None


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"negotiated_dollar": 1.0, "methodology": "case rate"}, "case_rate"),
        ({"negotiated_dollar": 1.0, "methodology": "per diem"}, "per_diem"),
        ({"negotiated_dollar": 1.0, "methodology": "fee schedule"}, "fee_schedule"),
        ({"negotiated_dollar": 1.0, "methodology": None}, "fee_schedule"),
        ({"negotiated_dollar": 1.0, "methodology": "other"}, "other"),
        (
            {"negotiated_percentage": 40.0, "methodology": "percent of total billed charges"},
            "percent_of_charges",
        ),
        ({"negotiated_algorithm": "see contract"}, "algorithm"),
        ({}, "other"),
    ],
)
def test_classify_rate_type(row: dict, expected: str) -> None:
    assert mrf.classify_rate_type(row) == expected


def test_sniff() -> None:
    assert mrf.sniff(b"PK\x03\x04xx") == "zip"
    assert mrf.sniff(b"\x1f\x8bxx") == "gzip"
    assert mrf.sniff(b'\xef\xbb\xbf  {"a"') == "json"
    assert mrf.sniff(b"\n<!DOCTYPE html><html>") == "html"
    assert mrf.sniff(b"\xd0\xcf\x11\xe0") == "xls"
    assert mrf.sniff(b"hospital_name,last_updated_on") == "csv"


# --------------------------------------------------------------------- CSV


def test_csv_v3_tall(matcher: mrf.PanelMatcher) -> None:
    r = _parse("v3_tall.csv", matcher)
    assert r.layout == "csv_tall"
    h = r.header
    assert h["hospital_name"] == "Synthetic Valley Hospital"
    assert h["version"] == "3.0.0"
    assert h["license_number"] == "123456" and h["license_state"] == "CA"
    assert h["type_2_npis"] == ["1000000001", "1000000006"]
    assert h["location_names"] == ["Synthetic Valley Hospital", "Synthetic Valley Surgery Center"]
    assert h["attestation"] is True and h["attester_name"] == "A. Attester"
    assert r.stats["data_rows"] == 6
    # APR-DRG row is dropped, RC code on the MRI row does not create a second row
    assert len(r.rows) == 5
    mri = [x for x in r.rows if x["code"] == "70553"]
    assert len(mri) == 2
    anthem = next(x for x in mri if x["payer_name"] == "Anthem Blue Cross")
    assert anthem["negotiated_dollar"] == 1500.0
    assert anthem["median_amount"] == 1400.0 and anthem["p10_amount"] == 1200.0
    assert anthem["count"] == "11"
    assert anthem["gross_charge"] == 4000.0 and anthem["discounted_cash"] == 2000.0
    assert anthem["code_type"] == "CPT" and anthem["setting"] == "outpatient"
    bs = next(x for x in mri if x["payer_name"] == "Blue Shield of California")
    assert (
        bs["negotiated_dollar"] is None and bs["negotiated_algorithm"] == "See contract exhibit B"
    )
    assert bs["count"] == "1 through 10"
    drg = next(x for x in r.rows if x["code"] == "470")
    assert drg["code_type"] == "MS-DRG" and drg["negotiated_dollar"] == 30000.0
    sepsis = next(x for x in r.rows if x["code"] == "871")
    assert sepsis["negotiated_percentage"] == 45.0
    assert set(r.rows[0]) == set(mrf.RATE_FIELDS)


def test_csv_v3_wide(matcher: mrf.PanelMatcher) -> None:
    r = _parse("v3_wide.csv", matcher)
    assert r.layout == "csv_wide"
    assert r.header["hospital_name"] == "Synthetic Wide Hospital"
    rows = sorted(r.rows, key=lambda x: (x["code"], x["payer_name"] or ""))
    colo = [x for x in rows if x["code"] == "45380"]
    assert {x["payer_name"] for x in colo} == {"Aetna", "Medi-Cal Plan"}
    aetna = next(x for x in colo if x["payer_name"] == "Aetna")
    assert aetna["plan_name"] == "Choice POS II"
    assert aetna["negotiated_dollar"] == 1800.0 and aetna["methodology"] == "case rate"
    assert aetna["code_type"] == "CPT" and aetna["code_type_raw"] == "HCPCS"
    mc = next(x for x in colo if x["payer_name"] == "Medi-Cal Plan")
    assert mc["negotiated_algorithm"] == "Medi-Cal FFS rate"
    visit = [x for x in rows if x["code"] == "99213"]
    assert len(visit) == 2
    # a panel item with no payer-specific charge still yields one row (gross/cash only)
    cmp_ = [x for x in rows if x["code"] == "80053"]
    assert len(cmp_) == 1 and cmp_[0]["payer_name"] is None and cmp_[0]["gross_charge"] == 120.0


def test_csv_v2_tall(matcher: mrf.PanelMatcher) -> None:
    r = _parse("v2_tall.csv", matcher)
    assert r.layout == "csv_tall"
    assert r.header["version"] == "2.0.0"
    assert r.header["location_names"] == ["Synthetic Old Hospital"]
    assert r.header["attestation"] is True
    ed = next(x for x in r.rows if x["code"] == "99284")
    assert ed["negotiated_dollar"] == 650.0  # "$650.00"
    sepsis = next(x for x in r.rows if x["code"] == "871")
    assert sepsis["code_raw"] == "0871" and sepsis["estimated_amount"] == 32000.0


def test_csv_nonconforming(matcher: mrf.PanelMatcher) -> None:
    with pytest.raises(mrf.NonConforming):
        _parse("custom.csv", matcher)


# -------------------------------------------------------------------- JSON


def test_json_v3(matcher: mrf.PanelMatcher) -> None:
    r = _parse("v3.json", matcher)
    assert r.layout == "json"
    h = r.header
    assert h["hospital_name"] == "Synthetic JSON Hospital"
    assert h["license_number"] == "777" and h["license_state"] == "CA"
    assert h["type_2_npis"] == ["1000000003"]
    assert h["attestation"] is True and h["attester_name"] == "C. Attester"
    assert r.stats["items"] == 3
    chole = sorted((x for x in r.rows if x["code"] == "47562"), key=lambda x: x["payer_name"])
    assert [x["payer_name"] for x in chole] == ["Blue Shield of California", "UnitedHealthcare"]
    uhc = chole[1]
    assert uhc["negotiated_dollar"] == 9000.5 and uhc["count"] == "25"
    assert uhc["min_charge"] == 6000.0 and uhc["gross_charge"] == 20000.0
    assert chole[0]["negotiated_percentage"] == 40.0
    hip = [x for x in r.rows if x["code"] == "470"]
    assert len(hip) == 1 and hip[0]["payer_name"] is None and hip[0]["modifiers"] == "50"
    assert not any(x["code"] == "12345" for x in r.rows)


def test_json_v22_header_after_items(matcher: mrf.PanelMatcher) -> None:
    r = _parse("v22.json", matcher)
    assert r.header["hospital_name"] == "Synthetic V2 JSON"
    assert r.header["location_names"] == ["Synthetic V2 JSON"]
    assert r.header["attestation"] is True
    (ecg,) = r.rows
    assert ecg["code"] == "93005" and ecg["estimated_amount"] == 75.0


def test_json_nonconforming(matcher: mrf.PanelMatcher) -> None:
    with pytest.raises(mrf.NonConforming):
        mrf.parse_json(io.BytesIO(b'{"reporting_entity_name": "x"}'), matcher)


# -------------------------------------------------------------- cms-hpt.txt


def test_txt_utf16_and_deviations() -> None:
    p = parse_txt((FIX / "cms-hpt-utf16.txt").read_bytes())
    assert [e.location_name for e in p.entries] == [
        "Synthetic Valley Hospital",
        "Second Campus",
        "Third Campus",
    ]
    assert p.entries[0].contact_email == "prices@synthetic.example"
    assert p.entries[2].mrf_url == "/relative/third.csv"
    for d in (
        "utf16",
        "key_case_or_spacing",
        "missing_blank_line_between_blocks",
        "mrf_url_not_absolute",
        "unknown_key:foo",
    ):
        assert d in p.deviations


def test_txt_clean_and_html() -> None:
    clean = (
        b"location-name: A\nsource-page-url: https://a.example/p\nmrf-url: https://a.example/f.csv\n"
        b"contact-name: X\ncontact-email: x@a.example\n\nlocation-name: B\nmrf-url: https://a.example/g.json\n"
    )
    p = parse_txt(clean)
    assert len(p.entries) == 2 and p.deviations == []
    assert parse_txt(b"\xef\xbb\xbf" + clean).deviations == ["utf8_bom"]
    assert parse_txt(b"<!DOCTYPE html><html><body>x</body></html>").deviations == [
        "served_html_not_text"
    ]
    assert parse_txt(b"location-name: A\n").deviations == ["entry_without_mrf_url"]
    p = parse_txt(
        b"HOSPITAL PRICE TRANSPARENCY\n\nlocation-name: A\nhttps://a.example/p\nmrf-url: https://a.example/f.csv\n"
    )
    assert len(p.entries) == 1 and p.entries[0].source_page_url is None
    assert p.deviations == ["unparseable_line", "line_without_key"]


def test_txt_whole_block_on_one_line() -> None:
    p = parse_txt(
        b"location-name: Synthetic Valley Hospital source-page-url: https://a.example/disclaimer? "
        b"mrf-url: https://a.example/f/123456789_synthetic_standardcharges.csv "
        b"contact-name: Pat Doe contact-email: pat@a.example"
    )
    assert len(p.entries) == 1
    e = p.entries[0]
    assert e.location_name == "Synthetic Valley Hospital"
    assert e.source_page_url == "https://a.example/disclaimer?"
    assert e.mrf_url == "https://a.example/f/123456789_synthetic_standardcharges.csv"
    assert e.contact_name == "Pat Doe" and e.contact_email == "pat@a.example"
    assert p.deviations == ["multiple_keys_on_one_line"]
    # a value that merely contains a colon is not split
    q = parse_txt(b"location-name: St. Mary: North Campus\nmrf-url: https://a.example/x.csv\n")
    assert q.entries[0].location_name == "St. Mary: North Campus" and q.deviations == []


def test_mrf_filename() -> None:
    f = parse_mrf_filename(
        "https://h.example/files/123456789-1000000001_synthetic-valley_standardcharges.csv?x=1"
    )
    assert f.conforms and f.ein == "123456789" and f.npi == "1000000001" and f.ext == "csv"
    g = parse_mrf_filename("https://h.example/123456789_Synthetic%20Hospital_StandardCharges.JSON")
    assert g.conforms and g.npi is None and g.ext == "json"
    bad = parse_mrf_filename("https://h.example/prices/chargemaster.xlsx")
    assert not bad.conforms and bad.ext == "xlsx" and bad.ein is None


def test_registrable() -> None:
    assert registrable("www.Example.org") == "example.org"
    assert registrable("health.ucdavis.edu") == "ucdavis.edu"


# ---------------------------------------------------------------- payers


@pytest.fixture(scope="module")
def payers() -> PayerMapper:
    return PayerMapper(load_payer_rules())


@pytest.mark.parametrize(
    ("payer", "plan", "insurer", "other", "lob"),
    [
        ("Blue Shield of California", "Trio HMO", "blue_shield_ca", None, "commercial"),
        ("Anthem Blue Cross", "PPO", "anthem_bc_ca", None, "commercial"),
        ("Blue Cross Blue Shield", "BlueCard", None, "bcbs_out_of_area", "commercial"),
        ("UnitedHealthcare", "Medicare Advantage", "uhc", None, "medicare_advantage"),
        ("Aetna", "Choice POS II", "aetna", None, "commercial"),
        ("Cigna", "OAP", "cigna", None, "commercial"),
        ("Kaiser Permanente", "HMO", None, "kaiser", "commercial"),
        ("Medi-Cal Plan", "Managed Medi-Cal", None, None, "medicaid"),
        ("United", "Commercial|Options PPO", "uhc", None, "commercial"),
        ("AARP", "Medicare Complete Out of Area", "uhc", None, "medicare_advantage"),
        ("Medicare", "Traditional", None, "medicare_ffs", "medicare_ffs"),
        ("United Way", "Employee plan", None, None, "commercial"),
    ],
)
def test_payer_rules(payers: PayerMapper, payer, plan, insurer, other, lob) -> None:
    m = payers.match(payer, plan)
    assert (m.insurer_id, m.other_payer_id, m.line_of_business) == (insurer, other, lob)


# --------------------------------------------------------------- matcher


def _dim(rows: list[dict]) -> pl.DataFrame:
    base = {"enrollment_legal_name": None, "enrollment_dba_name": None, "npis_all": []}
    return pl.DataFrame([{**base, **r} for r in rows])


def _entries(rows: list[dict]) -> pl.DataFrame:
    base = {k: None for k in ENTRY_SCHEMA}
    out = []
    for i, r in enumerate(rows):
        e = {**base, "entry_position": i, **r}
        e["txt_url"] = e["txt_url"] or f"https://{e['domain']}/cms-hpt.txt"
        out.append(e)
    return pl.DataFrame(out, schema=ENTRY_SCHEMA)


def test_match_entries() -> None:
    dim = _dim(
        [
            {"ccn": "050001", "hospital_name": "SPRINGTOWN GENERAL HOSPITAL", "city": "SPRINGTOWN"},
            {
                "ccn": "050002",
                "hospital_name": "ACME MEDICAL CENTER HILLVILLE",
                "city": "HILLVILLE",
            },
            {
                "ccn": "050003",
                "hospital_name": "ACME MEDICAL CENTER DALE",
                "city": "DALE",
                "npis_all": ["1000000009"],
            },
            {"ccn": "050004", "hospital_name": "NOWHERE COMMUNITY HOSPITAL", "city": "NOWHERE"},
        ]
    )
    ents = _entries(
        [
            {
                "domain": "springtowngeneral.org",
                "location_name": "Springtown General Hospital",
                "mrf_url": "https://springtowngeneral.org/a.csv",
            },
            {
                "domain": "acme.org",
                "location_name": "Acme Medical Center - Hillville",
                "mrf_url": "https://acme.org/h.csv",
            },
            {
                "domain": "acme.org",
                "location_name": "Acme Dale Campus",
                "mrf_url": "https://acme.org/d.csv",
                "filename_npi": "1000000009",
            },
            {
                "domain": "acme.org",
                "location_name": "Springtown General Hospital",
                "mrf_url": "https://acme.org/dup.csv",
            },
        ]
    )
    m = {r["ccn"]: r for r in match_entries(dim, ents, 0.8, 1.0).iter_rows(named=True)}
    # the same location-name on two domains is ambiguous, not silently resolved
    assert m["050001"]["match_status"] == "ambiguous"
    assert m["050001"]["match_confidence"] == "low"
    # another system's entry with a merely similar name is refused (foreign guard)
    ents = ents.with_columns(
        pl.when(pl.col("mrf_url") == "https://acme.org/dup.csv")
        .then(pl.lit("Springtown General Outpatient Imaging"))
        .otherwise(pl.col("location_name"))
        .alias("location_name")
    )
    m = {r["ccn"]: r for r in match_entries(dim, ents, 0.8, 1.0).iter_rows(named=True)}
    assert m["050001"]["mrf_url"] == "https://springtowngeneral.org/a.csv"
    assert m["050001"]["match_status"] == "matched"
    assert m["050002"]["mrf_url"] == "https://acme.org/h.csv"
    assert m["050002"]["domain_affinity"] is True
    assert m["050003"]["match_method"] == "filename_npi"
    assert m["050003"]["match_confidence"] == "high"
    assert m["050004"]["match_status"] == "no_entry"


# ----------------------------------------------------------------- fetch


def _serve(body: bytes, ctype: str = "text/csv"):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=body, headers={"content-type": ctype})

    return handler


def _zip(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", b"hi")
        z.writestr(name, data)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("body", "status", "container", "panel_rows"),
    [
        ((FIX / "v3_tall.csv").read_bytes(), "ok", "plain", 5),
        (gzip.compress((FIX / "v3.json").read_bytes(), mtime=0), "ok", "gzip", 3),
        (_zip("data/v3_wide.csv", (FIX / "v3_wide.csv").read_bytes()), "ok", "zip", 5),
        (_zip("xl/workbook.xml", b"<x/>"), "nonconforming", None, None),
        (b"<!DOCTYPE html><html><body>Prices</body></html>", "served_html", "plain", None),
        ((FIX / "custom.csv").read_bytes(), "nonconforming", None, None),
        (b'{"standard_charge_information": [ {"description": ', "parse_error", None, None),
    ],
)
def test_process_mrf(make_client, matcher, tmp_path, body, status, container, panel_rows) -> None:
    client = make_client(_serve(body))
    rec, rows = process_mrf(client, "https://h.example/f", matcher, tmp_path)
    assert rec["status"] == status, rec["message"]
    if container:
        assert rec["container"] == container
    assert (rec["panel_rows"] if status == "ok" else None) == panel_rows
    if status == "ok":
        assert len(rows) == panel_rows and rec["sha256"] and rec["complete"]
        assert rec["n_bytes"] == len(body)
    else:
        assert rows == []
    assert list(tmp_path.iterdir()) == []  # zip spool file deleted


def test_process_mrf_http_error(make_client, matcher, tmp_path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    rec, rows = process_mrf(make_client(handler), "https://h.example/f", matcher, tmp_path)
    assert rec["status"] == "http_404" and rows == []


def test_assign_shards_keeps_hosts_together() -> None:
    urls = [f"https://big.example/{i}.csv" for i in range(5)] + [
        "https://a.example/x.csv",
        "https://b.example/x.csv",
        "https://c.example/x.json",
        "https://c.example/y.json",
    ]
    shards = assign_shards(urls, 3)
    assert sorted(u for s in shards for u in s) == sorted(urls)
    for s in shards:
        hosts = {u.split("/")[2] for u in s}
        for h in hosts:
            assert all(u in s for u in urls if u.split("/")[2] == h)
    assert [len(s) for s in shards] == [5, 2, 2]
    assert assign_shards(list(reversed(urls)), 3) == shards
