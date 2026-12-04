"""Streaming filter for Transparency in Coverage in-network rate files.

Schema: CMSgov/price-transparency-guide, `schemas/in-network-rates` (v1.x and v2.x).
A file is one JSON object::

    {"reporting_entity_name": ..., "version": ...,
     "provider_references": [{"provider_group_id": 1, "network_name": [...],
                              "provider_groups": [{"npi": [...], "tin": {...}}]}
                             | {"provider_group_id": 2, "location": "https://..."}],   # v1.x
     "in_network": [{"negotiation_arrangement": "ffs", "billing_code_type": "CPT",
                     "billing_code": "70553", ...,
                     "negotiated_rates": [{"provider_references": [1, 2] | "provider_groups": [...],
                                           "negotiated_prices": [{...}, ...]}, ...]}, ...]}

Files are hundreds of GB uncompressed, so we cannot build Python objects for the whole
document (or even generate a parse event per token). Instead we scan the decompressed
bytes for the *start of each array element* and only JSON-decode the few elements we keep:

* An element start is ``{"<first key>":`` where the first key is read from the array's first
  element. That key must be one that cannot open a nested object inside the element
  (checked against ``_SAFE_ITEM_KEYS`` / ``_SAFE_RATE_KEYS``); otherwise the file is reported
  as ``unsupported_layout`` instead of being guessed at.
* ``in_network`` items: the head (everything before ``"negotiated_rates": [``) is decoded to
  read the billing code. Items outside the panel are skipped without decoding.
* Panel items: each negotiated-rate object is decoded only if it can refer to a hospital
  (its provider references intersect the kept groups, or are not known yet).
* ``provider_references`` entries are decoded only if they contain one of our hospital
  NPIs/EINs as a string, or a remote ``location``.

Section order does not matter: if ``in_network`` comes first we keep every rate of a panel
item that refers to a provider group, and the caller drops rates whose groups turned out
not to be hospitals. Everything here is pure: bytes in, rows out.
"""

from __future__ import annotations

import json
import re
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from clearcare.hospitals.mrf import PanelMatcher

GZIP_MAGIC = b"\x1f\x8b"
OVERLAP = 1024  # bytes kept when discarding, so a delimiter split across chunks is found

# First keys that never open a nested object inside the same element, so `{"key":` marks
# exactly one element start. (Nested objects in an item: negotiated_rates, negotiated_prices,
# provider_groups, tin, bundled_codes, covered_services; their keys are not in these sets.)
_SAFE_ITEM_KEYS = {"negotiation_arrangement", "name", "negotiated_rates"}
_SAFE_RATE_KEYS = {"provider_references", "negotiated_prices", "provider_groups"}
_SAFE_REF_KEYS = {"provider_group_id", "provider_groups", "network_name", "location"}

_RX_SECTION = re.compile(
    rb'(?P<pr>"provider_references"\s*:\s*\[\s*(?=\{))|(?P<inn>"in_network"\s*:\s*\[\s*)'
)
_RX_PR_START = re.compile(rb'"provider_references"\s*:\s*\[\s*(?=\{)')
_RX_DIGITS = re.compile(rb"\d{9,10}")
_RX_EIN_HYPHEN = re.compile(rb"\d{2}-\d{7}")
_RX_INN_START = re.compile(rb'"in_network"\s*:\s*\[')
_RX_FIRST_KEY = re.compile(rb'\s*\{\s*"([A-Za-z_]+)"\s*:')
_RX_RATE_START = re.compile(
    rb'\{\s*"(?:' + b"|".join(k.encode() for k in sorted(_SAFE_RATE_KEYS)) + rb')"\s*:'
)
_RX_RATES = re.compile(rb'"negotiated_rates"\s*:\s*\[\s*')
_RX_REFS = re.compile(rb'"provider_references"\s*:\s*\[([^\]]*)\]')
# NPI (10 digits) or EIN (9 digits, maybe "12-3456789"), quoted or not (v1 files use numbers).
# A cheap pre-check only: group_rows() makes the exact decision.
_RX_IDNUM = re.compile(rb"(?<![\d.-])(\d{10}|\d{9}|\d{2}-\d{7})(?![\d.-])")
_RX_HEADER = re.compile(
    rb'"(reporting_entity_name|reporting_entity_type|version|last_updated_on|plan_name|'
    rb'plan_id_type|plan_id|plan_market_type|issuer_name|plan_sponsor_name)"\s*:\s*"([^"]{0,300})"'
)

