"""Name and address normalization used to link records across CMS datasets.

These are deliberately simple and deterministic. Every link built from them carries a
confidence flag, so a wrong fuzzy match is visible downstream rather than silent.
"""

from __future__ import annotations

import re
from functools import lru_cache

_PUNCT = re.compile(r"[^A-Z0-9 ]+")
_SPACES = re.compile(r"\s+")

# Legal-form noise that never distinguishes one hospital from another.
_NAME_NOISE = frozenset(
    [
        "THE",
        "INC",
        "INCORPORATED",
        "LLC",
        "L",
        "L",
        "C",
        "LP",
        "LLP",
        "PC",
        "CORP",
        "CORPORATION",
        "CO",
        "COMPANY",
        "DBA",
        "OF",
        "AND",
        "AT",
        "A",
    ]
)
# Words so common in hospital names that sharing them is weak evidence of a match.
_NAME_GENERIC = frozenset(
    [
        "HOSPITAL",
        "HOSPITALS",
        "MEDICAL",
        "MED",
        "CENTER",
        "CENTERS",
        "CTR",
        "HEALTH",
        "HEALTHCARE",
        "CARE",
        "SYSTEM",
        "SYSTEMS",
        "REGIONAL",
        "COMMUNITY",
        "MEMORIAL",
        "GENERAL",
        "CAMPUS",
        "FOUNDATION",
        "SERVICES",
        "DISTRICT",
        "INPATIENT",
        "ACUTE",
        "CALIFORNIA",
        "CA",
    ]
)

_STREET_ABBR = {
    "STREET": "ST",
    "AVENUE": "AVE",
    "AV": "AVE",
    "BOULEVARD": "BLVD",
    "DRIVE": "DR",
    "ROAD": "RD",
    "LANE": "LN",
    "COURT": "CT",
    "PLACE": "PL",
    "PARKWAY": "PKWY",
    "HIGHWAY": "HWY",
    "CIRCLE": "CIR",
    "TERRACE": "TER",
    "WAY": "WAY",
    "SQUARE": "SQ",
    "TRAIL": "TRL",
    "NORTH": "N",
    "SOUTH": "S",
    "EAST": "E",
    "WEST": "W",
    "NORTHEAST": "NE",
    "NORTHWEST": "NW",
    "SOUTHEAST": "SE",
    "SOUTHWEST": "SW",
    "SAINT": "ST",
    "MOUNT": "MT",
}
_UNIT_WORDS = frozenset(
    ["STE", "SUITE", "UNIT", "BLDG", "BUILDING", "FL", "FLOOR", "RM", "ROOM", "APT", "DEPT"]
)


def clean(text: str | None) -> str:
    """Upper-case, '&' -> AND, punctuation -> space, collapse whitespace."""
    if not text:
        return ""
    s = text.upper().replace("&", " AND ").replace("'", "")
    s = _PUNCT.sub(" ", s)
    return _SPACES.sub(" ", s).strip()


def norm_name(text: str | None) -> str:
    return " ".join(t for t in clean(text).split() if t not in _NAME_NOISE)


@lru_cache(maxsize=262_144)
def name_tokens(text: str | None) -> frozenset[str]:
    return frozenset(norm_name(text).split())


@lru_cache(maxsize=262_144)
def distinctive_tokens(text: str | None) -> frozenset[str]:
    toks = name_tokens(text)
    return frozenset(t for t in toks if t not in _NAME_GENERIC)


def name_similarity(
    a: str | None,
    b: str | None,
    ignore: frozenset[str] = frozenset(),
    *,
    dice: bool = False,
) -> float:
    """Containment similarity on distinctive tokens, in [0, 1].

    |A ∩ B| / min(|A|, |B|) over tokens that are not generic hospital words; if either
    side has no distinctive tokens, falls back to all tokens. "KAISER FOUNDATION HOSPITAL
    SAN JOSE" vs "KAISER FDN HOSP SAN JOSE MEDICAL CENTER" scores high; two different
    "COMMUNITY HOSPITAL"s with nothing else in common score 0.
    """
    da, db = distinctive_tokens(a) - ignore, distinctive_tokens(b) - ignore
    if ignore and (not da or not db):
        # Callers pass `ignore` (e.g. the city's words) when those tokens are the only thing
        # the names could share by coincidence; with nothing else left there is no evidence.
        return 0.0
    if not da or not db:
        da, db = name_tokens(a), name_tokens(b)
    if not da or not db:
        return 0.0
    if dice:  # stricter: penalizes extra tokens on either side
        return 2 * len(da & db) / (len(da) + len(db))
    return len(da & db) / min(len(da), len(db))


def norm_address(text: str | None) -> str:
    """Street line normalized: abbreviations applied, unit/suite designators dropped."""
    toks = clean(text).split()
    out: list[str] = []
    for i, t in enumerate(toks):
        if t in _UNIT_WORDS or t.startswith("#"):
            break
        # Ordinal/street-name words after the number keep their meaning ("1ST", "SAINT ...").
        out.append(_STREET_ABBR.get(t, t) if i > 0 else t)
    return " ".join(out)


def address_key(text: str | None) -> str:
    """House number + first street-name token: robust to suffix/unit differences.

    "1111 Sonoma Ave Ste 200" -> "1111 SONOMA"; returns "" when there is no house number.
    """
    toks = norm_address(text).split()
    if not toks or not toks[0][0].isdigit():
        return ""
    num = re.match(r"\d+", toks[0])
    assert num is not None
    rest = [t for t in toks[1:] if t not in {"N", "S", "E", "W", "NE", "NW", "SE", "SW"}]
    return f"{num.group(0)} {rest[0]}" if rest else num.group(0)


def zip5(text: str | None) -> str:
    digits = re.sub(r"\D", "", text or "")
    return digits[:5] if len(digits) >= 5 else ""


def norm_city(text: str | None) -> str:
    return clean(text)
