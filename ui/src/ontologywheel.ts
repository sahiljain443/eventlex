/* Ontology hub-and-spoke layout — pure geometry, no React.
 *
 * The canonical model is the hub. Ring 1 carries the behaviour categories as
 * arcs, ring 2 the event classes (one radial branch each), and the outer ring
 * the telemetry assets, each with a straight spoke to every class it can
 * observe. Everything is derived from GET /ontology/graph (published bindings
 * only) and laid out deterministically, so the same data always draws the same
 * picture — no force simulation, no library.
 *
 * Angles are degrees, 0 at 12 o'clock, clockwise. The bottom ~42° of the class
 * ring is left empty on purpose: assets that ingest but bind nothing sit there,
 * visibly, instead of vanishing from the map.
 */

export type GraphAsset = {
  asset_id: string; source: string; scope: string; registry_status: string;
  identity_realm: string | null; selector: string | null; sensitivity: string | null;
  profile_priority: number | null; open_proposals: number;
};
export type GraphClass = {
  class_key: string; category: string; risk_tier: string | null;
  crosswalks?: Record<string, string> | null;
  external_refs?: { crosswalks?: Record<string, string> } | null;
  description: string; seeded: boolean;
};
export type GraphEventBinding = {
  asset_id: string; class_key: string; discriminator_field: string; discriminator_value: string;
  confidence: number | string | null; provenance: string; caveat: string | null;
};
export type GraphFieldBinding = {
  asset_id: string; class_key: string | null; canonical_field: string; source_path: string;
  value_format: string | null; coverage_ratio: number | string | null;
  confidence: number | string | null; provenance: string; caveat: string | null;
};
export type GraphIdentityLink = {
  link_id: string; from_asset_id: string; from_canonical_field: string;
  to_asset_id: string; to_canonical_field: string; provenance: string;
  confidence: number | string | null;
};
export type GraphGap = { asset_id: string; concept: string; reason: string };
export type OntologyGraph = {
  release_id: number | null;
  assets: GraphAsset[];
  classes: GraphClass[];
  event_bindings: GraphEventBinding[];
  field_bindings: GraphFieldBinding[];
  identity_links: GraphIdentityLink[];
  gaps: GraphGap[];
  canonical_fields: string[];
  identity_fields: string[];
  /** canonical field → a generic external crosswalk label for that field, if any. */
  field_crosswalk: Record<string, string>;
};

/* ---------- vocabulary ---------- */
export const CATEGORY_ORDER = [
  "financial", "data_access", "authorization", "authentication", "account_change",
  "application", "cloud", "source_code", "network", "endpoint", "device",
];
const CATEGORY_LABEL: Record<string, string> = {
  financial: "Financial", data_access: "Data access", authorization: "Authorization",
  authentication: "Authentication", account_change: "Account change", application: "Application",
  cloud: "Cloud", source_code: "Source code", network: "Network", endpoint: "Endpoint", device: "Device",
};
export function categoryLabel(k: string): string {
  return CATEGORY_LABEL[k] ?? k.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
}
export function shortClass(k: string): string {
  const i = k.indexOf(".");
  return i > 0 ? k.slice(i + 1) : k;
}
const RISK_RANK: Record<string, number> = { critical: 0, high: 1, medium: 2, low: 3 };
export function riskRank(t: string | null | undefined): number {
  return t != null && t in RISK_RANK ? RISK_RANK[t] : 4;
}
export const REALM_VAR: Record<string, string> = {
  external: "var(--onto-ext)", internal: "var(--onto-int)",
};
export function realmColor(realm: string | null | undefined): string {
  return (realm && REALM_VAR[realm]) || "var(--muted)";
}
export function riskColor(tier: string | null | undefined): string {
  switch (tier) {
    case "critical": return "var(--onto-risk-critical)";
    case "high": return "var(--onto-risk-high)";
    case "medium": return "var(--onto-risk-medium)";
    case "low": return "var(--onto-risk-low)";
    default: return "var(--faint)";
  }
}
export function shortAsset(id: string): string {
  return id.replace(/^datadog:/, "dd:");
}
export function num(v: number | string | null | undefined): number | null {
  if (v == null) return null;
  const n = typeof v === "number" ? v : parseFloat(v);
  return Number.isFinite(n) ? n : null;
}

