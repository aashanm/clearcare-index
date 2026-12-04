"""Streaming in-network filter: synthetic fixtures shaped like the CMS TiC schema."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest

from clearcare.hospitals.mrf import PanelMatcher
from clearcare.tic.innetwork import HospitalIds, decompressed, scan_in_network

FIX = Path(__file__).parent / "fixtures" / "tic"
PANEL = PanelMatcher([("MS-DRG", "470"), ("MS-DRG", "871"), ("CPT", "70553"), ("CPT", "71045")])
IDS = HospitalIds(npis=frozenset({"1000000001"}), eins=frozenset({"123456789", "123456780"}))


def chunked(data: bytes, n: int) -> list[bytes]:
    return [data[i : i + n] for i in range(0, len(data), n)]


def run(data: bytes, chunk: int = 1 << 20) -> tuple[Any, list[dict], list[dict]]:
    rates: list[dict] = []
    groups: list[dict] = []
    st = scan_in_network(
        decompressed(chunked(data, chunk)), PANEL, IDS, rates.append, groups.append
    )
    return st, rates, groups


@pytest.mark.parametrize("chunk", [1 << 20, 97, 7])
@pytest.mark.parametrize("gz", [False, True])
def test_v2_refs_first(chunk: int, gz: bool) -> None:
    raw = (FIX / "in_network_v2_refs_first.json").read_bytes()
    data = gzip.compress(raw) if gz else raw
    st, rates, groups = run(data, chunk)
    assert st.status == "ok", st.message
    assert st.order == ["provider_references", "in_network"]
    assert st.header["reporting_entity_name"] == "Synthetic Health Plan of California"
    assert st.header["version"] == "2.0.0"
    assert st.item_first_key == "negotiation_arrangement"
    # groups: 1 (NPI + EIN) and 2 (EIN only, npi [0], hyphenated); group 0 is not a hospital
    assert sorted(g["provider_group_id"] for g in groups) == [1, 2]
    g1 = next(g for g in groups if g["provider_group_id"] == 1)
    assert g1["matched_npis"] == "1000000001" and g1["tin_matched"] and g1["n_npi"] == 2
    g2 = next(g for g in groups if g["provider_group_id"] == 2)
    assert g2["matched_npis"] is None and g2["tin_value"] == "123456780"
    assert st.kept_group_ids == {1, 2}
    # rates: DRG 0470 -> 470; the rate for group 0 only is dropped (refs known first)
    assert st.n_items == 4 and st.n_panel_items == 3
    drg = [r for r in rates if r["panel_code"] == "470"]
    assert [r["negotiated_rate"] for r in drg] == [32000.5, 1200.0]
    assert drg[0]["provider_group_ids"] == [1, 0]
    assert drg[1]["negotiated_type"] == "per diem"
    assert drg[0]["billing_code"] == "0470" and drg[0]["severity_of_illness"] is None
    mri = [r for r in rates if r["panel_code"] == "70553"]
    assert len(mri) == 1 and mri[0]["service_code"] == "22|19"
    assert mri[0]["billing_code_modifier"] == "TC"
    assert not [r for r in rates if r["billing_code"] == "99999"]
    assert st.codes_seen == {"MS-DRG:470": 1, "CPT:70553": 1, "CPT:71045": 1}


def test_gzip_multi_member_and_pretty_items_first() -> None:
    raw = (FIX / "in_network_v1_items_first.json").read_bytes()
    half = len(raw) // 2
    data = gzip.compress(raw[:half]) + gzip.compress(raw[half:])  # two gzip members
    for chunk in (1 << 20, 13):
        st, rates, groups = run(data, chunk)
        assert st.status == "ok", st.message
        assert st.order == ["in_network", "provider_references"]
        assert st.header["plan_id"] == "12345CA0010001"
        # inline group with the hospital NPI (an int in v1) is kept with a synthetic id
        inline = [r for r in rates if r["negotiated_type"] == "fee schedule"]
        assert len(inline) == 1 and inline[0]["provider_group_ids"][0] < 0
        assert inline[0]["panel_code_type"] == "CPT"  # HCPCS type -> CPT panel key
        # rates by reference are kept because refs were not known yet when scanned
        assert {r["negotiated_rate"] for r in rates} == {1400.0, 55.0, 21000.0}
        # the inline non-hospital group was dropped; group 7 kept; 8 is remote
        assert st.remote_refs == {8: "https://insurer.example/refs/8.json"}
        assert 7 in st.kept_group_ids and 9 not in st.kept_group_ids
        assert sum(1 for g in groups if g["provider_group_id"] == 7) == 1


def test_unsupported_key_order_is_reported_not_guessed() -> None:
    st, rates, _ = run((FIX / "in_network_bad_order.json").read_bytes())
    assert st.status == "unsupported_layout"
    assert "billing_code" in (st.message or "")
    assert rates == []


def test_plain_and_truncated() -> None:
    raw = (FIX / "in_network_v2_refs_first.json").read_bytes()
    st, rates, _ = run(raw[: len(raw) // 2])  # cut in the middle of in_network
    assert st.status == "ok"  # what was read is kept; completeness comes from the fetch
    assert all(r["panel_code"] == "470" for r in rates)
    st2, _, _ = run(b'{"reporting_entity_name": "x", "provider_references": []}')
    assert st2.status == "no_in_network"


def test_process_file_end_to_end(make_client) -> None:  # type: ignore[no-untyped-def]
    import httpx

    from clearcare.tic.stage import process_file

    body = gzip.compress((FIX / "in_network_v1_items_first.json").read_bytes())
    remote = json.dumps(
        {"provider_groups": [{"npi": ["1000000001"], "tin": {"type": "ein", "value": "123456789"}}]}
    ).encode()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/inn.json.gz":
            return httpx.Response(200, content=body)
        if req.url.path == "/refs/8.json":
            return httpx.Response(200, content=remote)
        return httpx.Response(404)

    client = make_client(handler)
    f = {
        "url": "https://insurer.example/inn.json.gz?Signature=x",
        "insurer_id": "i",
        "network_id": "n",
        "part": 1,
    }
    rec, rates, groups = process_file(client, f, PANEL, IDS)
    assert rec["status"] == "ok" and rec["complete"] and rec["sha256"]
    assert rec["file_url"] == "https://insurer.example/inn.json.gz"  # signature not kept
    assert rec["schema_version"] == "1.0.0" and rec["n_remote_refs"] == 1
    # group 9 is not a hospital: the DRG 871 rate (refs [9]) is dropped after the scan
    assert {r["negotiated_rate"] for r in rates} == {1400.0, 55.0}
    pct = next(r for r in rates if r["negotiated_rate"] == 55.0)
    assert pct["provider_group_ids"] == [7, 8]  # 8 resolved from the remote reference
    assert any(g["provider_group_id"] == 8 and g["remote"] for g in groups)
    assert all(r["file_url"] == rec["file_url"] for r in rates)


def test_process_file_http_error(make_client) -> None:  # type: ignore[no-untyped-def]
    import httpx

    from clearcare.tic.stage import process_file

    client = make_client(lambda req: httpx.Response(404))
    f = {
        "url": "https://insurer.example/missing.json.gz",
        "insurer_id": "i",
        "network_id": "n",
        "part": 1,
    }
    rec, rates, groups = process_file(client, f, PANEL, IDS)
    assert rec["status"] == "http_404" and rates == [] and groups == []
