/**
 * Ontology · Review & Config — the working side of what eventlex knows about
 * its data sources (/review, a sub-page of the Ontology map at / under the
 * top nav).
 *
 * Triage-first layout: a stat strip for orientation, then the review docket
 * (the analyst's actionable queue — full rationale text, verdict actions
 * always on-screen), then the telemetry-asset and event-class catalogs as
 * bounded, searchable instruments. The catalogs sort signal-first so the
 * handful of assets with bindings or open reviews float above the long tail
 * of zero-signal discovered rows.
 *
 * The docket is organised by REVIEW LANE, one tab per kind of decision, so
 * new concepts and conflicts are never buried under a "failed validation"
 * label, and drift / outcome flags get their own verbs: Keep mapping / Retire
 * mapping (never Approve, which would bless a possibly broken binding at
 * high confidence).
 */
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { useCan } from "../auth";
import {
  Badge, Confidence, EmptyState, ErrorBanner, FilterHeader, Loading, PageHeader,
  SearchBox, Stat, countBy, fmtDateTime, relTime,
} from "../ui";
import { IconCheck, IconEye, IconRules, IconServer, IconTarget } from "../icons";

type Asset = {
  asset_id: string;
  source: string;
  scope: string;
  registry_status: string;
  identity_realm: string | null;
  sensitivity: string;
  selector: string | null;
  family_key: string | null;
  tags: string[] | null;
  profile_requested_at: string | null;
  last_verified_at: string | null;
  updated_at: string;
  event_bindings: number;
  field_bindings: number;
  open_proposals: number;
  profile_priority: number | null;
  reverify_suspect_until: string | null;
  no_discriminator: boolean | null;
  feed_low_volume: boolean | null;
};

type EventClass = {
  class_key: string;
  category: string;
  ocsf_class_uid: number | null;
  description: string;
  analyst_terms: string[];
  published_bindings: number;
  risk_tier: string | null;
  external_refs: {
    crosswalks?: Record<string, string>;
    citations?: string[];
    note?: string;
  } | null;
};

type KnowledgeSource = {
  source_key: string;
  kind: string;
  locator: string;
  title: string;
  purpose: string;
  status: string;
  revision: string | null;
  fetched_at: string | null;
  last_imported_at: string | null;
  facts: Record<string, unknown> | null;
  notes: string | null;
  event_bindings: number;
  field_bindings: number;
  event_classes: number;
};

type Knowledge = {
  sources: KnowledgeSource[];
  asset_gaps: { asset_id: string; concept: string; reason: string }[];
  unregistered_source_gaps: { concept: string; reason: string }[];
  classes_without_bindings: { class_key: string; category: string; risk_tier: string | null; description: string }[];
  last_import: {
    run_id: string; status: string; started_at: string; finished_at: string | null;
    assets_touched: number; proposals_created: number; error: string | null;
  } | null;
};

type Application = {
  app_id: string;
  name: string;
  parent_app_id: string | null;
  is_subsection: boolean;
  category: string | null;
  audiences: string[] | null;
  lifecycle: string | null;
  owner: string | null;
  services: number;
  services_logging: number;
  owning_channels: number;
};

type AppService = {
  service_id: string; name: string; repo: string | null; repo_url: string | null;
  group_name: string | null; tier: string | null; owner: string | null;
  contacts: { chat?: string; tracker?: string; slack?: string; jira?: string; department?: string } | null;
  lifecycle: string | null; compliance: string[] | null;
  source_patterns: string[] | null;
  live_source: { source_pattern?: string; events_24h?: number } | null;
};

type Proposal = {
  proposal_id: string;
  proposal_type: string;
  asset_id: string | null;
  target_table: string | null;
  target_id: string | null;
  payload: Record<string, any>;
  rationale: string;
  confidence: number | null;
  risk_tier: string;
  validation_result: Record<string, any> | null;
  status: string;
  review_lane: string | null;
  created_at: string;
};

type Summary = { lanes: Record<string, number>; awaiting_review: number };

type JobHealth = {
  run_type: string; label: string; schedule: string; produces: string;
  state: "ok" | "running" | "failed" | "overdue" | "never";
  last_started_at: string | null; last_finished_at: string | null;
  assets_touched: number; proposals_created: number; error: string | null; triggered_by: string | null;
};

type ScopeRow = { source: string };

const JOB_STATE_BADGE: Record<string, string> = {
  ok: "success", running: "running", failed: "failed", overdue: "needs_review", never: "neutral",
};
const JOB_STATE_TEXT: Record<string, string> = {
  ok: "on schedule", running: "running now", failed: "last run failed", overdue: "overdue", never: "never run",
};

/** One line per scheduled job: is the machine doing its work? Replaces a
 * manual "Run census" button — the schedule owns these; an admin's real
 * question is whether they ran, not whether to press something. */
function AutomationStrip({ jobs, loading }: { jobs: JobHealth[] | undefined; loading: boolean }) {
  if (loading) return <div className="onto-jobs t-muted text-sm">Checking scheduled jobs…</div>;
  if (!jobs) return null;
  const produced = (j: JobHealth) => {
    if (j.run_type === "census") return `${j.assets_touched} sources inventoried`;
    if (j.run_type === "profile") return `${j.assets_touched} source${j.assets_touched === 1 ? "" : "s"} profiled, ${j.proposals_created} proposal${j.proposals_created === 1 ? "" : "s"}`;
    if (j.run_type === "reverify") return `${j.assets_touched} source${j.assets_touched === 1 ? "" : "s"} checked, ${j.proposals_created} flag${j.proposals_created === 1 ? "" : "s"} raised`;
    return `${j.assets_touched} mapping${j.assets_touched === 1 ? "" : "s"} scored, ${j.proposals_created} flag${j.proposals_created === 1 ? "" : "s"}`;
  };
  return (
    <div className="onto-jobs" title="These jobs run on their own. Nothing here needs to be started by hand.">
      <span className="onto-jobs-k">Automation</span>
      {jobs.map((j) => (
        <span key={j.run_type} className={`onto-job ${j.state}`} title={`${j.label}: ${j.schedule}${j.error ? ` — last error: ${j.error}` : ""}`}>
          <Badge kind={JOB_STATE_BADGE[j.state] ?? "neutral"} dot>{j.label}</Badge>
          <span className="onto-job-meta">
            {j.state === "never"
              ? "never run"
              : <>{JOB_STATE_TEXT[j.state]} · last {relTime(j.last_finished_at ?? j.last_started_at)} · {produced(j)}</>}
          </span>
        </span>
      ))}
    </div>
  );
}

