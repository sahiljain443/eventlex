#!/usr/bin/env python3
"""Render the ontology as a hub-and-spoke wheel — one self-contained HTML page.

Same input document as render_map.py (see that module's docstring for the schema); this module
imports render_map.py for the shared loader and small helpers, so running it needs nothing beyond
the export JSON (or nothing at all, for the packaged-catalog default).

Two graphs on the page:
  1. The wheel — hub = the canonical model; ring 1 = behaviour categories (arcs); ring 2 = event
     classes (one radial branch each, coloured by risk tier, hollow when bound nowhere); outer
     ring = telemetry assets, each with a spoke to every class it can observe (width = number of
     raw values bound). Any published identity link between two assets is drawn as a dashed arc
     between them. Hover a node to isolate its spokes; click to pin.
  2. Field stars — one small hub per canonical field with a spoke to the raw path that fills it on
     each asset that binds it.

Layout is computed here deterministically (no force simulation, no JS library loaded from
anywhere), so the page is byte-identical across runs of the same input and works fully offline.

    python3 scripts/render_graph.py --output docs/renders/graph.html
    python3 scripts/render_graph.py --input export.json --output docs/renders/graph.html
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from render_map import (  # noqa: E402
    RISK_RANK,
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
DEFAULT_OUTPUT = ROOT / "docs" / "renders" / "graph.html"

# Wheel geometry (SVG user units)
VW, VH = 1780, 1540
CX, CY = VW / 2, VH / 2
R_HUB = 34
R_CAT = 168
R_CLS = 430
R_AST = 600
ARC_SPAN = 318.0
ARC_START = -ARC_SPAN / 2
MIN_ASSET_SEP = 13.5

RISK_COLOR: dict[str | None, str] = {
    "critical": "var(--critical)",
    "high": "var(--high)",
    "medium": "var(--medium)",
    "low": "var(--low)",
    None: "var(--muted)",
}


def pt(r: float, deg: float) -> tuple[float, float]:
    a = math.radians(deg)
    return CX + r * math.sin(a), CY - r * math.cos(a)


def norm(deg: float) -> float:
    return (deg + 180) % 360 - 180


def arc_path(r: float, a0: float, a1: float) -> str:
    x0, y0 = pt(r, a0)
    x1, y1 = pt(r, a1)
    large = 1 if (a1 - a0) % 360 > 180 else 0
    return f"M{x0:.1f},{y0:.1f} A{r},{r} 0 {large} 1 {x1:.1f},{y1:.1f}"


def radial_text(r: float, deg: float, text: str, cls: str, inward: bool, extra: str = "") -> str:
    x, y = pt(r, deg)
    d = norm(deg)
    right = 0 <= d < 180
    rot, anchor = (
        ((deg - 90, "end") if right else (deg + 90, "start"))
        if inward
        else ((deg - 90, "start") if right else (deg + 90, "end"))
    )
    return (
        f'<text class="{cls}" x="{x:.1f}" y="{y:.1f}" dy="0.35em" text-anchor="{anchor}" '
        f'transform="rotate({rot:.1f} {x:.1f} {y:.1f})" {extra}>{esc(text)}</text>'
    )


def circ_mean(angles_w: list[tuple[float, float]]) -> float:
    sx = sum(w * math.sin(math.radians(a)) for a, w in angles_w)
    sy = sum(w * math.cos(math.radians(a)) for a, w in angles_w)
    return math.degrees(math.atan2(sx, sy))


def spread(items: list[tuple[str, float]], min_sep: float) -> dict[str, float]:
    ang = {k: norm(v) for k, v in items}
    keys = sorted(ang, key=lambda k: ang[k])
    n = len(keys)
    for _ in range(200):
        moved = False
        for i in range(n):
            a, b = keys[i], keys[(i + 1) % n]
            gap = (ang[b] - ang[a]) % 360
            if gap < min_sep - 1e-6:
                push = (min_sep - gap) / 2
                ang[a] = norm(ang[a] - push)
                ang[b] = norm(ang[b] + push)
                moved = True
        keys = sorted(ang, key=lambda k: ang[k])
        if not moved:
            break
    return ang


def wheel(doc, classes, assets, ev, fb, colors) -> tuple[str, dict[str, list[str]]]:
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for c in classes.values():
        by_cat[c["category"]].append(c)
    cats = categories_in_order(classes)
    for cat in cats:
        by_cat[cat].sort(key=lambda k: (RISK_RANK.get(k.get("risk_tier")), k["class_key"]))

    pad = 1.3
    slot = ARC_SPAN / (len(classes) + pad * len(cats)) if classes else ARC_SPAN
    cursor = ARC_START
    cat_span: dict[str, tuple[float, float]] = {}
    cls_angle: dict[str, float] = {}
    for cat in cats:
        start = cursor + pad * slot / 2
        n = len(by_cat[cat])
        for i, c in enumerate(by_cat[cat]):
            cls_angle[c["class_key"]] = start + (i + 0.5) * slot
        end = start + n * slot
        cat_span[cat] = (start, end)
        cursor = end + pad * slot / 2

    asset_vals: dict[str, dict[str, int]] = defaultdict(dict)
    for (aid, ck), b in ev.items():
        if b:
            asset_vals[aid][ck] = len(b)

    raw: list[tuple[str, float]] = []
    orphans: list[str] = []
    for aid in assets:
        if asset_vals.get(aid):
            raw.append((aid, circ_mean([(cls_angle[ck], n) for ck, n in asset_vals[aid].items()])))
        else:
            orphans.append(aid)
    bottom0, bottom1 = ARC_START + ARC_SPAN, ARC_START + 360
    for i, aid in enumerate(orphans):
        raw.append((aid, bottom0 + (i + 1) * (bottom1 - bottom0) / (len(orphans) + 1)))
    ast_angle = spread(raw, MIN_ASSET_SEP) if raw else {}

    s: list[str] = []
    adj: dict[str, set[str]] = defaultdict(set)

    def link(a: str, b: str) -> None:
        adj[a].add(b)
        adj[b].add(a)

    for r in (R_CAT, R_CLS, R_AST):
        s.append(f'<circle class="ring" cx="{CX}" cy="{CY}" r="{r}"/>')

    for aid, a in assets.items():
        col = colors.get(a.get("identity_realm"), "var(--muted)")
        ax, ay = pt(R_AST, ast_angle[aid])
        for ck, n in asset_vals.get(aid, {}).items():
            cx_, cy_ = pt(R_CLS, cls_angle[ck])
            eid = f"E:{aid}|{ck}"
            b = ev[(aid, ck)]
            vals = ", ".join(f'"{x["discriminator_value"]}"' for x in b[:8]) + (
                f", … +{n - 8}" if n > 8 else ""
            )
            tip = f"{aid} → {ck}\n{b[0]['discriminator_field']} IN ({vals})"
            w = min(0.9 + 0.32 * n, 3.6)
            gap = " gap" if all(x.get("status") == "candidate" for x in b) else ""
            s.append(
                f'<line class="g spoke{gap}" data-n="{esc(eid)}" data-tip="{esc(tip)}" x1="{ax:.1f}" y1="{ay:.1f}" '
                f'x2="{cx_:.1f}" y2="{cy_:.1f}" style="stroke:{col};stroke-width:{w:.1f}"/>'
            )
            link(eid, f"A:{aid}")
            link(eid, f"C:{ck}")
            link(f"A:{aid}", f"C:{ck}")
            link(eid, f"K:{classes[ck]['category']}")
            link(f"A:{aid}", f"K:{classes[ck]['category']}")

    for link_row in doc.get("identity_links") or []:
        a0id, a1id = link_row["from_asset_id"], link_row["to_asset_id"]
        if a0id not in ast_angle or a1id not in ast_angle:
            continue
        a0, a1 = ast_angle[a0id], ast_angle[a1id]
        if (a1 - a0) % 360 > 180:
            a0, a1 = a1, a0
        eid = f"I:{a0id}|{a1id}"
        tip = f"identity link: {a0id}.{link_row['from_canonical_field']} ≡ {a1id}.{link_row['to_canonical_field']}"
        s.append(
            f'<path class="g ident" data-n="{esc(eid)}" data-tip="{esc(tip)}" d="{arc_path(R_AST + 26, a0, a1)}"/>'
        )
        link(eid, f"A:{a0id}")
        link(eid, f"A:{a1id}")

    for cat in cats:
        a0, a1 = cat_span[cat]
        kid = f"K:{cat}"
        n_vals = sum(asset_vals[aid].get(c["class_key"], 0) for c in by_cat[cat] for aid in assets)
        n_assets = len({aid for aid in assets for c in by_cat[cat] if asset_vals[aid].get(c["class_key"])})
        tip = f"{category_label(cat)} — {len(by_cat[cat])} classes · {n_vals} bound values · seen on {n_assets} assets"
        s.append(
            f'<path class="g catarc" data-n="{esc(kid)}" data-tip="{esc(tip)}" d="{arc_path(R_CAT, a0, a1)}"/>'
        )
        s.append(
            radial_text(
                R_CAT - 12, (a0 + a1) / 2, category_label(cat), "catlbl g", True, f'data-n="{esc(kid)}"'
            )
        )
        hx, hy = pt(R_HUB + 2, (a0 + a1) / 2)
        mx, my = pt(R_CAT - 6, (a0 + a1) / 2)
        s.append(
            f'<line class="g branch hub-branch" data-n="{esc(kid)}" x1="{hx:.1f}" y1="{hy:.1f}" x2="{mx:.1f}" y2="{my:.1f}"/>'
        )

    for cat in cats:
        for c in by_cat[cat]:
            ck = c["class_key"]
            ang = cls_angle[ck]
            cid = f"C:{ck}"
            link(cid, f"K:{cat}")
            bx0, by0 = pt(R_CAT + 6, ang)
            bx1, by1 = pt(R_CLS, ang)
            total = sum(asset_vals[aid].get(ck, 0) for aid in assets)
            seen = [f"{aid} ({asset_vals[aid][ck]})" for aid in assets if asset_vals[aid].get(ck)]
            tip = f"{ck}  [risk {c.get('risk_tier') or 'not set'}]\n{c.get('description', '')}" + (
                f"\nseen on: {', '.join(seen)}" if seen else "\nnot observed on any asset yet"
            )
            unb = " unbound" if total == 0 else ""
            s.append(
                f'<line class="g branch{unb}" data-n="{esc(cid)}" x1="{bx0:.1f}" y1="{by0:.1f}" x2="{bx1:.1f}" y2="{by1:.1f}"/>'
            )
            r = 4.5 + min(total, 12) * 0.35
            risk = c.get("risk_tier")
            fill = RISK_COLOR[risk] if total else "var(--surface)"
            s.append(
                f'<circle class="g cls{unb}" data-n="{esc(cid)}" data-tip="{esc(tip)}" cx="{bx1:.1f}" cy="{by1:.1f}" r="{r:.1f}" '
                f'style="fill:{fill};stroke:{RISK_COLOR[risk]}"/>'
            )
            s.append(
                radial_text(
                    R_CLS - r - 6,
                    ang,
                    ck.split(".", 1)[-1],
                    f"clslbl g{unb}",
                    True,
                    f'data-n="{esc(cid)}" data-tip="{esc(tip)}"',
                )
            )

    bottom = sorted(
        [aid for aid in assets if aid in ast_angle and abs(norm(ast_angle[aid])) > 140],
        key=lambda k: norm(ast_angle[k]),
    )
    bottom_row = {aid: i % 2 for i, aid in enumerate(bottom)}
    for aid, a in assets.items():
        if aid not in ast_angle:
            continue
        ang = ast_angle[aid]
        x, y = pt(R_AST, ang)
        n_vals = sum(asset_vals.get(aid, {}).values())
        n_cls = len(asset_vals.get(aid, {}))
        col = colors.get(a.get("identity_realm"), "var(--muted)")
        top = sorted(asset_vals.get(aid, {}).items(), key=lambda kv: -kv[1])[:6]
        tip = (
            f"{aid}\nsource: {a['source']}  scope: {a['scope']}\nidentity realm: {a.get('identity_realm') or 'not set'}"
            + (
                f"\n{n_vals} raw values → {n_cls} behaviours; most: "
                + ", ".join(f"{k.split('.', 1)[-1]} ({n})" for k, n in top)
                if n_vals
                else "\nno event bindings yet"
            )
        )
        r = 7 + min(n_vals, 40) * 0.12
        s.append(
            f'<circle class="g ast{" unbound" if not n_vals else ""}" data-n="A:{esc(aid)}" data-tip="{esc(tip)}" cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" style="fill:{col}"/>'
        )
        d = norm(ang)
        lx, ly = pt(R_AST + r + 10 + 24 * bottom_row.get(aid, 0), ang)
        if abs(d) < 12 or abs(d) > 168:
            anchor = "middle"
            ly += -6 if abs(d) < 12 else 14
        elif d > 0:
            anchor = "start"
        else:
            anchor = "end"
        cnt = (
            f' <tspan class="muted">· {n_vals}</tspan>' if n_vals else ' <tspan class="muted">· none</tspan>'
        )
        s.append(
            f'<text class="astlbl g{" unbound" if not n_vals else ""}" data-n="A:{esc(aid)}" data-tip="{esc(tip)}" '
            f'x="{lx:.1f}" y="{ly:.1f}" dy="0.35em" text-anchor="{anchor}">{esc(short(aid, 26))}{cnt}</text>'
        )

    s.append(f'<circle class="hub" cx="{CX}" cy="{CY}" r="{R_HUB}"/>')
    s.append(f'<text class="hublbl" x="{CX}" y="{CY - 5}" text-anchor="middle">canonical</text>')
    s.append(f'<text class="hublbl" x="{CX}" y="{CY + 9}" text-anchor="middle">model</text>')
    bx, by = pt(R_AST + 92, 180)
    s.append(
        f'<text class="muted small" x="{bx:.1f}" y="{by:.1f}" text-anchor="middle">ingested, no behaviour bindings yet</text>'
    )

    return "\n".join(s), {k: sorted(v) for k, v in adj.items()}


def stars(assets, fb) -> str:
    cards: list[str] = []
    singles: list[str] = []
    fields = sorted({f for (_, f) in fb if fb[(_, f)]})
    for canon in fields:
        leaves = []
        for aid in assets:
            b = fb[(aid, canon)]
            if not b:
                continue
            primary = sorted(b, key=lambda x: x.get("status") != "published")[0]
            leaves.append(
                (
                    aid,
                    primary,
                    any(x.get("status") == "published" for x in b),
                    any(x.get("caveat") for x in b),
                    b,
                )
            )
        if len(leaves) < 2:
            singles.append(f"{canon} ← {leaves[0][0]}: {leaves[0][1]['source_path']}" if leaves else canon)
            continue
        big = len(leaves) > 8
        SW, SH, R = 560, (390 if big else 340), (128 if big else 105)
        cx, cy = 280, SH / 2 + 2
        el: list[str] = [f'<circle class="ring" cx="{cx}" cy="{cy}" r="{R}"/>']
        n = len(leaves)
        for i, (aid, prim, is_pub, has_cav, b) in enumerate(leaves):
            ang = i * 360 / n
            rad = math.radians(ang)
            x, y = cx + R * math.sin(rad), cy - R * math.cos(rad)
            hx, hy = cx + 38 * math.sin(rad), cy - 38 * math.cos(rad)
            tip_lines = [f"{aid} · {canon}"]
            for x_ in b:
                sc = f"  [only for {x_['class_key']}]" if x_.get("class_key") else ""
                tip_lines.append(f"{x_['source_path']}{sc} [{x_['status']}]")
                if x_.get("caveat"):
                    tip_lines.append(f"   caveat: {x_['caveat']}")
            tip = "\n".join(tip_lines)
            el.append(f'<line class="branch" x1="{hx:.1f}" y1="{hy:.1f}" x2="{x:.1f}" y2="{y:.1f}"/>')
            el.append(
                f'<circle class="leaf{" pub" if is_pub else ""}" data-tip="{esc(tip)}" cx="{x:.1f}" cy="{y:.1f}" r="5"/>'
            )
            d = norm(ang)
            if abs(d) < 10 or abs(d) > 170:
                anchor = "middle"
                lx, ly = x, y + (-22 if abs(d) < 10 else 14)
            elif d > 0:
                anchor, lx, ly = "start", x + 9, y - 6
            else:
                anchor, lx, ly = "end", x - 9, y - 6
            path = prim["source_path"]
            if len(path) > 26:
                path = "…" + path[-25:]
            el.append(
                f'<text class="leaflbl" data-tip="{esc(tip)}" x="{lx:.1f}" y="{ly:.1f}" text-anchor="{anchor}">'
                f'<tspan class="leafasset">{esc(short(aid, 20))}</tspan>{" ⚠" if has_cav else ""}'
                f'<tspan x="{lx:.1f}" dy="13" class="mono">{esc(path)}</tspan></text>'
            )
        el.append(f'<circle class="hub" cx="{cx}" cy="{cy}" r="36"/>')
        el.append(
            f'<text class="hublbl mono" x="{cx}" y="{cy + 4}" text-anchor="middle">{esc(short(canon, 12))}</text>'
        )
        cards.append(
            f'<div class="star"><div class="star-t"><span class="mono">{esc(canon)}</span>'
            f' <span class="muted">· {n} sources</span></div>'
            f'<svg viewBox="0 0 {SW} {SH}" role="img" aria-label="{esc(canon)} hub">{"".join(el)}</svg></div>'
        )
    return (
        '<div class="stars">'
        + "".join(cards)
        + "</div>"
        + (
            f'<p class="muted small">Single-source fields (no star): {esc("; ".join(singles))}</p>'
            if singles
            else ""
        )
    )


TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ontology graph — hub and spoke</title>
<style>
:root { color-scheme: light; --page:#f9f9f7; --surface:#fcfcfb; --ink:#0b0b0b; --ink2:#52514e; --muted:#898781; --grid:#e1e0d9; --axis:#c3c2b7; --ring:rgba(11,11,11,0.10);
  --critical:#d03b3b; --high:#ec835a; --medium:#fab219; --low:#0ca30c; }
@media (prefers-color-scheme: dark) { :root { color-scheme: dark; --page:#0d0d0d; --surface:#1a1a19; --ink:#fff; --ink2:#c3c2b7; --muted:#898781; --grid:#2c2c2a; --axis:#383835; --ring:rgba(255,255,255,0.10); } }
* { box-sizing: border-box; }
html, body { margin:0; background:var(--page); color:var(--ink); font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif; }
body { padding:24px 24px 48px; max-width:1560px; margin:0 auto; }
code, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; }
h1 { font-size:26px; margin:0 0 6px; font-weight:650; letter-spacing:-0.01em; }
h2 { font-size:16px; margin:0; font-weight:650; }
.sub { color:var(--ink2); margin:0 0 14px; max-width:1100px; }
.muted { color:var(--muted); } .small { font-size:12px; }
.legend { display:flex; flex-wrap:wrap; align-items:center; gap:8px; color:var(--ink2); font-size:13px; margin-bottom:16px; }
.lg-title { font-weight:600; color:var(--ink); margin-right:2px; }
.lg-sep { display:inline-block; width:1px; height:18px; background:var(--axis); margin:0 10px; }
.chip { display:inline-flex; align-items:center; gap:5px; padding:1px 8px 1px 6px; border-radius:999px; border:1px solid var(--grid); font-size:11.5px; color:var(--ink2); white-space:nowrap; background:var(--surface); }
.chip i { width:8px; height:8px; border-radius:50%; display:inline-block; background: var(--dot, var(--muted)); }
.chip-none { color:var(--muted); border-style:dashed; }
.risk-critical i { background:var(--critical); } .risk-high i { background:var(--high); } .risk-medium i { background:var(--medium); } .risk-low i { background:var(--low); }
.risk-critical, .risk-high { font-weight:600; color:var(--ink); }
.lg-mark { display:inline-flex; align-items:center; gap:5px; margin-right:6px; }
.lg-mark svg { width:26px; height:14px; overflow:visible; }
.card { background:var(--surface); border:1px solid var(--ring); border-radius:10px; padding:16px 18px; margin-bottom:18px; }
.card-head { display:flex; flex-wrap:wrap; align-items:baseline; gap:6px 14px; margin-bottom:10px; }
.card-head .muted { font-size:12.5px; }
.wheel-wrap { display:flex; justify-content:center; }
svg.wheel { width:100%; max-width:1320px; height:auto; display:block; }
.ring { fill:none; stroke:var(--grid); stroke-width:1; }
.hub { fill:var(--ink); }
.hublbl { fill:var(--surface); font-size:11.5px; font-weight:600; }
.catarc { fill:none; stroke:var(--axis); stroke-width:11; stroke-linecap:butt; cursor:default; }
.catlbl { font-size:11.5px; font-weight:650; fill:var(--ink); paint-order:stroke; stroke:var(--surface); stroke-width:3px; stroke-linejoin:round; cursor:default; }
.branch { stroke:var(--grid); stroke-width:1; }
.hub-branch { stroke:var(--axis); }
.branch.unbound { stroke-dasharray:2 3; }
.cls { stroke-width:1.6; cursor:default; }
.cls.unbound { stroke-dasharray:2 2; }
.clslbl { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11px; fill:var(--ink); paint-order:stroke; stroke:var(--surface); stroke-width:3px; stroke-linejoin:round; cursor:default; }
.clslbl.unbound { fill:var(--muted); }
.spoke { stroke-opacity:0.42; stroke-linecap:round; cursor:default; }
.spoke.gap { stroke-dasharray:5 4; stroke-opacity:0.8; }
.ident { fill:none; stroke:var(--axis); stroke-width:1.6; stroke-dasharray:6 4; }
.ast { stroke:var(--surface); stroke-width:2; cursor:default; }
.ast.unbound { fill-opacity:0.35; }
.astlbl { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; font-weight:600; fill:var(--ink); paint-order:stroke; stroke:var(--surface); stroke-width:3px; stroke-linejoin:round; cursor:default; }
.astlbl .muted { font-weight:400; fill:var(--muted); }
.astlbl.unbound { fill:var(--ink2); }
.small { font-size:11.5px; fill:var(--muted); }
svg.wheel.focus .g { opacity:0.07; transition:opacity .12s; }
svg.wheel.focus .g.on { opacity:1; }
svg.wheel.focus .spoke.on { stroke-opacity:0.9; }
.stars { display:grid; grid-template-columns:repeat(3, 1fr); gap:14px; }
.star { border:1px solid var(--grid); border-radius:8px; padding:8px 10px 4px; background:var(--page); }
.star-t { font-size:12.5px; margin-bottom:2px; display:flex; align-items:center; gap:6px; }
.star svg { width:100%; height:auto; display:block; }
.star .hub { fill:var(--ink); }
.star .hublbl { font-size:10.5px; }
.leaf { fill:var(--surface); stroke:var(--axis); stroke-width:2; cursor:default; }
.leaf.pub { fill:var(--axis); }
.leaflbl { font-size:10.5px; fill:var(--ink2); paint-order:stroke; stroke:var(--page); stroke-width:3px; stroke-linejoin:round; cursor:default; }
.leaflbl .leafasset { font-weight:600; fill:var(--ink); }
.leaflbl .mono { font-size:10px; fill:var(--ink2); }
#tip { position:fixed; z-index:50; max-width:460px; background:var(--ink); color:var(--surface); padding:9px 11px; border-radius:6px; font-size:12px; line-height:1.4; white-space:pre-wrap; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; box-shadow:0 6px 20px rgba(0,0,0,0.25); pointer-events:none; }
#tip[hidden] { display:none; }
footer { margin-top:20px; font-size:12px; }
@media (max-width: 1100px) { .stars { grid-template-columns:repeat(2,1fr); } }
</style></head><body>
%%BODY%%
<div id="tip" role="tooltip" hidden></div>
<script>
(function () {
  var ADJ = %%ADJ%%;
  var tip = document.getElementById('tip');
  function show(el, evt) {
    var t = el.getAttribute('data-tip'); if (!t) return;
    tip.textContent = t; tip.hidden = false;
    var w = tip.offsetWidth, h = tip.offsetHeight;
    var x = evt.clientX + 14, y = evt.clientY + 14;
    if (x + w > window.innerWidth - 12) x = evt.clientX - w - 14; if (x < 12) x = 12;
    if (y + h > window.innerHeight - 12) y = evt.clientY - h - 14; if (y < 12) y = 12;
    tip.style.left = x + 'px'; tip.style.top = y + 'px';
  }
  function hide() { tip.hidden = true; }
  document.querySelectorAll('[data-tip]').forEach(function (el) {
    el.addEventListener('pointermove', function (e) { show(el, e); });
    el.addEventListener('pointerleave', hide);
  });
  var wheel = document.querySelector('svg.wheel'); var pinned = null;
  function focusOn(id) {
    var keep = {}; keep[id] = 1; (ADJ[id] || []).forEach(function (k) { keep[k] = 1; });
    wheel.classList.add('focus');
    wheel.querySelectorAll('.g').forEach(function (el) { el.classList.toggle('on', !!keep[el.getAttribute('data-n')]); });
  }
  function clear() { wheel.classList.remove('focus'); wheel.querySelectorAll('.g.on').forEach(function (el) { el.classList.remove('on'); }); }
  wheel.querySelectorAll('.g[data-n]').forEach(function (el) {
    el.addEventListener('pointerenter', function () { if (!pinned) focusOn(el.getAttribute('data-n')); });
    el.addEventListener('pointerleave', function () { if (!pinned) clear(); });
    el.addEventListener('click', function (e) {
      var id = el.getAttribute('data-n');
      if (pinned === id) { pinned = null; clear(); } else { pinned = id; focusOn(id); }
      e.stopPropagation();
    });
  });
  document.addEventListener('click', function () { if (pinned) { pinned = null; clear(); } });
})();
</script>
</body></html>
"""


