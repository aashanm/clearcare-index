"""Stream one hospital MRF, filter it to the panel, and describe the file.

Every outcome is a row (CLAUDE.md rule 9): fetch errors, HTML instead of data, Excel files,
non-template CSVs and JSON parse errors all become a ``status`` instead of an exception.
Zip archives must be seekable, so their bytes are spooled to a temporary file that is
deleted as soon as parsing ends (rule 2). Nothing else touches disk.
"""

from __future__ import annotations

import gzip
import io
import logging
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import IO, Any, cast
from urllib.parse import urlsplit

from clearcare.hospitals.mrf import NonConforming, PanelMatcher, ParseResult, parse_stream, sniff
from clearcare.http import FetchError, PoliteClient
from clearcare.provenance import PARSER_VERSIONS

log = logging.getLogger(__name__)

PARSER_FOR_LAYOUT = {
    "csv_tall": "hospitals.mrf_csv_tall",
    "csv_wide": "hospitals.mrf_csv_wide",
    "json": "hospitals.mrf_json",
}

FILE_FIELDS = (
    "mrf_url",
    "status",
    "message",
    "http_status",
    "final_url",
    "content_type",
    "content_length",
    "n_bytes",
    "sha256",
    "fetched_at",
    "complete",
    "container",
    "zip_member",
    "kind",
    "layout",
    "version",
    "hospital_name",
    "location_names",
    "hospital_addresses",
    "license_number",
    "license_state",
    "type_2_npis",
    "attestation",
    "attester_name",
    "last_updated_on",
    "source_rows",
    "panel_rows",
    "parser_name",
    "parser_version",
    "seconds",
)


def assign_shards(urls: list[str], n: int) -> list[list[str]]:
    """Split URLs into n shards with every host in exactly one shard.

    Parallel jobs must not hit one host at once (politeness: one connection per host), so
    hosts are the unit. Greedy and deterministic: hosts by URL count descending, each to
    the least-loaded shard (lowest index on ties).
    """
    by_host: dict[str, list[str]] = {}
    for u in sorted(set(urls)):
        by_host.setdefault((urlsplit(u).hostname or "").lower(), []).append(u)
    shards: list[list[str]] = [[] for _ in range(n)]
    for _host, us in sorted(by_host.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        min(shards, key=lambda s: (len(s), shards.index(s))).extend(us)
    return [sorted(s) for s in shards]


def _peek(r: io.BufferedReader, n: int = 4096) -> bytes:
    return r.peek(n)[:n]


def _parse_zip(path: Path, matcher: PanelMatcher) -> tuple[str, ParseResult]:
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if any(n.startswith("xl/") for n in names):
            raise NonConforming("zip is an Excel workbook (.xlsx), not a CMS template format")
        data = [n for n in names if n.lower().endswith((".csv", ".json")) and not n.endswith("/")]
        if not data:
            raise NonConforming(f"zip has no .csv/.json member: {names[:10]}")
        # Largest member: archives sometimes carry a small readme next to the data.
        member = max(data, key=lambda n: z.getinfo(n).file_size)
        with z.open(member) as fh:
            r = io.BufferedReader(cast(Any, fh), 1 << 20)
            kind = sniff(_peek(r))
            return member, parse_stream(cast(IO[bytes], r), kind, matcher)


def process_mrf(
    client: PoliteClient, url: str, matcher: PanelMatcher, tmp_dir: Path
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rec: dict[str, Any] = {k: None for k in FILE_FIELDS}
    rec["mrf_url"] = url
    t0 = time.monotonic()
    rows: list[dict[str, Any]] = []
    try:
        with client.stream(url, allow_large=True) as dl:
            r = dl.reader()
            head = _peek(r)
            kind = sniff(head)
            container = "plain"
            rec.update(
                http_status=dl.record.status_code,
                final_url=dl.record.final_url,
                content_type=dl.record.content_type,
                content_length=dl.record.content_length,
            )
            result: ParseResult | None = None
            if kind == "gzip":
                container = "gzip"
                g = io.BufferedReader(cast(Any, gzip.GzipFile(fileobj=r)), 1 << 20)
                kind = sniff(_peek(g))
                rec["kind"] = kind
                if kind in ("csv", "json"):
                    result = parse_stream(cast(IO[bytes], g), kind, matcher)
            elif kind == "zip":
                container = "zip"
                with tempfile.NamedTemporaryFile(dir=tmp_dir, suffix=".zip", delete=True) as tmp:
                    shutil.copyfileobj(r, tmp, 1 << 20)
                    tmp.flush()
                    member, result = _parse_zip(Path(tmp.name), matcher)
                    rec["zip_member"] = member
                    kind = "json" if member.lower().endswith(".json") else "csv"
            elif kind in ("csv", "json"):
                result = parse_stream(cast(IO[bytes], r), kind, matcher)
            rec["container"], rec["kind"] = container, kind
            if result is None:
                rec["status"] = {"html": "served_html", "xls": "excel_file"}.get(
                    kind, "unsupported"
                )
                rec["message"] = head[:200].decode("utf-8", "replace")
            else:
                dl.drain()  # hash the whole body even if the parser stopped early
                rows = result.rows
                rec.update(result.header)
                rec.update(
                    status="ok",
                    layout=result.layout,
                    source_rows=result.stats.get("data_rows", result.stats.get("items")),
                    panel_rows=len(rows),
                    parser_name=PARSER_FOR_LAYOUT[result.layout],
                    parser_version=PARSER_VERSIONS[PARSER_FOR_LAYOUT[result.layout]],
                )
        final = dl.record
        rec.update(
            n_bytes=final.n_bytes,
            sha256=final.sha256,
            fetched_at=final.fetched_at,
            complete=final.complete,
        )
    except FetchError as e:
        rec.update(
            status=f"http_{e.status_code}" if e.kind == "http_status" else e.kind,
            http_status=e.status_code,
            message=str(e)[:500],
        )
    except NonConforming as e:
        rec.update(status="nonconforming", message=str(e)[:500])
        rows = []
    except Exception as e:  # malformed JSON, broken zip, decoding errors ...
        log.warning("parse error for %s: %s", url, e)
        rec.update(status="parse_error", message=f"{type(e).__name__}: {e}"[:500])
        rows = []
    rec["seconds"] = round(time.monotonic() - t0, 1)
    if rec["status"] != "ok":
        rows = []
    return rec, rows
