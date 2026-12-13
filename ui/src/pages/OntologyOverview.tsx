/**
 * Ontology landing page (/) — the hub-and-spoke map.
 *
 * The canonical model is the hub; behaviour categories ring it as arcs; every
 * event class is a node on the next ring with its own branch; every telemetry
 * source sits on the outer ring with a straight spoke to each behaviour it can
 * see. Published bindings only (GET /ontology/graph) — this is what downstream
 * consumers can lean on today. Everything still in flight (the review docket,
 * catalogs, knowledge sources, admin controls) lives on the sub-page
 * /review.
 *
 * Interaction: hover a source, behaviour or category to isolate its spokes;
 * click a behaviour or category to pin; click a source to open its asset page.
 * Identity is never colour-alone: realm and risk are always paired with a
 * label, and the tooltip restates both.
 */
import { useMemo, useState } from "react";
import type { CSSProperties, ReactNode } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api";
import { EmptyState, ErrorBanner, Loading, PageHeader, Stat } from "../ui";
import { IconEye, IconGlobe, IconRules, IconServer, IconTarget } from "../icons";
import {
  layoutStars, layoutWheel, norm, num, polar, radialText, realmColor, riskColor,
  shortAsset, shortClass,
} from "../ontologywheel";
import type { OntologyGraph, Star, WheelLayout } from "../ontologywheel";

type Summary = { lanes: Record<string, number>; awaiting_review: number };
type Tip = { text: string; x: number; y: number };

const fmtConf = (v: number | string | null | undefined) => {
  const n = num(v);
  return n == null ? "" : ` · ${n.toFixed(2)}`;
};

/** First crosswalk name on a class, generically labelled by its key
 * (e.g. "vendor-catalog: Suspicious Login") rather than naming a platform. */
function firstCrosswalk(
  cls: { crosswalks?: Record<string, string> | null; external_refs?: { crosswalks?: Record<string, string> } | null } | null | undefined,
): string | null {
  const map = cls?.crosswalks ?? cls?.external_refs?.crosswalks;
  const entries = map ? Object.entries(map) : [];
  if (entries.length === 0) return null;
  const [label, name] = entries[0];
  return `${label}: ${name}`;
}

/* ---------- small chips (colour + label, never colour alone) ---------- */
function Chip({ color, hollow, children }: { color?: string; hollow?: boolean; children: ReactNode }) {
  const style = { "--c": color ?? "var(--muted)" } as CSSProperties;
  return <span className={`onto-chip${hollow ? " hollow" : ""}`} style={style}><i />{children}</span>;
}

