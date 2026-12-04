"""Static scorecard site for GitHub Pages: one HTML page, no build step, no external assets.

The page works without JavaScript (plain tables); a few lines of script add sorting and a
filter box to the hospital table.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

import polars as pl

from clearcare.config import Config

RELATIONSHIP = {
    "both": "both list it",
    "hospital_only": "hospital lists insurer; insurer file omits hospital",
    "insurer_only": "insurer file lists hospital; hospital lists no rates for insurer",
    "none": "no contract evident",
    "unknown": "a file could not be read",
}
COMPONENTS = [
    ("availability", "Files available"),
    ("completeness", "Services covered"),
    ("overlap", "Services on both sides"),
    ("concordance", "Rates agree"),
    ("plausibility", "Rates plausible"),
    ("conflicts", "Free of conflicts"),
    ("ghost_rates", "Free of ghost rates"),
]


def e(x: object) -> str:
    return html.escape("" if x is None else str(x))


def pct(x: object) -> str:
    return f"{100 * x:.0f}%" if isinstance(x, int | float) else "–"


def gh_anchor(title: str) -> str:
    """GitHub's heading anchor: lowercase, drop punctuation, spaces to hyphens."""
    s = re.sub(r"[^\w\- ]", "", title.lower(), flags=re.UNICODE)
    return s.replace(" ", "-")


def parse_findings(md: str) -> list[dict[str, str]]:
    """`## F-0NN Title` headings with their Status line, newest first."""
    out: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for line in md.splitlines():
        m = re.match(r"^## (F-\d+)\s+(.*)$", line)
        if m:
            cur = {"id": m.group(1), "title": m.group(2).strip(), "status": ""}
            cur["anchor"] = gh_anchor(line[3:].strip())
            out.append(cur)
            continue
        s = re.match(r"^\* \*\*Status:\*\*\s*(.*)$", line)
        if s and cur is not None and not cur["status"]:
            cur["status"] = s.group(1).strip()
    return list(reversed(out))


def network_summary(
    scores: pl.DataFrame, comp: pl.DataFrame | None, cfg: Config
) -> list[dict[str, object]]:
    labels = {n.id: (i.name, n.label) for i in cfg.insurers.insurers for n in i.networks}
    rows: list[dict[str, object]] = []
    for net, g in scores.group_by("network_id", maintain_order=True):
        nid = str(net[0])
        scored = g.filter(pl.col("scored"))
        agree = divergent = compared = 0
        if comp is not None and comp.height:
            c = comp.filter((pl.col("network_id") == nid) & pl.col("band").is_not_null())
            compared = c.height
            agree = c.filter(pl.col("band").is_in(["exact", "near"])).height
            divergent = c.filter(pl.col("band") == "divergent").height
        ins, label = labels.get(nid, (g["insurer_id"][0], nid))
        rows.append(
            {
                "insurer": ins,
                "network": label,
                "network_id": nid,
                "primary": bool(g["is_primary"][0]),
                "scored": scored.height,
                "in_file": int(g["insurer_lists_hospital"].sum())
                if "insurer_lists_hospital" in g.columns
                else int(g.filter(pl.col("relationship").is_in(["both", "insurer_only"])).height),
                "compared": compared,
                "agree": agree / compared if compared else None,
                "divergent": divergent / compared if compared else None,
                "composite": scored["composite"].median() if scored.height else None,
            }
        )
    rows.sort(key=lambda r: (not r["primary"], str(r["insurer"]), str(r["network"])))
    return rows


CSS = """
:root{--fg:#1b1f24;--muted:#57606a;--bg:#fff;--line:#d0d7de;--soft:#f6f8fa;--accent:#0b5cad}
@media (prefers-color-scheme:dark){:root{--fg:#e6edf3;--muted:#9aa4ae;--bg:#0d1117;
--line:#30363d;--soft:#161b22;--accent:#58a6ff}}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 system-ui,-apple-system,"Segoe UI",
Roboto,sans-serif;color:var(--fg);background:var(--bg)}
main{max-width:1180px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:28px;margin:0 0 4px}h2{font-size:20px;margin:40px 0 8px}
p{max-width:72ch}.muted{color:var(--muted)}a{color:var(--accent)}
table{border-collapse:collapse;width:100%;font-size:14px;font-variant-numeric:tabular-nums}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{background:var(--soft);position:sticky;top:0;cursor:default}
td.n,th.n{text-align:right}th[data-sort]{cursor:pointer}
.stats{display:flex;flex-wrap:wrap;gap:12px;margin:16px 0}
.stat{border:1px solid var(--line);border-radius:8px;padding:10px 14px;min-width:150px}
.stat b{display:block;font-size:22px}.wrap{overflow-x:auto;max-height:70vh}
input[type=search]{font:inherit;padding:6px 10px;border:1px solid var(--line);
border-radius:6px;background:var(--bg);color:var(--fg);width:min(420px,100%)}
.tag{font-size:12px;border:1px solid var(--line);border-radius:10px;padding:0 6px}
footer{margin-top:48px;font-size:14px;color:var(--muted)}
"""

