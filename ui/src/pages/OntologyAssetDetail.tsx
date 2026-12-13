/**
 * Ontology asset detail (/assets/:assetId).
 *
 * Everything published the ontology knows about one telemetry asset: event
 * bindings (raw discriminator value → event class, with confidence /
 * provenance / caveats) and field bindings (canonical field → raw path, with
 * value-format notes), plus publish-time baseline vs latest measured coverage
 * and the drift streak. The lifecycle selector doubles as the "all mappings"
 * review view.
 *
 * Admins also get the correction surface: asset controls (sensitivity, realm,
 * profiling priority, enable/disable), per-row Retire and Edit, and an
 * Add-mapping form. Every action is audited server-side.
 */
import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { useCan } from "../auth";
import { Badge, ErrorBanner, Loading, PageHeader, fmtDateTime, relTime } from "../ui";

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
  observed_volume_per_hour: number | null;
  last_verified_at: string | null;
  published_in_release: number | null;
  profile_priority: number | null;
  reverify_suspect_until: string | null;
  profile_notes: Record<string, any> | null;
  created_at: string;
  updated_at: string;
};

type EventBinding = {
  binding_id: string;
  discriminator_field: string;
  discriminator_value: string;
  class_key: string;
  category: string;
  class_description: string;
  status: string;
  confidence: number | null;
  outcome_score: number | null;
  provenance: string;
  evidence: Record<string, any> | null;
  last_verified_at: string | null;
  drift_streak: number | null;
};

type FieldBinding = {
  binding_id: string;
  class_key: string | null;
  canonical_field: string;
  source_path: string;
  value_format: string | null;
  observed_type: string | null;
  coverage_ratio: number | null;
  baseline_coverage: number | null;
  drift_streak: number | null;
  status: string;
  confidence: number | null;
  provenance: string;
  evidence: Record<string, any> | null;
  last_verified_at: string | null;
};

type Vocab = {
  value_formats: string[];
  canonical_fields: string[];
  sensitivities: string[];
  crosswalk_labels: string[];
  realms: Record<string, { description: string; sensitivity_notes: string }>;
  settable_statuses: string[];
  class_keys: string[];
};

const LIFECYCLE = [
  "published", "analyst_confirmed", "machine_validated", "llm_proposed", "discovered", "deprecated",
];

const PROVENANCE_BADGE: Record<string, string> = {
  imported_mapping: "info",
  imported_knowledge: "info",
  analyst: "success",
  discovery_llm: "neutral",
};

function Conf({ value }: { value: number | null }) {
  if (value == null) return <span className="t-muted">—</span>;
  const n = Number(value);
  return <span className={n < 0.85 ? "t-danger" : undefined}>{n.toFixed(2)}</span>;
}

const pct = (v: number | null | undefined) =>
  v == null ? null : `${(Number(v) * 100).toFixed(v >= 0.995 || v < 0.1 ? 1 : 0)}%`;

/** Publish-time baseline vs latest measurement, with the streak when non-zero. */
function CoverageCell({ b }: { b: FieldBinding }) {
  const latest = pct(b.coverage_ratio);
  const base = pct(b.baseline_coverage);
  if (!latest && !base) return <span className="t-muted">unmeasured</span>;
  const drifting = (b.drift_streak ?? 0) > 0;
  return (
    <span title={`latest measured coverage${base ? ` · baseline at publish ${base}` : ""}`}>
      <span className={drifting ? "t-danger" : undefined}>{latest ?? "—"}</span>
      {base && base !== latest && <span className="t-muted text-sm"> / {base}</span>}
      {drifting && <span className="t-muted text-sm" title="consecutive sweeps below the drift threshold"> · streak {b.drift_streak}</span>}
    </span>
  );
}

