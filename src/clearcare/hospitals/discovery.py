"""Find each hospital's MRF: candidate domains -> /cms-hpt.txt -> entry matched to a CCN.

Candidate domains (D-017):
  1. registrable domains of the hospital's NPPES endpoint records (Direct / FHIR
     addresses), minus vendor domains listed in config/scope.yaml;
  2. the reviewed seed list config/hospital_domains.yaml.
Every domain is tried at https://<domain>/cms-hpt.txt, then https://www.<domain>/...
All entries from all files go into one pool and are matched to hospitals by name (and by
the NPI in the MRF file name when present), so a system-level file (e.g. one cms-hpt.txt
for 20 hospitals) covers all of its hospitals.
"""

from __future__ import annotations

import ipaddress
import logging
import math
import random
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import polars as pl
import yaml

from clearcare.config import DEFAULT_CONFIG_DIR, Config
from clearcare.hospitals.txtfile import parse_mrf_filename, parse_txt
from clearcare.http import FetchError, PoliteClient
from clearcare.normalize.text import distinctive_tokens, name_tokens, norm_city

log = logging.getLogger(__name__)

TXT_MAX_BYTES = 2 * 1024**2

DOMAIN_SCHEMA: dict[str, Any] = {
    "domain": pl.Utf8,
    "sources": pl.List(pl.Utf8),
    "txt_url": pl.Utf8,
    "status": pl.Utf8,  # ok | no_entries | served_html | http_<code> | <fetch error kind>
    "http_status": pl.Int64,
    "final_url": pl.Utf8,
    "fetched_at": pl.Utf8,
    "sha256": pl.Utf8,
    "n_entries": pl.Int64,
    "deviations": pl.List(pl.Utf8),
    "attempts": pl.List(pl.Utf8),
}

ENTRY_SCHEMA: dict[str, Any] = {
    "domain": pl.Utf8,
    "txt_url": pl.Utf8,
    "entry_position": pl.Int64,
    "location_name": pl.Utf8,
    "source_page_url": pl.Utf8,
    "mrf_url": pl.Utf8,
    "contact_name": pl.Utf8,
    "contact_email_domain": pl.Utf8,  # domain only: no personal addresses stored
    "mrf_filename": pl.Utf8,
    "filename_conforms": pl.Boolean,
    "filename_ein": pl.Utf8,
    "filename_npi": pl.Utf8,
    "filename_ext": pl.Utf8,
}