type Verdict = "approve" | "reject" | "keep" | "retire";

/* What the verdict endpoint returns. `closed` = proposals the server closed
   without touching published truth because the world had moved on (binding
   already retired, class already exists); an `applied` entry may carry a
   message too (approving a duplicate confirms the published mapping). */
type VerdictEntry = { proposal_id: string; type?: string; reason?: string; message?: string };
type VerdictResult = {
  verdict: Verdict; applied: VerdictEntry[]; closed?: VerdictEntry[];
  skipped: VerdictEntry[]; release_id: number | null;
};

/** "409 {"detail":"…"}" → "…": the analyst needs the sentence, not the transport. */
function verdictErrorText(err: unknown): string {
  const raw = String((err as Error)?.message ?? err);
  const m = raw.match(/^\d{3}\s+([\s\S]*)$/);
  const body = m ? m[1] : raw;
  try {
    const j = JSON.parse(body);
    if (j && typeof j.detail === "string") return j.detail;
  } catch { /* plain text already */ }
  return body;
}

const STATUS_BADGE: Record<string, string> = {
  curated: "success",
  registered: "info",
  catalogued: "neutral",
  discovered: "neutral",
  disabled: "disabled",
};

/** One tab per kind of decision. `human` lanes count toward "Awaiting review". */
const LANES: { key: string; label: string; human: boolean; warn?: boolean }[] = [
  { key: "mapping", label: "Mappings", human: true },
  { key: "concept", label: "New concepts", human: true },
  { key: "conflict", label: "Conflicts", human: true },
  { key: "drift", label: "Drift", human: true, warn: true },
  { key: "outcome", label: "Outcome", human: true, warn: true },
  { key: "auto_published", label: "Auto-published", human: false },
  { key: "failed_checks", label: "Failed checks", human: false },
];

/* Lane hints are written for a junior analyst: what the rows are, what the
   two buttons do, and the one question to ask. */
const LANE_HINT: Record<string, string> = {
  mapping:
    "Each row says: \"in this data source, this raw value (or field) means this concept.\" We saw it in real events. Approve makes the mapping official so consumers can rely on it; Reject closes it. Ask: does the raw value really mean what the category says?",
  concept:
    "Each row proposes a new category of event that our catalog does not have yet. Approve creates the category (the raw event types get attached to it on later scans); Reject drops the idea. Ask: is this a kind of event a hunter would ever search for, and is it not already covered? If two rows describe the same thing, approve one and reject the other.",
  conflict:
    "Each row disagrees with a mapping that is already official. The two versions are shown side by side. Reject keeps what we have. Approve does not replace it on its own: retire the official mapping first (on the asset page), then approve. Ask: which path or category matches the real events?",
  drift:
    "Each row is a mapping that has stopped matching the data the way it used to, on two nightly checks in a row, compared against the same weekday in earlier weeks. Keep mapping means \"this is expected, leave it\" and does not change its trust score. Retire mapping removes it; rules that use it will show a warning until they are recompiled.",
  outcome:
    "Each row is a mapping that consumers have used for two weeks without ever matching an event. Keep mapping if the behaviour is genuinely rare right now. Retire mapping if the mapping points at data that can never match.",
  auto_published:
    "These mappings are already in use. They were published automatically because every automatic check passed with high confidence. Nothing is required here; review them when you can. Approve confirms a human agrees; Reject removes the mapping.",
  failed_checks:
    "These proposals failed a real data check: the value or field was not found in sampled events, or a live search returned nothing. They were not published. Approve overrides the check and publishes anyway; Reject discards.",
};

/* Jargon that stays on screen gets a hover explanation. */
const TIP = {
  tier: "Who decides: \"analyst gated\" means a person must approve this; \"auto publishable\" means it could go live without one.",
  via: "The field in the raw event whose value tells us which kind of event this is.",
  matches: "How many different raw event-type values in this source would fall under the new category.",
  conf: "How sure the discovery model is, from 0 to 1. Below 0.85 always needs a person.",
  coverage: "How often the field is present in the sampled events.",
  format: "The shape of the values (for example ISO country codes vs full country names). Rules must compare against the right shape.",
  target: "The official mapping this row is about.",
  eventClass: "A category of event in our catalog, such as authentication.logon_failure.",
} as const;

type Plain = {
  found: string; why: string; hunting_value: "yes" | "maybe" | "no"; hunting_reason: string;
  suggested: "approve" | "reject" | "review" | "keep" | "retire"; suggested_reason: string;
};

const HUNT_BADGE: Record<string, string> = { yes: "success", maybe: "needs_review", no: "rejected" };
const SUGGEST_BADGE: Record<string, string> = { approve: "success", keep: "success", reject: "rejected", retire: "rejected", review: "needs_review" };

/** The junior-analyst explanation block; the model's full reasoning folds below it. */
function PlainBlock({ plain, rationale }: { plain: Plain | null | undefined; rationale: string }) {
  if (!plain || !plain.found) {
    return <div className="rq-why">{rationale || <span className="t-muted">No rationale recorded.</span>}</div>;
  }
  return (
    <div className="rq-plain">
      <div className="rq-plain-row"><span className="rq-plain-k">What we found</span><span>{plain.found}</span></div>
      <div className="rq-plain-row"><span className="rq-plain-k">Why</span><span>{plain.why}</span></div>
      <div className="rq-plain-row">
        <span className="rq-plain-k">Useful for hunting?</span>
        <span><Badge kind={HUNT_BADGE[plain.hunting_value] ?? "neutral"}>{plain.hunting_value}</Badge> {plain.hunting_reason}</span>
      </div>
      <div className="rq-plain-row">
        <span className="rq-plain-k">Suggested</span>
        <span><Badge kind={SUGGEST_BADGE[plain.suggested] ?? "neutral"}>{plain.suggested}</Badge> {plain.suggested_reason}</span>
      </div>
      {rationale && (
        <details className="rq-details">
          <summary>Details: the model's full reasoning</summary>
          <div className="rq-why">{rationale}</div>
        </details>
      )}
    </div>
  );
}

