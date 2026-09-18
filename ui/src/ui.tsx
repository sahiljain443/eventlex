// Shared presentational components used across all pages.
import type { ReactNode } from "react";
import { useEffect, useRef, useState } from "react";
import { IconSearch } from "./icons";

/* ---------- formatting helpers ---------- */
export function fmtDateTime(v?: string | number | null): string {
  if (!v) return "—";
  const d = new Date(v);
  return isNaN(d.getTime()) ? "—" : d.toLocaleString(undefined, {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
}

export function fmtTime(v?: string | number | null): string {
  if (!v) return "—";
  const d = new Date(v);
  return isNaN(d.getTime()) ? "—" : d.toLocaleTimeString(undefined, {
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
}

export function relTime(v?: string | number | null): string {
  if (!v) return "—";
  const then = new Date(v).getTime();
  if (isNaN(then)) return "—";
  const diff = Date.now() - then;
  const s = Math.round(diff / 1000);
  if (s < 60) return `${s}s ago`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h}h ago`;
  return `${Math.round(h / 24)}d ago`;
}

/* ---------- Badge ---------- */
export function Badge({ kind, children, dot, lg, title }: { kind: string; children?: ReactNode; dot?: boolean; lg?: boolean; title?: string }) {
  return (
    <span className={`badge ${kind}${lg ? " lg" : ""}`} title={title}>
      {dot && <span className="dot" />}
      {children ?? kind}
    </span>
  );
}

/* ---------- MITRE chip → attack.mitre.org ---------- */
export function MitreChip({ t }: { t: string }) {
  const href = `https://attack.mitre.org/techniques/${t.trim().replace(".", "/")}/`;
  return (
    <a className="chip fd-mitre" href={href} target="_blank" rel="noreferrer" title={`Open ${t} on MITRE ATT&CK`}>
      <span className="ck">ATT&CK</span>{t}
    </a>
  );
}

/* ---------- Confidence meter ---------- */
/** Default palette is threat-confidence (high = red — confident-malicious).
 * Pass `good` when the meter means trustworthiness (ontology proposals):
 * there high = green and low = red. */
export function Confidence({ value, good }: { value: number; good?: boolean }) {
  const v = Number(value) || 0;
  const pct = Math.min(100, Math.max(0, v * 100));
  const tier = v >= 0.8 ? "hi" : v >= 0.5 ? "mid" : "lo";
  const fill = good ? ({ hi: "lo", mid: "mid", lo: "hi" } as const)[tier] : tier;
  return (
    <div className="conf">
      <div className="conf-track"><div className={`conf-fill ${fill}`} style={{ width: `${pct}%` }} /></div>
      <span className="conf-num">{v.toFixed(2)}</span>
    </div>
  );
}

/* ---------- Page header ---------- */
export function PageHeader({ title, subtitle, actions }: { title: string; subtitle?: ReactNode; actions?: ReactNode }) {
  return (
    <div className="page-head">
      <div>
        <h2>{title}</h2>
        {subtitle && <p className="sub">{subtitle}</p>}
      </div>
      {actions && <div className="page-head-actions">{actions}</div>}
    </div>
  );
}

/* ---------- Loading / Empty / Error ---------- */
export function Loading({ label = "Loading…" }: { label?: string }) {
  return <div className="loading-row"><span className="spinner" />{label}</div>;
}

export function EmptyState({ icon, title, children }: { icon?: ReactNode; title: string; children?: ReactNode }) {
  return (
    <div className="empty">
      {icon && <div className="empty-icon">{icon}</div>}
      <h4>{title}</h4>
      {children && <p>{children}</p>}
    </div>
  );
}

export function ErrorBanner({ error }: { error: unknown }) {
  if (!error) return null;
  return <div className="error-banner">{String((error as Error)?.message ?? error)}</div>;
}

/* ---------- Time-range select ---------- */
export const TIME_RANGES = [
  { hours: 24, label: "Last 24 hours" },
  { hours: 72, label: "Last 3 days" },
  { hours: 168, label: "Last 7 days" },
  { hours: 336, label: "Last 14 days" },
  { hours: 720, label: "Last 30 days" },
];

/** Sentinel for "no time window" — pages that opt in omit `hours` from the
 *  request when the value is 0 (the API treats a missing `hours` as all time). */
export const ALL_TIME_HOURS = 0;

export function TimeRangeSelect({ value, onChange, allowAllTime }: {
  value: number; onChange: (hours: number) => void; allowAllTime?: boolean;
}) {
  const ranges = allowAllTime ? [...TIME_RANGES, { hours: ALL_TIME_HOURS, label: "All time" }] : TIME_RANGES;
  return (
    <select
      className="time-range"
      value={value}
      onChange={(e) => onChange(Number(e.target.value))}
      title={allowAllTime ? "Only show records within this window (All time = no window)" : "Only show records within this window"}
    >
      {ranges.map((r) => (
        <option key={r.hours} value={r.hours}>{r.label}</option>
      ))}
    </select>
  );
}

/* ---------- Search box ---------- */
export function SearchBox({ value, onChange, placeholder }: { value: string; onChange: (v: string) => void; placeholder?: string }) {
  return (
    <span className="search">
      <IconSearch />
      <input value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder ?? "Search…"} />
    </span>
  );
}

/* ---------- Column-header filter ---------- */
export type FilterOption = { value: string; label: string; count: number };

/** Excel-style column-header filter: the header itself is clickable and opens a
 * dropdown of the column's distinct values (with counts). Single-select; picking
 * the active value again — or "All" — clears it. */
export function FilterHeader({
  label,
  options,
  value,
  onChange,
}: {
  label: string;
  options: FilterOption[];
  value: string;
  onChange: (v: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLTableCellElement>(null);

  // Close on outside click / Escape.
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const active = value !== "";
  return (
    <th ref={ref} className={`th-filter ${active ? "is-filtered" : ""}`}>
      <button className="th-filter-btn" onClick={() => setOpen((o) => !o)}>
        {label}
        <span className="th-caret">{active ? "◈" : "▾"}</span>
      </button>
      {open && (
        <div className="th-menu">
          <button
            className={`th-menu-item ${!active ? "on" : ""}`}
            onClick={() => { onChange(""); setOpen(false); }}
          >
            All
          </button>
          {options.map((o) => (
            <button
              key={o.value}
              className={`th-menu-item ${value === o.value ? "on" : ""}`}
              onClick={() => { onChange(value === o.value ? "" : o.value); setOpen(false); }}
            >
              <span>{o.label}</span>
              <span className="th-menu-count">{o.count}</span>
            </button>
          ))}
        </div>
      )}
    </th>
  );
}

/** Distinct values of a column with row counts, most frequent first. */
export function countBy(rows: any[], get: (r: any) => string | null | undefined, labelFor?: (v: string) => string): FilterOption[] {
  const seen = new Map<string, number>();
  for (const r of rows) {
    const v = get(r);
    if (v) seen.set(v, (seen.get(v) ?? 0) + 1);
  }
  return [...seen.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([value, count]) => ({ value, label: labelFor ? labelFor(value) : value, count }));
}

/* ---------- Stat card ---------- */
export function Stat({
  label, value, meta, tone, icon,
}: { label: ReactNode; value: ReactNode; meta?: ReactNode; tone?: "danger" | "warn" | "success" | "info"; icon?: ReactNode }) {
  return (
    <div className={`stat${tone ? ` is-${tone}` : ""}`}>
      {icon && <span className="stat-icon">{icon}</span>}
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
      {meta && <div className="stat-meta">{meta}</div>}
    </div>
  );
}