def registrable(domain: str | None) -> str | None:
    """Rough eTLD+1 (no public-suffix list): last two labels; three for *.ca.gov etc."""
    if not domain:
        return None
    d = domain.strip().lower().rstrip(".")
    try:
        ipaddress.ip_address(d)
        return None
    except ValueError:
        pass
    parts = [p for p in d.split(".") if p]
    if len(parts) < 2 or not parts[-1].isalpha():
        return None
    if len(parts) >= 3 and parts[-1] in ("gov", "us") and len(parts[-2]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def load_seed_domains(cfg: Config, config_dir: str | Path | None = None) -> list[str]:
    d = Path(config_dir) if config_dir else DEFAULT_CONFIG_DIR
    doc = yaml.safe_load((d / cfg.scope.hospitals.seed_domains_file).read_text())
    return [str(x).strip().lower() for x in doc.get("domains", []) if str(x).strip()]


def candidate_domains(
    seed: Iterable[str], endpoints: pl.DataFrame, bridge: pl.DataFrame, vendors: Iterable[str]
) -> dict[str, list[str]]:
    """domain -> sources ('seed', 'nppes_endpoint')."""
    vend = {v.lower() for v in vendors}
    out: dict[str, set[str]] = {}
    for d in seed:
        out.setdefault(d, set()).add("seed")
    strong = set(bridge.filter(pl.col("confidence").is_in(["high", "medium"]))["npi"].to_list())
    for npi, dom in endpoints.select("npi", "endpoint_domain").iter_rows():
        if npi not in strong:
            continue
        reg = registrable(dom)
        if reg and reg not in vend:
            out.setdefault(reg, set()).add("nppes_endpoint")
    return {d: sorted(s) for d, s in sorted(out.items())}


def _txt_urls(domain: str) -> list[str]:
    urls = [f"https://{domain}/cms-hpt.txt"]
    if not domain.startswith("www.") and domain.count(".") == 1:
        urls.append(f"https://www.{domain}/cms-hpt.txt")
    return urls


def fetch_txt(client: PoliteClient, domain: str, sources: list[str]) -> tuple[dict, list[dict]]:
    attempts: list[str] = []
    last: dict[str, Any] = {}
    for url in _txt_urls(domain):
        try:
            body, rec = client.get_bytes(url, max_bytes=TXT_MAX_BYTES)
        except FetchError as e:
            status = f"http_{e.status_code}" if e.kind == "http_status" else e.kind
            attempts.append(f"{url} -> {status}")
            last = {"txt_url": url, "status": status, "http_status": e.status_code}
            continue
        parsed = parse_txt(body)
        status = (
            "ok"
            if parsed.entries
            else ("served_html" if "served_html_not_text" in parsed.deviations else "no_entries")
        )
        attempts.append(f"{url} -> {status}")
        last = {
            "txt_url": url,
            "status": status,
            "http_status": rec.status_code,
            "final_url": rec.final_url,
            "fetched_at": rec.fetched_at,
            "sha256": rec.sha256,
            "n_entries": len(parsed.entries),
            "deviations": parsed.deviations,
        }
        if status == "ok":
            entries = []
            for ent in parsed.entries:
                fn = parse_mrf_filename(ent.mrf_url or "")
                d = ent.as_dict()
                email = d.pop("contact_email")
                entries.append(
                    {
                        "domain": domain,
                        "txt_url": url,
                        **d,
                        "contact_email_domain": (
                            str(email).rsplit("@", 1)[-1].lower()
                            if email and "@" in str(email)
                            else None
                        ),
                        "mrf_filename": fn.filename or None,
                        "filename_conforms": fn.conforms,
                        "filename_ein": fn.ein,
                        "filename_npi": fn.npi,
                        "filename_ext": fn.ext,
                    }
                )
            return {"domain": domain, "sources": sources, "attempts": attempts, **last}, entries
    return {"domain": domain, "sources": sources, "attempts": attempts, **last}, []


def fetch_all_txt(
    client: PoliteClient, domains: dict[str, list[str]], workers: int = 8
) -> tuple[pl.DataFrame, pl.DataFrame]:
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(lambda kv: fetch_txt(client, kv[0], kv[1]), domains.items()))
    dom_rows = [{k: r.get(k) for k in DOMAIN_SCHEMA} for r, _ in results]
    ent_rows = [e for _, es in results for e in es]
    doms = pl.DataFrame(dom_rows, schema=DOMAIN_SCHEMA).sort("domain")
    ents = pl.DataFrame(ent_rows, schema=ENTRY_SCHEMA).sort(["domain", "entry_position"])
    return doms, ents


# ------------------------------------------------------------------------ matching

MATCH_SCHEMA: dict[str, Any] = {
    "ccn": pl.Utf8,
    "match_status": pl.Utf8,  # matched | ambiguous | no_entry
    "match_confidence": pl.Utf8,
    "match_method": pl.Utf8,
    "match_score": pl.Float64,
    "name_dice": pl.Float64,
    "domain_affinity": pl.Boolean,
    "city_in_name": pl.Boolean,
    "n_candidates": pl.Int64,
    "domain": pl.Utf8,
    "txt_url": pl.Utf8,
    "entry_position": pl.Int64,
    "location_name": pl.Utf8,
    "mrf_url": pl.Utf8,
    "runner_up_location_name": pl.Utf8,
    "runner_up_score": pl.Float64,
}


class TokenWeights:
    """IDF weights over every hospital and entry name: rare words count more (D-017)."""

    def __init__(self, names: Iterable[str]) -> None:
        docs = [name_tokens(n) for n in names if n]
        self.n = max(len(docs), 1)
        df: dict[str, int] = {}
        for d in docs:
            for t in d:
                df[t] = df.get(t, 0) + 1
        self.idf = {t: math.log(self.n / c) for t, c in df.items()}
        self.default = math.log(self.n)

    def w(self, toks: frozenset[str]) -> float:
        return sum(self.idf.get(t, self.default) for t in toks)

    def dice(self, a: str, b: str, drop: frozenset[str] = frozenset()) -> float:
        ta, tb = name_tokens(a) - drop, name_tokens(b) - drop
        denom = self.w(ta) + self.w(tb)
        return 2 * self.w(ta & tb) / denom if denom else 0.0