/* ---------- trig ---------- */
const rad = (d: number) => (d * Math.PI) / 180;
export function polar(cx: number, cy: number, r: number, deg: number): { x: number; y: number } {
  return { x: cx + r * Math.sin(rad(deg)), y: cy - r * Math.cos(rad(deg)) };
}
/** Normalise to (-180, 180]. */
export function norm(deg: number): number {
  return ((((deg + 180) % 360) + 360) % 360) - 180;
}
export function arcPath(cx: number, cy: number, r: number, a0: number, a1: number): string {
  const p0 = polar(cx, cy, r, a0);
  const p1 = polar(cx, cy, r, a1);
  const large = ((a1 - a0) % 360 + 360) % 360 > 180 ? 1 : 0;
  return `M${p0.x.toFixed(1)},${p0.y.toFixed(1)} A${r},${r} 0 ${large} 1 ${p1.x.toFixed(1)},${p1.y.toFixed(1)}`;
}
function circMean(items: { angle: number; w: number }[]): number {
  let sx = 0, sy = 0;
  for (const it of items) { sx += it.w * Math.sin(rad(it.angle)); sy += it.w * Math.cos(rad(it.angle)); }
  return (Math.atan2(sx, sy) * 180) / Math.PI;
}
/** Push angles apart until neighbours are at least minSep degrees apart (circular). */
function spread(items: { id: string; angle: number }[], minSep: number): Record<string, number> {
  const ang: Record<string, number> = {};
  for (const it of items) ang[it.id] = norm(it.angle);
  let keys = Object.keys(ang).sort((a, b) => ang[a] - ang[b]);
  const n = keys.length;
  if (n < 2) return ang;
  for (let iter = 0; iter < 200; iter++) {
    let moved = false;
    for (let i = 0; i < n; i++) {
      const a = keys[i], b = keys[(i + 1) % n];
      const gap = ((ang[b] - ang[a]) % 360 + 360) % 360;
      if (gap < minSep - 1e-6) {
        const push = (minSep - gap) / 2;
        ang[a] = norm(ang[a] - push);
        ang[b] = norm(ang[b] + push);
        moved = true;
      }
    }
    keys = Object.keys(ang).sort((a, b) => ang[a] - ang[b]);
    if (!moved) break;
  }
  return ang;
}

/* ---------- radial text placement ---------- */
export type RadialText = { x: number; y: number; rotate: number; anchor: "start" | "end" };
/** Text running along the radius at `deg`. inward: it ends at radius r and runs toward the centre. */
export function radialText(cx: number, cy: number, r: number, deg: number, inward: boolean): RadialText {
  const p = polar(cx, cy, r, deg);
  const d = norm(deg);
  const right = d >= 0 && d < 180;
  let rotate: number, anchor: "start" | "end";
  if (inward) { [rotate, anchor] = right ? [deg - 90, "end"] : [deg + 90, "start"]; }
  else { [rotate, anchor] = right ? [deg - 90, "start"] : [deg + 90, "end"]; }
  return { x: p.x, y: p.y, rotate, anchor };
}

/* ---------- layout ---------- */
export type WheelCategory = {
  key: string; label: string; a0: number; a1: number; mid: number;
  classKeys: string[]; values: number; seen: number;
};
export type WheelClass = {
  key: string; cls: GraphClass; angle: number; x: number; y: number; r: number;
  total: number; assets: { asset_id: string; n: number }[]; gapAssets: string[];
};
export type WheelAsset = {
  id: string; asset: GraphAsset; angle: number; x: number; y: number; r: number;
  values: number; classes: number; labelRow: number; orphan: boolean;
};
export type WheelSpoke = {
  id: string; asset_id: string; class_key: string; n: number;
  x1: number; y1: number; x2: number; y2: number; bindings: GraphEventBinding[];
};
export type WheelGapSpoke = {
  id: string; asset_id: string; class_key: string; reason: string;
  x1: number; y1: number; x2: number; y2: number;
};
export type WheelIdentityArc = { id: string; link: GraphIdentityLink; d: string };
export type WheelLayout = {
  W: number; H: number; cx: number; cy: number;
  rHub: number; rCat: number; rCls: number; rAst: number;
  categories: WheelCategory[]; classes: WheelClass[]; assets: WheelAsset[];
  spokes: WheelSpoke[]; gapSpokes: WheelGapSpoke[]; identityArcs: WheelIdentityArc[];
  /** node/edge id → every id that should stay lit when it is hovered */
  adjacency: Record<string, string[]>;
  totals: { values: number; assetsWithSpokes: number; classesSeen: number };
};

