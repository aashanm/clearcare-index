"""TOC discovery adapters on synthetic inputs shaped like each insurer's real TOC."""

from __future__ import annotations

import gzip
import io
import json
import zipfile
from collections.abc import Iterator

import pytest

from clearcare.config import Insurer
from clearcare.tic.sources import (
    anthem_scan,
    cigna_files,
    cigna_toc_url,
    part_of,
    strip_query,
    uhc_files,
)

TOC = ("https://toc.example/index.json?sig=abc", "2026-12-03T00:00:00Z", "deadbeef")


def insurer(kind: str, nets: list[tuple[str, str]], member: str | None = None) -> Insurer:
    return Insurer.model_validate(
        {
            "id": "synthetic",
            "name": "Synthetic",
            "source": {
                "kind": kind,
                "url": "https://toc.example/",
                "toc_member": member,
                "evidence": "test",
            },
            "networks": [
                {"id": nid, "label": nid, "product": "ppo", "match": m, "evidence": "test"}
                for nid, m in nets
            ],
        }
    )


def test_helpers() -> None:
    assert (
        strip_query("https://a.example/x/f.json.gz?Expires=1&Signature=z")
        == "https://a.example/x/f.json.gz"
    )
    assert part_of("2026-12_040_05C0_in-network-rates_3_of_10.json.gz") == (3, 10)
    assert part_of("plain_in-network-rates.json.gz") == (1, 1)


def test_uhc_listing() -> None:
    listing = {
        "blobs": [
            {
                "name": "2026-12-01_Plan-A_Insurer_Net-1_in-network-rates.json.gz",
                "downloadUrl": "https://u.example/d/a",
                "size": 10,
            },
            {
                "name": "2026-11-01_Plan-A_Insurer_Net-1_in-network-rates.json.gz",
                "downloadUrl": "https://u.example/d/old",
                "size": 9,
            },
            {
                "name": "2026-12-01_Plan-A_index.json",
                "downloadUrl": "https://u.example/d/i",
                "size": 1,
            },
        ]
    }
    ins = insurer(
        "uhc_blob_listing",
        [("net1", "Plan-A_Insurer_Net-1_in-network-rates.json.gz"), ("net2", "Nope.json.gz")],
    )
    files, missing = uhc_files(listing, ins, "2026-12", TOC)
    assert [f.url for f in files] == ["https://u.example/d/a"]  # this month's, not last month's
    assert files[0].size_bytes == 10 and files[0].toc_url == "https://toc.example/index.json"
    assert missing == ["net2"]


def _toc(entries: list[tuple[int, str, str]]) -> dict:
    return {
        "reporting_entity_name": "Synthetic",
        "version": "2.2.1",
        "reporting_structure": [
            {
                "reporting_plans": [
                    {
                        "plan_name": f"P{i}",
                        "plan_id_type": "ein",
                        "plan_id": str(i),
                        "plan_market_type": "group",
                    }
                    for i in range(n)
                ],
                "in_network_files": [{"description": desc, "location": loc}],
            }
            for n, desc, loc in entries
        ],
    }


def test_cigna_zip_and_lookup() -> None:
    lookup = {
        "mrfs": [{"kind": "TOC", "files": [{"url": "https://c.example/toc.zip?Signature=x"}]}]
    }
    assert cigna_toc_url(lookup) == "https://c.example/toc.zip?Signature=x"
    assert cigna_toc_url({"mrfs": []}) is None
    toc = _toc(
        [
            (3, "2026-12-01_synthetic_oap_in-network-rates", "https://c.example/oap.json.gz?s=1"),
            (2, "2026-12-01_synthetic_oap_in-network-rates", "https://c.example/oap.json.gz?s=2"),
            (5, "2026-12-01_synthetic_hmo-cap_in-network-rates", "https://c.example/cap.json.gz"),
        ]
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("2026-12-01_other_index.json", json.dumps(_toc([])))
        z.writestr("2026-12-01_synthetic_index.json", json.dumps(toc))
    ins = insurer(
        "cigna_toc_zip",
        [("oap", "synthetic_oap_in-network-rates"), ("hmo", "synthetic_hmo_in-network-rates")],
        member="synthetic_index.json",
    )
    files, missing = cigna_files(buf.getvalue(), ins, "2026-12", TOC)
    assert len(files) == 1 and files[0].network_id == "oap"
    assert files[0].plans_referencing == 5  # summed over reporting structures
    assert files[0].url == "https://c.example/oap.json.gz?s=1"  # first location kept
    assert missing == ["hmo"]  # "-cap" is a different network; no prefix matching


def _anthem_index(n_filler: int) -> bytes:
    rs = []
    for i in range(n_filler):
        rs.append(
            {
                "reporting_plans": [{"plan_name": f"P{i}"}],
                "in_network_files": [
                    {
                        "description": "x",
                        "location": f"https://b.example/2026-12_999_99X0_in-network-rates_{i}.json.gz?s",
                    }
                ],
            }
        )
    parts = [3, 1, 2]
    for k in parts:
        rs.insert(
            k * 7,
            {
                "reporting_plans": [],
                "in_network_files": [
                    {
                        "description": "In-Network Negotiated Rates Files",
                        "location": f"https://ca.example/2026-12_040_05C0_in-network-rates_{k}_of_3.json.gz?Expires=1&Signature=s{k}",
                    }
                ],
            },
        )
    return gzip.compress(
        json.dumps({"reporting_entity_name": "Synthetic", "reporting_structure": rs}).encode()
    )


def test_anthem_scan_stops_early() -> None:
    data = _anthem_index(5000)
    consumed = 0

    def chunks() -> Iterator[bytes]:
        nonlocal consumed
        for i in range(0, len(data), 997):
            consumed += 997
            yield data[i : i + 997]

    ins = insurer("anthem_index", [("ca", "040_05C0_in-network-rates")])
    files, missing, stopped = anthem_scan(chunks(), ins, "2026-12", TOC)
    assert missing == [] and stopped
    assert [f.part for f in files] == [1, 2, 3] and {f.n_parts for f in files} == {3}
    assert files[0].url.endswith("Signature=s1")
    assert consumed < len(data)  # the rest of the index was never read


@pytest.mark.parametrize("n_filler", [0, 50])
def test_anthem_scan_missing_part(n_filler: int) -> None:
    raw = gzip.decompress(_anthem_index(n_filler)).replace(b"_2_of_3", b"_2_of_3_GONE")
    ins = insurer("anthem_index", [("ca", "040_05C0_in-network-rates")])
    files, missing, stopped = anthem_scan([gzip.compress(raw)], ins, "2026-12", TOC)
    assert missing == ["ca"] and not stopped
    assert sorted(f.part for f in files) == [1, 3]
