#!/usr/bin/env python3
"""Render the ontology as a behaviour × asset coverage matrix, plus a canonical-field crosswalk
table, plus the stated coverage gaps — one self-contained HTML page.

Input is the export document produced by export_ontology.py:

    {"generated_at": "...", "release_id": 5 | null,
     "realms": {"<realm_key>": {"description": "..."}, ...},
     "classes": [{"class_key", "category", "risk_tier", "description", "analyst_terms",
                  "canonical_fields", "crosswalks"}, ...],
     "assets": [{"asset_id", "source", "scope", "identity_realm", "registry_status",
                 "open_proposals"}, ...],
     "event_bindings": [{"asset_id", "discriminator_field", "discriminator_value", "class_key",
                         "status", "confidence", "provenance", "caveat"}, ...],
     "field_bindings": [{"asset_id", "class_key", "canonical_field", "source_path",
                         "value_format", "coverage_ratio", "status", "caveat"}, ...],
     "identity_links": [...], "canonical_fields": [...], "gaps": [{"asset_id", "summary"}, ...]}

Every label this page draws — category names, asset column headers, crosswalk column headers,
realm swatches — comes from that document. Nothing about a particular deployment's vendors,
sources or vocabulary is hard-coded here; a repointed export changes what the page says without
changing this file.

    python3 scripts/render_map.py --output docs/renders/map.html
    python3 scripts/render_map.py --input export.json --output docs/renders/map.html
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from collections import OrderedDict, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "docs" / "renders" / "map.html"

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


# ── shared vocabulary (fixed, not a vendor's) ────────────────────────────────

RISK_TIERS: tuple[str, ...] = ("critical", "high", "medium", "low")
RISK_RANK: dict[str | None, int] = {t: i for i, t in enumerate(RISK_TIERS)}
RISK_RANK[None] = len(RISK_TIERS)

# A small, fixed categorical palette for identity realms. However many realms an export defines,
# each gets one of these in the order the export lists them — the palette has no opinion on what
# a realm is named.
REALM_PALETTE: tuple[str, ...] = (
    "#2a78d6",
    "#eb6834",
    "#2f9e5b",
    "#a34fd1",
    "#c9a227",
    "#3aa0a0",
    "#c2487a",
    "#6b7cd6",
)


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def realm_colors(doc: dict[str, Any]) -> dict[str | None, str]:
    colors: dict[str | None, str] = {None: "var(--muted)"}
    for i, key in enumerate(doc.get("realms") or {}):
        colors[key] = REALM_PALETTE[i % len(REALM_PALETTE)]
    return colors


def realm_chip(realm: str | None, colors: dict[str | None, str]) -> str:
    if not realm:
        return '<span class="chip chip-none" title="identity realm not set">unassigned</span>'
    col = colors.get(realm, "var(--muted)")
    return f'<span class="chip" style="--dot:{col}"><i></i>{esc(realm)}</span>'


def risk_chip(tier: str | None) -> str:
    if not tier:
        return '<span class="chip chip-none" title="no risk tier recorded">—</span>'
    return f'<span class="chip risk-{esc(tier)}"><i></i>{esc(tier)}</span>'


def category_label(category: str) -> str:
    words = category.replace("_", " ").replace("-", " ").split()
    return " ".join([words[0].capitalize()] + words[1:]) if words else category


def short(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


# ── loading + indexing ───────────────────────────────────────────────────────


def load_export(input_path: Path | None) -> dict[str, Any]:
    if input_path is not None:
        return json.loads(Path(input_path).read_text())
    from export_ontology import build_export  # local import: only needed for the no-input path

    return build_export(from_catalog=True)


def index_export(doc: dict[str, Any]) -> tuple[dict, dict, dict, dict, list]:
    """Build the lookups every renderer needs from the flat export lists: classes and assets by
    id, event/field bindings grouped by (asset, key), and the gap list as-is."""
    classes: OrderedDict[str, dict] = OrderedDict((c["class_key"], c) for c in doc["classes"])
    assets: OrderedDict[str, dict] = OrderedDict((a["asset_id"], a) for a in doc["assets"])

    ev: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for b in doc.get("event_bindings") or []:
        if b["class_key"] not in classes or b["asset_id"] not in assets:
            continue
        ev[(b["asset_id"], b["class_key"])].append(b)

    fb: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for b in doc.get("field_bindings") or []:
        if b["asset_id"] not in assets:
            continue
        ck = b.get("class_key")
        if ck is not None and ck not in classes:
            continue
        fb[(b["asset_id"], b["canonical_field"])].append(b)

    gaps = list(doc.get("gaps") or [])
    return classes, assets, ev, fb, gaps


def categories_in_order(classes: dict[str, dict]) -> list[str]:
    seen: list[str] = []
    for c in classes.values():
        if c["category"] not in seen:
            seen.append(c["category"])
    return seen


def sources_in_order(assets: dict[str, dict]) -> OrderedDict[str, list[str]]:
    groups: OrderedDict[str, list[str]] = OrderedDict()
    for aid, a in assets.items():
        groups.setdefault(a["source"], []).append(aid)
    return groups


def crosswalk_labels(classes: dict[str, dict]) -> list[str]:
    labels: set[str] = set()
    for c in classes.values():
        labels.update((c.get("crosswalks") or {}).keys())
    return sorted(labels)


def binding_status_class(bindings: list[dict]) -> str:
    """solid ('pub') when every binding in the cell is published, hatched ('cand') when every one
    is still a candidate, 'mixed' when the cell carries both — the one visual cue the whole set of
    renderers uses for "how much can I trust this"."""
    statuses = {b.get("status") for b in bindings}
    if statuses <= {"published"}:
        return "pub"
    if statuses <= {"candidate"}:
        return "cand"
    return "mixed"


def step_for(n: int) -> str:
    if n <= 0:
        return "s0"
    if n == 1:
        return "s1"
    if n <= 3:
        return "s2"
    if n <= 6:
        return "s3"
    if n <= 10:
        return "s4"
    return "s5"


# ── behaviour × asset matrix ─────────────────────────────────────────────────


def render_matrix(doc, classes, assets, ev, colors) -> str:
    cats = categories_in_order(classes)
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for c in classes.values():
        by_cat[c["category"]].append(c)
    for c in by_cat.values():
        c.sort(key=lambda k: (RISK_RANK.get(k.get("risk_tier")), k["class_key"]))

    src_groups = sources_in_order(assets)
    asset_ids = [aid for ids in src_groups.values() for aid in ids]
    cw_labels = crosswalk_labels(classes)

    def asset_header(aid: str) -> str:
        a = assets[aid]
        n_vals = sum(len(ev[(aid, ck)]) for ck in classes)
        tip = f"{aid}\nsource: {a['source']}\nscope: {a['scope']}\n{n_vals} discriminator value(s) bound"
        return (
            f'<th class="ath" data-tip="{esc(tip)}" tabindex="0"><div class="ath-in">'
            f'<span class="ath-name">{esc(short(a["scope"], 18))}</span>'
            f"{realm_chip(a.get('identity_realm'), colors)}"
            f'<span class="ath-n muted">{n_vals if n_vals else "—"}</span></div></th>'
        )

    rows: list[str] = []
    for cat in cats:
        cl = by_cat[cat]
        n_cat_vals = sum(len(ev[(aid, c["class_key"])]) for aid in asset_ids for c in cl)
        rows.append(
            f'<tr class="cat"><th colspan="{2 + len(cw_labels)}">{esc(category_label(cat))} '
            f'<span class="muted">· {len(cl)} classes · {n_cat_vals} bound values</span></th>'
            + "".join('<td class="catcell"></td>' for _ in asset_ids)
            + "</tr>"
        )
        for c in cl:
            ck = c["class_key"]
            bound_on = [aid for aid in asset_ids if ev[(aid, ck)]]
            cells = []
            for aid in asset_ids:
                b = ev[(aid, ck)]
                if not b:
                    cells.append('<td class="cell empty" title="no binding on this asset"></td>')
                    continue
                n = len(b)
                lines = [f"{aid} → {ck}"]
                for x in b[:12]:
                    conf = (
                        f" · {x['confidence']:.2f}" if isinstance(x.get("confidence"), (int, float)) else ""
                    )
                    cav = " ⚠" if x.get("caveat") else ""
                    lines.append(
                        f'  {x["discriminator_field"]} = "{x["discriminator_value"]}"{conf} [{x["status"]}]{cav}'
                    )
                if n > 12:
                    lines.append(f"  … +{n - 12} more")
                cells.append(
                    f'<td class="cell {step_for(n)} {binding_status_class(b)}" '
                    f'data-tip="{esc(chr(10).join(lines))}" tabindex="0">{n}</td>'
                )
            cw_cells = "".join(
                f'<th class="cw">{esc(c.get("crosswalks", {}).get(lbl, ""))}</th>' for lbl in cw_labels
            )
            rows.append(
                f'<tr class="{"unbound" if not bound_on else ""}">'
                f'<th class="rk">{risk_chip(c.get("risk_tier"))}</th>'
                f'<th class="cls" data-tip="{esc(c.get("description", ""))}" tabindex="0">'
                f'<span class="cls-k">{esc(ck)}</span>'
                + ("" if bound_on else '<span class="muted cls-u"> · not yet seen</span>')
                + f"</th>{cw_cells}"
                + "".join(cells)
                + f'<td class="summary muted">bound on {len(bound_on)} of {len(asset_ids)} assets</td></tr>'
            )

    heads = "".join(
        f'<th colspan="{len(ids)}" class="srch">{esc(src)}</th>' for src, ids in src_groups.items()
    )
    cw_head = "".join(f'<th class="corner cw">{esc(lbl)}</th>' for lbl in cw_labels)
    return f"""