_DECODER = json.JSONDecoder()


# --------------------------------------------------------------------------- decompress


def decompressed(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Yield decompressed bytes. Handles gzip with several members and plain JSON.

    (Servers sometimes send `.json.gz` with Content-Encoding: gzip, in which case the HTTP
    layer has already decoded it and we see plain JSON; sniff instead of trusting names.)
    """
    it = iter(chunks)
    first = b""
    for c in it:
        if c:
            first = c
            break
    if first[:2] != GZIP_MAGIC:
        if first:
            yield first
        yield from it
        return
    d = zlib.decompressobj(31)
    data = first
    while True:
        while data:
            out = d.decompress(data)
            if out:
                yield out
            if d.eof:
                data = d.unused_data.lstrip(b"\x00")  # next member (skip zero padding)
                d = zlib.decompressobj(31)
            else:
                data = b""
        nxt = next(it, None)
        if nxt is None:
            break
        data = nxt


# ------------------------------------------------------------------------------ buffer

COMPACT = 32 * 1024**2  # drop consumed bytes once the cursor passes this offset


class _Buf:
    """A forward-only window over a byte stream with a cursor (`pos`).

    Consumed bytes are dropped in bulk (`compact`) rather than per element: slicing a
    30 MB buffer once per 300-byte element would make the scan quadratic.
    """

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._it = iter(chunks)
        self.buf = b""
        self.pos = 0
        self.eof = False
        self.n_in = 0  # decompressed bytes read so far

    def more(self) -> bool:
        if self.eof:
            return False
        for c in self._it:
            if c:
                if self.pos > COMPACT:
                    self.buf = self.buf[self.pos :]
                    self.pos = 0
                self.buf += c
                self.n_in += len(c)
                return True
        self.eof = True
        return False

    def search(
        self, rx: re.Pattern[bytes], start: int, *, keep: bool = True
    ) -> re.Match[bytes] | None:
        """Find `rx` at or after absolute index `start`, reading more input as needed.

        With keep=False, bytes before the search window are discarded (minus an overlap)
        while reading, for skipping content we do not want; the cursor moves with them.
        Match positions refer to `self.buf` as it is when the call returns.
        """
        while True:
            m = rx.search(self.buf, start)
            if m:
                return m
            if not keep:
                cut = max(self.pos, len(self.buf) - OVERLAP)
                start = max(start, cut)
                self.pos = cut  # nothing before `cut` is needed any more
            else:
                start = max(start, len(self.buf) - OVERLAP)
            off = self.pos
            if not self.more():
                return rx.search(self.buf, start)
            start -= off - self.pos  # more() may have compacted (pos -> 0)

    def ensure(self, n: int) -> None:
        """Make at least `n` bytes after the cursor available (if the input has them)."""
        while len(self.buf) - self.pos < n and self.more():
            pass


# ------------------------------------------------------------------------------- types


@dataclass(frozen=True)
class HospitalIds:
    """Identifiers that make a provider group relevant (hospital NPIs and EINs)."""

    npis: frozenset[str]
    eins: frozenset[str]

    @property
    def all(self) -> frozenset[str]:
        return self.npis | self.eins


@dataclass
class ScanStats:
    status: str = "ok"
    message: str | None = None
    header: dict[str, str] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)  # section order seen
    item_first_key: str | None = None
    rate_first_key: str | None = None
    n_items: int = 0
    n_panel_items: int = 0
    n_rates_seen: int = 0  # negotiated_rates objects in panel items
    n_rates_kept: int = 0
    n_price_rows: int = 0
    n_ref_entries: int = 0
    n_ref_entries_kept: int = 0
    n_groups_kept: int = 0
    n_bad_elements: int = 0
    n_code_after_rates: int = 0
    remote_refs: dict[int, str] = field(default_factory=dict)  # v1 provider_references.location
    kept_group_ids: set[int] = field(default_factory=set)
    decompressed_bytes: int = 0
    codes_seen: dict[str, int] = field(default_factory=dict)  # panel key -> items


RowSink = Callable[[dict[str, Any]], None]


def _s(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _join(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, list):
        parts = [str(x).strip() for x in v if x is not None and str(x).strip()]
        return "|".join(parts) if parts else None
    return _s(v)


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except ValueError:
        return None


def _ids(v: Any) -> list[int]:
    out: list[int] = []
    for x in v if isinstance(v, list) else []:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return out


def _decode(seg: bytes) -> Any:
    """Decode the first JSON value in `seg` (trailing `]`, `}`, `,` etc. are ignored)."""
    obj, _ = _DECODER.raw_decode(seg.decode("utf-8", "replace"))
    return obj


# ----------------------------------------------------------------------------- groups


def group_rows(entry: dict[str, Any], ids: HospitalIds) -> list[dict[str, Any]]:
    """Rows for the provider groups in one provider_references entry that match a hospital."""
    gid = entry.get("provider_group_id")
    nets = _join(entry.get("network_name"))
    rows = []
    for k, pg in enumerate(entry.get("provider_groups") or []):
        if not isinstance(pg, dict):
            continue
        npis = [str(n).strip() for n in (pg.get("npi") or []) if n is not None]
        tin = pg.get("tin") or {}
        tin_value = _s(tin.get("value")) if isinstance(tin, dict) else None
        tin_digits = re.sub(r"\D", "", tin_value or "")
        hit_npis = sorted(n for n in npis if n in ids.npis)
        tin_hit = tin_digits in ids.eins if tin_digits else False
        if not hit_npis and not tin_hit:
            continue
        rows.append(
            {
                "provider_group_id": gid,
                "group_index": k,
                "network_name": nets,
                "tin_type": _s(tin.get("type")) if isinstance(tin, dict) else None,
                "tin_value": tin_digits or tin_value,
                "business_name": _s(tin.get("business_name")) if isinstance(tin, dict) else None,
                "n_npi": len(npis),
                "matched_npis": "|".join(hit_npis) if hit_npis else None,
                "tin_matched": tin_hit,
            }
        )
    return rows


# ------------------------------------------------------------------------------- scan


def scan_in_network(
    chunks: Iterable[bytes],
    matcher: PanelMatcher,
    ids: HospitalIds,
    on_rate: RowSink,
    on_group: RowSink,
) -> ScanStats:
    """Scan one decompressed in-network file. Calls `on_rate`/`on_group` with plain rows."""
    st = ScanStats()
    b = _Buf(chunks)
    ids_all = ids.all
    ids_b = frozenset(x.encode() for x in ids_all)
    state = {"refs_done": False, "inline_seq": 0}

    def header_from(lo: int, hi: int) -> None:
        for m in _RX_HEADER.finditer(b.buf, lo, hi):
            st.header.setdefault(m.group(1).decode(), m.group(2).decode("utf-8", "replace"))

    def element_key() -> str | None:
        b.ensure(4096)
        m = _RX_FIRST_KEY.match(b.buf, b.pos)
        if not m:
            return None
        b.pos = m.start() + m.group(0).index(b"{")  # cursor on the element's `{`
        return m.group(1).decode()

    def element_literal() -> bytes:
        """The exact bytes that open the element at the cursor, e.g. b'{"name":'.

        Serializers write every element of an array the same way, so this literal can be
        found with bytes.find (memchr speed) instead of a regex; segments that fail to
        decode are counted (n_bad_elements), which would expose a file that mixes styles.
        """
        m = _RX_FIRST_KEY.match(b.buf, b.pos)
        assert m is not None
        return m.group(0)[m.group(0).index(b"{") :]

    def has_hospital_id(seg: bytes) -> bool:
        return any(n.replace(b"-", b"") in ids_b for n in _RX_IDNUM.findall(seg))

    def rate_relevant(seg: bytes) -> bool:
        m = _RX_REFS.search(seg)
        if m:
            refs = {int(x) for x in re.findall(rb"\d+", m.group(1))}
            if not state["refs_done"]:
                return bool(refs)
            return bool(refs & st.kept_group_ids) or bool(refs & st.remote_refs.keys())
        return has_hospital_id(seg)  # inline provider_groups (v1.x)

    def emit_rate(item: dict[str, Any], key: tuple[str, str], rate: dict[str, Any]) -> None:
        refs = _ids(rate.get("provider_references"))
        inline_ids: list[int] = []
        for pg in rate.get("provider_groups") or []:
            state["inline_seq"] += 1
            gid = -state["inline_seq"]  # synthetic id for an inline group
            rows = group_rows({"provider_group_id": gid, "provider_groups": [pg]}, ids)
            if rows:
                inline_ids.append(gid)
                for r in rows:
                    on_group(r)
                    st.n_groups_kept += 1
        if not refs and not inline_ids:
            return
        st.n_rates_kept += 1
        for price in rate.get("negotiated_prices") or []:
            if not isinstance(price, dict):
                continue
            info = _s(price.get("additional_information"))
            on_rate(
                {
                    "panel_code_type": key[0],
                    "panel_code": key[1],
                    "billing_code_type": _s(item.get("billing_code_type")),
                    "billing_code": _s(item.get("billing_code")),
                    "billing_code_type_version": _s(item.get("billing_code_type_version")),
                    "negotiation_arrangement": _s(item.get("negotiation_arrangement")),
                    "severity_of_illness": _s(item.get("severity_of_illness")),
                    "negotiated_type": _s(price.get("negotiated_type")),
                    "negotiated_rate": _num(price.get("negotiated_rate")),
                    "negotiated_rate_raw": _s(price.get("negotiated_rate")),
                    "billing_class": _s(price.get("billing_class")),
                    "setting": _s(price.get("setting")),
                    "service_code": _join(price.get("service_code")),
                    "billing_code_modifier": _join(price.get("billing_code_modifier")),
                    "expiration_date": _s(price.get("expiration_date")),
                    "additional_information": info[:500] if info else None,
                    "provider_group_ids": refs + inline_ids,
                }
            )
            st.n_price_rows += 1

    def scan_refs() -> None:
        """Cursor just after `"provider_references": [`. Returns at the next section or EOF.

        Works on large windows: one findall of 9/10-digit numbers per window, and only the
        entries holding a hospital id (or a remote `location`) are located and decoded.
        """
        st.order.append("provider_references")
        key = element_key()
        if key not in _SAFE_REF_KEYS:
            raise _Unsupported(f"provider_references element starts with key {key!r}")
        lit = element_literal()
        while True:
            b.ensure(8 * 1024**2)
            m_end = _RX_INN_START.search(b.buf, b.pos)
            if m_end:
                hi = m_end.start()
            elif b.eof:
                hi = len(b.buf)
            else:
                hi = b.buf.rfind(lit, b.pos + 1)  # last entry may be incomplete: keep it
                if hi <= b.pos:
                    if not b.more():
                        continue
                    continue
            window_lo = b.pos
            st.n_ref_entries += b.buf.count(lit, window_lo, hi)
            starts: set[int] = set()
            found = set(_RX_DIGITS.findall(b.buf, window_lo, hi)) & ids_b
            found |= {
                h
                for h in _RX_EIN_HYPHEN.findall(b.buf, window_lo, hi)
                if h.replace(b"-", b"") in ids_b
            }
            if found:  # locate the entries that hold them (rare: most windows have none)
                rx = re.compile(
                    rb"(?<![\d-])(?:"
                    + b"|".join(re.escape(h) for h in sorted(found))
                    + rb")(?![\d-])"
                )
                for mm in rx.finditer(b.buf, window_lo, hi):
                    starts.add(max(window_lo, b.buf.rfind(lit, window_lo, mm.start() + 1)))
            q = b.buf.find(b'"location"', window_lo, hi)
            while q >= 0:
                starts.add(max(window_lo, b.buf.rfind(lit, window_lo, q)))
                q = b.buf.find(b'"location"', q + 1, hi)
            for s0 in sorted(starts):
                e0 = b.buf.find(lit, s0 + 1, hi)
                seg = b.buf[s0 : e0 if e0 >= 0 else hi]
                try:
                    entry = _decode(seg)
                except ValueError:
                    st.n_bad_elements += 1
                    continue
                if not isinstance(entry, dict):
                    continue
                gid = entry.get("provider_group_id")
                loc = _s(entry.get("location"))
                if loc and isinstance(gid, int):
                    st.remote_refs[gid] = loc
                rows = group_rows(entry, ids)
                if rows:
                    st.n_ref_entries_kept += 1
                    if isinstance(gid, int):
                        st.kept_group_ids.add(gid)
                    for r in rows:
                        on_group(r)
                        st.n_groups_kept += 1
            b.pos = hi
            if m_end or b.eof:
                state["refs_done"] = True
                return

    def find_next_item(lit: bytes, start: int) -> bool:
        """Skip to the next in_network item (True) or past the array (False).

        A top-level `provider_references` can only follow the last item, so the regex for
        it runs only over windows that contain no item start.
        """
        while True:
            q = b.buf.find(lit, start)
            if q >= 0:
                b.pos = q
                return True
            m = _RX_PR_START.search(b.buf, start)
            if m:
                b.pos = m.end()
                scan_refs()
                return False
            cut = max(b.pos, len(b.buf) - OVERLAP)
            b.pos = start = cut
            if not b.more():
                b.pos = len(b.buf)
                return False
            start = b.pos  # more() may have compacted

    def scan_items() -> None:
        """Cursor just after `"in_network": [`."""
        st.order.append("in_network")
        key = element_key()
        st.item_first_key = key
        if key is None:  # empty array
            return
        if key not in _SAFE_ITEM_KEYS:
            raise _Unsupported(f"in_network item starts with key {key!r}")
        lit = element_literal()
        while True:
            st.n_items += 1
            # head: from the item start to `"negotiated_rates": [`
            q = b.buf.find(b'"negotiated_rates"', b.pos + 1)
            while q < 0 and b.more():
                q = b.buf.find(b'"negotiated_rates"', b.pos + 1)
            nxt_item = b.buf.find(lit, b.pos + 1, q if q >= 0 else len(b.buf))
            mr = _RX_RATES.match(b.buf, q) if q >= 0 else None
            if q < 0 or nxt_item >= 0 or mr is None:  # item without negotiated_rates
                st.n_bad_elements += 1
                if not find_next_item(lit, b.pos + 1):
                    return
                continue
            head = b.buf[b.pos : q]
            try:
                item = json.loads(head.rstrip().rstrip(b",") + b"}")
            except ValueError:
                item = None
            pk = None
            if isinstance(item, dict):
                if not item.get("billing_code"):
                    st.n_code_after_rates += 1
                pk = matcher.match(_s(item.get("billing_code_type")), _s(item.get("billing_code")))
            else:
                st.n_bad_elements += 1
            b.pos = mr.end()
            if pk is None or not isinstance(item, dict):
                if not find_next_item(lit, b.pos):
                    return
                continue
            st.n_panel_items += 1
            ks = f"{pk[0]}:{pk[1]}"
            st.codes_seen[ks] = st.codes_seen.get(ks, 0) + 1
            rkey = element_key()
            if rkey is None:  # empty negotiated_rates
                if not find_next_item(lit, b.pos):
                    return
                continue
            if st.rate_first_key is None:
                st.rate_first_key = rkey
            if rkey not in _SAFE_RATE_KEYS:
                raise _Unsupported(f"negotiated_rates element starts with key {rkey!r}")
            # v1 files mix rates opening with provider_groups and provider_references
            rate_stop = re.compile(
                rb"(?P<rate>"
                + _RX_RATE_START.pattern
                + rb")|(?P<item>"
                + re.escape(lit)
                + rb")|(?P<pr>"
                + _RX_PR_START.pattern
                + rb")"
            )
            while True:
                r = b.search(rate_stop, b.pos + 1)
                end = r.start() if r else len(b.buf)
                seg = b.buf[b.pos : end]
                st.n_rates_seen += 1
                if rate_relevant(seg):
                    try:
                        rate = _decode(seg)
                    except ValueError:
                        st.n_bad_elements += 1
                        rate = None
                    if isinstance(rate, dict):
                        emit_rate(item, pk, rate)
                b.pos = end
                if r is None or not r.group("rate"):
                    break
            if r is None:
                return
            if r.group("pr"):
                b.pos = r.end()
                scan_refs()
                return
            b.pos = r.start()

    try:
        while True:
            m = b.search(_RX_SECTION, b.pos)
            if m is None:
                header_from(b.pos, len(b.buf))
                break
            header_from(b.pos, m.start())
            b.pos = m.end()
            if m.group("pr"):
                scan_refs()
            else:
                scan_items()
            if b.eof and b.pos >= len(b.buf):
                break
    except _Unsupported as e:
        st.status = "unsupported_layout"
        st.message = str(e)
    st.decompressed_bytes = b.n_in
    if st.status == "ok":
        if "in_network" not in st.order:
            st.status = "no_in_network"
        elif st.n_items and st.n_code_after_rates == st.n_items:
            st.status = "unsupported_layout"
            st.message = "billing_code comes after negotiated_rates in every item"
    return st


class _Unsupported(Exception):
    pass