JS = """
document.querySelectorAll('table[data-sortable]').forEach(t=>{
 const body=t.tBodies[0];
 t.querySelectorAll('th[data-sort]').forEach((th,i)=>{let asc=true;
  th.addEventListener('click',()=>{const rows=[...body.rows];const num=th.dataset.sort==='n';
   rows.sort((a,b)=>{let x=a.cells[i].dataset.v??a.cells[i].textContent,
    y=b.cells[i].dataset.v??b.cells[i].textContent;
    if(num){x=parseFloat(x);y=parseFloat(y);x=isNaN(x)?-1:x;y=isNaN(y)?-1:y;return asc?x-y:y-x}
    return asc?x.localeCompare(y):y.localeCompare(x)});
   asc=!asc;rows.forEach(r=>body.appendChild(r))})})});
const f=document.getElementById('filter');
if(f){f.addEventListener('input',()=>{const q=f.value.toLowerCase();
 document.querySelectorAll('#pairs tbody tr').forEach(r=>{
  r.hidden=!r.textContent.toLowerCase().includes(q)})})}
"""


def _num(x: object) -> str:
    return f"{x:.6f}" if isinstance(x, int | float) else ""


def render_site(
    site: Path,
    month: str,
    frames: dict[str, pl.DataFrame],
    cfg: Config,
    findings_md: str = "",
) -> Path:
    site.mkdir(parents=True, exist_ok=True)
    pub = cfg.scope.publish
    scores = frames.get("hospital_scores", pl.DataFrame())
    comp = frames.get("rate_comparison")
    hfiles = frames.get("hospital_files", pl.DataFrame())
    ifiles = frames.get("insurer_files", pl.DataFrame())
    n_hosp = scores["ccn"].n_unique() if scores.height else 0
    n_mrf_ok = hfiles.filter(pl.col("availability_status") == "ok").height if hfiles.height else 0
    n_ifiles_ok = ifiles.filter(pl.col("status") == "ok").height if ifiles.height else 0
    parts: list[str] = []
    a = parts.append
    a("<!doctype html><html lang='en'><head><meta charset='utf-8'>")
    a("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    a(f"<title>ClearCare Index: California, {e(month)}</title>")
    a(
        "<meta name='description' content='Do hospital and insurer price transparency files agree? "
        "A monthly open audit for California hospitals.'>"
    )
    a(f"<style>{CSS}</style></head><body><main>")
    a(f"<h1>ClearCare Index</h1><p class='muted'>California hospitals · data for {e(month)}</p>")
    a(
        "<p>Hospitals and insurers must each publish their negotiated prices. This audit "
        "compares the two, service by service, for a fixed panel of common services, and "
        "scores every hospital × insurer network on whether the files exist, cover the "
        "services, and agree.</p>"
    )
    a("<div class='stats'>")
    for label, val in [
        ("hospitals in scope", n_hosp),
        ("hospital price files read", n_mrf_ok),
        ("insurer files read", f"{n_ifiles_ok} of {ifiles.height}" if ifiles.height else 0),
        (
            "rates compared",
            comp.filter(pl.col("band").is_not_null()).height if comp is not None else 0,
        ),
    ]:
        a(f"<div class='stat'><b>{e(val)}</b>{e(label)}</div>")
    a("</div>")

    # networks
    a(
        "<h2>By insurer network</h2><p class='muted'>“Rates agree” counts services where the "
        "hospital publishes a rate within 10% (or $1) of the insurer's for the same service. "
        "Primary networks are each insurer's main PPO/OAP file.</p>"
    )
    a(
        "<div class='wrap'><table><thead><tr><th>Insurer</th><th>Network</th>"
        "<th class='n'>Hospitals scored</th><th class='n'>In insurer file</th>"
        "<th class='n'>Rates compared</th><th class='n'>Rates agree</th>"
        "<th class='n'>Divergent</th><th class='n'>Median score</th></tr></thead><tbody>"
    )
    for r in network_summary(scores, comp, cfg) if scores.height else []:
        tag = " <span class='tag'>primary</span>" if r["primary"] else ""
        a(
            f"<tr><td>{e(r['insurer'])}</td><td>{e(r['network'])}{tag}</td>"
            f"<td class='n'>{r['scored']}</td><td class='n'>{r['in_file']}</td>"
            f"<td class='n'>{r['compared']}</td><td class='n'>{pct(r['agree'])}</td>"
            f"<td class='n'>{pct(r['divergent'])}</td>"
            f"<td class='n'>{pct(r['composite'])}</td></tr>"
        )
    a("</tbody></table></div>")

    # findings
    found = parse_findings(findings_md)
    if found:
        a(
            "<h2>Findings</h2><p class='muted'>Broken or ambiguous public data found while "
            "building the audit. Each links to its evidence.</p><ul>"
        )
        for f in found:
            url = f"{pub.repo_url}/blob/main/docs/findings.md#{f['anchor']}"
            st = f" <span class='muted'>({e(f['status'])})</span>" if f["status"] else ""
            a(f"<li><a href='{e(url)}'>{e(f['id'])}</a> {e(f['title'])}{st}</li>")
        a("</ul>")

    # hospital table: scored pairs, primary networks
    a(
        "<h2>Hospital scores</h2><p class='muted'>Primary networks; pairs with no evident "
        "contract are not scored. Click a column to sort. Scores are shares from 0 to 100%; "
        "– means the component could not be computed.</p>"
    )
    a(
        "<p><input id='filter' type='search' placeholder='Filter by hospital, city or insurer'"
        " aria-label='Filter hospitals'></p>"
    )
    head = "".join(f"<th class='n' data-sort='n'>{e(lbl)}</th>" for _, lbl in COMPONENTS)
    a(
        "<div class='wrap'><table id='pairs' data-sortable><thead><tr>"
        "<th data-sort='s'>Hospital</th><th data-sort='s'>City</th>"
        "<th data-sort='s'>Insurer network</th><th data-sort='s'>Contract evidence</th>"
        f"{head}<th class='n' data-sort='n'>Score</th></tr></thead><tbody>"
    )
    if scores.height:
        labels = {n.id: n.label for i in cfg.insurers.insurers for n in i.networks}
        prim = scores.filter(pl.col("is_primary") & pl.col("scored")).sort(
            ["composite", "ccn"], descending=[True, False], nulls_last=True
        )
        for r in prim.iter_rows(named=True):
            cells = "".join(
                f"<td class='n' data-v='{_num(r[m])}'>{pct(r[m])}</td>" for m, _ in COMPONENTS
            )
            a(
                f"<tr><td>{e(r['hospital_name'])} <span class='muted'>{e(r['ccn'])}</span></td>"
                f"<td>{e(r['city'])}</td><td>{e(labels.get(str(r['network_id']), r['network_id']))}"
                f"</td><td>{e(RELATIONSHIP.get(str(r['relationship']), r['relationship']))}</td>"
                f"{cells}<td class='n' data-v='{_num(r['composite'])}'>"
                f"<b>{pct(r['composite'])}</b></td></tr>"
            )
    a("</tbody></table></div>")

    # method + downloads
    a("<h2>How it works</h2><ul>")
    a(
        "<li>Hospital files are found through each hospital's <code>cms-hpt.txt</code>; "
        "insurer files through each insurer's table of contents. Insurer files are streamed "
        "and filtered, never stored.</li>"
    )
    a(
        "<li>Rates are matched by hospital (NPI or EIN), service code and rate type. A hospital "
        "lists one rate per plan; the closest hospital rate to the insurer's is compared, and "
        "HMO plans are only compared with HMO networks.</li>"
    )
    a(
        "<li>The score is the weighted mean of the components that could be computed. Weights "
        f"and thresholds: <a href='{e(pub.repo_url)}/blob/main/config/scoring.yaml'>"
        f"scoring.yaml</a>; definitions: <a href='{e(pub.repo_url)}/blob/main/docs/"
        "decisions.md'>decisions.md</a>.</li></ul>"
    )
    a("<h2>Data</h2><ul>")
    a(
        f"<li><a href='data/{e(month)}/hospital_scores.csv'>hospital_scores.csv</a> · "
        f"<a href='data/{e(month)}/hospital_scores.parquet'>parquet</a></li>"
    )
    a(
        f"<li><a href='data/{e(month)}/rate_comparison.csv'>rate_comparison.csv</a> · "
        f"<a href='data/{e(month)}/rate_comparison.parquet'>parquet</a></li>"
    )
    if pub.hf_repo:
        a(
            f"<li>Full monthly dataset with provenance: <a href='https://huggingface.co/"
            f"datasets/{e(pub.hf_repo)}'>huggingface.co/datasets/{e(pub.hf_repo)}</a></li>"
        )
    a("</ul>")
    a(
        f"<footer>Open source: <a href='{e(pub.repo_url)}'>{e(pub.repo_url)}</a>. Derived data "
        "CC BY 4.0. CPT® is a registered trademark of the American Medical Association; codes "
        "are shown without descriptors. Not medical or financial advice.</footer>"
    )
    a(f"</main><script>{JS}</script></body></html>")
    out = site / "index.html"
    out.write_text("".join(parts), encoding="utf-8")
    (site / ".nojekyll").write_text("")
    return out
