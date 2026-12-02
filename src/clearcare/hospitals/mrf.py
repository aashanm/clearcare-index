"""Streaming parsers for hospital machine-readable files (45 CFR 180.50).

Layouts and field names come from the CMS templates at
github.com/CMSgov/hospital-price-transparency @ 6855f04 (v3.0.0 current; v2.0.0, v2.1.0,
v2.2.0, v2.2.1 archived):

* CSV (tall and wide): row 1 = general data element names, row 2 = their values, row 3 =
  standard charge column names, then one row per item. Names are case-insensitive and may
  have spaces around the pipe ("code | 1"). Tall files have ``payer_name``/``plan_name``
  columns; wide files encode payer and plan in the column name
  (``standard_charge|[payer]|[plan]|negotiated_dollar``).
* JSON: top-level ``hospital_name``, ``last_updated_on``, ``version``, ``location_name``
  (v2: ``hospital_location``), ``hospital_address``, ``license_information``,
  ``type_2_npi`` (v3), ``attestation`` (v3; v2: ``affirmation``) and
  ``standard_charge_information[]`` with ``code_information``, ``standard_charges[]`` and
  ``payers_information[]``.

Parsers read a binary stream once, keep only items carrying a panel code, and return
(header, rows, stats). They never fetch and never write the source to disk.
"""

from __future__ import annotations

import csv
import io
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import IO, Any

import ijson

csv.field_size_limit(sys.maxsize)

NOTES_MAX = 500
ALGO_MAX = 1000

# Panel code type -> code types a hospital may use for the same code (D-018).
TYPE_EQUIV = {"CPT": ("CPT", "HCPCS"), "MS-DRG": ("MS-DRG", "DRG")}

RATE_FIELDS = (
    "mrf_row",
    "description",
    "code",
    "code_type",
    "code_raw",
    "code_type_raw",
    "other_codes",
    "modifiers",
    "setting",
    "gross_charge",
    "discounted_cash",
    "payer_name",
    "plan_name",
    "negotiated_dollar",
    "negotiated_percentage",
    "negotiated_algorithm",
    "estimated_amount",
    "median_amount",
    "p10_amount",
    "p90_amount",
    "count",
    "methodology",
    "min_charge",
    "max_charge",
    "notes",
)


class NonConforming(ValueError):
    """The file does not follow any CMS template layout we know."""


@dataclass
class ParseResult:
    layout: str  # csv_tall | csv_wide | json
    header: dict[str, Any]
    rows: list[dict[str, Any]]
    stats: dict[str, Any] = field(default_factory=dict)


# ----------------------------------------------------------------------- helpers


def norm_code(code_type: str, code: str) -> str:
    c = (code or "").strip().upper()
    if code_type == "MS-DRG":
        digits = re.sub(r"\D", "", c.split(".")[0])
        if len(digits) == 4 and digits.startswith("0"):
            digits = digits[1:]
        return digits.zfill(3) if digits else ""
    return c.split(".")[0] if re.fullmatch(r"[0-9A-Z]{5}\.0+", c) else c


class PanelMatcher:
    def __init__(self, panel_keys: Iterable[tuple[str, str]]) -> None:
        self.keys = set(panel_keys)
        self.by_raw_type: dict[str, str] = {}
        for panel_type, raw_types in TYPE_EQUIV.items():
            for rt in raw_types:
                self.by_raw_type[rt] = panel_type
        self.codes = {c for _, c in self.keys}

    def match(self, raw_type: str | None, raw_code: str | None) -> tuple[str, str] | None:
        if not raw_code:
            return None
        ptype = self.by_raw_type.get((raw_type or "").strip().upper())
        if ptype is None:
            return None
        code = norm_code(ptype, raw_code)
        return (ptype, code) if (ptype, code) in self.keys else None