<section class="card">
  <div class="card-head"><h2>Behaviour coverage — which asset can see which behaviour</h2>
    <span class="muted">cell = number of raw discriminator values bound to that class on that asset ·
    hover or focus a cell for the values, their confidence and status · rows grouped by category, riskiest first ·
    columns grouped by source</span></div>
  <div class="scroll">
  <table class="matrix">
    <thead>
      <tr class="src"><th colspan="{2 + len(cw_labels)}" class="corner"></th>{heads}<th class="corner"></th></tr>
      <tr><th class="corner rk">risk</th><th class="corner cls">event class</th>{cw_head}
        {"".join(asset_header(a) for a in asset_ids)}<th class="corner">coverage</th></tr>
    </thead>
    <tbody>{"".join(rows)}</tbody>
  </table>
  </div>
  <div class="scale"><span class="muted">values bound:</span>
    <span class="sw s1"></span>1 <span class="sw s2"></span>2–3 <span class="sw s3"></span>4–6
    <span class="sw s4"></span>7–10 <span class="sw s5"></span>11+
    <span class="lg-sep"></span><span class="sw pub"></span>published
    <span class="sw cand"></span>candidate (unreviewed)
    <span class="muted">· ⚠ in a tooltip = the binding carries a caveat</span></div>
</section>
"""


# ── canonical-field crosswalk table ──────────────────────────────────────────


def render_crosswalk(doc, assets, fb) -> str:
    src_groups = sources_in_order(assets)
    asset_ids = [aid for ids in src_groups.values() for aid in ids]
    canon_order = list(doc.get("canonical_fields") or [])
    extra = sorted({f for (_, f) in fb if f not in canon_order and fb[(_, f)]})
    fields_present = [f for f in canon_order if any(fb[(aid, f)] for aid in asset_ids)] + extra

    rows: list[str] = []
    for field in fields_present:
        cells = []
        for aid in asset_ids:
            b = fb[(aid, field)]
            if not b:
                cells.append('<td class="fcell empty"></td>')
                continue
            primary = sorted(b, key=lambda x: x.get("status") != "published")[0]
            has_caveat = any(x.get("caveat") for x in b)
            scoped = [x for x in b if x.get("class_key")]
            tip_lines = [f"{aid} · {field}"]
            for x in b:
                fmt = f" ({x['value_format']})" if x.get("value_format") else ""
                scope = f"  [only for {x['class_key']}]" if x.get("class_key") else ""
                tip_lines.append(f"{x['source_path']}{fmt} [{x['status']}]{scope}")
                if x.get("caveat"):
                    tip_lines.append(f"   caveat: {x['caveat']}")
            cells.append(
                f'<td class="fcell {binding_status_class(b)}" data-tip="{esc(chr(10).join(tip_lines))}" tabindex="0">'
                f'<span class="mono fp">{esc(primary["source_path"])}</span>'
                + (
                    f'<span class="fsub muted">{esc(primary.get("value_format") or "")}</span>'
                    if primary.get("value_format")
                    else ""
                )
                + ('<span class="warn" title="binding carries a caveat">⚠</span>' if has_caveat else "")
                + (f'<span class="fsub muted">+{len(scoped)} class-scoped</span>' if scoped else "")
                + "</td>"
            )
        rows.append(
            f'<tr><th class="fcanon"><span class="mono">{esc(field)}</span></th>{"".join(cells)}</tr>'
        )

    heads = "".join(
        f'<th colspan="{len(ids)}" class="srch">{esc(src)}</th>' for src, ids in src_groups.items()
    )
    ath = "".join(
        f'<th class="ath" data-tip="{esc(a)}" tabindex="0"><div class="ath-in">'
        f'<span class="ath-name">{esc(short(assets[a]["scope"], 18))}</span></div></th>'
        for a in asset_ids
    )
    return f"""
