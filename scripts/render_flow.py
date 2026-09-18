#!/usr/bin/env python3
"""Render the ontology as a flow of visibility — one self-contained HTML page.

Same input document as render_map.py (see that module's docstring for the schema); this module
imports render_map.py for the shared loader and small helpers.

Sankey: asset source → behaviour category → risk tier. A ribbon's width is the number of raw
discriminator values bound along that path. Sources and categories with nothing bound are drawn
as ghost nodes, not omitted. Below it: visibility by risk tier (behaviours with at least one
published binding vs. candidate-only vs. none) and the backlog of critical/high behaviours with
no published binding.

    python3 scripts/render_flow.py --output docs/renders/flow.html
    python3 scripts/render_flow.py --input export.json --output docs/renders/flow.html
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from render_map import (  # noqa: E402
    RISK_TIERS,
    categories_in_order,
    category_label,
    esc,
    index_export,
    load_export,
    realm_chip,
    realm_colors,
    risk_chip,
    short,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "docs" / "renders" / "flow.html"

TIERS: list[str | None] = [*RISK_TIERS, None]
TIER_LABEL: dict[str | None, str] = {
    "critical": "Critical",
    "high": "High",
    "medium": "Medium",
    "low": "Low",
    None: "No tier",
}
TIER_COLOR: dict[str | None, str] = {
    "critical": "var(--critical)",
    "high": "var(--high)",
    "medium": "var(--medium)",
    "low": "var(--low)",
    None: "var(--axis)",
}

SVG_W = 1400
X_SRC, X_CAT, X_RISK = 262, 730, 1180
NODE_W = 16
COL_H = 560
PAD = 12
TOP = 26


def sankey(doc, classes, assets, ev, colors):
    cats = categories_in_order(classes)
    f1: dict[tuple[str, str], int] = defaultdict(int)
    f2: dict[tuple[str, str, str | None], int] = defaultdict(int)
    detail1: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
    detail2: dict[tuple[str, str, str | None], dict[str, int]] = defaultdict(dict)
    for (aid, ck), b in ev.items():
        if not b:
            continue
        c = classes[ck]
        f1[(aid, c["category"])] += len(b)
        f2[(aid, c["category"], c.get("risk_tier"))] += len(b)
        detail1[(aid, c["category"])][ck] = len(b)
        detail2[(aid, c["category"], c.get("risk_tier"))][ck] = len(b)
    total = sum(f1.values())

    src_val: dict[str, int] = defaultdict(int)
    cat_val: dict[str, int] = defaultdict(int)
    risk_val: dict[str | None, int] = defaultdict(int)
    for (s, c), v in f1.items():
        src_val[s] += v
        cat_val[c] += v
    for (_, _, r), v in f2.items():
        risk_val[r] += v

    srcs = sorted([a for a in assets if src_val[a]], key=lambda a: (-src_val[a], a))
    ghost_srcs = [a for a in assets if not src_val[a]]
    cats_live = [c for c in cats if cat_val[c]]
    ghost_cats = [c for c in cats if not cat_val[c]]
    tiers_live = [t for t in TIERS if risk_val[t]]

    if total == 0:
        empty_svg = f'<svg class="sankey" viewBox="0 0 {SVG_W} 80"><text x="20" y="40" class="ghosthead">no bound values in this export yet</text></svg>'
        return empty_svg, {}, 0, srcs, ghost_srcs, risk_val

    n_max = max(len(srcs), len(cats_live), len(tiers_live), 1)
    k = (COL_H - PAD * (n_max - 1)) / total

    def place(ids, vals):
        h = sum(vals[i] * k for i in ids) + PAD * max(len(ids) - 1, 0)
        y = TOP + (COL_H - h) / 2
        out = {}
        for i in ids:
            out[i] = (y, y + vals[i] * k)
            y += vals[i] * k + PAD
        return out

    y_src = place(srcs, src_val)
    y_cat = place(cats_live, cat_val)
    y_risk = place(tiers_live, risk_val)

    cat_order = {c: i for i, c in enumerate(cats)}
    src_order = {s: i for i, s in enumerate(srcs)}
    tier_order = {t: i for i, t in enumerate(TIERS)}

    out1 = {s: y_src[s][0] for s in srcs}
    in1 = {c: y_cat[c][0] for c in cats_live}
    out2 = {c: y_cat[c][0] for c in cats_live}
    in2 = {t: y_risk[t][0] for t in tiers_live}

    ribbons: list[str] = []
    hl: dict[str, set[str]] = defaultdict(set)

    def path(x0, y0, x1, y1, w, col, rid, tip):
        xm = (x0 + x1) / 2
        return (
            f'<path class="rib" data-r="{esc(rid)}" data-tip="{esc(tip)}" '
            f'd="M{x0:.1f},{y0:.1f} C{xm:.1f},{y0:.1f} {xm:.1f},{y1:.1f} {x1:.1f},{y1:.1f}" '
            f'style="stroke:{col};stroke-width:{max(w, 0.8):.2f}"/>'
        )

    stage1 = sorted(f1.items(), key=lambda kv: (src_order[kv[0][0]], cat_order[kv[0][1]]))
    src_side: dict[tuple[str, str], float] = {}
    for s in srcs:
        for c in sorted({c_ for (s_, c_) in f1 if s_ == s}, key=lambda c_: cat_order[c_]):
            v = f1[(s, c)]
            src_side[(s, c)] = out1[s] + v * k / 2
            out1[s] += v * k
    cat_side: dict[tuple[str, str], float] = {}
    for c in cats_live:
        for s in sorted({s_ for (s_, c_) in f1 if c_ == c}, key=lambda s_: src_order[s_]):
            v = f1[(s, c)]
            cat_side[(s, c)] = in1[c] + v * k / 2
            in1[c] += v * k
    for (s, c), v in stage1:
        rid = f"R1|{s}|{c}"
        d = detail1[(s, c)]
        tip = f"{s} → {category_label(c)}: {v} raw values across {len(d)} behaviours\n" + "\n".join(
            f"  {ck.split('.', 1)[-1]} ×{n}" for ck, n in sorted(d.items(), key=lambda kv: -kv[1])[:10]
        )
        ribbons.append(
            path(
                X_SRC + NODE_W,
                src_side[(s, c)],
                X_CAT,
                cat_side[(s, c)],
                v * k,
                colors.get(assets[s].get("identity_realm"), "var(--muted)"),
                rid,
                tip,
            )
        )
        hl[f"N|{s}"].add(rid)
        hl[f"N|{c}"].add(rid)
        hl[rid].add(rid)

    stage2 = sorted(
        f2.items(), key=lambda kv: (cat_order[kv[0][1]], tier_order[kv[0][2]], src_order[kv[0][0]])
    )
    cat_out: dict[tuple, float] = {}
    for (s, c, r), v in stage2:
        cat_out[(s, c, r)] = out2[c] + v * k / 2
        out2[c] += v * k
    risk_in: dict[tuple, float] = {}
    for (s, c, r), v in sorted(
        stage2, key=lambda kv: (tier_order[kv[0][2]], cat_order[kv[0][1]], src_order[kv[0][0]])
    ):
        risk_in[(s, c, r)] = in2[r] + v * k / 2
        in2[r] += v * k
    for (s, c, r), v in stage2:
        rid = f"R2|{s}|{c}|{r}"
        d = detail2[(s, c, r)]
        tip = f"{s} · {category_label(c)} → {TIER_LABEL[r]}: {v} raw values\n" + "\n".join(
            f"  {ck.split('.', 1)[-1]} ×{n}" for ck, n in sorted(d.items(), key=lambda kv: -kv[1])[:10]
        )
        ribbons.append(
            path(
                X_CAT + NODE_W,
                cat_out[(s, c, r)],
                X_RISK,
                risk_in[(s, c, r)],
                v * k,
                colors.get(assets[s].get("identity_realm"), "var(--muted)"),
                rid,
                tip,
            )
        )
        r1 = f"R1|{s}|{c}"
        for nid in (f"N|{s}", f"N|{c}", f"N|{r}"):
            hl[nid].add(rid)
        hl[f"N|{r}"].add(r1)
        hl[rid].update({rid, r1})
        hl[r1].add(rid)

    nodes: list[str] = []

    def node(nid, x, y0, y1, col, label, sub, anchor, tip, ghost=False):
        h = max(y1 - y0, 2)
        cls = "node ghost" if ghost else "node"
        nodes.append(
            f'<rect class="{cls}" data-n="{esc(nid)}" data-tip="{esc(tip)}" x="{x}" y="{y0:.1f}" width="{NODE_W}" height="{h:.1f}" rx="2" style="fill:{col}"/>'
        )
        lx = x - 8 if anchor == "end" else x + NODE_W + 8
        ly = (y0 + y1) / 2
        nodes.append(
            f'<text class="nlbl{" ghostlbl" if ghost else ""}" data-n="{esc(nid)}" data-tip="{esc(tip)}" x="{lx}" y="{ly:.1f}" dy="0.35em" text-anchor="{anchor}">{esc(label)}<tspan class="nsub"> · {esc(sub)}</tspan></text>'
        )

    for s in srcs:
        a = assets[s]
        n_cls = len({ck for (aid, ck), b in ev.items() if aid == s and b})
        tip = f"{s}\nsource: {a['source']}  scope: {a['scope']}\n{src_val[s]} raw values → {n_cls} behaviours"
        node(
            f"N|{s}",
            X_SRC,
            *y_src[s],
            colors.get(a.get("identity_realm"), "var(--muted)"),
            short(s, 22),
            str(src_val[s]),
            "end",
            tip,
        )
    for c in cats_live:
        n_cls = len([kk for kk in classes.values() if kk["category"] == c])
        n_seen = len(
            {
                kk["class_key"]
                for kk in classes.values()
                if kk["category"] == c and any(ev[(aid, kk["class_key"])] for aid in assets)
            }
        )
        tip = f"{category_label(c)}: {cat_val[c]} raw values · {n_seen} of {n_cls} behaviours seen on at least one asset"
        node(
            f"N|{c}",
            X_CAT,
            *y_cat[c],
            "var(--axis)",
            category_label(c),
            f"{n_seen}/{n_cls} seen",
            "start",
            tip,
        )
    for t in tiers_live:
        n_cls = len([kk for kk in classes.values() if kk.get("risk_tier") == t])
        n_seen = len(
            {
                kk["class_key"]
                for kk in classes.values()
                if kk.get("risk_tier") == t and any(ev[(aid, kk["class_key"])] for aid in assets)
            }
        )
        tip = f"{TIER_LABEL[t]}: {risk_val[t]} raw values · {n_seen} of {n_cls} behaviours seen"
        node(
            f"N|{t}", X_RISK, *y_risk[t], TIER_COLOR[t], TIER_LABEL[t], f"{n_seen}/{n_cls} seen", "start", tip
        )

    gy = TOP + COL_H + 34
    ghost_lines: list[str] = [
        '<text class="ghosthead" x="'
        + str(X_SRC + NODE_W)
        + '" y="'
        + str(gy - 14)
        + '" text-anchor="end">ingested, nothing bound yet</text>'
    ]
    for i, s in enumerate(ghost_srcs):
        a = assets[s]
        tip = f"{s}\nsource: {a['source']}  scope: {a['scope']}\nno event bindings"
        node(
            f"N|{s}",
            X_SRC,
            gy + i * 18,
            gy + i * 18 + 6,
            "var(--axis)",
            short(s, 22),
            "none",
            "end",
            tip,
            ghost=True,
        )
    if ghost_cats:
        ghost_lines.append(
            f'<text class="ghosthead" x="{X_CAT}" y="{gy - 14}" text-anchor="start">defined, seen nowhere</text>'
        )
    for i, c in enumerate(ghost_cats):
        n_cls = len([kk for kk in classes.values() if kk["category"] == c])
        node(
            f"N|{c}",
            X_CAT,
            gy + i * 18,
            gy + i * 18 + 6,
            "var(--axis)",
            category_label(c),
            f"0/{n_cls} seen",
            "start",
            f"{category_label(c)}: {n_cls} behaviours defined, none observed on any asset",
            ghost=True,
        )
    svg_h = gy + max(len(ghost_srcs), len(ghost_cats), 1) * 18 + 10

    heads = (
        f'<text class="colhead" x="{X_SRC + NODE_W}" y="14" text-anchor="end">Telemetry asset</text>'
        f'<text class="colhead" x="{X_CAT}" y="14" text-anchor="start">Behaviour category</text>'
        f'<text class="colhead" x="{X_RISK}" y="14" text-anchor="start">Risk tier of the behaviour</text>'
    )
    svg = (
        f'<svg class="sankey" viewBox="0 0 {SVG_W} {svg_h:.0f}" role="img" aria-label="Visibility flow">'
        + heads
        + "".join(ribbons)
        + "".join(nodes)
        + "".join(ghost_lines)
        + "</svg>"
    )
    return svg, {kk: sorted(v) for kk, v in hl.items()}, total, srcs, ghost_srcs, risk_val


def risk_bars(classes, assets, ev):
    state: dict[str, str] = {}
    for ck in classes:
        n_pub = len({aid for aid in assets if any(x.get("status") == "published" for x in ev[(aid, ck)])})
        n_any = len({aid for aid in assets if ev[(aid, ck)]})
        state[ck] = "published" if n_pub else "candidate" if n_any else "unseen"
    maxn = (
        max((len([kk for kk in classes.values() if kk.get("risk_tier") == t]) for t in TIERS), default=1) or 1
    )
    seg_label = {
        "published": "published on ≥1 asset",
        "candidate": "candidate-only",
        "unseen": "defined, unseen",
    }
    rows = []
    backlog: list[dict] = []
    for t in TIERS:
        ks = [kk for kk in classes.values() if kk.get("risk_tier") == t]
        counts = {
            s_: len([kk for kk in ks if state[kk["class_key"]] == s_])
            for s_ in ("published", "candidate", "unseen")
        }
        segs = []
        for s_ in ("published", "candidate", "unseen"):
            n = counts[s_]
            if not n:
                continue
            w = n / maxn * 100
            names = ", ".join(kk["class_key"] for kk in ks if state[kk["class_key"]] == s_)
            tip = f"{TIER_LABEL[t]} · {seg_label[s_]}: {n}\n{names}"
            segs.append(
                f'<div class="seg {s_}" style="width:{w:.2f}%" data-tip="{esc(tip)}">{n if w > 4 else ""}</div>'
            )
        seen = counts["published"] + counts["candidate"]
        lbl = risk_chip(t) if t else '<span class="chip chip-none">no tier</span>'
        rows.append(
            f'<div class="rb-row"><div class="rb-lbl">{lbl}</div><div class="rb-bar">{"".join(segs) or "<span class=muted>no behaviours defined in this tier</span>"}</div><div class="rb-n">{seen} of {len(ks)} seen</div></div>'
        )
        if t in ("critical", "high"):
            for kk in ks:
                if state[kk["class_key"]] != "published":
                    backlog.append({"key": kk["class_key"], "risk": t, "state": state[kk["class_key"]]})
    return "".join(rows), backlog, state


def render_class_index(classes, state) -> str:
    """Every behaviour the catalog defines, full class_key included, grouped by category — the
    itemised list backing the risk-tier bars above. The bars answer "how much is covered"; this
    answers "covered or not, which one, exactly"."""
    state_label = {"published": "published", "candidate": "candidate", "unseen": "unseen"}
    groups: list[str] = []
    for cat in categories_in_order(classes):
        items = "".join(
            f'<li>{risk_chip(c.get("risk_tier"))}<span class="mono">{esc(c["class_key"])}</span>'
            f'<span class="idx-state {esc(state[c["class_key"]])}">{esc(state_label[state[c["class_key"]]])}</span></li>'
            for c in classes.values()
            if c["category"] == cat
        )
        groups.append(
            f'<div class="idx-group"><h3>{esc(category_label(cat))}</h3><ul class="idx-list">{items}</ul></div>'
        )
    return f'<div class="class-index">{"".join(groups)}</div>'


TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ontology flow — visibility</title>
<style>
:root { color-scheme: light; --page:#f9f9f7; --surface:#fcfcfb; --ink:#0b0b0b; --ink2:#52514e; --muted:#898781; --grid:#e1e0d9; --axis:#c3c2b7; --ring:rgba(11,11,11,0.10);
  --critical:#d03b3b; --high:#ec835a; --medium:#fab219; --low:#0ca30c; --s-pub:#2a78d6; --s-cand:#86b6ef; --s-unseen:#fcfcfb; }
@media (prefers-color-scheme: dark) { :root { color-scheme: dark; --page:#0d0d0d; --surface:#1a1a19; --ink:#fff; --ink2:#c3c2b7; --muted:#898781; --grid:#2c2c2a; --axis:#383835; --ring:rgba(255,255,255,0.10);
  --s-pub:#3987e5; --s-cand:#184f95; --s-unseen:#1a1a19; } }
* { box-sizing:border-box; }
html, body { margin:0; background:var(--page); color:var(--ink); font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif; }
body { padding:24px 24px 48px; max-width:1500px; margin:0 auto; }
code, .mono { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12.5px; }
h1 { font-size:26px; margin:0 0 6px; font-weight:650; letter-spacing:-0.01em; }
h2 { font-size:16px; margin:0; font-weight:650; }
.sub { color:var(--ink2); margin:0 0 14px; max-width:1100px; }
.muted { color:var(--muted); }
.legend { display:flex; flex-wrap:wrap; align-items:center; gap:8px; color:var(--ink2); font-size:13px; margin-bottom:16px; }
.lg-title { font-weight:600; color:var(--ink); margin-right:2px; }
.lg-sep { display:inline-block; width:1px; height:18px; background:var(--axis); margin:0 10px; }
.chip { display:inline-flex; align-items:center; gap:5px; padding:1px 8px 1px 6px; border-radius:999px; border:1px solid var(--grid); font-size:11.5px; color:var(--ink2); white-space:nowrap; background:var(--surface); }
.chip i { width:8px; height:8px; border-radius:50%; display:inline-block; background: var(--dot, var(--muted)); }
.chip-none { color:var(--muted); border-style:dashed; }
.risk-critical i { background:var(--critical); } .risk-high i { background:var(--high); } .risk-medium i { background:var(--medium); } .risk-low i { background:var(--low); }
.risk-critical, .risk-high { font-weight:600; color:var(--ink); }
.card { background:var(--surface); border:1px solid var(--ring); border-radius:10px; padding:16px 18px; margin-bottom:18px; }
.card-head { display:flex; flex-wrap:wrap; align-items:baseline; gap:6px 14px; margin-bottom:10px; }
.card-head .muted { font-size:12.5px; }
.kpis { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin-bottom:18px; }
.tile { background:var(--surface); border:1px solid var(--ring); border-radius:10px; padding:12px 14px; }
.k-label { color:var(--ink2); font-size:12.5px; } .k-value { font-size:34px; font-weight:600; line-height:1.1; margin:2px 0 4px; } .k-note { color:var(--muted); font-size:12px; }
svg.sankey { width:100%; height:auto; display:block; }
.colhead { font-size:11.5px; letter-spacing:.06em; text-transform:uppercase; fill:var(--muted); }
.rib { fill:none; stroke-opacity:.42; transition:stroke-opacity .12s, opacity .12s; }
.sankey.focus .rib { opacity:.08; }
.sankey.focus .rib.on { opacity:1; stroke-opacity:.85; }
.node { stroke:var(--surface); stroke-width:1; cursor:default; }
.node.ghost { fill-opacity:.5; stroke:var(--muted); stroke-dasharray:3 2; }
.nlbl { font-size:12.5px; font-weight:600; fill:var(--ink); paint-order:stroke; stroke:var(--surface); stroke-width:3px; stroke-linejoin:round; cursor:default; }
.nlbl .nsub { font-weight:400; fill:var(--muted); }
.ghostlbl { font-weight:500; fill:var(--ink2); font-size:12px; }
.ghosthead { font-size:11px; fill:var(--muted); letter-spacing:.04em; text-transform:uppercase; }
.rb-row { display:grid; grid-template-columns:160px 1fr 120px; align-items:center; gap:14px; margin:9px 0; }
.rb-bar { display:flex; gap:2px; height:22px; align-items:center; }
.seg { height:22px; display:flex; align-items:center; justify-content:center; font-size:12px; color:var(--ink); cursor:default; }
.seg:last-child { border-top-right-radius:4px; border-bottom-right-radius:4px; }
.seg.published { background:var(--s-pub); color:#fff; } .seg.candidate { background:var(--s-cand); }
.seg.unseen { background:var(--s-unseen); border:1px dashed var(--axis); color:var(--ink2); }
@media (prefers-color-scheme: dark) { .seg.candidate { color:#fff; } }
.rb-n { font-size:12.5px; color:var(--ink2); font-variant-numeric:tabular-nums; }
.rb-legend { display:flex; gap:14px; align-items:center; font-size:12px; color:var(--ink2); margin-top:8px; flex-wrap:wrap; }
.sw { display:inline-block; width:16px; height:12px; border-radius:2px; margin-right:5px; vertical-align:-1px; }
.sw.published { background:var(--s-pub); } .sw.candidate { background:var(--s-cand); } .sw.unseen { background:var(--s-unseen); border:1px dashed var(--axis); }
.backlog { list-style:none; margin:10px 0 0; padding:0; display:grid; grid-template-columns:1fr 1fr; gap:6px 18px; }
.backlog li { display:flex; align-items:baseline; gap:8px; font-size:13px; }
.backlog .why { color:var(--muted); font-size:12px; }
.class-index { display:grid; grid-template-columns:repeat(3, 1fr); gap:14px; }
.idx-group h3 { font-size:12.5px; margin:0 0 6px; font-weight:650; }
.idx-list { list-style:none; margin:0; padding:0; }
.idx-list li { display:flex; align-items:baseline; gap:6px; font-size:12px; margin:3px 0; }
.idx-list .mono { flex:1; overflow:hidden; text-overflow:ellipsis; }
.idx-state { font-size:10.5px; padding:0 6px; border-radius:999px; border:1px solid var(--grid); color:var(--ink2); }
.idx-state.published { background:var(--s-pub); color:#fff; border-color:transparent; }
.idx-state.candidate { background:var(--s-cand); }
.idx-state.unseen { color:var(--muted); }
@media (max-width: 900px) { .class-index { grid-template-columns:1fr; } }
#tip { position:fixed; z-index:50; max-width:460px; background:var(--ink); color:var(--surface); padding:9px 11px; border-radius:6px; font-size:12px; line-height:1.4; white-space:pre-wrap; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; box-shadow:0 6px 20px rgba(0,0,0,.25); pointer-events:none; }
#tip[hidden] { display:none; }
footer { margin-top:20px; font-size:12px; }
</style></head><body>
%%BODY%%
<div id="tip" role="tooltip" hidden></div>
<script>
(function () {
  var HL = %%HL%%;
  var tip = document.getElementById('tip');
  function show(el, e) { var t = el.getAttribute('data-tip'); if (!t) return; tip.textContent = t; tip.hidden = false;
    var w = tip.offsetWidth, h = tip.offsetHeight, x = e.clientX + 14, y = e.clientY + 14;
    if (x + w > window.innerWidth - 12) x = e.clientX - w - 14; if (x < 12) x = 12;
    if (y + h > window.innerHeight - 12) y = e.clientY - h - 14; if (y < 12) y = 12;
    tip.style.left = x + 'px'; tip.style.top = y + 'px'; }
  function hide() { tip.hidden = true; }
  document.querySelectorAll('[data-tip]').forEach(function (el) { el.addEventListener('pointermove', function (e) { show(el, e); }); el.addEventListener('pointerleave', hide); });
  var svg = document.querySelector('svg.sankey'), pinned = null;
  function focusOn(id) { var keep = {}; (HL[id] || []).forEach(function (k) { keep[k] = 1; });
    svg.classList.add('focus'); svg.querySelectorAll('.rib').forEach(function (r) { r.classList.toggle('on', !!keep[r.getAttribute('data-r')]); }); }
  function clear() { svg.classList.remove('focus'); svg.querySelectorAll('.rib.on').forEach(function (r) { r.classList.remove('on'); }); }
  svg.querySelectorAll('[data-n],[data-r]').forEach(function (el) {
    var id = el.getAttribute('data-n') || el.getAttribute('data-r');
    el.addEventListener('pointerenter', function () { if (!pinned) focusOn(id); });
    el.addEventListener('pointerleave', function () { if (!pinned) clear(); });
    el.addEventListener('click', function (e) { if (pinned === id) { pinned = null; clear(); } else { pinned = id; focusOn(id); } e.stopPropagation(); });
  });
  document.addEventListener('click', function () { if (pinned) { pinned = null; clear(); } });
})();
</script></body></html>
"""