/** Human-facing notes the profiler / re-verifier leave on an asset. */
function ProfileNotes({ a }: { a: Asset }) {
  const n = a.profile_notes ?? {};
  const items: { kind: string; text: string }[] = [];
  if (n.no_discriminator) {
    items.push({ kind: "info", text: "No event-type field identified in this asset's events — the ontology holds field mappings only, no event classes. Event-shaped hunts on this scope cannot be grounded here." });
  }
  if (n.feed_low_volume) {
    const v = n.feed_low_volume;
    items.push({ kind: "warn", text: `Feed volume is low: ${Number(v.volume_24h ?? 0).toLocaleString()} events in 24h vs ~${Number(v.expected_same_weekday ?? 0).toLocaleString()} expected for a ${v.weekday ?? "same weekday"}. Field drift is not judged while the feed is starved.` });
  }
  if (n.composition_shift) {
    items.push({ kind: "warn", text: `The last sample's event mix differed from the previous sweep's (shape field ${n.composition_shift.field ?? "?"}, distance ${n.composition_shift.distance ?? "?"}). Field coverage was recorded but not judged for drift.` });
  }
  if (typeof n.analyst_notes === "string" && n.analyst_notes.trim()) {
    items.push({ kind: "info", text: `How to read this source (analyst notes, shown to downstream consumers): ${n.analyst_notes}` });
  }
  if (Array.isArray(n.known_gaps) && n.known_gaps.length > 0) {
    items.push({ kind: "info", text: `Known gaps (verified absent at the source): ${n.known_gaps.join(", ")}.` });
  }
  if (a.reverify_suspect_until && new Date(a.reverify_suspect_until) > new Date()) {
    items.push({ kind: "warn", text: `Under daily re-verification until ${fmtDateTime(a.reverify_suspect_until)} — a sweep found a mapping below its same-weekday norm; a flag is raised only if it persists.` });
  }
  if (a.profile_requested_at) {
    items.push({ kind: "info", text: `A manual profile was requested ${relTime(a.profile_requested_at)}; results land in the review queue within minutes of the sweep completing.` });
  }
  if (items.length === 0) return null;
  return (
    <div style={{ marginBottom: 14, display: "grid", gap: 6 }}>
      {items.map((it, i) => (
        <div key={i} className={it.kind === "warn" ? "warn-banner" : "info-banner"} style={{ margin: 0 }}>
          {it.text}
        </div>
      ))}
    </div>
  );
}

/* ---------- admin: asset controls ---------- */