export const WHEEL = {
  W: 1340, H: 1120, rHub: 28, rCat: 132, rCls: 335, rAst: 465,
  arcSpan: 318, minAssetSep: 13.5,
};

export function layoutWheel(g: OntologyGraph): WheelLayout {
  const { W, H, rHub, rCat, rCls, rAst, arcSpan } = WHEEL;
  const cx = W / 2, cy = H / 2;
  const arcStart = -arcSpan / 2;

  const classByKey = new Map(g.classes.map((c) => [c.class_key, c]));
  // event bindings grouped per (asset, class)
  const ev = new Map<string, GraphEventBinding[]>();
  for (const b of g.event_bindings) {
    if (!classByKey.has(b.class_key)) continue;
    const k = `${b.asset_id}|${b.class_key}`;
    if (!ev.has(k)) ev.set(k, []);
    ev.get(k)!.push(b);
  }
  const assetIds = new Set(g.assets.map((a) => a.asset_id));

  // categories, riskiest first, then any the vocabulary does not know
  const byCat = new Map<string, GraphClass[]>();
  for (const c of g.classes) {
    if (!byCat.has(c.category)) byCat.set(c.category, []);
    byCat.get(c.category)!.push(c);
  }
  const catKeys = [
    ...CATEGORY_ORDER.filter((k) => byCat.has(k)),
    ...[...byCat.keys()].filter((k) => !CATEGORY_ORDER.includes(k)).sort(),
  ];
  for (const k of catKeys) {
    byCat.get(k)!.sort((a, b) => riskRank(a.risk_tier) - riskRank(b.risk_tier) || a.class_key.localeCompare(b.class_key));
  }
  const pad = 1.3;
  const slot = arcSpan / (g.classes.length + pad * catKeys.length || 1);
  let cursor = arcStart;
  const clsAngle = new Map<string, number>();
  const categories: WheelCategory[] = [];
  for (const k of catKeys) {
    const cls = byCat.get(k)!;
    const start = cursor + (pad * slot) / 2;
    cls.forEach((c, i) => clsAngle.set(c.class_key, start + (i + 0.5) * slot));
    const end = start + cls.length * slot;
    categories.push({ key: k, label: categoryLabel(k), a0: start, a1: end, mid: (start + end) / 2,
      classKeys: cls.map((c) => c.class_key), values: 0, seen: 0 });
    cursor = end + (pad * slot) / 2;
  }

  // per-asset value counts per class
  const assetVals = new Map<string, Map<string, number>>();
  for (const [k, list] of ev) {
    const [aid, ck] = k.split("|");
    if (!assetIds.has(aid)) continue;
    if (!assetVals.has(aid)) assetVals.set(aid, new Map());
    assetVals.get(aid)!.set(ck, list.length);
  }
  const gapsByAsset = new Map<string, GraphGap[]>();
  for (const gp of g.gaps) {
    if (!assetIds.has(gp.asset_id) || !clsAngle.has(gp.concept)) continue;
    if (!gapsByAsset.has(gp.asset_id)) gapsByAsset.set(gp.asset_id, []);
    gapsByAsset.get(gp.asset_id)!.push(gp);
  }

  // asset angles: weighted circular mean of what they can see
  const raw: { id: string; angle: number }[] = [];
  const orphans: string[] = [];
  for (const a of g.assets) {
    const vals = assetVals.get(a.asset_id);
    const gaps = gapsByAsset.get(a.asset_id);
    if (vals && vals.size) {
      raw.push({ id: a.asset_id, angle: circMean([...vals].map(([ck, n]) => ({ angle: clsAngle.get(ck)!, w: n }))) });
    } else if (gaps && gaps.length) {
      raw.push({ id: a.asset_id, angle: circMean(gaps.map((gp) => ({ angle: clsAngle.get(gp.concept)!, w: 1 }))) });
    } else {
      orphans.push(a.asset_id);
    }
  }
  const bottom0 = arcStart + arcSpan, bottom1 = arcStart + 360;
  orphans.forEach((id, i) => raw.push({ id, angle: bottom0 + ((i + 1) * (bottom1 - bottom0)) / (orphans.length + 1) }));
  const minSep = Math.min(WHEEL.minAssetSep, 340 / Math.max(raw.length, 1));
  const astAngle = spread(raw, minSep);

  const adjacency: Record<string, Set<string>> = {};
  const link = (a: string, b: string) => {
    (adjacency[a] ??= new Set()).add(b);
    (adjacency[b] ??= new Set()).add(a);
  };

  // classes
  const classes: WheelClass[] = [];
  for (const cat of categories) {
    for (const ck of cat.classKeys) {
      const cls = classByKey.get(ck)!;
      const angle = clsAngle.get(ck)!;
      const p = polar(cx, cy, rCls, angle);
      const assets: { asset_id: string; n: number }[] = [];
      for (const a of g.assets) {
        const n = assetVals.get(a.asset_id)?.get(ck) ?? 0;
        if (n) assets.push({ asset_id: a.asset_id, n });
      }
      const total = assets.reduce((s, x) => s + x.n, 0);
      cat.values += total;
      if (total) cat.seen += 1;
      const gapAssets = g.gaps.filter((gp) => gp.concept === ck).map((gp) => gp.asset_id);
      classes.push({ key: ck, cls, angle, x: p.x, y: p.y, r: 4.5 + Math.min(total, 12) * 0.35, total, assets, gapAssets });
      link(`C:${ck}`, `K:${cat.key}`);
    }
  }

  // assets + spokes. Horizontal labels crowd near the vertical axis. At the
  // top, the centre-anchored label (within 8° of 12 o'clock) moves out two
  // rows so its flanking start/end-anchored neighbours never touch it; at the
  // bottom, where several unbound sources sit close together, neighbours
  // alternate between two rows.
  const labelRow = new Map<string, number>();
  for (const a of g.assets) if (Math.abs(norm(astAngle[a.asset_id])) < 8) labelRow.set(a.asset_id, 2);
  const crowdedBottom = g.assets.map((a) => a.asset_id).filter((id) => Math.abs(norm(astAngle[id])) > 140)
    .sort((a, b) => norm(astAngle[a]) - norm(astAngle[b]));
  crowdedBottom.forEach((id, i) => labelRow.set(id, i % 2));
  const assets: WheelAsset[] = [];
  const spokes: WheelSpoke[] = [];
  const gapSpokes: WheelGapSpoke[] = [];
  let totalValues = 0;
  for (const a of g.assets) {
    const angle = astAngle[a.asset_id];
    const p = polar(cx, cy, rAst, angle);
    const vals = assetVals.get(a.asset_id) ?? new Map<string, number>();
    const values = [...vals.values()].reduce((s, n) => s + n, 0);
    totalValues += values;
    assets.push({ id: a.asset_id, asset: a, angle, x: p.x, y: p.y, r: 7 + Math.min(values, 40) * 0.12,
      values, classes: vals.size, labelRow: labelRow.get(a.asset_id) ?? 0, orphan: orphans.includes(a.asset_id) });
    for (const [ck, n] of vals) {
      const q = polar(cx, cy, rCls, clsAngle.get(ck)!);
      const id = `E:${a.asset_id}|${ck}`;
      spokes.push({ id, asset_id: a.asset_id, class_key: ck, n, x1: p.x, y1: p.y, x2: q.x, y2: q.y,
        bindings: ev.get(`${a.asset_id}|${ck}`) ?? [] });
      const catKey = classByKey.get(ck)!.category;
      link(id, `A:${a.asset_id}`); link(id, `C:${ck}`); link(`A:${a.asset_id}`, `C:${ck}`);
      link(id, `K:${catKey}`); link(`A:${a.asset_id}`, `K:${catKey}`);
    }
    for (const gp of gapsByAsset.get(a.asset_id) ?? []) {
      const q = polar(cx, cy, rCls, clsAngle.get(gp.concept)!);
      const id = `G:${a.asset_id}|${gp.concept}`;
      gapSpokes.push({ id, asset_id: a.asset_id, class_key: gp.concept, reason: gp.reason, x1: p.x, y1: p.y, x2: q.x, y2: q.y });
      link(id, `A:${a.asset_id}`); link(id, `C:${gp.concept}`); link(`A:${a.asset_id}`, `C:${gp.concept}`);
    }
  }

  // published identity joins between two assets on the ring
  const identityArcs: WheelIdentityArc[] = [];
  for (const l of g.identity_links) {
    if (!(l.from_asset_id in astAngle) || !(l.to_asset_id in astAngle) || l.from_asset_id === l.to_asset_id) continue;
    let a0 = astAngle[l.from_asset_id], a1 = astAngle[l.to_asset_id];
    if (((a1 - a0) % 360 + 360) % 360 > 180) [a0, a1] = [a1, a0];
    const id = `I:${l.link_id}`;
    identityArcs.push({ id, link: l, d: arcPath(cx, cy, rAst + 26, a0, a1) });
    link(id, `A:${l.from_asset_id}`); link(id, `A:${l.to_asset_id}`);
  }

  const adjacencyOut: Record<string, string[]> = {};
  for (const [k, v] of Object.entries(adjacency)) adjacencyOut[k] = [...v];

  return {
    W, H, cx, cy, rHub, rCat, rCls, rAst,
    categories, classes, assets, spokes, gapSpokes, identityArcs, adjacency: adjacencyOut,
    totals: {
      values: totalValues,
      assetsWithSpokes: assets.filter((a) => a.values > 0).length,
      classesSeen: classes.filter((c) => c.total > 0).length,
    },
  };
}