SVG_STYLE = """
:root { --surface:#fcfcfb; --ink:#0b0b0b; --ink2:#52514e; --muted:#898781; --grid:#e1e0d9; --axis:#c3c2b7; --ring:rgba(11,11,11,0.10);
  --critical:#d03b3b; --high:#ec835a; --medium:#fab219; --low:#0ca30c; }
@media (prefers-color-scheme: dark) { :root { --surface:#1a1a19; --ink:#fff; --ink2:#c3c2b7; --muted:#898781; --grid:#2c2c2a; --axis:#383835; --ring:rgba(255,255,255,0.10); } }
text { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
.ring { fill:none; stroke:var(--grid); stroke-width:1; }
.hub { fill:var(--ink); }
.hublbl { fill:var(--surface); font-size:11.5px; font-weight:600; }
.catarc { fill:none; stroke:var(--axis); stroke-width:11; stroke-linecap:butt; }
.catlbl { font-size:11.5px; font-weight:650; fill:var(--ink); paint-order:stroke; stroke:var(--surface); stroke-width:3px; stroke-linejoin:round; }
.branch { stroke:var(--grid); stroke-width:1; }
.hub-branch { stroke:var(--axis); }
.branch.unbound { stroke-dasharray:2 3; }
.cls { stroke-width:1.6; }
.cls.unbound { stroke-dasharray:2 2; }
.clslbl { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11px; fill:var(--ink); paint-order:stroke; stroke:var(--surface); stroke-width:3px; stroke-linejoin:round; }
.clslbl.unbound { fill:var(--muted); }
.spoke { stroke-opacity:0.42; stroke-linecap:round; }
.spoke.gap { stroke-dasharray:5 4; stroke-opacity:0.8; }
.ident { fill:none; stroke:var(--axis); stroke-width:1.6; stroke-dasharray:6 4; }
.ast { stroke:var(--surface); stroke-width:2; }
.ast.unbound { fill-opacity:0.35; }
.astlbl { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; font-weight:600; fill:var(--ink); paint-order:stroke; stroke:var(--surface); stroke-width:3px; stroke-linejoin:round; }
.astlbl .muted { font-weight:400; fill:var(--muted); }
.astlbl.unbound { fill:var(--ink2); }
.small { font-size:11.5px; fill:var(--muted); }
""".strip()