function AssetControls({ a, vocab, onSaved }: { a: Asset; vocab: Vocab; onSaved: () => void }) {
  const [sensitivity, setSensitivity] = useState(a.sensitivity);
  const [realm, setRealm] = useState<string>(a.identity_realm ?? "");
  const [priority, setPriority] = useState<string>(a.profile_priority == null ? "" : String(a.profile_priority));
  const savedNotes: string = typeof a.profile_notes?.analyst_notes === "string" ? a.profile_notes.analyst_notes : "";
  const [notes, setNotes] = useState<string>(savedNotes);
  useEffect(() => {
    setSensitivity(a.sensitivity);
    setRealm(a.identity_realm ?? "");
    setPriority(a.profile_priority == null ? "" : String(a.profile_priority));
    setNotes(savedNotes);
  }, [a.asset_id, a.sensitivity, a.identity_realm, a.profile_priority, savedNotes]);

  const save = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      api(`/ontology/assets/${encodeURIComponent(a.asset_id)}`, { method: "PATCH", body: JSON.stringify(body) }),
    onSuccess: onSaved,
  });
  // Manual profiling triggers an immediate on-demand profile_asset job so
  // analysts can re-scan right after approving new categories for a source.
  const profileNow = useMutation({
    mutationFn: () =>
      api("/ontology/discovery/run", {
        method: "POST",
        body: JSON.stringify({ kind: "profile_asset", asset_id: a.asset_id }),
      }),
    onSuccess: onSaved,
  });

  const dirty: Record<string, unknown> = {};
  if (sensitivity !== a.sensitivity) dirty.sensitivity = sensitivity;
  if ((realm || null) !== a.identity_realm) dirty.identity_realm = realm || null;
  const pri = priority.trim() === "" ? null : Number(priority);
  if (pri !== a.profile_priority) dirty.profile_priority = pri;
  if (notes.trim() !== savedNotes.trim()) dirty.notes = notes.trim();
  const disabled = a.registry_status === "disabled";
  const realmKeys = Object.keys(vocab.realms ?? {});

  return (
    <div className="card" style={{ marginBottom: 20 }}>
      <div className="card-section-head" style={{ padding: 0, marginBottom: 10 }}>
        <span>Admin controls</span>
        <span className="t-muted text-sm">changes are audited</span>
      </div>
      {save.error != null && <ErrorBanner error={save.error} />}
      {profileNow.error != null && <ErrorBanner error={profileNow.error} />}
      <div className="cluster" style={{ gap: 14, alignItems: "flex-end", flexWrap: "wrap" }}>
        <label className="text-sm">
          <div className="field-label">Sensitivity</div>
          <select value={sensitivity} onChange={(e) => setSensitivity(e.target.value)} title="medium lets the discovery LLM see enum-like sample values (identity-shaped values stay masked); high shows field names only">
            {vocab.sensitivities.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
        </label>
        <label className="text-sm">
          <div className="field-label">Identity realm</div>
          <select value={realm} onChange={(e) => setRealm(e.target.value)}>
            <option value="">— none —</option>
            {realmKeys.map((r) => <option key={r} value={r} title={vocab.realms[r]?.description}>{r}</option>)}
          </select>
        </label>
        <label className="text-sm">
          <div className="field-label">Profiling priority</div>
          <input type="number" min={1} max={99} value={priority} placeholder="—" style={{ width: 72 }}
                 onChange={(e) => setPriority(e.target.value)} title="1 = profiled first; blank = not on the priority list" />
        </label>
        <button className="primary" disabled={save.isPending || Object.keys(dirty).length === 0}
                onClick={() => save.mutate(dirty)}>
          {save.isPending ? "Saving…" : "Save"}
        </button>
        <button className="ghost" disabled={profileNow.isPending || disabled}
                title="Sample this source now and propose mappings/categories for it (runs in the background; results land in the review queue within minutes)"
                onClick={() => profileNow.mutate()}>
          {profileNow.isPending ? "Starting…" : profileNow.isSuccess ? "Profile started ✓" : "Profile this source now"}
        </button>
        <button className={disabled ? "ghost" : "ghost danger"} disabled={save.isPending}
                title={disabled ? "Re-enable: the asset becomes eligible for profiling, re-verification and consumer resolution again" : "Disable: hides the asset from consumers and stops profiling/re-verification; bindings are kept"}
                onClick={() => save.mutate({ registry_status: disabled ? "registered" : "disabled" })}>
          {disabled ? "Enable asset" : "Disable asset"}
        </button>
      </div>
      <label className="text-sm" style={{ display: "block", marginTop: 12 }}>
        <div className="field-label">How to read this source (shown to downstream consumers as verified knowledge)</div>
        <textarea rows={3} style={{ width: "100%" }} value={notes} maxLength={2000} onChange={(e) => setNotes(e.target.value)}
                  placeholder="Facts no single mapping can express — e.g. which IP field is a load balancer rather than the client, where the real client IP lives, how tenants are encoded in paths." />
      </label>
    </div>
  );
}

/* ---------- admin: add mapping ---------- */

