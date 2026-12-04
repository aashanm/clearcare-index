"""Find this month's in-network file URLs for each selected network (D-021).

One adapter per TOC style, each verified against the insurer's own site (config/insurers.yaml
`evidence`). Adapters are pure where possible: they take the bytes the client fetched and
return `TicFile` records, so they can be tested on synthetic inputs.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

from clearcare.config import Insurer, TicNetwork
from clearcare.http import PoliteClient
from clearcare.tic.innetwork import decompressed

_PART_RE = re.compile(r"_(\d+)_of_(\d+)\.json(?:\.gz)?$")


@dataclass
class TicFile:
    insurer_id: str
    network_id: str
    network_label: str
    product: str
    part: int
    n_parts: int
    url: str  # full URL as listed (may carry a signature)
    file_name: str
    description: str | None
    size_bytes: int | None
    plans_referencing: int | None
    toc_url: str
    toc_fetched_at: str | None
    toc_sha256: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def strip_query(url: str) -> str:
    """URL without its query string (signatures are not published)."""
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}{p.path}"


def file_name(url: str) -> str:
    return urlsplit(url).path.rsplit("/", 1)[-1]


def part_of(name: str) -> tuple[int, int]:
    m = _PART_RE.search(name)
    return (int(m.group(1)), int(m.group(2))) if m else (1, 1)


def _undated(name: str, month: str) -> str:
    prefix = f"{month}-01_"
    return name[len(prefix) :] if name.startswith(prefix) else name


# ------------------------------------------------------------------------------- UHC


def uhc_files(
    listing: dict[str, Any], ins: Insurer, month: str, toc: tuple[str, str | None, str | None]
) -> tuple[list[TicFile], list[str]]:
    """Select files from the UHC blob listing ({"blobs": [{name, downloadUrl, size}]})."""
    blobs = listing.get("blobs") or []
    by_name = {b.get("name"): b for b in blobs if isinstance(b, dict)}
    out: list[TicFile] = []
    missing: list[str] = []
    for net in ins.networks:
        b = by_name.get(f"{month}-01_{net.match}")
        if not b:
            missing.append(net.id)
            continue
        out.append(_file(ins, net, b["downloadUrl"], b["name"], None, b.get("size"), None, toc))
    return out, missing


# ----------------------------------------------------------------------------- Cigna


def cigna_toc_url(lookup: dict[str, Any]) -> str | None:
    """The TOC zip URL from cigna.com/static/mrf/latest.json."""
    for m in lookup.get("mrfs") or []:
        if m.get("kind") == "TOC":
            for f in m.get("files") or []:
                if f.get("url"):
                    return str(f["url"])
    return None


def toc_networks(
    toc: dict[str, Any], nets: Iterable[TicNetwork], month: str, by: str = "description"
) -> dict[str, tuple[str, str | None, int]]:
    """For each network: (location, description, plans referencing it) from a TOC object."""
    want = {n.id: n.match for n in nets}
    found: dict[str, tuple[str, str | None, int]] = {}
    for rs in toc.get("reporting_structure") or []:
        n_plans = len(rs.get("reporting_plans") or [])
        for f in rs.get("in_network_files") or []:
            desc = f.get("description")
            loc = f.get("location")
            if not loc:
                continue
            key = desc if by == "description" else file_name(loc)
            key = _undated(str(key or ""), month)
            for nid, match in want.items():
                if key == match:
                    loc0, d0, c0 = found.get(nid, (loc, desc, 0))
                    found[nid] = (loc0, d0, c0 + n_plans)
    return found


def cigna_files(
    zip_bytes: bytes, ins: Insurer, month: str, toc: tuple[str, str | None, str | None]
) -> tuple[list[TicFile], list[str]]:
    zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    member = next(
        (n for n in zf.namelist() if ins.source.toc_member and n.endswith(ins.source.toc_member)),
        None,
    )
    if member is None:
        return [], [n.id for n in ins.networks]
    obj = json.loads(zf.read(member))
    found = toc_networks(obj, ins.networks, month)
    out = []
    for net in ins.networks:
        if net.id in found:
            loc, desc, n = found[net.id]
            out.append(_file(ins, net, loc, file_name(loc), desc, None, n, toc))
    return out, [n.id for n in ins.networks if n.id not in found]


# ---------------------------------------------------------------------------- Anthem


_LOC_RE = re.compile(rb'"location"\s*:\s*"(https://[^"]+)"')


def anthem_scan(
    chunks: Iterable[bytes], ins: Insurer, month: str, toc: tuple[str, str | None, str | None]
) -> tuple[list[TicFile], list[str], bool]:
    """Scan the (huge) Anthem index for the selected networks' file parts.

    Returns (files, missing network ids, stopped_early). Stops reading as soon as every part
    (`_N_of_M`) of every selected network has been seen, so the rest is never downloaded.
    """
    pats = {n.id: f"{month}_{n.match}" for n in ins.networks}
    nets = {n.id: n for n in ins.networks}
    parts: dict[str, dict[int, str]] = {nid: {} for nid in pats}
    totals: dict[str, int] = {}
    tail = b""

    def done() -> bool:
        return all(nid in totals and len(parts[nid]) >= totals[nid] for nid in pats)

    stopped = False
    for chunk in decompressed(chunks):
        data = tail + chunk
        last = data.rfind(b'"location"')
        cut = last if last > 0 else max(0, len(data) - 4096)
        for m in _LOC_RE.finditer(data, 0, cut):
            url = m.group(1).decode("utf-8", "replace")
            name = file_name(url)
            for nid, pat in pats.items():
                if name.startswith(pat):
                    k, n = part_of(name)
                    parts[nid].setdefault(k, url)
                    totals[nid] = n
        tail = data[cut:]
        if done():
            stopped = True
            break
    out: list[TicFile] = []
    for nid, ps in parts.items():
        for k in sorted(ps):
            url = ps[k]
            f = _file(ins, nets[nid], url, file_name(url), None, None, None, toc)
            f.part, f.n_parts = k, totals.get(nid, len(ps))
            out.append(f)
    missing = [nid for nid in pats if not (nid in totals and len(parts[nid]) >= totals[nid])]
    return out, missing, stopped


# ---------------------------------------------------------------------------- common


def _file(
    ins: Insurer,
    net: TicNetwork,
    url: str,
    name: str,
    desc: str | None,
    size: int | None,
    plans: int | None,
    toc: tuple[str, str | None, str | None],
) -> TicFile:
    k, n = part_of(name)
    return TicFile(
        insurer_id=ins.id,
        network_id=net.id,
        network_label=net.label,
        product=net.product,
        part=k,
        n_parts=n,
        url=url,
        file_name=name,
        description=desc,
        size_bytes=int(size) if size is not None else None,
        plans_referencing=plans,
        toc_url=strip_query(toc[0]),
        toc_fetched_at=toc[1],
        toc_sha256=toc[2],
    )


def discover(client: PoliteClient, ins: Insurer, month: str) -> dict[str, Any]:
    """Fetch the insurer's TOC and return {"files": [TicFile...], "status": ..., ...}."""
    src = ins.source
    if src.kind == "pending" or not src.url:
        return {"status": "pending", "files": [], "missing": [n.id for n in ins.networks]}
    if src.kind == "uhc_blob_listing":
        body, rec = client.get_bytes(src.url, max_bytes=512 * 1024**2)
        files, missing = uhc_files(
            json.loads(body), ins, month, (src.url, rec.fetched_at, rec.sha256)
        )
        return {"status": "ok" if not missing else "partial", "files": files, "missing": missing}
    if src.kind == "cigna_toc_zip":
        body, rec = client.get_bytes(src.url, max_bytes=16 * 1024**2)
        zurl = cigna_toc_url(json.loads(body))
        if not zurl:
            return {
                "status": "toc_not_listed",
                "files": [],
                "missing": [n.id for n in ins.networks],
            }
        zbytes, zrec = client.get_bytes(zurl, max_bytes=512 * 1024**2)
        files, missing = cigna_files(zbytes, ins, month, (zurl, zrec.fetched_at, zrec.sha256))
        return {"status": "ok" if not missing else "partial", "files": files, "missing": missing}
    if src.kind == "anthem_index":
        url = src.url.format(month=month)
        with client.stream(url, allow_large=True) as dl:
            files, missing, stopped = anthem_scan(
                dl.iter_bytes(), ins, month, (url, dl.record.fetched_at, None)
            )
            n_read = dl.record.n_bytes
        return {
            "status": "ok" if not missing else "partial",
            "files": files,
            "missing": missing,
            "index_bytes_read": n_read,
            "index_read_fully": not stopped,
        }
    raise ValueError(f"unknown TOC source kind {src.kind!r}")