/* ---------- the wheel ---------- */
function Wheel({ g, L }: { g: OntologyGraph; L: WheelLayout }) {
  const navigate = useNavigate();
  const [hover, setHover] = useState<string | null>(null);
  const [pinned, setPinned] = useState<string | null>(null);
  const [tip, setTip] = useState<Tip | null>(null);
  const focus = hover ?? pinned;
  const lit = useMemo(() => {
    if (!focus) return null;
    return new Set([focus, ...(L.adjacency[focus] ?? [])]);
  }, [focus, L]);
  const cls = (id: string, base: string) => `${base} ow-g${lit ? (lit.has(id) ? " on" : "") : ""}`;

  const enter = (id: string, text: string, x: number, y: number) => () => { setHover(id); setTip({ text, x, y }); };
  const leave = () => { setHover(null); setTip(null); };
  const togglePin = (id: string) => (e: React.MouseEvent) => { e.stopPropagation(); setPinned((p) => (p === id ? null : id)); };

  const assetById = useMemo(() => new Map(g.assets.map((a) => [a.asset_id, a])), [g]);
  const classById = useMemo(() => new Map(L.classes.map((c) => [c.key, c])), [L]);

  const assetTip = (a: WheelLayout["assets"][number]) => {
    const meta = a.asset;
    const lines = [a.id, meta.selector ? `selector: ${meta.selector}` : "", `realm: ${meta.identity_realm ?? "not set"}`];
    if (a.values) {
      const top = L.spokes.filter((s) => s.asset_id === a.id).sort((x, y) => y.n - x.n).slice(0, 6)
        .map((s) => `${shortClass(s.class_key)} (${s.n})`).join(", ");
      lines.push(`${a.values} raw values → ${a.classes} behaviours; most: ${top}`);
    } else {
      lines.push(L.gapSpokes.some((s) => s.asset_id === a.id) ? "no event bindings yet — stated gap drawn dashed" : "no event bindings yet");
    }
    if (meta.registry_status === "disabled") lines.push("DISABLED in the registry");
    if (meta.open_proposals) lines.push(`${meta.open_proposals} proposal${meta.open_proposals === 1 ? "" : "s"} awaiting review`);
    lines.push("click to open the asset");
    return lines.filter(Boolean).join("\n");
  };
  const classTip = (c: WheelLayout["classes"][number]) => {
    const xwalk = firstCrosswalk(c.cls);
    const head = c.key + (c.cls.risk_tier ? `  [risk ${c.cls.risk_tier}]` : "  [seeded, no tier]") + (xwalk ? `  crosswalk: ${xwalk}` : "");
    const seen = c.assets.length ? `seen on: ${c.assets.map((x) => `${shortAsset(x.asset_id)} (${x.n})`).join(", ")}` : "not observed on any source yet";
    const gaps = c.gapAssets.length ? `stated gap on: ${c.gapAssets.map((x) => shortAsset(x ?? "no registered scope")).join(", ")}` : "";
    return [head, c.cls.description, seen, gaps].filter(Boolean).join("\n");
  };
  const spokeTip = (s: WheelLayout["spokes"][number]) => {
    const vals = s.bindings.slice(0, 8).map((b) => `"${b.discriminator_value}"${fmtConf(b.confidence)}${b.caveat ? " ⚠" : ""}`).join(", ");
    const more = s.bindings.length > 8 ? `, … +${s.bindings.length - 8}` : "";
    const cav = s.bindings.find((b) => b.caveat)?.caveat;
    return `${s.asset_id} → ${s.class_key}\n${s.bindings[0]?.discriminator_field ?? "?"} IN (${vals}${more})${cav ? `\nCAVEAT: ${cav}` : ""}`;
  };

  const { cx, cy, rHub, rCat, rCls, rAst, W, H } = L;
  const tipStyle: CSSProperties | undefined = tip ? {
    left: `${Math.min(Math.max((tip.x / W) * 100, 14), 86)}%`,
    top: `${(tip.y / H) * 100}%`,
    transform: tip.y > H * 0.72 ? "translate(-50%, calc(-100% - 14px))" : "translate(-50%, 14px)",
  } : undefined;

  return (
    <div className="ow-wrap">
      <svg className={`onto-wheel${lit ? " focus" : ""}`} viewBox={`0 0 ${W} ${H}`} role="img"
           aria-label="Ontology hub-and-spoke map" onClick={() => setPinned(null)}>
        {[rCat, rCls, rAst].map((r) => <circle key={r} className="ow-ring" cx={cx} cy={cy} r={r} />)}

        {/* source → behaviour spokes */}
        {L.spokes.map((s) => (
          <line key={s.id} className={cls(s.id, "ow-spoke")} x1={s.x1} y1={s.y1} x2={s.x2} y2={s.y2}
                style={{ stroke: realmColor(assetById.get(s.asset_id)?.identity_realm), strokeWidth: Math.min(0.9 + 0.32 * s.n, 3.6) }}
                onPointerEnter={enter(s.id, spokeTip(s), (s.x1 + s.x2) / 2, (s.y1 + s.y2) / 2)} onPointerLeave={leave} />
        ))}
        {L.gapSpokes.map((s) => (
          <line key={s.id} className={cls(s.id, "ow-spoke gap")} x1={s.x1} y1={s.y1} x2={s.x2} y2={s.y2}
                onPointerEnter={enter(s.id, `STATED GAP — ${s.asset_id} should carry ${s.class_key} but cannot yet\n${s.reason}`, (s.x1 + s.x2) / 2, (s.y1 + s.y2) / 2)}
                onPointerLeave={leave} />
        ))}
        {L.identityArcs.map((a) => {
          const l = a.link;
          const text = `IDENTITY JOIN — ${l.from_asset_id}.${l.from_canonical_field} ≡ ${l.to_asset_id}.${l.to_canonical_field}\n${l.provenance}${fmtConf(l.confidence)}`;
          const mid = polar(cx, cy, rAst + 26, (norm(L.assets.find((x) => x.id === l.from_asset_id)?.angle ?? 0) + norm(L.assets.find((x) => x.id === l.to_asset_id)?.angle ?? 0)) / 2);
          return <path key={a.id} className={cls(a.id, "ow-ident")} d={a.d} onPointerEnter={enter(a.id, text, mid.x, mid.y)} onPointerLeave={leave} />;
        })}

        {/* category arcs, labels, hub branches */}
        {L.categories.map((k) => {
          const id = `K:${k.key}`;
          const t = radialText(cx, cy, rCat - 12, k.mid, true);
          const h0 = polar(cx, cy, rHub + 2, k.mid), h1 = polar(cx, cy, rCat - 6, k.mid);
          const text = `${k.label} — ${k.classKeys.length} behaviours · ${k.seen} seen · ${k.values} bound values`;
          const mid = polar(cx, cy, rCat, k.mid);
          return (
            <g key={id}>
              <line className={cls(id, "ow-branch hub")} x1={h0.x} y1={h0.y} x2={h1.x} y2={h1.y} />
              <path className={cls(id, "ow-catarc")} d={`M${polar(cx, cy, rCat, k.a0).x},${polar(cx, cy, rCat, k.a0).y} A${rCat},${rCat} 0 0 1 ${polar(cx, cy, rCat, k.a1).x},${polar(cx, cy, rCat, k.a1).y}`}
                    onPointerEnter={enter(id, text, mid.x, mid.y)} onPointerLeave={leave} onClick={togglePin(id)} />
              <text className={cls(id, "ow-catlbl")} x={t.x} y={t.y} dy="0.35em" textAnchor={t.anchor}
                    transform={`rotate(${t.rotate.toFixed(1)} ${t.x.toFixed(1)} ${t.y.toFixed(1)})`}
                    onPointerEnter={enter(id, text, mid.x, mid.y)} onPointerLeave={leave} onClick={togglePin(id)}>{k.label}</text>
            </g>
          );
        })}

        {/* behaviour branches, nodes, labels */}
        {L.classes.map((c) => {
          const id = `C:${c.key}`;
          const b0 = polar(cx, cy, rCat + 6, c.angle);
          const t = radialText(cx, cy, rCls - c.r - 6, c.angle, true);
          const unb = c.total === 0 ? " unbound" : "";
          const text = classTip(c);
          return (
            <g key={id}>
              <line className={cls(id, `ow-branch${unb}`)} x1={b0.x} y1={b0.y} x2={c.x} y2={c.y} />
              <circle className={cls(id, `ow-cls${unb}`)} cx={c.x} cy={c.y} r={c.r}
                      style={{ fill: c.total ? riskColor(c.cls.risk_tier) : undefined, stroke: riskColor(c.cls.risk_tier) }}
                      onPointerEnter={enter(id, text, c.x, c.y)} onPointerLeave={leave} onClick={togglePin(id)} />
              <text className={cls(id, `ow-clslbl${unb}`)} x={t.x} y={t.y} dy="0.35em" textAnchor={t.anchor}
                    transform={`rotate(${t.rotate.toFixed(1)} ${t.x.toFixed(1)} ${t.y.toFixed(1)})`}
                    onPointerEnter={enter(id, text, c.x, c.y)} onPointerLeave={leave} onClick={togglePin(id)}>{shortClass(c.key)}</text>
            </g>
          );
        })}

        {/* sources */}
        {L.assets.map((a) => {
          const id = `A:${a.id}`;
          const d = norm(a.angle);
          const lp = polar(cx, cy, rAst + a.r + 10 + 24 * a.labelRow, a.angle);
          let anchor: "start" | "end" | "middle" = d > 0 ? "start" : "end";
          let ly = lp.y;
          if (Math.abs(d) < 8) { anchor = "middle"; ly -= 14; }
          else if (Math.abs(d) > 168) { anchor = "middle"; ly += 8; }
          const text = assetTip(a);
          const sub = a.values ? `${a.values} values · ${a.classes} behaviours` : (L.gapSpokes.some((s) => s.asset_id === a.id) ? "gap noted" : "nothing bound yet");
          const review = a.asset.open_proposals ? ` · ${a.asset.open_proposals} to review` : "";
          const faded = a.values === 0 || a.asset.registry_status === "disabled";
          const open = (e: React.MouseEvent) => { e.stopPropagation(); navigate(`/assets/${encodeURIComponent(a.id)}`); };
          return (
            <g key={id}>
              <circle className={cls(id, `ow-ast${faded ? " unbound" : ""}`)} cx={a.x} cy={a.y} r={a.r}
                      style={{ fill: realmColor(a.asset.identity_realm) }}
                      onPointerEnter={enter(id, text, a.x, a.y)} onPointerLeave={leave} onClick={open} />
              <text className={cls(id, `ow-astlbl${faded ? " unbound" : ""}`)} x={lp.x} y={ly} textAnchor={anchor}
                    onPointerEnter={enter(id, text, a.x, a.y)} onPointerLeave={leave} onClick={open}>
                <tspan x={lp.x}>{shortAsset(a.id)}</tspan>
                <tspan x={lp.x} dy="13" className="sub">{sub}{review}</tspan>
              </text>
            </g>
          );
        })}

        {/* hub */}
        <circle className="ow-hub" cx={cx} cy={cy} r={rHub} />
        <text className="ow-hublbl" x={cx} y={cy - 4} textAnchor="middle">canonical</text>
        <text className="ow-hublbl" x={cx} y={cy + 9} textAnchor="middle">model</text>
        {L.assets.some((a) => a.orphan) && (
          <text className="ow-caption" x={polar(cx, cy, rAst + 96, 180).x} y={polar(cx, cy, rAst + 96, 180).y} textAnchor="middle">
            ingested, no behaviour bindings yet
          </text>
        )}
      </svg>
      {tip && <div className="ow-tip" style={tipStyle}>{tip.text}</div>}
    </div>
  );
}