function AddMapping({ assetId, vocab, onAdded }: { assetId: string; vocab: Vocab; onAdded: () => void }) {
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<"event" | "field">("field");
  const [form, setForm] = useState<Record<string, string>>({});
  const set = (k: string) => (e: { target: { value: string } }) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const add = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      api(`/ontology/assets/${encodeURIComponent(assetId)}/bindings`, { method: "POST", body: JSON.stringify(body) }),
    onSuccess: () => { setForm({}); setOpen(false); onAdded(); },
  });
  if (!open) {
    return <button className="ghost" onClick={() => setOpen(true)}>Add mapping</button>;
  }
  const body: Record<string, unknown> = { kind, rationale: form.rationale ?? "" };
  if (kind === "event") {
    body.discriminator_field = form.discriminator_field; body.discriminator_value = form.discriminator_value; body.class_key = form.class_key;
  } else {
    body.canonical_field = form.canonical_field; body.source_path = form.source_path;
    if (form.value_format) body.value_format = form.value_format;
    if (form.class_key) body.class_key = form.class_key;
    if (form.caveat?.trim()) body.caveat = form.caveat.trim();
  }
  const ready = kind === "event"
    ? !!(form.discriminator_field && form.discriminator_value && form.class_key && form.rationale)
    : !!(form.canonical_field && form.source_path && form.rationale);
  return (
    <div className="card" style={{ marginTop: 12 }}>
      <div className="card-section-head" style={{ padding: 0, marginBottom: 10 }}>
        <span>Add a mapping by hand</span>
        <span className="cluster" style={{ gap: 6 }}>
          <button className={kind === "field" ? "primary" : "ghost"} onClick={() => setKind("field")}>field</button>
          <button className={kind === "event" ? "primary" : "ghost"} onClick={() => setKind("event")}>event type</button>
        </span>
      </div>
      {add.error != null && <ErrorBanner error={add.error} />}
      <div className="cluster" style={{ gap: 12, alignItems: "flex-end", flexWrap: "wrap" }}>
        {kind === "event" ? (
          <>
            <label className="text-sm"><div className="field-label">Discriminator field</div>
              <input value={form.discriminator_field ?? ""} onChange={set("discriminator_field")} placeholder="eventType" /></label>
            <label className="text-sm"><div className="field-label">Raw value</div>
              <input value={form.discriminator_value ?? ""} onChange={set("discriminator_value")} placeholder="user.session.start" /></label>
            <label className="text-sm"><div className="field-label">Event class</div>
              <select value={form.class_key ?? ""} onChange={set("class_key")}>
                <option value="">— choose —</option>
                {vocab.class_keys.map((c) => <option key={c} value={c}>{c}</option>)}
              </select></label>
          </>
        ) : (
          <>
            <label className="text-sm"><div className="field-label">Canonical field</div>
              <select value={form.canonical_field ?? ""} onChange={set("canonical_field")}>
                <option value="">— choose —</option>
                {vocab.canonical_fields.map((c) => <option key={c} value={c}>{c}</option>)}
              </select></label>
            <label className="text-sm"><div className="field-label">Raw source path</div>
              <input value={form.source_path ?? ""} onChange={set("source_path")} placeholder="data.location_info.country_code" style={{ minWidth: 260 }} /></label>
            <label className="text-sm"><div className="field-label">Value format</div>
              <select value={form.value_format ?? ""} onChange={set("value_format")}>
                <option value="">— none —</option>
                {vocab.value_formats.map((v) => <option key={v} value={v}>{v}</option>)}
              </select></label>
            <label className="text-sm"><div className="field-label">Scope to class (optional)</div>
              <select value={form.class_key ?? ""} onChange={set("class_key")}>
                <option value="">asset-wide</option>
                {vocab.class_keys.map((c) => <option key={c} value={c}>{c}</option>)}
              </select></label>
            <label className="text-sm"><div className="field-label">Read caveat (optional, shown to consumers)</div>
              <input value={form.caveat ?? ""} onChange={set("caveat")} placeholder="e.g. load-balancer address, not the client" style={{ minWidth: 300 }} /></label>
          </>
        )}
      </div>
      <label className="text-sm" style={{ display: "block", marginTop: 10 }}>
        <div className="field-label">How did you verify this? (required, recorded as evidence)</div>
        <textarea rows={2} style={{ width: "100%" }} value={form.rationale ?? ""} onChange={set("rationale")}
                  placeholder="e.g. spath on 500 live events: country_code present on 39%, ISO alpha-2 codes" />
      </label>
      <div className="cluster" style={{ gap: 8, marginTop: 10 }}>
        <button className="primary" disabled={!ready || add.isPending} onClick={() => add.mutate(body)}>
          {add.isPending ? "Publishing…" : "Publish mapping"}
        </button>
        <button className="ghost" onClick={() => setOpen(false)}>Cancel</button>
        <span className="t-muted text-sm">Published immediately with analyst provenance and confidence 0.95.</span>
      </div>
    </div>
  );
}