# Words that say where or what a hospital is, not which organization it belongs to.
_NOT_A_SYSTEM = frozenset(
    (
        "VALLEY COMMUNITY REGIONAL MEMORIAL GENERAL SAINT ST SANTA SAN NORTH SOUTH EAST WEST "
        "COAST DESERT MOUNTAIN MOUNTAINS LAKE RIVER BAY CITY COUNTY OAKS HILLS PACIFIC "
        "CALIFORNIA DOCTORS PHYSICIANS HEALTH MEDICAL CENTER HOSPITAL CARE UNIVERSITY"
    ).split()
)


def _affinity(domain: str, tokens: frozenset[str]) -> bool:
    """True when the domain's main label starts with a distinctive organization word of the
    hospital's names (SUTTER -> sutterhealth.org, KAISER -> healthy.kaiserpermanente.org)."""
    labels = [lab for lab in domain.lower().replace("-", "").split(".")[:-1] if lab != "www"]
    return any(
        len(t) >= 4 and t not in _NOT_A_SYSTEM and any(lab.startswith(t.lower()) for lab in labels)
        for t in tokens
    )


def match_entries(
    dim: pl.DataFrame,
    entries: pl.DataFrame,
    min_score: float,
    high_score: float,
    *,
    affinity_bonus: float = 0.25,
    city_bonus: float = 0.15,
    secondary_name_factor: float = 0.9,
    min_dice_with_affinity: float = 0.45,
    foreign_min_dice: float = 0.85,
    ambiguity_margin: float = 0.05,
) -> pl.DataFrame:
    """Assign at most one cms-hpt.txt entry to each hospital (D-017).

    Pair score = IDF-weighted Dice(name, location-name), with enrollment names discounted
    by `secondary_name_factor`, + `affinity_bonus` if the entry's domain starts with an
    organization word from the hospital's names, + `city_bonus` if the hospital's city is
    in the location-name. A pair is a candidate if the MRF file-name NPI belongs to the
    hospital, or (affinity and Dice >= min_dice_with_affinity), or score >= min_score
    without affinity. Pairs are then assigned greedily, best first, one entry per hospital
    and one hospital per entry. 'ambiguous' when the hospital's next-best candidate scores
    within `ambiguity_margin`.
    """
    ents = [e for e in entries.iter_rows(named=True) if e["location_name"] or e["filename_npi"]]
    hosp = []
    for h in dim.iter_rows(named=True):
        primary = h["hospital_name"]
        secondary = [n for n in (h.get("enrollment_legal_name"), h.get("enrollment_dba_name")) if n]
        hosp.append((h, primary, secondary))
    weights = TokenWeights(
        [n for _, p, ss in hosp for n in [p, *ss]] + [e["location_name"] or "" for e in ents]
    )
    # Domains that belong to an organization: some hospital's org word is in the domain.
    system_domains = {
        dom
        for dom in {e["domain"] for e in ents}
        for h, p, ss in hosp
        if _affinity(
            dom,
            frozenset().union(*(distinctive_tokens(n) for n in [p, *ss]))
            - frozenset(norm_city(h["city"]).split()),
        )
    }
    cands: dict[str, list[tuple[tuple[bool, float], float, bool, bool, dict]]] = {}
    for h, primary, secondary in hosp:
        city = frozenset(norm_city(h["city"]).split())
        npis = set(h["npis_all"] or [])
        distinct = frozenset().union(*(distinctive_tokens(n) for n in [primary, *secondary]))
        lst = []
        for e in ents:
            loc = e["location_name"] or ""
            fn_npi = bool(e["filename_npi"] and e["filename_npi"] in npis)
            # Best of: names as written, and names without the city's words (the city is
            # also scored by city_bonus). Kaiser-style names are mostly the city; others
            # ("El Camino Hospital (Mountain View)") match better without it.
            dice = max(
                f * weights.dice(n, loc, drop)
                for f, n in [(1.0, primary)] + [(secondary_name_factor, x) for x in secondary]
                for drop in (frozenset(), city)
            )
            # A file-name NPI is decisive only if the names do not contradict it: one
            # system labelled another hospital's file with this hospital's NPI (F-013).
            fn_npi = fn_npi and dice >= 0.3
            if not fn_npi and dice < 0.3:
                continue
            aff = _affinity(e["domain"], distinct - city)
            city_in = bool(city) and city <= name_tokens(loc)
            score = round(dice + affinity_bonus * aff + city_bonus * city_in, 6)
            # Another organization's domain needs a near-exact name to count (D-017).
            foreign = not aff and e["domain"] in system_domains
            ok = (
                fn_npi
                or (aff and dice >= min_dice_with_affinity)
                or (not aff and score >= min_score and (not foreign or dice >= foreign_min_dice))
            )
            if ok:
                lst.append(((fn_npi, score), dice, aff, city_in, e))
        lst.sort(key=lambda s: (s[0], s[4]["domain"], -s[4]["entry_position"]), reverse=True)
        cands[h["ccn"]] = lst

    # greedy one-to-one assignment
    pairs = sorted(
        ((c[0], ccn, i) for ccn, lst in cands.items() for i, c in enumerate(lst)),
        key=lambda t: (t[0], t[1]),
        reverse=True,
    )
    assigned: dict[str, int] = {}
    used: set[tuple[str, int]] = set()
    for _, ccn, i in pairs:
        e = cands[ccn][i][4]
        key = (e["txt_url"], e["entry_position"])
        if ccn in assigned or key in used:
            continue
        assigned[ccn] = i
        used.add(key)

    rows: list[dict[str, Any]] = []
    for h, _, _ in hosp:
        ccn = h["ccn"]
        lst = cands[ccn]
        base = {"ccn": ccn, "n_candidates": len(lst)}
        if ccn not in assigned:
            status = "no_entry" if not lst else "entry_taken_by_better_match"
            rows.append({**base, "match_status": status})
            continue
        (fn_npi, score), dice, aff, city_in, best = lst[assigned[ccn]]
        taken_by_others = used - {(best["txt_url"], best["entry_position"])}
        runner = next(
            (
                c
                for j, c in enumerate(lst)
                if j != assigned[ccn]
                and c[4]["mrf_url"] != best["mrf_url"]
                and (c[4]["txt_url"], c[4]["entry_position"]) not in taken_by_others
            ),
            None,
        )

        ambiguous = (
            not fn_npi
            and runner is not None
            and not runner[0][0]
            and score - runner[0][1] < ambiguity_margin
        )
        if fn_npi:
            conf, method = "high", "filename_npi"
        elif score >= high_score:
            conf, method = "high", "name"
        elif score >= (min_score + high_score) / 2:
            conf, method = "medium", "name"
        else:
            conf, method = "low", "name"
        rows.append(
            {
                **base,
                "match_status": "ambiguous" if ambiguous else "matched",
                "match_confidence": "low" if ambiguous else conf,
                "match_method": method,
                "match_score": score,
                "name_dice": dice,
                "domain_affinity": aff,
                "city_in_name": city_in,
                "domain": best["domain"],
                "txt_url": best["txt_url"],
                "entry_position": best["entry_position"],
                "location_name": best["location_name"],
                "mrf_url": best["mrf_url"],
                "runner_up_location_name": runner[4]["location_name"] if runner else None,
                "runner_up_score": runner[0][1] if runner else None,
            }
        )
    return pl.DataFrame(rows, schema=MATCH_SCHEMA).sort("ccn")


def sample_ccns(matches: pl.DataFrame, n: int, seed: int) -> list[str]:
    """Deterministic sample among hospitals with a matched MRF URL."""
    pool = sorted(
        matches.filter((pl.col("match_status") == "matched") & pl.col("mrf_url").is_not_null())[
            "ccn"
        ].to_list()
    )
    return sorted(random.Random(seed).sample(pool, min(n, len(pool))))