<section class="card">
  <div class="card-head"><h2>Canonical-field crosswalk — where each concept lives in each source</h2>
    <span class="muted">cell = the raw field path (and value format, when declared) that fills the canonical
    column · solid = published, hatched = candidate · ⚠ = binding caveat</span></div>
  <div class="scroll">
  <table class="matrix fields">
    <thead>
      <tr class="src"><th class="corner"></th>{heads}</tr>
      <tr><th class="corner fcanon">canonical field</th>{ath}</tr>
    </thead>
    <tbody>{"".join(rows)}</tbody>
  </table>
  </div>
</section>
"""


# ── gaps ──────────────────────────────────────────────────────────────────────


def render_gaps(gaps: list[dict]) -> str:
    if not gaps:
        items = '<li class="muted">no stated gaps in this export</li>'
    else:
        items = "".join(
            f'<li><b>{esc(g.get("asset_id", "—"))}</b><br><span class="gap-why">{esc(g.get("summary", ""))}</span></li>'
            for g in gaps
        )
    return f"""
<section class="card">
  <div class="card-head"><h2>Stated coverage gaps</h2>
    <span class="muted">facts the ontology records instead of guessing a binding</span></div>
  <ol class="gaps">{items}</ol>
</section>
"""


# ── page shell ────────────────────────────────────────────────────────────────

TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%%TITLE%%</title>
<style>
:root {
  color-scheme: light;
  --page: #f9f9f7; --surface: #fcfcfb; --ink: #0b0b0b; --ink2: #52514e; --muted: #898781;
  --grid: #e1e0d9; --axis: #c3c2b7; --ring: rgba(11,11,11,0.10);
  --s1: #cde2fb; --s2: #9ec5f4; --s3: #6da7ec; --s4: #3987e5; --s5: #1c5cab;
  --critical: #d03b3b; --high: #ec835a; --medium: #fab219; --low: #0ca30c;
  --cand-bg: #fcefc8;
}
@media (prefers-color-scheme: dark) {
  :root {
    color-scheme: dark;
    --page: #0d0d0d; --surface: #1a1a19; --ink: #ffffff; --ink2: #c3c2b7; --muted: #898781;
    --grid: #2c2c2a; --axis: #383835; --ring: rgba(255,255,255,0.10);
    --s1: #184f95; --s2: #1c5cab; --s3: #256abf; --s4: #3987e5; --s5: #86b6ef;
    --cand-bg: #4a3d17;
  }
}
* { box-sizing: border-box; }
html, body { margin: 0; background: var(--page); color: var(--ink); font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
body { padding: 24px 24px 48px; max-width: 1640px; margin: 0 auto; }
code, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; }
h1 { font-size: 26px; margin: 0 0 6px; font-weight: 650; letter-spacing: -0.01em; }
h2 { font-size: 16px; margin: 0; font-weight: 650; }
.sub { color: var(--ink2); margin: 0 0 14px; max-width: 1100px; }
.muted { color: var(--muted); }
.hdr { margin-bottom: 18px; }
.legend { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; color: var(--ink2); font-size: 13px; }
.lg-title { font-weight: 600; color: var(--ink); margin-right: 2px; }
.lg-sep { display: inline-block; width: 1px; height: 18px; background: var(--axis); margin: 0 10px; }
.card { background: var(--surface); border: 1px solid var(--ring); border-radius: 10px; padding: 16px 18px; margin-bottom: 18px; }
.card-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 14px; margin-bottom: 12px; }
.card-head .muted { font-size: 12.5px; }

.chip { display: inline-flex; align-items: center; gap: 5px; padding: 1px 8px 1px 6px; border-radius: 999px; border: 1px solid var(--grid); font-size: 11.5px; color: var(--ink2); white-space: nowrap; background: var(--surface); }
.chip i { width: 8px; height: 8px; border-radius: 50%; display: inline-block; background: var(--dot, var(--muted)); }
.chip-none { color: var(--muted); border-style: dashed; }
.risk-critical i { background: var(--critical); } .risk-high i { background: var(--high); }
.risk-medium i { background: var(--medium); } .risk-low i { background: var(--low); }
.risk-critical, .risk-high { font-weight: 600; color: var(--ink); }

.kpis { display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; margin-bottom: 18px; }
.tile { background: var(--surface); border: 1px solid var(--ring); border-radius: 10px; padding: 12px 14px; }
.k-label { color: var(--ink2); font-size: 12.5px; }
.k-value { font-size: 34px; font-weight: 600; line-height: 1.1; margin: 2px 0 4px; }
.k-note { color: var(--muted); font-size: 12px; }

.scroll { overflow: auto; max-height: 78vh; border: 1px solid var(--grid); border-radius: 8px; }
table.matrix { border-collapse: separate; border-spacing: 0; width: max-content; min-width: 100%; font-variant-numeric: tabular-nums; }
.matrix th, .matrix td { border-bottom: 1px solid var(--grid); border-right: 1px solid var(--grid); padding: 0; }
.matrix thead th { position: sticky; top: 0; background: var(--surface); z-index: 3; }
.matrix thead tr.src th { height: 26px; font-size: 11.5px; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); text-align: left; padding: 0 10px; }
.matrix thead tr:nth-child(2) th { top: 26px; }
.matrix th.corner.rk, .matrix th.corner.cls, .matrix th.corner.cw, .matrix th.corner.fcanon { text-align: left; font-size: 11.5px; color: var(--muted); font-weight: 500; padding: 0 10px; text-transform: uppercase; letter-spacing: 0.06em; }
.matrix th.rk { position: sticky; left: 0; background: var(--surface); z-index: 2; width: 84px; min-width: 84px; text-align: left; padding: 6px 8px; }
.matrix th.cls { position: sticky; left: 84px; background: var(--surface); z-index: 2; width: 260px; min-width: 260px; text-align: left; padding: 6px 10px; font-weight: 500; cursor: help; }
.matrix .cls-k { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; }
.matrix tr.unbound .cls-k { color: var(--muted); }
.matrix tr.cat th { background: var(--page); color: var(--ink); font-weight: 650; text-align: left; padding: 8px 10px; position: sticky; left: 0; z-index: 2; font-size: 13px; }
.matrix tr.cat .catcell { background: var(--page); }
.matrix th.cw { min-width: 110px; text-align: left; padding: 6px 10px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: var(--ink2); }
.ath { vertical-align: bottom; min-width: 60px; width: 60px; max-width: 60px; padding: 6px 1px !important; overflow: hidden; }
.ath-in { display: flex; flex-direction: column; align-items: center; gap: 4px; }
.ath-name { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px; writing-mode: vertical-rl; transform: rotate(180deg); height: 132px; display: inline-flex; align-items: center; color: var(--ink); }
.ath-n { font-size: 11px; }
.ath .chip { padding: 0 4px 0 4px; font-size: 9.5px; gap: 3px; max-width: 58px; }
.ath .chip i { width: 7px; height: 7px; }
.srch { border-left: 2px solid var(--axis) !important; }
td.cell { text-align: center; height: 30px; min-width: 60px; font-size: 12.5px; color: var(--ink); cursor: default; }
td.cell.empty { background: repeating-linear-gradient(135deg, var(--grid) 0 6px, var(--surface) 6px 12px); }
td.cell.s1 { background: var(--s1); } td.cell.s2 { background: var(--s2); } td.cell.s3 { background: var(--s3); }
td.cell.s4 { background: var(--s4); color: #fff; } td.cell.s5 { background: var(--s5); color: #fff; }
td.cell.cand { background-image: repeating-linear-gradient(45deg, rgba(0,0,0,0.14) 0 4px, transparent 4px 9px); }
@media (prefers-color-scheme: dark) { td.cell.s1, td.cell.s2, td.cell.s3, td.cell.s4 { color: #fff; } td.cell.s5 { color: #0b0b0b; } }
td.cell[data-tip]:hover, td.cell[data-tip]:focus, th[data-tip]:hover, th[data-tip]:focus, td.fcell[data-tip]:hover, td.fcell[data-tip]:focus { outline: 2px solid var(--axis); outline-offset: -2px; }
td.summary { font-size: 11.5px; padding: 4px 10px; white-space: nowrap; }
.scale { display: flex; align-items: center; gap: 6px; margin-top: 10px; font-size: 12px; color: var(--ink2); flex-wrap: wrap; }
.sw { display: inline-block; width: 16px; height: 12px; border-radius: 2px; margin-left: 8px; border: 1px solid var(--grid); }
.sw.s1 { background: var(--s1); } .sw.s2 { background: var(--s2); } .sw.s3 { background: var(--s3); } .sw.s4 { background: var(--s4); } .sw.s5 { background: var(--s5); }
.sw.pub { background: var(--s3); } .sw.cand { background: var(--s3); background-image: repeating-linear-gradient(45deg, rgba(0,0,0,0.25) 0 4px, transparent 4px 9px); }

.matrix.fields th.fcanon { position: sticky; left: 0; background: var(--surface); z-index: 2; width: 190px; min-width: 190px; text-align: left; padding: 6px 10px; font-weight: 500; }
.matrix.fields .ath { min-width: 150px; width: 150px; }
td.fcell { padding: 5px 8px; min-width: 150px; max-width: 150px; vertical-align: top; font-size: 12px; }
td.fcell.empty { background: repeating-linear-gradient(135deg, var(--grid) 0 6px, var(--surface) 6px 12px); }
td.fcell.cand { background: var(--cand-bg); }
.fp { display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 132px; }
.fsub { display: block; font-size: 10.5px; }
.warn { color: var(--high); font-size: 12px; margin-left: 4px; }

.gaps { margin: 0; padding-left: 20px; }
.gaps li { margin: 8px 0; }
.gap-why { color: var(--ink2); font-size: 12.5px; }
footer { margin-top: 20px; font-size: 12px; }

#tip { position: fixed; z-index: 50; max-width: 460px; background: var(--ink); color: var(--surface); padding: 9px 11px; border-radius: 6px; font-size: 12px; line-height: 1.4; white-space: pre-wrap; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; box-shadow: 0 6px 20px rgba(0,0,0,0.25); pointer-events: none; }
#tip[hidden] { display: none; }
@media print { .scroll { max-height: none; overflow: visible; } #tip { display: none !important; } body { padding: 0; } }
</style>
</head>
<body>
%%BODY%%
<script>
(function () {
  var tip = document.getElementById('tip');
  function show(el) {
    var t = el.getAttribute('data-tip'); if (!t) return;
    tip.textContent = t; tip.hidden = false;
    var r = el.getBoundingClientRect(); var w = tip.offsetWidth, h = tip.offsetHeight;
    var x = r.left + r.width / 2 - w / 2, y = r.bottom + 8;
    if (x + w > window.innerWidth - 12) x = window.innerWidth - 12 - w; if (x < 12) x = 12;
    if (y + h > window.innerHeight - 12) y = r.top - h - 8; if (y < 12) y = 12;
    tip.style.left = x + 'px'; tip.style.top = y + 'px';
  }
  function hide() { tip.hidden = true; }
  document.querySelectorAll('[data-tip]').forEach(function (el) {
    el.addEventListener('pointerenter', function () { show(el); });
    el.addEventListener('pointerleave', hide);
    el.addEventListener('focus', function () { show(el); });
    el.addEventListener('blur', hide);
  });
  document.querySelectorAll('.scroll').forEach(function (s) { s.addEventListener('scroll', hide); });
})();
</script>
<div id="tip" role="tooltip" hidden></div>
</body>
</html>
"""