/* ---------- admin: per-row actions ---------- */

function RowActions({
  table, id, vocab, current, onDone,
}: { table: "event_bindings" | "field_bindings"; id: string; vocab: Vocab; current: { value_format?: string | null; class_key?: string | null }; onDone: () => void }) {
  const [editing, setEditing] = useState(false);
  const [val, setVal] = useState<string>(table === "field_bindings" ? (current.value_format ?? "") : (current.class_key ?? ""));
  const edit = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      api(`/ontology/bindings/${table}/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
    onSuccess: () => { setEditing(false); onDone(); },
  });
  const retire = useMutation({
    mutationFn: (reason: string) =>
      api(`/ontology/bindings/${table}/${id}/retire`, { method: "POST", body: JSON.stringify({ reason }) }),
    onSuccess: onDone,
  });
  const err = edit.error ?? retire.error;
  if (editing) {
    const options = table === "field_bindings" ? vocab.value_formats : vocab.class_keys;
    return (
      <span className="cluster" style={{ gap: 6 }}>
        <select value={val} onChange={(e) => setVal(e.target.value)}>
          {table === "field_bindings" && <option value="">— none —</option>}
          {options.map((o) => <option key={o} value={o}>{o}</option>)}
        </select>
        <button className="primary" disabled={edit.isPending}
                onClick={() => edit.mutate(table === "field_bindings" ? { value_format: val || null } : { class_key: val })}>
          {edit.isPending ? "Saving…" : "Save"}
        </button>
        <button className="ghost" onClick={() => setEditing(false)}>Cancel</button>
      </span>
    );
  }
  return (
    <span className="cluster" style={{ gap: 6 }}>
      {err != null && <span className="t-danger text-sm" title={String((err as any)?.message ?? err)}>failed</span>}
      <button className="ghost" onClick={() => setEditing(true)} title={table === "field_bindings" ? "Change the value format" : "Change the event class"}>
        {table === "field_bindings" ? "Edit format" : "Edit class"}
      </button>
      <button className="ghost danger" disabled={retire.isPending}
              title="Deprecate this mapping; open proposals on it are closed and rules that used it keep their drift banner until recompiled"
              onClick={() => {
                const reason = window.prompt("Retire this mapping — why? (recorded as evidence)");
                if (reason !== null) retire.mutate(reason);
              }}>
        {retire.isPending ? "Retiring…" : "Retire"}
      </button>
    </span>
  );
}

/* ---------- cross-asset identity joins ---------- */

type IdentityLink = {
  link_id: string;
  from_asset_id: string;
  from_canonical_field: string;
  to_asset_id: string;
  to_canonical_field: string;
  provenance: string;
  status: string;
  confidence: number | null;
  evidence: Record<string, any> | null;
  created_at: string;
};

/** "Field X here names the same identity as field Y on another source" —
 *  the join that lets a hunt carry facts (real client IP, user_id, geo) across
 *  assets. */
function IdentityLinks({ assetId, links, admin, onDone }: { assetId: string; links: IdentityLink[]; admin: Vocab | null; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState<Record<string, string>>({});
  const set = (k: string) => (e: { target: { value: string } }) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const add = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      api(`/ontology/identity-links`, { method: "POST", body: JSON.stringify(body) }),
    onSuccess: () => { setForm({}); setOpen(false); onDone(); },
  });
  const revoke = useMutation({
    mutationFn: ({ id, reason }: { id: string; reason: string }) =>
      api(`/ontology/identity-links/${id}/revoke`, { method: "POST", body: JSON.stringify({ reason }) }),
    onSuccess: onDone,
  });
  const ready = !!(form.from_canonical_field && form.to_asset_id?.trim() && form.to_canonical_field && form.rationale?.trim());
  return (
    <div className="card flush" style={{ marginTop: 20 }}>
      <div className="card-section-head">
        <span>Identity joins — which field here names the same identity as a field on another source</span>
        <span className="t-muted text-sm">{links.length}</span>
      </div>
      <div className="table-wrap">
      <table className="table">
        <thead>
          <tr>
            <th>Field on this asset</th>
            <th>Same identity on</th>
            <th>Conf.</th>
            <th>How it was verified</th>
            <th>Since</th>
            {admin && <th></th>}
          </tr>
        </thead>
        <tbody>
          {links.map((l) => {
            const here = l.from_asset_id === assetId;
            const mine = here ? l.from_canonical_field : l.to_canonical_field;
            const other = here ? l.to_asset_id : l.from_asset_id;
            const otherField = here ? l.to_canonical_field : l.from_canonical_field;
            return (
              <tr key={l.link_id}>
                <td><code>{mine}</code></td>
                <td><Link to={`/assets/${encodeURIComponent(other)}`}>{other}</Link> · <code>{otherField}</code></td>
                <td><Conf value={l.confidence} /></td>
                <td className="text-sm" style={{ maxWidth: 460 }}>{l.evidence?.rationale ?? <span className="t-muted">—</span>}</td>
                <td title={fmtDateTime(l.created_at)}>{relTime(l.created_at)}</td>
                {admin && (
                  <td>
                    <button className="ghost danger" disabled={revoke.isPending}
                            onClick={() => { const reason = window.prompt("Revoke this join — why? (recorded as evidence)"); if (reason !== null) revoke.mutate({ id: l.link_id, reason }); }}>
                      Revoke
                    </button>
                  </td>
                )}
              </tr>
            );
          })}
          {links.length === 0 && (
            <tr><td colSpan={admin ? 6 : 5} className="t-muted">No published identity joins for this asset.</td></tr>
          )}
        </tbody>
      </table>
      </div>
      {admin && (
        <div style={{ padding: "10px 16px 14px" }}>
          {add.error != null && <ErrorBanner error={add.error} />}
          {revoke.error != null && <ErrorBanner error={revoke.error} />}
          {!open ? (
            <button className="ghost" onClick={() => setOpen(true)}>Add identity join</button>
          ) : (
            <>
              <div className="cluster" style={{ gap: 12, alignItems: "flex-end", flexWrap: "wrap" }}>
                <label className="text-sm"><div className="field-label">Field on this asset</div>
                  <select value={form.from_canonical_field ?? ""} onChange={set("from_canonical_field")}>
                    <option value="">— choose —</option>
                    {admin.canonical_fields.map((c) => <option key={c} value={c}>{c}</option>)}
                  </select></label>
                <label className="text-sm"><div className="field-label">Other asset</div>
                  <input value={form.to_asset_id ?? ""} onChange={set("to_asset_id")} placeholder="splunk:idp" style={{ minWidth: 200 }} /></label>
                <label className="text-sm"><div className="field-label">Field on the other asset</div>
                  <select value={form.to_canonical_field ?? ""} onChange={set("to_canonical_field")}>
                    <option value="">— choose —</option>
                    {admin.canonical_fields.map((c) => <option key={c} value={c}>{c}</option>)}
                  </select></label>
              </div>
              <label className="text-sm" style={{ display: "block", marginTop: 10 }}>
                <div className="field-label">How did you verify the two fields name the same identity? (required, recorded as evidence)</div>
                <textarea rows={2} style={{ width: "100%" }} value={form.rationale ?? ""} onChange={set("rationale")}
                          placeholder="e.g. 3 users spot-checked: this asset's cs_username equals the other asset's actor.alternateId within the same minute" />
              </label>
              <div className="cluster" style={{ gap: 8, marginTop: 10 }}>
                <button className="primary" disabled={!ready || add.isPending}
                        onClick={() => add.mutate({
                          from_asset_id: assetId, from_canonical_field: form.from_canonical_field,
                          to_asset_id: form.to_asset_id.trim(), to_canonical_field: form.to_canonical_field,
                          rationale: form.rationale.trim(),
                        })}>
                  {add.isPending ? "Publishing…" : "Publish join"}
                </button>
                <button className="ghost" onClick={() => setOpen(false)}>Cancel</button>
                <span className="t-muted text-sm">Published immediately with analyst provenance and confidence 0.95.</span>
              </div>
            </>
          )}
        </div>
      )}
    </div>
  );
}

export default function OntologyAssetDetail() {
  const { assetId = "" } = useParams();
  const canAdmin = useCan("admin");
  const qc = useQueryClient();
  const [lifecycle, setLifecycle] = useState("published");
  const enc = encodeURIComponent(assetId);

  const asset = useQuery<Asset>({
    queryKey: ["ontology-asset", assetId],
    queryFn: () => api(`/ontology/assets/${enc}`),
  });
  const bindings = useQuery<{ event_bindings: EventBinding[]; field_bindings: FieldBinding[]; identity_links?: IdentityLink[] }>({
    queryKey: ["ontology-bindings", assetId, lifecycle],
    queryFn: () => api(`/ontology/assets/${enc}/bindings?status=${lifecycle}`),
  });
  const vocab = useQuery<Vocab>({
    queryKey: ["ontology-vocab"],
    queryFn: () => api(`/ontology/vocab`),
    enabled: canAdmin,
  });
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["ontology-asset", assetId] });
    qc.invalidateQueries({ queryKey: ["ontology-bindings", assetId] });
    qc.invalidateQueries({ queryKey: ["ontology-assets"] });
    qc.invalidateQueries({ queryKey: ["ontology-proposals"] });
    qc.invalidateQueries({ queryKey: ["ontology-proposals-summary"] });
  };

  if (asset.isLoading) return <Loading />;
  if (asset.error) return <ErrorBanner error={asset.error} />;
  const a = asset.data!;
  const admin = canAdmin && vocab.data ? vocab.data : null;
  const canAct = admin != null && lifecycle === "published";

  return (
    <div>
      <PageHeader
        title={a.asset_id}
        subtitle={
          <>
            <Badge kind={a.registry_status === "curated" ? "success" : a.registry_status === "disabled" ? "disabled" : "neutral"}>{a.registry_status}</Badge>{" "}
            {a.identity_realm && <Badge kind="info">{a.identity_realm} realm</Badge>}{" "}
            <Badge kind="neutral">sensitivity: {a.sensitivity}</Badge>{" "}
            {a.profile_priority != null && (
              <><Badge kind="info">profile priority {a.profile_priority}</Badge>{" "}</>
            )}
            {a.family_key && <Badge kind="neutral">family: {a.family_key}</Badge>}{" "}
            <code className="text-sm">{a.selector}</code>
            {a.published_in_release != null && (
              <span className="t-muted text-sm"> · release #{a.published_in_release}</span>
            )}
          </>
        }
        actions={<><Link className="ghost" to="/review">← All assets</Link>{" "}<Link className="ghost" to="/">Map</Link></>}
      />

      <ProfileNotes a={a} />
      {admin && <AssetControls a={a} vocab={admin} onSaved={refresh} />}

      <div style={{ marginBottom: 14, display: "flex", alignItems: "center", gap: 14, flexWrap: "wrap" }}>
        <span>
          <label className="t-muted text-sm" style={{ marginRight: 8 }}>Lifecycle:</label>
          <select value={lifecycle} onChange={(e) => setLifecycle(e.target.value)}>
            {LIFECYCLE.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
        </span>
        {admin && <AddMapping assetId={a.asset_id} vocab={admin} onAdded={refresh} />}
      </div>

      {bindings.error && <ErrorBanner error={bindings.error} />}

      <div className="card flush" style={{ marginBottom: 20 }}>
        <div className="card-section-head">
          <span>Event bindings — what each raw event type means</span>
          <span className="t-muted text-sm">{bindings.data?.event_bindings?.length ?? 0}</span>
        </div>
        <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th>Raw value</th>
              <th>Event class</th>
              <th>Conf.</th>
              <th>Provenance</th>
              <th>Caveat</th>
              <th>Last verified</th>
              {canAct && <th></th>}
            </tr>
          </thead>
          <tbody>
            {(bindings.data?.event_bindings ?? []).map((b) => (
              <tr key={b.binding_id}>
                <td>
                  <code className="text-sm">{b.discriminator_value}</code>
                  <div className="t-muted text-sm">{b.discriminator_field}</div>
                </td>
                <td title={b.class_description}>
                  <code>{b.class_key}</code>
                </td>
                <td><Conf value={b.confidence} /></td>
                <td><Badge kind={PROVENANCE_BADGE[b.provenance] ?? "neutral"}>{b.provenance.replaceAll("_", " ")}</Badge></td>
                <td className="text-sm" style={{ maxWidth: 360 }}>
                  {b.evidence?.caveat
                    ? <span className="t-danger">{b.evidence.caveat}</span>
                    : (b.drift_streak ?? 0) > 0
                      ? <span className="t-danger">no live events in {b.drift_streak} consecutive sweep{b.drift_streak === 1 ? "" : "s"}</span>
                      : <span className="t-muted">—</span>}
                </td>
                <td title={fmtDateTime(b.last_verified_at)}>
                  {b.last_verified_at ? relTime(b.last_verified_at) : <span className="t-muted">never</span>}
                </td>
                {canAct && (
                  <td><RowActions table="event_bindings" id={b.binding_id} vocab={admin!} current={{ class_key: b.class_key }} onDone={refresh} /></td>
                )}
              </tr>
            ))}
            {(bindings.data?.event_bindings ?? []).length === 0 && (
              <tr><td colSpan={canAct ? 7 : 6} className="t-muted">No {lifecycle} event bindings.</td></tr>
            )}
          </tbody>
        </table>
        </div>
      </div>

      <div className="card flush">
        <div className="card-section-head">
          <span>Field bindings — where each canonical field lives</span>
          <span className="t-muted text-sm">{bindings.data?.field_bindings?.length ?? 0}</span>
        </div>
        <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th>Canonical field</th>
              <th>Raw source path</th>
              <th>Format</th>
              <th>Type</th>
              <th title="latest measured coverage / baseline at publish">Coverage</th>
              <th>Conf.</th>
              <th>Last verified</th>
              {canAct && <th></th>}
            </tr>
          </thead>
          <tbody>
            {(bindings.data?.field_bindings ?? []).map((b) => (
              <tr key={b.binding_id}>
                <td>
                  <code>{b.canonical_field}</code>
                  {b.class_key && <div className="t-muted text-sm">{b.class_key}</div>}
                </td>
                <td>
                  <code className="text-sm">{b.source_path}</code>
                  {b.evidence?.caveat && <div className="t-danger text-sm" style={{ maxWidth: 380 }}>{b.evidence.caveat}</div>}
                </td>
                <td>{b.value_format ?? <span className="t-muted">—</span>}</td>
                <td>{b.observed_type ?? <span className="t-muted">—</span>}</td>
                <td><CoverageCell b={b} /></td>
                <td><Conf value={b.confidence} /></td>
                <td title={fmtDateTime(b.last_verified_at)}>
                  {b.last_verified_at ? relTime(b.last_verified_at) : <span className="t-muted">never</span>}
                </td>
                {canAct && (
                  <td><RowActions table="field_bindings" id={b.binding_id} vocab={admin!} current={{ value_format: b.value_format }} onDone={refresh} /></td>
                )}
              </tr>
            ))}
            {(bindings.data?.field_bindings ?? []).length === 0 && (
              <tr><td colSpan={canAct ? 8 : 7} className="t-muted">No {lifecycle} field bindings.</td></tr>
            )}
          </tbody>
        </table>
        </div>
      </div>

      <IdentityLinks assetId={a.asset_id} links={bindings.data?.identity_links ?? []} admin={canAct ? admin : null} onDone={refresh} />
    </div>
  );
}