def render_svg(doc: dict[str, Any]) -> str:
    """Render the hub-and-spoke wheel alone as a standalone SVG (suitable for README embeds)."""
    classes, assets, ev, fb, _ = index_export(doc)
    colors = realm_colors(doc)
    svg_body, _ = wheel(doc, classes, assets, ev, fb, colors)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {VW} {VH}" '
        f'width="{VW}" height="{VH}" role="img" aria-label="Ontology hub-and-spoke wheel">\n'
        f"<style>{SVG_STYLE}</style>\n"
        f'<rect width="{VW}" height="{VH}" rx="18" fill="var(--surface)" stroke="var(--ring)" stroke-width="2"/>\n'
        f"{svg_body}\n"
        "</svg>\n"
    )


def render(doc: dict[str, Any]) -> str:
    classes, assets, ev, fb, gaps = index_export(doc)
    colors = realm_colors(doc)
    svg_body, adj = wheel(doc, classes, assets, ev, fb, colors)
    n_assets_bound = len({aid for (aid, _), v in ev.items() if v})
    n_unbound = len([c for c in classes.values() if not any(ev[(aid, c["class_key"])] for aid in assets)])
    realm_legend = (
        "".join(realm_chip(k, colors) for k in (doc.get("realms") or {}))
        or '<span class="chip chip-none">no realms defined</span>'
    )
    body = f"""
<header>
  <h1>Ontology graph — hub and spoke</h1>
  <p class="sub">The canonical model is the hub. Each behaviour category is an arc around it, each behaviour a
  node on the next ring with its own branch, and every telemetry asset sits on the outer ring with a spoke to
  each behaviour it can see. Hover any asset, behaviour or category to isolate its spokes; click to pin.</p>
  <div class="legend">
    <span class="lg-title">Assets (outer ring)</span>{realm_legend}
    <span class="muted">spoke width = raw values bound · faded node = ingested but no behaviour bound</span>
    <span class="lg-sep"></span>
    <span class="lg-title">Behaviours (inner ring)</span>{risk_chip("critical")}{risk_chip("high")}{risk_chip("medium")}{risk_chip("low")}<span class="chip chip-none">no tier</span>
    <span class="muted">hollow node = defined but seen nowhere</span>
    <span class="lg-sep"></span>
    <span class="lg-mark"><svg viewBox="0 0 26 14"><line x1="1" y1="7" x2="25" y2="7" stroke="var(--axis)" stroke-width="1.6" stroke-dasharray="6 4"/></svg>identity link</span>
  </div>
</header>
<section class="card">
  <div class="card-head"><h2>The wheel — {len(assets)} assets, {len(classes)} behaviours, {sum(len(v) for v in ev.values())} bound values</h2>
    <span class="muted">{n_assets_bound} assets carry behaviour spokes · {n_unbound} behaviours have no spoke yet</span></div>
  <div class="wheel-wrap"><svg class="wheel" viewBox="0 0 {VW} {VH}" role="img" aria-label="Ontology wheel">{svg_body}</svg></div>
</section>
<section class="card">
  <div class="card-head"><h2>Each canonical field as a hub — the same concept under every asset's own path</h2>
    <span class="muted">spoke ends at the raw path that fills the field on that asset · filled dot = published binding, hollow = candidate</span></div>
  {stars(assets, fb)}
</section>
<footer class="muted">Generated by scripts/render_graph.py (shares its loader with render_map.py). The matrix view is render_map.py's output.</footer>
"""
    return TEMPLATE.replace("%%BODY%%", body).replace("%%ADJ%%", json.dumps(adj, sort_keys=True))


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
    parser.add_argument(
        "--svg-output",
        type=Path,
        default=None,
        help="also write a standalone wheel SVG (e.g. docs/renders/wheel.svg)",
    )
    args = parser.parse_args()

    doc = load_export(args.input)
    out = render(doc)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(out)
    print(f"wrote {args.output}: {len(out)} bytes")
    if args.svg_output is not None:
        svg = render_svg(doc)
        args.svg_output.parent.mkdir(parents=True, exist_ok=True)
        args.svg_output.write_text(svg)
        print(f"wrote {args.svg_output}: {len(svg)} bytes")


if __name__ == "__main__":
    main()