def render(doc: dict[str, Any]) -> str:
    classes, assets, ev, fb, gaps = index_export(doc)
    colors = realm_colors(doc)
    src_groups = sources_in_order(assets)

    n_ev = sum(len(v) for v in ev.values())
    n_ev_pub = sum(len([x for x in v if x.get("status") == "published"]) for v in ev.values())
    n_fb = sum(len(v) for v in fb.values())
    bound_classes = {ck for (_, ck), v in ev.items() if v}
    unbound = [c for c in classes.values() if c["class_key"] not in bound_classes]

    realm_legend = "".join(realm_chip(k, colors) for k in (doc.get("realms") or {}))
    if not realm_legend:
        realm_legend = '<span class="muted">no identity realms defined in this export</span>'

    header = f"""
<header class="hdr">
  <h1>Ontology map — behaviour coverage and the canonical-field crosswalk</h1>
  <p class="sub">How raw telemetry is named, so a query, a finding and an analyst all mean the same thing.
  Rendered from an ontology export ({esc(doc.get("generated_at", "unknown time"))}
  {f", release {esc(doc['release_id'])}" if doc.get("release_id") is not None else ", no release yet — a catalog snapshot"}).</p>
  <div class="legend">
    <span class="lg-title">Identity realm</span>{realm_legend}
    <span class="lg-sep"></span>
    <span class="lg-title">Behaviour risk</span>{risk_chip("critical")}{risk_chip("high")}{risk_chip("medium")}{risk_chip("low")}
  </div>
</header>
"""

    kpis = f"""
<section class="kpis">
  <div class="tile"><div class="k-label">Telemetry assets</div><div class="k-value">{len(assets)}</div><div class="k-note">{len(src_groups)} source(s)</div></div>
  <div class="tile"><div class="k-label">Event classes (behaviours)</div><div class="k-value">{len(classes)}</div><div class="k-note">{len(unbound)} not yet bound anywhere</div></div>
  <div class="tile"><div class="k-label">Event bindings (value → class)</div><div class="k-value">{n_ev}</div><div class="k-note">{n_ev_pub} published · {n_ev - n_ev_pub} candidate</div></div>
  <div class="tile"><div class="k-label">Field bindings (raw path → canonical)</div><div class="k-value">{n_fb}</div><div class="k-note">across {len(doc.get("canonical_fields") or [])} canonical fields</div></div>
  <div class="tile"><div class="k-label">Identity links</div><div class="k-value">{len(doc.get("identity_links") or [])}</div><div class="k-note">published cross-asset identity joins</div></div>
</section>
"""

    body = (
        header
        + kpis
        + render_matrix(doc, classes, assets, ev, colors)
        + render_crosswalk(doc, assets, fb)
        + render_gaps(gaps)
        + '<footer class="muted">Generated by scripts/render_map.py from an ontology export. '
        + "Companion views: render_graph.py (hub and spoke), render_flow.py (visibility flow).</footer>"
    )
    return TEMPLATE.replace("%%BODY%%", body).replace("%%TITLE%%", "Ontology map")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="ontology export JSON (default: build one from the packaged catalog)",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="HTML file to write")
    args = parser.parse_args()

    doc = load_export(args.input)
    html_out = render(doc)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(html_out)
    classes, assets, ev, fb, gaps = index_export(doc)
    print(
        f"wrote {args.output}: {len(assets)} assets, {len(classes)} classes, "
        f"{sum(len(v) for v in ev.values())} event bindings, {sum(len(v) for v in fb.values())} field-binding rows, "
        f"{len(gaps)} gaps"
    )


if __name__ == "__main__":
    main()