/* left-rail color per change kind: drift/outcome on a published binding is a
   warning, a brand-new concept is informational, mappings ride the scope hue */
const RAIL: Record<string, string> = {
  drift: "rq-warn",
  outcome: "rq-warn",
  concept: "rq-info",
  conflict: "rq-info",
};

const FLAG_TYPES = new Set(["reverify_drift", "outcome_low"]);

/** What is being proposed, rendered as raw → canonical. */
function Subject({ p }: { p: Proposal }) {
  const pl = p.payload ?? {};
  switch (p.proposal_type) {
    case "new_event_binding":
    case "update_event_binding":
      return (
        <span className="rq-subject">
          <code className="rq-code">{pl.discriminator_value ?? "—"}</code>
          <span className="rq-arrow">→</span>
          <code className="rq-code tgt">{pl.class_key ?? "—"}</code>
        </span>
      );
    case "new_field_binding":
    case "update_field_binding":
      return (
        <span className="rq-subject">
          <code className="rq-code tgt">{pl.canonical_field ?? "—"}</code>
          <span className="rq-arrow">←</span>
          <code className="rq-code">{pl.source_path ?? "—"}</code>
        </span>
      );
    case "new_event_class":
      return (
        <span className="rq-subject">
          <code className="rq-code tgt">{pl.class_key ?? "—"}</code>
          {pl.category && <span className="rq-fact"><span className="fk">category</span>{pl.category}</span>}
        </span>
      );
    default: // reverify_drift / outcome_low: describe the flagged binding
      if (pl.canonical_field) {
        return (
          <span className="rq-subject">
            <code className="rq-code tgt">{pl.canonical_field}</code>
            <span className="rq-arrow">←</span>
            <code className="rq-code">{pl.source_path ?? "—"}</code>
          </span>
        );
      }
      return (
        <span className="rq-subject">
          <code className="rq-code">{pl.discriminator_value ?? p.target_table ?? p.proposal_type}</code>
          {pl.class_key && (<><span className="rq-arrow">→</span><code className="rq-code tgt">{pl.class_key}</code></>)}
        </span>
      );
  }
}

/** Human-readable reasons the validator said no (shown as amber flags). */
function validationFlags(p: Proposal): string[] {
  const vr: any = p.validation_result;
  if (!vr || vr.passed !== false) return [];
  const checks = vr.checks ?? {};
  const flags: string[] = [];
  if (checks.grounded === false) flags.push("not grounded in sampled events");
  if (checks.live === false) flags.push("no live matches in 24h");
  if (checks.live === null && checks.grounded === true && checks.note) flags.push(String(checks.note));
  if (vr.conflicts) flags.push("conflicts with a published mapping");
  return flags;
}

const pct = (v: any) => (v == null ? "—" : `${(Number(v) * 100).toFixed(0)}%`);

/** Conflict rows: what is published vs what is proposed. */
function ConflictSides({ p }: { p: Proposal }) {
  const c = (p.validation_result as any)?.checks?.conflict;
  if (!c) return null;
  const published = c.published_path ?? c.published_class;
  const proposed = p.payload?.source_path ?? p.payload?.class_key;
  return (
    <div className="rq-vs">
      <span className="rq-vs-k">published</span><code className="rq-code">{published ?? "—"}</code>
      <span className="rq-vs-k">proposed</span><code className="rq-code tgt">{proposed ?? "—"}</code>
    </div>
  );
}

/** Drift / outcome rows: the measurement behind the flag. */
function FlagEvidence({ p }: { p: Proposal }) {
  const pl = p.payload ?? {};
  if (p.proposal_type === "outcome_low") {
    return (
      <div className="rq-drift">
        <span className="rq-drift-cell">consumers using <b>{pl.consumers_using ?? pl.rules_using ?? "?"}</b></span>
        <span className="rq-drift-cell">consumer runs <b>{pl.total_runs ?? "?"}</b></span>
        <span className="rq-drift-cell">window <b>{pl.window_days ?? 14}d</b></span>
      </div>
    );
  }
  if (pl.canonical_field) {
    return (
      <div className="rq-drift">
        <span className="rq-drift-cell">measured <b>{pct(pl.measured_coverage)}</b></span>
        <span className="rq-drift-cell">expected <b>{pct(pl.expected_coverage)}</b>{pl.weekday && <> (same-weekday, {pl.weekday})</>}</span>
        {pl.baseline_coverage != null && <span className="rq-drift-cell">baseline <b>{pct(pl.baseline_coverage)}</b></span>}
        {pl.denominator != null && <span className="rq-drift-cell">events <b>{pl.denominator}</b></span>}
        {pl.drift_streak != null && <span className="rq-drift-cell">streak <b>{pl.drift_streak}</b> sweeps</span>}
      </div>
    );
  }
  return (
    <div className="rq-drift">
      <span className="rq-drift-cell">live events, 7d <b>{pl.live_count_7d ?? 0}</b></span>
      {pl.drift_streak != null && <span className="rq-drift-cell">streak <b>{pl.drift_streak}</b> sweeps</span>}
      {pl.weekday && <span className="rq-drift-cell">measured on <b>{pl.weekday}</b></span>}
    </div>
  );
}

/** Concept rows: other open concepts sharing ≥50% of the same raw values. */
function duplicateHints(rows: Proposal[]): Map<string, string[]> {
  const out = new Map<string, string[]>();
  const vals = (p: Proposal) => new Set<string>((p.payload?.matching_discriminator_values ?? []).map(String));
  for (const a of rows) {
    const va = vals(a);
    if (va.size === 0) continue;
    for (const b of rows) {
      if (a.proposal_id === b.proposal_id) continue;
      const vb = vals(b);
      if (vb.size === 0) continue;
      let shared = 0;
      va.forEach((v) => { if (vb.has(v)) shared += 1; });
      if (shared / Math.min(va.size, vb.size) >= 0.5) {
        out.set(a.proposal_id, [...(out.get(a.proposal_id) ?? []), String(b.payload?.class_key ?? "?")]);
      }
    }
  }
  return out;
}


