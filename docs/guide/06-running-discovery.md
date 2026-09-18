# 6. Running discovery

Every job is a named **action** that any scheduler can run through the CLI:

| action | what it does | suggested cadence |
|---|---|---|
| `census` | metadata-only inventory of every asset the credentials can see → `discovered` rows | weekly |
| `profile` | plan → profile up to N assets (samples, families, shapes, coverage, redaction, proposals, validation, publication) → finish | nightly |
| `reverify` | re-measure published bindings on due assets; raise drift; stamp consumer pins | nightly |
| `feedback` | score bindings from consumer outcomes (needs an `OutcomeSource`) | nightly |
| `knowledge_import` | probe and propose cited candidates from the corpus | on demand / after corpus edits |
| `sync_registry` | upsert the scope registry (also part of `bootstrap`) | on change |

```bash
eventlex discovery profile --json '{"triggered_by":"scheduled"}'
eventlex discovery profile_asset --json '{"asset_id":"splunk:idp"}'      # one asset, now
eventlex discovery knowledge_import --json '{"asset_ids":["splunk:idp"],"refresh":true}'
```

`deploy/scheduler/run.sh` is a minimal interval runner for the reference deployment; production
deployments use cron, a Kubernetes CronJob or a state machine. The `profile` action is plan → N ×
`profile_asset` → `finish_run`, so a Map state maps onto it directly.

## How the profiler picks assets

In order: the scope registry is synced; identity-realm assets due by cadence; assets an analyst asked
for (`POST /ontology/assets/{id}/profile` sets `profile_requested_at`); then by `profile_priority`.
Caps: `EVENTLEX_PROFILE_MAX_ASSETS_PER_RUN` (default 8), `EVENTLEX_PROFILE_PRIORITY_PER_RUN` (1),
`EVENTLEX_PROFILE_REPROFILE_AFTER_DAYS` (7), `EVENTLEX_PROFILE_CONCURRENCY` (3).

## What a profile run does to one asset

1. **Sample** — time-stratified (six equal slices of the window) so a measurement reflects the whole
   day, not the newest seconds of a firehose.
2. **Split families** — by the asset's `family_key` (Splunk `sourcetype`); each family gets its own
   discriminator and shapes so inventory snapshots do not pollute activity logs.
3. **Shapes** — server-side counts by discriminator where the adapter supports it, else derived from
   the sample.
4. **Field statistics** — path, type, coverage per family; store metadata prefixes skipped.
5. **Redact** — `compact_profile` keeps names/types/coverage; values only for enum-like fields on
   `low`/`medium` sensitivity assets.
6. **Propose** — one forced tool call to the provider (skipped with the `null` provider).
7. **Validate** — grounding (did the path/value appear?), type, live count probe, conflicts, dedupe.
8. **Publish** — the policy decides auto-publish vs docket; measurements recorded.

`profile_notes` on the asset records what the profiler concluded ("no event-type field identified",
"feed volume low") for humans.

## Re-verification

Identity-realm assets daily, others weekly, drifted assets daily until they recover
(`EVENTLEX_REVERIFY_MAX_ASSETS` per run). Coverage is compared with the binding's baseline and the
same-weekday history; two consecutive drifted sweeps raise a `reverify_drift` proposal. Event
bindings whose value produced zero live events are flagged the same way. A recovered measurement
auto-supersedes an open drift flag.

## Budgets

Every adapter call is bounded (windows, row caps, HTTP timeouts). Census caps new assets per run
(`EVENTLEX_CENSUS_MAX_NEW_ASSETS_PER_RUN`, default 50). Knowledge probes run in batches of 25 values.
Keep sensitivity at `high` until an owner has seen the profile.
