"""`cms-hpt.txt` parsing and MRF file-name checks.

Spec (CMS hpt-tool, src/pages/txt-generator.jsx): a plain-text file at the root of the
hospital's public website, ``https://<domain>/cms-hpt.txt``, with one block per hospital
location::

    location-name: <name>
    source-page-url: <page where the MRF link is posted>
    mrf-url: <direct link to the MRF>
    contact-name: <name>
    contact-email: <email>

Blocks are separated by blank lines. The parser is tolerant (case, spacing, BOM, CRLF,
missing blank lines) and records every deviation, because deviations are findings.

MRF file name (45 CFR 180.50(d)(5); hpt-tool wizard.jsx):
``<EIN>[-<NPI>]_<hospital-name>_standardcharges.<csv|json>``.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

KEYS = ("location-name", "source-page-url", "mrf-url", "contact-name", "contact-email")
_KEY_RE = re.compile(r"^\s*([A-Za-z][A-Za-z _-]*?)\s*:\s*(.*?)\s*$")
# A known key that starts mid-line ("... mrf-url: https://..."): a whole block written on one
# line, as when a web form turns newlines into spaces (seen in the wild, F-014).
_INLINE_KEY_RE = re.compile(
    r"\s+(?=(?:location|source[ _-]?page[ _-]?url|mrf[ _-]?url|contact)[ _-]?(?:name|email)?\s*:)",
    re.I,
)


@dataclass
class TxtEntry:
    location_name: str | None = None
    source_page_url: str | None = None
    mrf_url: str | None = None
    contact_name: str | None = None
    contact_email: str | None = None
    position: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "location_name": self.location_name,
            "source_page_url": self.source_page_url,
            "mrf_url": self.mrf_url,
            "contact_name": self.contact_name,
            "contact_email": self.contact_email,
            "entry_position": self.position,
        }


@dataclass
class TxtParse:
    entries: list[TxtEntry]
    deviations: list[str] = field(default_factory=list)


def looks_like_html(text: str) -> bool:
    head = text.lstrip()[:500].lower()
    return head.startswith(("<!doctype", "<html")) or "<html" in head or "<body" in head


def _split_inline_keys(line: str) -> list[str]:
    """Split a line holding several ``key: value`` pairs into one line per known key."""
    parts = _INLINE_KEY_RE.split(line)
    out = [parts[0]]
    for part in parts[1:]:
        m = _KEY_RE.match(part)
        key = m.group(1).strip().lower().replace("_", "-").replace(" ", "-") if m else ""
        if key in KEYS:
            out.append(part)
        else:
            out[-1] = f"{out[-1]} {part}"
    return out


def parse_txt(raw: bytes) -> TxtParse:
    dev: list[str] = []
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        # UTF-16 with a byte-order mark (seen in the wild); not plain text as the spec intends
        dev.append("utf16")
        raw = raw.decode("utf-16").encode("utf-8")
    if raw.startswith(b"\xef\xbb\xbf"):
        dev.append("utf8_bom")
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
        dev.append("not_utf8")
    if looks_like_html(text):
        return TxtParse([], ["served_html_not_text"])
    entries: list[TxtEntry] = []
    cur: TxtEntry | None = None
    unknown: set[str] = set()
    lines: list[str] = []
    for raw_line in text.splitlines():
        parts = _split_inline_keys(raw_line)
        if len(parts) > 1:
            dev.append("multiple_keys_on_one_line")
        lines += parts
    for line in lines:
        if not line.strip():
            if cur is not None:
                entries.append(cur)
                cur = None
            continue
        if line.lstrip().startswith("#"):
            continue
        m = _KEY_RE.match(line)
        if m and m.group(2).startswith("//"):
            # a bare URL with no key ("https://...")
            dev.append("line_without_key")
            continue
        if not m:
            dev.append("unparseable_line")
            continue
        key = m.group(1).strip().lower().replace("_", "-").replace(" ", "-")
        val = m.group(2).strip() or None
        if key != m.group(1).strip():
            dev.append("key_case_or_spacing")
        if key not in KEYS:
            unknown.add(key)
            continue
        attr = key.replace("-", "_")
        # A repeated key without a blank line means a new block started.
        if cur is not None and (
            getattr(cur, attr) is not None or (key == "location-name" and cur.location_name)
        ):
            entries.append(cur)
            dev.append("missing_blank_line_between_blocks")
            cur = None
        if cur is None:
            cur = TxtEntry(position=len(entries))
        setattr(cur, attr, val)
    if cur is not None:
        entries.append(cur)
    for i, e in enumerate(entries):
        e.position = i
        if not e.mrf_url:
            dev.append("entry_without_mrf_url")
        if not e.location_name:
            dev.append("entry_without_location_name")
        if e.mrf_url and not re.match(r"^https?://", e.mrf_url, re.I):
            dev.append("mrf_url_not_absolute")
    dev += [f"unknown_key:{k}" for k in sorted(unknown)]
    if not entries:
        dev.append("no_entries")
    # keep order of first appearance, unique
    seen: set[str] = set()
    uniq = [d for d in dev if not (d in seen or seen.add(d))]  # type: ignore[func-returns-value]
    return TxtParse(entries, uniq)


_FILENAME_RE = re.compile(
    r"^(?P<ein>\d{9})(?:-(?P<npi>\d{10}))?_(?P<name>.+)_standardcharges\.(?P<ext>csv|json)$",
    re.I,
)


@dataclass(frozen=True)
class FileName:
    filename: str
    conforms: bool
    ein: str | None
    npi: str | None
    ext: str | None


def parse_mrf_filename(url: str) -> FileName:
    name = posixpath.basename(unquote(urlsplit(url).path))
    m = _FILENAME_RE.match(name)
    if not m:
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else None
        return FileName(name, False, None, None, ext)
    return FileName(name, True, m.group("ein"), m.group("npi"), m.group("ext").lower())