def _num(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return float(v)
    s = str(v).strip().replace("$", "").replace(",", "")
    if not s or s.upper() in {"N/A", "NA", "NULL", "NONE", "-"}:
        return None
    if s.endswith("%"):
        s = s[:-1]
    try:
        return float(s)
    except ValueError:
        return None


def _txt(v: Any, limit: int | None = None) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    return s[:limit] if limit else s


def _count(v: Any) -> str | None:
    # v3 'count' is "0", "1 through 10" or an integer >= 11: keep as text.
    return _txt(v)


def methodology_class(methodology: str | None) -> str | None:
    m = (methodology or "").strip().lower()
    if not m:
        return None
    if "case" in m:
        return "case_rate"
    if "per diem" in m or "per_diem" in m or "perdiem" in m:
        return "per_diem"
    if "percent" in m or "%" in m:
        return "percent_of_charges"
    if "fee" in m:
        return "fee_schedule"
    return "other"


def classify_rate_type(row: dict[str, Any]) -> str:
    """Rate type for comparison (config/scoring.yaml rate_types.classes)."""
    has_dollar = row.get("negotiated_dollar") is not None
    meth = methodology_class(row.get("methodology"))
    if has_dollar:
        if meth in ("case_rate", "per_diem", "fee_schedule"):
            return meth
        if meth == "percent_of_charges":
            return "percent_of_charges"  # dollar is an estimate derived from a percentage
        return "fee_schedule" if meth is None else "other"
    if row.get("negotiated_percentage") is not None:
        return "percent_of_charges"
    if row.get("negotiated_algorithm"):
        return "algorithm"
    return "other"


# ------------------------------------------------------------------------- CSV


def _norm_col(name: str) -> str:
    parts = [p.strip() for p in name.replace("﻿", "").split("|")]
    parts[0] = parts[0].lower()
    if len(parts) > 1:
        parts[-1] = parts[-1].lower()
    return "|".join(parts)


_ATTEST_PREFIXES = ("to the best of its knowledge",)


def _general_header(names: list[str], values: list[str]) -> dict[str, Any]:
    h: dict[str, Any] = {}
    for i, raw in enumerate(names):
        key = _norm_col(raw) if raw else ""
        if not key:
            continue
        val = values[i].strip() if i < len(values) else ""
        if key.lower().startswith(_ATTEST_PREFIXES):
            h["attestation"] = val
            continue
        if key.lower().startswith("license_number"):
            h["license_number"] = val
            h["license_state"] = key.split("|", 1)[1].upper() if "|" in key else None
            continue
        h[key.lower()] = val
    return h


def _split_pipes(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [p.strip() for p in str(v).split("|") if p.strip()]


def _bool(v: Any) -> bool | None:
    """CSV attestation is text ("TRUE", "true", "Yes"); JSON is a boolean."""
    if v is None or isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("true", "t", "yes", "y", "1"):
        return True
    if s in ("false", "f", "no", "n", "0"):
        return False
    return None


def finalize_header(h: dict[str, Any]) -> dict[str, Any]:
    """Uniform header keys across layouts and versions."""
    loc = h.get("location_name", h.get("hospital_location"))
    return {
        "hospital_name": _txt(h.get("hospital_name")),
        "last_updated_on": _txt(h.get("last_updated_on")),
        "version": _txt(h.get("version")),
        "location_names": _split_pipes(loc),
        "hospital_addresses": _split_pipes(h.get("hospital_address")),
        "license_number": _txt(h.get("license_number")),
        "license_state": _txt(h.get("license_state")),
        "type_2_npis": [re.sub(r"\D", "", x) for x in _split_pipes(h.get("type_2_npi"))],
        "attestation": _bool(h.get("attestation")),
        "attester_name": _txt(h.get("attester_name")),
    }


_WIDE_RE = re.compile(
    r"^(standard_charge|estimated_amount|median_amount|10th_percentile|90th_percentile|count|"
    r"additional_payer_notes)\|(.+)$"
)
_WIDE_FIELDS = {
    "negotiated_dollar": "negotiated_dollar",
    "negotiated_percentage": "negotiated_percentage",
    "negotiated_algorithm": "negotiated_algorithm",
    "methodology": "methodology",
}
_PREFIX_FIELDS = {
    "estimated_amount": "estimated_amount",
    "median_amount": "median_amount",
    "10th_percentile": "p10_amount",
    "90th_percentile": "p90_amount",
    "count": "count",
    "additional_payer_notes": "notes",
}


def _wide_groups(cols: list[str]) -> dict[tuple[str, str], dict[str, int]]:
    """Map (payer, plan) -> {field: column index} from wide-format column names."""
    groups: dict[tuple[str, str], dict[str, int]] = {}
    for i, c in enumerate(cols):
        m = _WIDE_RE.match(c)
        if not m:
            continue
        prefix, rest = m.group(1), m.group(2).split("|")
        if prefix == "standard_charge":
            if len(rest) < 3 or rest[-1] not in _WIDE_FIELDS:
                continue  # standard_charge|gross etc.
            payer, plan, fld = "|".join(rest[:-2]), rest[-2], _WIDE_FIELDS[rest[-1]]
        else:
            if len(rest) < 2:
                continue
            payer, plan, fld = "|".join(rest[:-1]), rest[-1], _PREFIX_FIELDS[prefix]
        groups.setdefault((payer, plan), {})[fld] = i
    return groups


def parse_csv(fh: IO[bytes], matcher: PanelMatcher) -> ParseResult:
    text = io.TextIOWrapper(fh, encoding="utf-8", errors="replace", newline="")
    reader = csv.reader(text)
    try:
        names = next(reader)
        values = next(reader)
        cols_raw = next(reader)
    except StopIteration as e:
        raise NonConforming("CSV has fewer than three rows") from e
    header = _general_header(names, values)
    cols = [_norm_col(c) for c in cols_raw]
    low = [c.lower() for c in cols]
    if "description" not in low or not any(re.fullmatch(r"code\|\d+", c) for c in low):
        raise NonConforming(f"row 3 is not a CMS standard-charge header: {cols_raw[:12]}")
    ix = {c: i for i, c in enumerate(low)}
    code_pairs = sorted(
        (int(m.group(1)), ix[c], ix.get(f"code|{m.group(1)}|type"))
        for c in low
        if (m := re.fullmatch(r"code\|(\d+)", c))
    )
    tall = "payer_name" in ix
    groups = {} if tall else _wide_groups(cols)
    layout = "csv_tall" if tall else "csv_wide"  # wide with no payer columns: gross/cash only

    def g(row: list[str], name: str) -> str | None:
        i = ix.get(name)
        return row[i] if i is not None and i < len(row) else None

    rows: list[dict[str, Any]] = []
    n = 0
    for row in reader:
        n += 1
        codes = [
            ((row[ti] if ti is not None and ti < len(row) else ""), row[ci])
            for _, ci, ti in code_pairs
            if ci < len(row) and row[ci]
        ]
        matches = [(mt, t, c) for t, c in codes if (mt := matcher.match(t, c))]
        if not matches:
            continue
        base = {
            "description": _txt(g(row, "description"), NOTES_MAX),
            "modifiers": _txt(g(row, "modifiers")),
            "setting": _txt(g(row, "setting")),
            "gross_charge": _num(g(row, "standard_charge|gross")),
            "discounted_cash": _num(g(row, "standard_charge|discounted_cash")),
            "min_charge": _num(g(row, "standard_charge|min")),
            "max_charge": _num(g(row, "standard_charge|max")),
        }
        generic_notes = _txt(g(row, "additional_generic_notes"), NOTES_MAX)
        other = "|".join(f"{t}:{c}" for t, c in codes)
        for (ptype, pcode), rawt, rawc in matches:
            ident = {
                "mrf_row": n,
                "code": pcode,
                "code_type": ptype,
                "code_raw": rawc.strip(),
                "code_type_raw": (rawt or "").strip() or None,
                "other_codes": other,
            }
            if tall:
                rows.append(
                    {
                        **base,
                        **ident,
                        "payer_name": _txt(g(row, "payer_name")),
                        "plan_name": _txt(g(row, "plan_name")),
                        "negotiated_dollar": _num(g(row, "standard_charge|negotiated_dollar")),
                        "negotiated_percentage": _num(
                            g(row, "standard_charge|negotiated_percentage")
                        ),
                        "negotiated_algorithm": _txt(
                            g(row, "standard_charge|negotiated_algorithm"), ALGO_MAX
                        ),
                        "estimated_amount": _num(g(row, "estimated_amount")),
                        "median_amount": _num(g(row, "median_amount")),
                        "p10_amount": _num(g(row, "10th_percentile")),
                        "p90_amount": _num(g(row, "90th_percentile")),
                        "count": _count(g(row, "count")),
                        "methodology": _txt(g(row, "standard_charge|methodology")),
                        "notes": generic_notes,
                    }
                )
                continue
            emitted = False
            for (payer, plan), fl in sorted(groups.items()):
                vals = {f: (row[i] if i < len(row) else None) for f, i in fl.items()}
                rec = {
                    "payer_name": payer,
                    "plan_name": plan,
                    "negotiated_dollar": _num(vals.get("negotiated_dollar")),
                    "negotiated_percentage": _num(vals.get("negotiated_percentage")),
                    "negotiated_algorithm": _txt(vals.get("negotiated_algorithm"), ALGO_MAX),
                    "estimated_amount": _num(vals.get("estimated_amount")),
                    "median_amount": _num(vals.get("median_amount")),
                    "p10_amount": _num(vals.get("p10_amount")),
                    "p90_amount": _num(vals.get("p90_amount")),
                    "count": _count(vals.get("count")),
                    "methodology": _txt(vals.get("methodology")),
                    "notes": _txt(vals.get("notes"), NOTES_MAX) or generic_notes,
                }
                if not any(
                    rec[k] is not None
                    for k in ("negotiated_dollar", "negotiated_percentage", "negotiated_algorithm")
                ):
                    continue
                rows.append({**base, **ident, **rec})
                emitted = True
            if not emitted:  # item listed with gross/cash only
                rows.append(
                    {
                        **base,
                        **ident,
                        **{k: None for k in RATE_FIELDS if k not in base and k not in ident},
                    }
                )
    stats = {"data_rows": n, "payer_plan_columns": len(groups) if not tall else None}
    return ParseResult(layout, finalize_header(header), _complete(rows), stats)


def _complete(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: r.get(k) for k in RATE_FIELDS} for r in rows]


# ------------------------------------------------------------------------ JSON

_ITEM = "standard_charge_information.item"


def parse_json(fh: IO[bytes], matcher: PanelMatcher) -> ParseResult:
    raw_header: dict[str, Any] = {}
    rows: list[dict[str, Any]] = []
    n_items = 0
    builder: ijson.ObjectBuilder | None = None
    depth = 0
    saw_items = False
    for prefix, event, value in ijson.parse(fh, use_float=False):
        if builder is not None:
            builder.event(event, value)
            if event in ("start_map", "start_array"):
                depth += 1
            elif event in ("end_map", "end_array"):
                depth -= 1
                if depth == 0:
                    n_items += 1
                    _json_item(builder.value, n_items, matcher, rows)
                    builder = None
            continue
        if prefix == _ITEM and event == "start_map":
            saw_items = True
            builder = ijson.ObjectBuilder()
            builder.event(event, value)
            depth = 1
            continue
        if prefix.startswith(("standard_charge_information", "modifier_information")):
            continue
        if event in ("string", "number", "boolean"):
            # top-level scalars and lists of scalars: hospital_name, location_name.item,
            # license_information.license_number, attestation.confirm_attestation, ...
            key = prefix.removesuffix(".item")
            if prefix.endswith(".item"):
                raw_header.setdefault(key, []).append(value)
            else:
                raw_header[key] = value
    if not saw_items and not raw_header.get("hospital_name"):
        raise NonConforming("JSON has no standard_charge_information and no hospital_name")
    h = {
        "hospital_name": raw_header.get("hospital_name"),
        "last_updated_on": raw_header.get("last_updated_on"),
        "version": raw_header.get("version"),
        "location_name": raw_header.get("location_name", raw_header.get("hospital_location")),
        "hospital_address": raw_header.get("hospital_address"),
        "license_number": raw_header.get("license_information.license_number"),
        "license_state": raw_header.get("license_information.state"),
        "type_2_npi": raw_header.get("type_2_npi"),
        "attestation": raw_header.get(
            "attestation.confirm_attestation", raw_header.get("affirmation.confirm_affirmation")
        ),
        "attester_name": raw_header.get("attestation.attester_name"),
    }
    stats = {"items": n_items, "has_standard_charge_information": saw_items}
    return ParseResult("json", finalize_header(h), _complete(rows), stats)


def _json_item(
    item: dict[str, Any], n: int, matcher: PanelMatcher, rows: list[dict[str, Any]]
) -> None:
    codes = [
        (str(ci.get("type") or ""), str(ci.get("code") or ""))
        for ci in item.get("code_information") or []
        if isinstance(ci, dict)
    ]
    matches = [(mt, t, c) for t, c in codes if (mt := matcher.match(t, c))]
    if not matches:
        return
    other = "|".join(f"{t}:{c}" for t, c in codes)
    for sc in item.get("standard_charges") or []:
        if not isinstance(sc, dict):
            continue
        mods = sc.get("modifier_code")
        base = {
            "mrf_row": n,
            "description": _txt(item.get("description"), NOTES_MAX),
            "other_codes": other,
            "modifiers": "|".join(map(str, mods)) if isinstance(mods, list) else _txt(mods),
            "setting": _txt(sc.get("setting")),
            "gross_charge": _num(sc.get("gross_charge")),
            "discounted_cash": _num(sc.get("discounted_cash")),
            "min_charge": _num(sc.get("minimum")),
            "max_charge": _num(sc.get("maximum")),
        }
        generic_notes = _txt(sc.get("additional_generic_notes"), NOTES_MAX)
        payers = [p for p in sc.get("payers_information") or [] if isinstance(p, dict)]
        for (ptype, pcode), rawt, rawc in matches:
            ident = {
                "code": pcode,
                "code_type": ptype,
                "code_raw": rawc.strip(),
                "code_type_raw": rawt.strip() or None,
            }
            if not payers:
                rows.append({**base, **ident, "notes": generic_notes})
            for p in payers:
                rows.append(
                    {
                        **base,
                        **ident,
                        "payer_name": _txt(p.get("payer_name")),
                        "plan_name": _txt(p.get("plan_name")),
                        "negotiated_dollar": _num(p.get("standard_charge_dollar")),
                        "negotiated_percentage": _num(p.get("standard_charge_percentage")),
                        "negotiated_algorithm": _txt(p.get("standard_charge_algorithm"), ALGO_MAX),
                        "estimated_amount": _num(p.get("estimated_amount")),
                        "median_amount": _num(p.get("median_amount")),
                        "p10_amount": _num(p.get("10th_percentile")),
                        "p90_amount": _num(p.get("90th_percentile")),
                        "count": _count(p.get("count")),
                        "methodology": _txt(p.get("methodology")),
                        "notes": _txt(p.get("additional_payer_notes"), NOTES_MAX) or generic_notes,
                    }
                )


# ------------------------------------------------------------------- dispatch


def sniff(head: bytes) -> str:
    """Container/format from the first bytes: zip | gzip | json | csv | html | xlsx?"""
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    s = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if s[:1] in (b"{", b"["):
        return "json"
    low = s[:200].lower()
    if low.startswith((b"<!doctype html", b"<html")) or b"<html" in low:
        return "html"
    if s.startswith(b"\xd0\xcf\x11\xe0"):
        return "xls"
    return "csv"


def parse_stream(fh: IO[bytes], kind: str, matcher: PanelMatcher) -> ParseResult:
    if kind == "json":
        return parse_json(fh, matcher)
    if kind == "csv":
        return parse_csv(fh, matcher)
    raise NonConforming(f"unsupported content: {kind}")