/* ---------- field stars (one hub per canonical field) ---------- */
export type StarLeaf = {
  asset_id: string; primary: GraphFieldBinding; isKnowledge: boolean; hasCaveat: boolean;
  scoped: number; all: GraphFieldBinding[]; angle: number; x: number; y: number; hx: number; hy: number;
  anchor: "start" | "end" | "middle"; lx: number; ly: number;
};
export type Star = { field: string; crosswalk: string | null; isJoinKey: boolean; W: number; H: number; cx: number; cy: number; R: number; leaves: StarLeaf[] };

export function layoutStars(g: OntologyGraph): { stars: Star[]; singles: { field: string; asset_id: string; path: string }[] } {
  const byField = new Map<string, Map<string, GraphFieldBinding[]>>();
  for (const b of g.field_bindings) {
    if (!byField.has(b.canonical_field)) byField.set(b.canonical_field, new Map());
    const m = byField.get(b.canonical_field)!;
    if (!m.has(b.asset_id)) m.set(b.asset_id, []);
    m.get(b.asset_id)!.push(b);
  }
  const order = [...g.canonical_fields.filter((f) => byField.has(f)), ...[...byField.keys()].filter((f) => !g.canonical_fields.includes(f)).sort()];
  const assetOrder = new Map(g.assets.map((a, i) => [a.asset_id, i]));
  const stars: Star[] = [];
  const singles: { field: string; asset_id: string; path: string }[] = [];
  for (const field of order) {
    const perAsset = [...byField.get(field)!].sort((a, b) => (assetOrder.get(a[0]) ?? 999) - (assetOrder.get(b[0]) ?? 999));
    if (perAsset.length < 2) {
      const [aid, list] = perAsset[0];
      singles.push({ field, asset_id: aid, path: list[0].source_path });
      continue;
    }
    const big = perAsset.length > 8;
    const W = 560, H = big ? 390 : 340, R = big ? 128 : 105, cx = 280, cy = H / 2 + 2;
    const leaves: StarLeaf[] = perAsset.map(([aid, list], i) => {
      const general = list.filter((b) => !b.class_key);
      const scoped = list.filter((b) => b.class_key);
      const primary = (general[0] ?? scoped[0]);
      const angle = (i * 360) / perAsset.length;
      const p = polar(cx, cy, R, angle);
      const h = polar(cx, cy, 38, angle);
      const d = norm(angle);
      let anchor: "start" | "end" | "middle", lx: number, ly: number;
      if (Math.abs(d) < 10 || Math.abs(d) > 170) { anchor = "middle"; lx = p.x; ly = p.y + (Math.abs(d) < 10 ? -22 : 14); }
      else if (d > 0) { anchor = "start"; lx = p.x + 9; ly = p.y - 6; }
      else { anchor = "end"; lx = p.x - 9; ly = p.y - 6; }
      return {
        asset_id: aid, primary, all: list,
        isKnowledge: primary.provenance !== "imported_mapping",
        hasCaveat: list.some((b) => !!b.caveat), scoped: scoped.length,
        angle, x: p.x, y: p.y, hx: h.x, hy: h.y, anchor, lx, ly,
      };
    });
    stars.push({ field, crosswalk: g.field_crosswalk[field] ?? null, isJoinKey: g.identity_fields.includes(field), W, H, cx, cy, R, leaves });
  }
  return { stars, singles };
}