/* ---------- one hub per canonical field ---------- */
function FieldStar({ s, realms }: { s: Star; realms: Map<string, string | null> }) {
  const two = s.field.length > 11 && s.field.includes("_");
  const [head, tail] = two ? [s.field.slice(0, s.field.lastIndexOf("_") + 1), s.field.slice(s.field.lastIndexOf("_") + 1)] : [s.field, ""];
  return (
    <div className="onto-star">
      <div className="onto-star-t">
        <code>{s.field}</code>
        {s.isJoinKey && <Chip hollow>join key</Chip>}
        <span className="t-muted text-sm">· {s.leaves.length} sources</span>
      </div>
      <svg viewBox={`0 0 ${s.W} ${s.H}`} role="img" aria-label={`${s.field} across sources`}>
        <circle className="ow-ring" cx={s.cx} cy={s.cy} r={s.R} />
        {s.leaves.map((lf) => {
          const asset = shortAsset(lf.asset_id);
          let path = lf.primary.source_path;
          if (path.length > 26) path = "…" + path.slice(-25);
          const title = [
            `${lf.asset_id} · ${s.field}`,
            ...lf.all.map((b) => `${b.source_path}${fmtConf(b.confidence)}${b.class_key ? `  [only for ${b.class_key}]` : ""}\n   via ${b.provenance}${b.caveat ? `\n   CAVEAT: ${b.caveat}` : ""}`),
          ].join("\n");
          const color = realmColor(realms.get(lf.asset_id));
          return (
            <g key={lf.asset_id} className="ow-leaf-g">
              <line className="ow-branch" x1={lf.hx} y1={lf.hy} x2={lf.x} y2={lf.y} />
              <circle className={`ow-leaf${lf.isKnowledge ? " know" : ""}`} cx={lf.x} cy={lf.y} r={5}
                      style={{ "--c": lf.primary.provenance === "analyst" ? "var(--scope)" : color } as CSSProperties}>
                <title>{title}</title>
              </circle>
              <text className="ow-leaflbl" x={lf.lx} y={lf.ly} textAnchor={lf.anchor}>
                <title>{title}</title>
                <tspan className="asset">{asset.length > 20 ? asset.slice(0, 19) + "…" : asset}</tspan>
                {lf.hasCaveat && <tspan className="warn"> ⚠</tspan>}
                <tspan x={lf.lx} dy="13" className="path">{path}</tspan>
                {lf.scoped > 0 && <tspan x={lf.lx} dy="12" className="scoped">+{lf.scoped} class-scoped</tspan>}
              </text>
            </g>
          );
        })}
        <circle className="ow-hub" cx={s.cx} cy={s.cy} r={36} />
        {two ? (
          <>
            <text className="ow-hublbl" x={s.cx} y={s.cy - 2} textAnchor="middle">{head}</text>
            <text className="ow-hublbl" x={s.cx} y={s.cy + 10} textAnchor="middle">{tail}</text>
          </>
        ) : (
          <text className="ow-hublbl" x={s.cx} y={s.cy + 4} textAnchor="middle">{s.field}</text>
        )}
        <text className="ow-crosswalk" x={s.cx} y={s.cy + 54} textAnchor="middle">{s.crosswalk ? `crosswalk: ${s.crosswalk}` : "no crosswalk"}</text>
      </svg>
    </div>
  );
}