/* ---------- knowledge provenance ----------
 * A class the ontology imported can always say which document said so, and
 * which external catalogs use a different name for the same behaviour.
 * Rendered small and foldable: the citation matters when someone doubts a
 * mapping, and should not compete with the meaning the rest of the time. */
function ClassCitation({ refs }: { refs: EventClass["external_refs"] }) {
  if (!refs) return null;
  const crosswalks = Object.entries(refs.crosswalks ?? {});
  const citations = refs.citations ?? [];
  if (crosswalks.length === 0 && citations.length === 0 && !refs.note) return null;
  return (
    <details className="onto-cite">
      <summary>Source of record</summary>
      {crosswalks.length > 0 && (
        <div className="cluster" style={{ gap: 6, marginTop: 4 }}>
          {crosswalks.map(([label, name]) => (
            <span key={label} className="onto-chip" title={`${label} crosswalk`}><i />{label}: {name}</span>
          ))}
        </div>
      )}
      {citations.length > 0 && (
        <div>
          <span className="t-muted">Cited: </span>
          {citations.join(", ")}
        </div>
      )}
      {refs.note && <div className="t-muted">{refs.note}</div>}
    </details>
  );
}

/* ---------- applications ----------
 * Which application an event belongs to and who owns it. `Logging` is the
 * honest column — how many of the app's services were actually observed
 * emitting logs in the last day, which is measured during the knowledge
 * import rather than assumed from the inventory. */