def render(doc: dict[str, Any]) -> str:
    classes, assets, ev, fb, gaps = index_export(doc)
    colors = realm_colors(doc)
    svg, hl, total, srcs, ghost_srcs, risk_val = sankey(doc, classes, assets, ev, colors)
    bars, backlog, state = risk_bars(classes, assets, ev)

    ch = [kk for kk in classes.values() if kk.get("risk_tier") in ("critical", "high")]
    ch_seen = len([kk for kk in ch if state[kk["class_key"]] == "published"])
    ch_vals = risk_val["critical"] + risk_val["high"] if total else 0
    published_classes = len([kk for kk in classes.values() if state[kk["class_key"]] == "published"])
    pct = f"{ch_vals * 100 // total}%" if total else "0%"

    def bl_item(b):
        why = (
            "candidate binding only, not yet published"
            if b["state"] == "candidate"
            else "no binding on any asset"
        )
        return f'<li>{risk_chip(b["risk"])}<span class="mono">{esc(b["key"])}</span><span class="why">{esc(why)}</span></li>'

    realm_legend = (
        "".join(realm_chip(k, colors) for k in (doc.get("realms") or {}))
        or '<span class="chip chip-none">no realms defined</span>'
    )
    body = f"""
<header>
  <h1>Ontology flow — where visibility comes from, and where it lands</h1>
  <p class="sub">Each ribbon is a set of raw event values the ontology can name: it starts at the asset that
  emits them, passes through the behaviour category they were mapped to, and ends at the risk tier of that
  behaviour. Width is the number of values. Hover an asset, category, tier or ribbon to follow one path; click
  to pin.</p>
  <div class="legend">
    <span class="lg-title">Ribbon colour</span>{realm_legend}
    <span class="lg-sep"></span>
    <span class="lg-title">Risk tier</span>{risk_chip("critical")}{risk_chip("high")}{risk_chip("medium")}{risk_chip("low")}<span class="chip chip-none">no tier</span>
    <span class="lg-sep"></span><span class="muted">dashed ghost nodes = assets or categories with nothing bound yet</span>
  </div>
</header>
<section class="kpis">
  <div class="tile"><div class="k-label">Raw values the ontology can name</div><div class="k-value">{total}</div><div class="k-note">across {len(srcs)} of {len(assets)} assets</div></div>
  <div class="tile"><div class="k-label">Values landing on critical or high behaviours</div><div class="k-value">{ch_vals}</div><div class="k-note">{pct} of all flow</div></div>
  <div class="tile"><div class="k-label">Critical + high behaviours with a published binding</div><div class="k-value">{ch_seen} <span class="muted" style="font-size:18px">of {len(ch)}</span></div><div class="k-note">{len(ch) - ch_seen} still on the backlog below</div></div>
  <div class="tile"><div class="k-label">Behaviours with any published binding</div><div class="k-value">{published_classes}</div><div class="k-note">of {len(classes)} defined</div></div>
</section>
<section class="card">
  <div class="card-head"><h2>Flow of visibility — asset → behaviour category → risk tier</h2><span class="muted">ribbon width = raw discriminator values bound · hover for the behaviours inside a ribbon</span></div>
  {svg}
</section>
<section class="card">
  <div class="card-head"><h2>Visibility by risk tier — how many behaviours in each tier can be seen at all</h2><span class="muted">bar length = number of behaviours defined in the tier; segments = how well each is covered</span></div>
  {bars}
  <div class="rb-legend"><span><i class="sw published"></i>published on ≥1 asset</span><span><i class="sw candidate"></i>candidate-only (unreviewed)</span><span><i class="sw unseen"></i>defined, seen nowhere</span></div>
  <div class="card-head" style="margin-top:16px;padding-top:12px;border-top:1px solid var(--grid)"><h2 style="font-size:14px">The critical and high behaviours with no published binding ({len(backlog)})</h2><span class="muted">this is the ontology's backlog, in priority order</span></div>
  <ul class="backlog">{"".join(bl_item(b) for b in backlog)}</ul>
</section>
<section class="card">
  <div class="card-head"><h2>Full behaviour index</h2><span class="muted">every class the catalog defines, grouped by category, with the coverage state the bars above summarise</span></div>
  {render_class_index(classes, state)}
</section>
<footer class="muted">Generated by scripts/render_flow.py (shares its loader with render_map.py). Companion views: render_map.py (matrix), render_graph.py (hub and spoke).</footer>
"""
    return TEMPLATE.replace("%%BODY%%", body).replace("%%HL%%", json.dumps(hl, sort_keys=True))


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
    out = render(doc)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(out)
    print(f"wrote {args.output}: {len(out)} bytes")


if __name__ == "__main__":
    main()