/* ---------- page ---------- */
export default function OntologyOverview() {
  const graph = useQuery<OntologyGraph>({ queryKey: ["ontology-graph"], queryFn: () => api("/ontology/graph") });
  const summary = useQuery<Summary>({ queryKey: ["ontology-proposals-summary"], queryFn: () => api("/ontology/proposals/summary") });

  const L = useMemo(() => (graph.data ? layoutWheel(graph.data) : null), [graph.data]);
  const stars = useMemo(() => (graph.data ? layoutStars(graph.data) : null), [graph.data]);
  const realms = useMemo(
    () => new Map((graph.data?.assets ?? []).map((a) => [a.asset_id, a.identity_realm])),
    [graph.data],
  );

  const g = graph.data;
  const awaiting = summary.data?.awaiting_review ?? 0;
  const eventCount = g?.event_bindings.length ?? 0;
  const fieldCount = g?.field_bindings.length ?? 0;
  const critHigh = g ? g.classes.filter((c) => c.risk_tier === "critical" || c.risk_tier === "high") : [];
  const critHighSeen = L ? L.classes.filter((c) => c.total > 0 && (c.cls.risk_tier === "critical" || c.cls.risk_tier === "high")).length : 0;

  return (
    <div>
      <PageHeader
        title="Ontology"
        subtitle="What eventlex can name in each source, drawn as hub and spoke: the canonical model at the centre, behaviours around it, and every telemetry source on the outer ring with a spoke to each behaviour it can see. Published knowledge only — this is what downstream consumers lean on."
        actions={<Link className="ghost" to="/review">Review &amp; configuration →</Link>}
      />
      {graph.error != null && <ErrorBanner error={graph.error} />}

      <div className="stat-grid">
        <Stat label="Sources with visibility" value={L ? `${L.totals.assetsWithSpokes}` : "…"}
              meta={g ? `of ${g.assets.length} registered sources` : undefined} icon={<IconServer />} />
        <Stat label="Behaviours seen" value={L ? `${L.totals.classesSeen}` : "…"}
              meta={g ? `of ${g.classes.length} defined · ${critHighSeen} of ${critHigh.length} critical/high` : undefined} icon={<IconRules />} />
        <Stat label="Published bindings" value={g ? eventCount + fieldCount : "…"}
              meta={g ? `${eventCount} event · ${fieldCount} field${g.release_id != null ? ` · release #${g.release_id}` : ""}` : undefined} icon={<IconTarget />} />
        <Stat label="Awaiting review" value={summary.isLoading ? "…" : awaiting}
              tone={awaiting > 0 ? "warn" : "success"}
              meta={<Link to="/review">open the review docket →</Link>} icon={<IconEye />} />
      </div>

      <div className="card flush" style={{ marginBottom: 16 }}>
        <div className="card-section-head">
          <span>Hub and spoke — what each source can see</span>
          <span className="t-muted text-sm">hover to isolate · click a behaviour to pin · click a source to open it</span>
        </div>
        <div className="onto-legend">
          <span className="onto-legend-t">Sources</span>
          <Chip color="var(--onto-ext)">external · customer identities</Chip>
          <Chip color="var(--onto-int)">internal · workforce</Chip>
          <Chip hollow>realm not set</Chip>
          <span className="t-muted text-sm">spoke width = raw values bound · faded = ingested, nothing bound</span>
          <span className="onto-legend-sep" />
          <span className="onto-legend-t">Behaviours</span>
          <Chip color="var(--onto-risk-critical)">critical</Chip>
          <Chip color="var(--onto-risk-high)">high</Chip>
          <Chip color="var(--onto-risk-medium)">medium</Chip>
          <Chip color="var(--onto-risk-low)">low</Chip>
          <Chip hollow>seeded, no tier</Chip>
          <span className="t-muted text-sm">hollow node = defined, seen nowhere · dashed spoke = stated gap · dashed outer arc = identity join</span>
        </div>
        {graph.isLoading && <div style={{ padding: 20 }}><Loading label="Loading the ontology map…" /></div>}
        {g && L && g.assets.length === 0 && (
          <EmptyState icon={<IconGlobe />} title="No registered sources yet">
            Seed the registry from the <Link to="/review">review page</Link> to draw the map.
          </EmptyState>
        )}
        {g && L && g.assets.length > 0 && <Wheel g={g} L={L} />}
      </div>

      <div className="card flush">
        <div className="card-section-head">
          <span>Each canonical field as a hub — the same concept under every source's name</span>
          <span className="t-muted text-sm">filled dot = live-probed or imported knowledge, hollow = mapping YAML, cyan = analyst-authored · ⚠ = read caveat · crosswalk = an external catalog's name for the same field</span>
        </div>
        {stars && stars.stars.length === 0 && (
          <EmptyState icon={<IconGlobe />} title="No published field bindings yet">
            Field bindings publish from the <Link to="/review">review page</Link>.
          </EmptyState>
        )}
        {stars && stars.stars.length > 0 && (
          <>
            <div className="onto-stars">{stars.stars.map((s) => <FieldStar key={s.field} s={s} realms={realms} />)}</div>
            {stars.singles.length > 0 && (
              <p className="t-muted text-sm" style={{ padding: "0 16px 14px", margin: 0 }}>
                Single-source fields (no star): {stars.singles.map((x) => `${x.field} ← ${shortAsset(x.asset_id)}: ${x.path}`).join("; ")}
              </p>
            )}
          </>
        )}
      </div>
    </div>
  );
}