function ApplicationsCard({ q }: { q: { data?: Application[]; error?: unknown; isLoading: boolean } }) {
  const [open, setOpen] = useState<string | null>(null);
  const rows = q.data ?? [];
  return (
    <div className="card flush">
      <div className="card-section-head">
        <span>Applications and owners</span>
        <span className="t-muted text-sm">
          {rows.length} applications · {rows.reduce((n, a) => n + Number(a.services), 0)} services
        </span>
      </div>
      {q.error ? (
        <div style={{ padding: 12 }}><ErrorBanner error={q.error} /></div>
      ) : q.isLoading ? (
        <div style={{ padding: 12 }}><Loading /></div>
      ) : rows.length === 0 ? (
        <div style={{ padding: 12 }}>
          <EmptyState title="No application inventory yet">
            Run the ontology-discovery job with{" "}
            <code>{'{"action": "knowledge_import"}'}</code> to import it.
          </EmptyState>
        </div>
      ) : (
        <div className="onto-scroll">
          <table className="table">
            <thead>
              <tr>
                <th>Application</th>
                <th>Category</th>
                <th>Audiences</th>
                <th title="Services observed emitting logs in the last 24h / total services">Logging</th>
                <th>Owner</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((a) => (
                <ApplicationRow
                  key={a.app_id}
                  app={a}
                  open={open === a.app_id}
                  onToggle={() => setOpen(open === a.app_id ? null : a.app_id)}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function ApplicationRow({ app, open, onToggle }: { app: Application; open: boolean; onToggle: () => void }) {
  const detail = useQuery<{ services: AppService[] }>({
    queryKey: ["ontology-application", app.app_id],
    queryFn: () => api(`/ontology/applications/${encodeURIComponent(app.app_id)}`),
    enabled: open,
  });
  return (
    <>
      <tr onClick={onToggle} style={{ cursor: "pointer" }}>
        <td>
          <span className="t-muted" style={{ marginRight: 6 }}>{open ? "▾" : "▸"}</span>
          {app.is_subsection && <span className="t-muted" title="a section of a larger application">└ </span>}
          {app.name}
          <div className="onto-sel">{app.app_id}</div>
        </td>
        <td className="text-sm">{app.category ?? <span className="t-muted">—</span>}</td>
        <td className="text-sm">
          {(app.audiences ?? []).length > 0
            ? (app.audiences ?? []).join(", ")
            : <span className="t-muted">—</span>}
        </td>
        <td className="t-num">
          {Number(app.services_logging)}/{Number(app.services)}
        </td>
        <td className="text-sm">{app.owner ?? <span className="t-muted">—</span>}</td>
      </tr>
      {open && (
        <tr>
          <td colSpan={5} style={{ background: "var(--bg-2)" }}>
            {detail.isLoading ? <Loading /> : detail.error ? <ErrorBanner error={detail.error} /> : (
              <div className="table-wrap">
                <table className="table">
                  <thead>
                    <tr>
                      <th>Service</th>
                      <th>Tier</th>
                      <th>Owning team</th>
                      <th>Channel</th>
                      <th>Tracker</th>
                      <th title="Log source pattern observed live during the last knowledge import">Live log source</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(detail.data?.services ?? []).map((sv) => (
                      <tr key={sv.service_id}>
                        <td>
                          {sv.repo_url ? (
                            <a href={sv.repo_url} target="_blank" rel="noreferrer">{sv.name}</a>
                          ) : sv.name}
                          {sv.group_name && <div className="onto-sel">{sv.group_name}</div>}
                        </td>
                        <td className="text-sm">{sv.tier ?? <span className="t-muted">—</span>}</td>
                        <td className="text-sm">{sv.owner ?? <span className="t-muted">—</span>}</td>
                        <td className="text-sm">
                          {(() => {
                            const chat = sv.contacts?.chat ?? sv.contacts?.slack;
                            if (!chat) return <span className="t-muted">—</span>;
                            return <code className="rq-code">{chat.startsWith("#") ? chat : `#${chat}`}</code>;
                          })()}
                        </td>
                        <td className="text-sm">{sv.contacts?.tracker ?? sv.contacts?.jira ?? <span className="t-muted">—</span>}</td>
                        <td className="text-sm">
                          {(sv.source_patterns ?? []).length > 0 ? (
                            <>
                              <code className="rq-code">{(sv.source_patterns ?? [])[0]}</code>
                              {sv.live_source?.events_24h != null && (
                                <div className="onto-sel">
                                  {Number(sv.live_source.events_24h).toLocaleString()} events/24h
                                </div>
                              )}
                            </>
                          ) : (
                            <span className="t-muted" title="no log source seen for this service">not seen</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </td>
        </tr>
      )}
    </>
  );
}

/* ---------- knowledge sources + gaps ----------
 * Answers three questions the platform could not answer before: which upstream
 * documents the ontology believes and at which revision, which behaviours we can
 * define but not observe, and which log sources security watches that eventlex
 * has no scope for. A gap shown is a gap someone can close. */
function KnowledgeCard({ q }: { q: { data?: Knowledge; error?: unknown; isLoading: boolean } }) {
  const k = q.data;
  const gaps = [
    ...(k?.asset_gaps ?? []).map((g) => ({ ...g, where: g.asset_id })),
    ...(k?.unregistered_source_gaps ?? []).map((g) => ({ ...g, where: "no scope registered" })),
  ];
  const unbound = k?.classes_without_bindings ?? [];
  return (
    <div className="card flush">
      <div className="card-section-head">
        <span>Knowledge sources</span>
        <span className="t-muted text-sm">
          {k?.last_import
            ? `last import ${relTime(k.last_import.started_at)} · ${k.last_import.status}`
            : "never imported"}
        </span>
      </div>
      {q.error ? (
        <div style={{ padding: 12 }}><ErrorBanner error={q.error} /></div>
      ) : q.isLoading ? (
        <div style={{ padding: 12 }}><Loading /></div>
      ) : (
        <>
          <div className="rq-hint">
            The ontology imports cited vendor and internal reference facts;
            every mapping it publishes carries its citation and is probed live
            before publishing. After updating the YAML files in your knowledge
            directory, review the diff and run{" "}
            <code>eventlex discovery knowledge_import</code>.
          </div>
          <div className="onto-scroll">
            <table className="table">
              <thead>
                <tr>
                  <th>Source of record</th>
                  <th>Status</th>
                  <th>Revision</th>
                  <th>Classes</th>
                  <th>Bindings</th>
                  <th>What it gives us</th>
                </tr>
              </thead>
              <tbody>
                {(k?.sources ?? []).map((s) => (
                  <tr key={s.source_key}>
                    <td>
                      {s.title}
                      <div className="onto-sel">{s.locator}</div>
                    </td>
                    <td>
                      <Badge kind={s.status === "active" ? "success" : s.status === "unadopted" ? "high" : "neutral"}>
                        {s.status}
                      </Badge>
                    </td>
                    <td className="text-sm">
                      <code className="rq-code">{s.revision ?? "—"}</code>
                      {s.fetched_at && <div className="onto-sel">fetched {s.fetched_at}</div>}
                    </td>
                    <td className="t-num">{Number(s.event_classes)}</td>
                    <td className="t-num">{Number(s.event_bindings) + Number(s.field_bindings)}</td>
                    <td className="text-sm" style={{ maxWidth: 420 }}>
                      {s.purpose}
                      {s.notes && <div className="t-warn text-sm" style={{ marginTop: 4 }}>{s.notes}</div>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {gaps.length > 0 && (
            <>
              <div className="card-section-head">
                <span>Known coverage gaps</span>
                <span className="t-muted text-sm">{gaps.length} stated</span>
              </div>
              <div className="table-wrap">
                <table className="table">
                  <thead>
                    <tr><th>Behaviour</th><th>Where</th><th>Why we cannot see it</th></tr>
                  </thead>
                  <tbody>
                    {gaps.map((g, i) => (
                      <tr key={`${g.concept}-${i}`}>
                        <td><code>{g.concept}</code></td>
                        <td className="text-sm">{g.where}</td>
                        <td className="text-sm" style={{ maxWidth: 620 }}>{g.reason}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}

          {unbound.length > 0 && (
            <>
              <div className="card-section-head">
                <span>Defined but not yet observed</span>
                <span className="t-muted text-sm">{unbound.length} classes with no published binding</span>
              </div>
              <div className="rq-hint">
                These behaviours have a definition and a risk ranking but no source
                bound to them yet — a data-coverage question, not a modelling one.
              </div>
              <div className="onto-scroll">
                <table className="table">
                  <thead>
                    <tr><th>Class</th><th>Risk</th><th>Category</th><th>Meaning</th></tr>
                  </thead>
                  <tbody>
                    {unbound.map((c) => (
                      <tr key={c.class_key}>
                        <td><code>{c.class_key}</code></td>
                        <td>{c.risk_tier ? <Badge kind={c.risk_tier}>{c.risk_tier}</Badge> : <span className="t-muted">—</span>}</td>
                        <td className="text-sm">{c.category}</td>
                        <td className="text-sm" style={{ maxWidth: 520 }}>{c.description}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </>
      )}
    </div>
  );
}

export default function OntologyAssets() {
  const can = useCan("analyst");
  const qc = useQueryClient();

  const [source, setSource] = useState("");
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [realmFilter, setRealmFilter] = useState("");
  const [laneChoice, setLaneChoice] = useState<string | null>(null);

  const assets = useQuery<Asset[]>({
    queryKey: ["ontology-assets", source],
    queryFn: () => api(`/ontology/assets${source ? `?source=${source}` : ""}`),
  });
  const classes = useQuery<EventClass[]>({
    queryKey: ["ontology-classes"],
    queryFn: () => api(`/ontology/classes`),
  });
  const summary = useQuery<Summary>({
    queryKey: ["ontology-proposals-summary"],
    queryFn: () => api(`/ontology/proposals/summary`),
  });
  // Source filter options are whatever the registry actually has scopes for —
  // never a hard-coded vendor list.
  const scopes = useQuery<ScopeRow[]>({
    queryKey: ["registry-scopes"],
    queryFn: () => api(`/registry/scopes`),
  });
  const sourceOptions = useMemo(() => {
    const seen = new Set<string>();
    for (const s of scopes.data ?? []) if (s.source) seen.add(s.source);
    return [...seen].sort();
  }, [scopes.data]);
  // Land on the first lane that has work; the analyst can still browse empty ones.
  const lane = useMemo(() => {
    if (laneChoice) return laneChoice;
    const counts = summary.data?.lanes ?? {};
    return LANES.find((l) => l.human && (counts[l.key] ?? 0) > 0)?.key ?? "mapping";
  }, [laneChoice, summary.data]);
  const proposals = useQuery<Proposal[]>({
    queryKey: ["ontology-proposals", "lane", lane],
    queryFn: () => api(`/ontology/proposals?lane=${lane}`),
  });

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["ontology-proposals"] });
    qc.invalidateQueries({ queryKey: ["ontology-proposals-summary"] });
    qc.invalidateQueries({ queryKey: ["ontology-assets"] });
    qc.invalidateQueries({ queryKey: ["ontology-classes"] });
  };
  const [notice, setNotice] = useState<string | null>(null);
  const resolve = useMutation({
    mutationFn: ({ id, verdict }: { id: string; verdict: Verdict }) =>
      api<VerdictResult>(`/ontology/proposals/${id}/${verdict}`, { method: "POST" }),
    onMutate: () => setNotice(null),
    onSuccess: (r) => {
      // The server may have closed a moot proposal, or confirmed the published
      // mapping in place of a duplicate, rather than applying the verdict
      // literally. Say so in its words; otherwise stay quiet.
      const msgs = [...(r.closed ?? []), ...(r.applied ?? [])]
        .map((e) => e.message).filter((m): m is string => Boolean(m));
      setNotice(msgs.length ? msgs.join(" ") : null);
    },
    onSettled: invalidate,
  });
  const knowledge = useQuery<Knowledge>({
    queryKey: ["ontology-knowledge"],
    queryFn: () => api(`/ontology/knowledge`),
  });
  const applications = useQuery<Application[]>({
    queryKey: ["ontology-applications"],
    queryFn: () => api(`/ontology/applications`),
  });
  const status = useQuery<{ jobs: JobHealth[] }>({
    queryKey: ["ontology-status"],
    queryFn: () => api(`/ontology/status`),
    refetchInterval: 60_000,
  });

  const allAssets = assets.data ?? [];
  const shownAssets = useMemo(() => {
    const q = search.trim().toLowerCase();
    const filtered = allAssets.filter((a) =>
      (!q || a.asset_id.toLowerCase().includes(q) || (a.selector ?? "").toLowerCase().includes(q)) &&
      (!statusFilter || a.registry_status === statusFilter) &&
      (!realmFilter || a.identity_realm === realmFilter),
    );
    // Signal first: open reviews > has bindings > the zero-signal long tail.
    const sig = (x: Asset) =>
      (Number(x.open_proposals) > 0 ? 2 : 0) +
      (Number(x.event_bindings) + Number(x.field_bindings) > 0 ? 1 : 0);
    return filtered.sort((a, b) => sig(b) - sig(a) || a.asset_id.localeCompare(b.asset_id));
  }, [allAssets, search, statusFilter, realmFilter]);

  const queueRows = proposals.data ?? [];
  const dupHints = useMemo<Map<string, string[]>>(
    () => (lane === "concept" ? duplicateHints(queueRows) : new Map<string, string[]>()),
    [lane, queueRows],
  );

  if (assets.isLoading) return <Loading />;
  if (assets.error) return <ErrorBanner error={assets.error} />;

  const curated = allAssets.filter((a) => a.registry_status === "curated").length;
  const eventBindings = allAssets.reduce((s, a) => s + Number(a.event_bindings), 0);
  const fieldBindings = allAssets.reduce((s, a) => s + Number(a.field_bindings), 0);
  const laneCounts = summary.data?.lanes ?? {};
  const awaiting = summary.data?.awaiting_review ?? 0;
  const awaitingMeta = [
    laneCounts.drift ? `${laneCounts.drift} drift` : null,
    laneCounts.concept ? `${laneCounts.concept} concepts` : null,
    laneCounts.conflict ? `${laneCounts.conflict} conflicts` : null,
    laneCounts.mapping ? `${laneCounts.mapping} mappings` : null,
    laneCounts.outcome ? `${laneCounts.outcome} outcome` : null,
  ].filter(Boolean).join(" · ") || "analyst decisions across all lanes";

  const busyId = resolve.isPending ? (resolve.variables as any)?.id : null;
  const busyVerdict = resolve.isPending ? (resolve.variables as any)?.verdict : null;

  return (
    <div>
      <PageHeader
        title="Ontology · Review & configuration"
        subtitle="The working side of the ontology — the review docket, telemetry-asset and event-class catalogs, applications, knowledge sources and admin controls. The published result is drawn on the Ontology map."
        actions={<Link className="ghost" to="/">← Ontology map</Link>}
      />
      {resolve.error != null && (
        <div className="error-banner" role="alert" style={{ display: "flex", alignItems: "center", gap: 9, flexWrap: "wrap" }}>
          <span style={{ flex: 1 }}>{verdictErrorText(resolve.error)}</span>
          <button className="ghost" onClick={() => resolve.reset()}>Dismiss</button>
        </div>
      )}
      {notice && (
        <div className="notice-banner" role="status">
          <span>{notice}</span>
          <span className="spacer" />
          <button className="ghost" onClick={() => setNotice(null)}>Dismiss</button>
        </div>
      )}
      <AutomationStrip jobs={status.data?.jobs} loading={status.isLoading} />

      <div className="stat-grid">
        <Stat
          label="Telemetry assets"
          value={allAssets.length}
          meta={`${curated} curated · ${allAssets.length - curated} uncurated`}
          icon={<IconServer />}
        />
        <Stat
          label="Published bindings"
          value={eventBindings + fieldBindings}
          meta={`${eventBindings} event · ${fieldBindings} field`}
          icon={<IconTarget />}
        />
        <Stat
          label="Awaiting review"
          value={summary.isLoading ? "…" : awaiting}
          tone={awaiting > 0 ? "warn" : "success"}
          meta={awaitingMeta}
          icon={<IconEye />}
        />
        <Stat
          label="Event classes"
          value={classes.data?.length ?? "…"}
          meta="canonical concepts"
          icon={<IconRules />}
        />
      </div>

      {/* ---- review docket: one lane per kind of decision ---- */}
      <div className="card flush" style={{ marginBottom: 20 }}>
        <div className="card-section-head">
          <span>Review queue</span>
          <span className="t-muted text-sm">{queueRows.length} in this lane</span>
        </div>
        <div className="rq-lanes" role="tablist">
          {LANES.map((l) => (
            <button
              key={l.key}
              role="tab"
              aria-selected={lane === l.key}
              className={`rq-lane${lane === l.key ? " active" : ""}${l.human ? "" : " info"}${l.warn && (laneCounts[l.key] ?? 0) > 0 ? " warn" : ""}`}
              onClick={() => setLaneChoice(l.key)}
            >
              {l.label}
              <span className="rq-lane-n">{summary.isLoading ? "…" : laneCounts[l.key] ?? 0}</span>
            </button>
          ))}
        </div>
        {LANE_HINT[lane] && <div className="rq-hint">{LANE_HINT[lane]}</div>}
        {proposals.error ? (
          <div style={{ padding: 12 }}><ErrorBanner error={proposals.error} /></div>
        ) : proposals.isLoading ? (
          <div style={{ padding: "4px 20px" }}><Loading label="Loading proposals…" /></div>
        ) : queueRows.length === 0 ? (
          <EmptyState icon={<IconCheck />} title="Lane clear">
            {LANES.find((l) => l.key === lane)?.human
              ? "Nothing awaiting a decision in this lane."
              : "No proposals in this state."}
          </EmptyState>
        ) : (
          <div className="rq-scroll">
            {queueRows.map((p) => {
              const flags = validationFlags(p);
              const pl = p.payload ?? {};
              const busy = busyId === p.proposal_id;
              const isFlag = FLAG_TYPES.has(p.proposal_type);
              const dups = dupHints.get(p.proposal_id);
              return (
                <div key={p.proposal_id} className={`rq-item ${RAIL[p.review_lane ?? ""] ?? ""}`}>
                  <div className="rq-main">
                    <div className="rq-top">
                      <Badge kind={isFlag ? "needs_review" : "neutral"}>
                        <span title={p.proposal_type === "new_event_class" ? TIP.eventClass : undefined}>
                          {p.proposal_type.replaceAll("_", " ")}
                        </span>
                      </Badge>
                      {p.asset_id ? (
                        <Link to={`/assets/${encodeURIComponent(p.asset_id)}`}>
                          <code className="text-sm">{p.asset_id}</code>
                        </Link>
                      ) : (
                        <span className="t-muted text-sm">cross-source</span>
                      )}
                      <span className="rq-when" title={fmtDateTime(p.created_at)}>{relTime(p.created_at)}</span>
                    </div>
                    <Subject p={p} />
                    {p.review_lane === "conflict" && <ConflictSides p={p} />}
                    {isFlag && <FlagEvidence p={p} />}
                    <PlainBlock plain={pl.plain as Plain | undefined} rationale={p.rationale} />
                    {dups && dups.length > 0 && (
                      <div className="rq-dup">
                        Possible duplicate of {dups.map((d, i) => <span key={d}>{i > 0 && ", "}<code>{d}</code></span>)} — same raw values.
                      </div>
                    )}
                    <div className="rq-facts">
                      {p.confidence != null && (
                        <span className="rq-fact" title={TIP.conf}><span className="fk">conf</span><Confidence value={Number(p.confidence)} good /></span>
                      )}
                      {p.proposal_type === "new_event_binding" && pl.discriminator_field && (
                        <span className="rq-fact" title={TIP.via}><span className="fk">via</span>{pl.discriminator_field}</span>
                      )}
                      {p.proposal_type === "new_field_binding" && pl.coverage_ratio != null && (
                        <span className="rq-fact" title={TIP.coverage}><span className="fk">coverage</span>{pct(pl.coverage_ratio)}</span>
                      )}
                      {p.proposal_type === "new_field_binding" && pl.value_format && (
                        <span className="rq-fact" title={TIP.format}><span className="fk">format</span>{pl.value_format}</span>
                      )}
                      {p.proposal_type === "new_event_class" && Array.isArray(pl.matching_discriminator_values) && pl.matching_discriminator_values.length > 0 && (
                        <span className="rq-fact" title={`${TIP.matches} Values: ${pl.matching_discriminator_values.join(", ")}`}>
                          <span className="fk">matches</span>{pl.matching_discriminator_values.length} raw value{pl.matching_discriminator_values.length === 1 ? "" : "s"}
                        </span>
                      )}
                      {p.target_id && p.target_table && (
                        <span className="rq-fact" title={TIP.target}><span className="fk">target</span>{p.target_table.replaceAll("_", " ")}</span>
                      )}
                      <span className="rq-fact" title={TIP.tier}><span className="fk">tier</span>{p.risk_tier.replaceAll("_", " ")}</span>
                      {flags.map((f) => <span key={f} className="rq-flag">{f}</span>)}
                    </div>
                  </div>
                  {can && (
                    <div className="rq-actions">
                      {isFlag ? (
                        <>
                          <button
                            className="ghost"
                            disabled={resolve.isPending}
                            onClick={() => resolve.mutate({ id: p.proposal_id, verdict: "keep" })}
                            title="Keep the mapping — records your judgment and resets the drift streak; confidence is not changed"
                          >
                            {busy && busyVerdict === "keep" ? "Keeping…" : "Keep mapping"}
                          </button>
                          <button
                            className="ghost danger"
                            disabled={resolve.isPending}
                            onClick={() => resolve.mutate({ id: p.proposal_id, verdict: "retire" })}
                            title="Retire the mapping — deprecates the published binding; rules using it keep their drift banner until recompiled"
                          >
                            {busy && busyVerdict === "retire" ? "Retiring…" : "Retire mapping"}
                          </button>
                          <span className="rq-verb-hint">Keep = expected behaviour. Retire = the field or event type is gone.</span>
                        </>
                      ) : (
                        <>
                          <button
                            className="primary"
                            disabled={resolve.isPending}
                            onClick={() => resolve.mutate({ id: p.proposal_id, verdict: "approve" })}
                            title={p.review_lane === "auto_published"
                              ? "Confirm this mapping — analyst provenance, confidence raised"
                              : p.proposal_type === "new_event_class"
                                ? "Create this event class in the catalog"
                                : "Publish this mapping — analyst-reviewed"}
                          >
                            {busy && busyVerdict === "approve" ? "Approving…" : "Approve"}
                          </button>
                          <button
                            className="ghost danger"
                            disabled={resolve.isPending}
                            onClick={() => resolve.mutate({ id: p.proposal_id, verdict: "reject" })}
                            title={p.target_id ? "Reject — the published target binding gets deprecated" : "Reject — closes the proposal, nothing is published"}
                          >
                            {busy && busyVerdict === "reject" ? "Rejecting…" : "Reject"}
                          </button>
                        </>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* ---- telemetry-asset catalog: bounded, searchable, signal-first ---- */}
      <div className="card flush" style={{ marginBottom: 20 }}>
        <div className="card-section-head">
          <span>Telemetry assets</span>
          <span style={{ display: "inline-flex", gap: 8, alignItems: "center" }}>
            <SearchBox value={search} onChange={setSearch} placeholder="Filter assets…" />
            <select value={source} onChange={(e) => setSource(e.target.value)}>
              <option value="">all sources</option>
              {sourceOptions.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
            <span className="t-muted text-sm">
              {shownAssets.length === allAssets.length ? allAssets.length : `${shownAssets.length} / ${allAssets.length}`}
            </span>
          </span>
        </div>
        <div className="onto-scroll">
          <table className="table">
            <thead>
              <tr>
                <th>Asset</th>
                <FilterHeader
                  label="Status"
                  value={statusFilter}
                  onChange={setStatusFilter}
                  options={countBy(allAssets, (a) => a.registry_status)}
                />
                <FilterHeader
                  label="Realm"
                  value={realmFilter}
                  onChange={setRealmFilter}
                  options={countBy(allAssets, (a) => a.identity_realm)}
                />
                <th>Bindings</th>
                <th>Open reviews</th>
                <th>Last verified</th>
              </tr>
            </thead>
            <tbody>
              {shownAssets.map((a) => {
                const eb = Number(a.event_bindings);
                const fb = Number(a.field_bindings);
                return (
                  <tr key={a.asset_id}>
                    <td>
                      <Link to={`/assets/${encodeURIComponent(a.asset_id)}`}>
                        <code>{a.asset_id}</code>
                      </Link>
                      {a.selector && <div className="onto-sel">{a.selector}</div>}
                      {a.tags && a.tags.length > 0 && <div className="onto-sel">{a.tags.join(", ")}</div>}
                    </td>
                    <td>
                      <Badge kind={STATUS_BADGE[a.registry_status] ?? "neutral"}>{a.registry_status}</Badge>
                      {a.profile_priority != null && (
                        <span className="onto-sel" title="analyst profiling priority (1 = first)"> pri {a.profile_priority}</span>
                      )}
                      {a.no_discriminator && (
                        <span className="onto-sel" title="No event-type field identified — field mappings only"> · fields only</span>
                      )}
                      {a.feed_low_volume && (
                        <span className="onto-sel" title="Feed volume far below its same-weekday norm"> · low volume</span>
                      )}
                    </td>
                    <td>{a.identity_realm ?? <span className="t-muted">—</span>}</td>
                    <td title="published event / field bindings">
                      {eb + fb > 0
                        ? <span className="onto-bind">{eb} ev · {fb} fld</span>
                        : <span className="t-muted">—</span>}
                    </td>
                    <td>
                      {Number(a.open_proposals) > 0
                        ? <Badge kind="pending_review">{Number(a.open_proposals)}</Badge>
                        : <span className="t-muted">0</span>}
                    </td>
                    <td title={fmtDateTime(a.last_verified_at)}>
                      {a.last_verified_at ? relTime(a.last_verified_at) : <span className="t-muted">never</span>}
                    </td>
                  </tr>
                );
              })}
              {shownAssets.length === 0 && (
                <tr>
                  <td colSpan={6} className="t-muted">
                    {allAssets.length === 0
                      ? "No assets yet — run the ontology bootstrap import."
                      : "No assets match the current filters."}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* ---- applications (joined to live log sources) ---- */}
      <ApplicationsCard q={applications} />

      {/* ---- knowledge sources + coverage gaps ---- */}
      <KnowledgeCard q={knowledge} />

      {/* ---- event-class catalog ---- */}
      <div className="card flush">
        <div className="card-section-head">
          <span>Event-class catalog</span>
          <span className="t-muted text-sm">{classes.data?.length ?? 0} classes</span>
        </div>
        {classes.error ? (
          <div style={{ padding: 12 }}><ErrorBanner error={classes.error} /></div>
        ) : (
          <div className="onto-scroll">
            <table className="table">
              <thead>
                <tr>
                  <th>Class</th>
                  <th>Risk</th>
                  <th>Category</th>
                  <th title="Names other catalogs give this same behaviour">Crosswalks</th>
                  <th>Meaning</th>
                  <th>Bindings</th>
                </tr>
              </thead>
              <tbody>
                {(classes.data ?? []).map((c) => {
                  const crosswalks = Object.entries(c.external_refs?.crosswalks ?? {});
                  return (
                    <tr key={c.class_key}>
                      <td>
                        <code>{c.class_key}</code>
                        {(c.analyst_terms ?? []).length > 0 && (
                          <div className="onto-sel" title={(c.analyst_terms ?? []).join(", ")}>
                            {(c.analyst_terms ?? []).join(", ")}
                          </div>
                        )}
                      </td>
                      <td>
                        {c.risk_tier ? (
                          <Badge kind={c.risk_tier}>{c.risk_tier}</Badge>
                        ) : (
                          <span className="t-muted">—</span>
                        )}
                      </td>
                      <td>{c.category}</td>
                      <td className="text-sm">
                        {crosswalks.length > 0 ? (
                          <span className="cluster" style={{ gap: 4 }}>
                            {crosswalks.map(([label, name]) => (
                              <span key={label} className="onto-chip" title={`${label} crosswalk`}><i />{label}: {name}</span>
                            ))}
                          </span>
                        ) : (
                          <span className="t-muted" title="No external crosswalk recorded for this behaviour">—</span>
                        )}
                      </td>
                      <td className="text-sm" style={{ maxWidth: 420 }}>
                        {c.description}
                        <ClassCitation refs={c.external_refs} />
                      </td>
                      <td className="t-num">{Number(c.published_bindings)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
