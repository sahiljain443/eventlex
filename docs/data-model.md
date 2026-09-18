# Data model

All tables live in the `ontology` schema; the only extension required is `pgcrypto`
(`gen_random_uuid()`). Migrations are in `migrations/versions/0001…0006` and apply with
`eventlex db upgrade`.

```
releases ──────────────┐
                       │ published_in_release / superseded_in_release
identity_realms ◀── telemetry_assets ◀── event_bindings ──▶ event_classes
                           ▲     ▲                          ▲
                           │     └── field_bindings ─────────┘ (class_key nullable = asset-wide)
                           │
                       change_proposals ── target_table/target_id ──▶ (event|field)_bindings
                       identity_key_bindings (asset.field = asset.field)
                       binding_measurements / asset_measurements
                       binding_usage / consumer_pins
                       knowledge_sources ◀── applications ◀── application_services
                       discovery_runs · audit_log · llm_usage
```

## Core entities

**telemetry_assets** — one row per `source:scope`. `source` is the key of a registered adapter;
`selector` is the adapter-native prefix scoping every query (`index=idp`, `source:idp`);
`family_key` names the field that splits the scope into record families (Splunk `sourcetype`).
`registry_status`: `discovered` (census) → `catalogued` → `registered` (scope registry) →
`curated` (hand-verified) | `disabled`. `sensitivity` (`low|medium|high|restricted`, default `high`)
governs what the redactor may show a model. `identity_realm` is configuration, never inferred.
Profiling controls: `profile_priority`, `profile_requested_at`, `profile_notes` (analyst notes,
description, service-name pattern), `reverify_suspect_until`.

**event_classes** — the fixed catalog of behaviours (`authentication.logon_failure`,
`account_change.mfa_factor_change`, …). OCSF ids are labels; `canonical_fields` is the per-class
template `{field: {required: bool}}` that makes coverage gaps queryable; `analyst_terms` are aliases
for intent matching; `risk_tier` is the hunting priority of the behaviour; `external_refs` holds
citations and `crosswalks` (`{label: name}`) to other vocabularies. New classes are always
analyst-gated.

**event_bindings** — `(asset, discriminator_field, discriminator_value) → class_key`. The "parser
row": `eventType=user.session.start` on one asset and `data.type=s` on another both bind to
`authentication.logon_success`.

**field_bindings** — `canonical_field ← source_path` per asset, optionally class-scoped.
`value_format` (fixed vocabulary) and `coverage_ratio` / `baseline_coverage` / `drift_streak` make
"mapped" a measured, decaying claim rather than a constant.

Both binding tables carry the lifecycle `discovered → llm_proposed → machine_validated →
analyst_confirmed → published → deprecated`, `provenance` (`discovery_llm | analyst |
imported_mapping | imported_knowledge`), `confidence`, `outcome_score`, `evidence` JSONB,
`last_verified_at`, and a **partial unique index guaranteeing one published truth per fact**.

**releases** — a monotonic counter. Rows carry `published_in_release` / `superseded_in_release`
ranges rather than full snapshots. Analyst review sessions reuse one release for 30 minutes.

## Review and trust

**change_proposals** — the single funnel. `proposal_type` ∈ new/update event/field binding, new
event class, new identity link, deprecate, `reverify_ok`, `reverify_drift`, `outcome_low`.
`risk_tier` (`auto_publishable | analyst_gated`) is set by deterministic code from the auto-publish
policy. `review_lane` ∈ `mapping | concept | conflict | drift | outcome | auto_published |
failed_checks`. `status` ∈ `pending_validation | validated | auto_published | pending_review |
approved | rejected | superseded | kept | retired`. `validation_result` records probe outcomes
(`live: true/false/null`).

**binding_measurements / asset_measurements** — append-only history stamped with UTC weekday;
drift is judged against same-weekday history.

**identity_key_bindings** — analyst-declared joins between fields on different assets.

## Consumers

**consumer_pins** — `(consumer_kind, consumer_id, consumer_version)` → `release_id`,
`bindings_used` JSONB, `drift_detected_at`. **binding_usage** — append-only usage facts feeding
outcome feedback. Consumer ids are opaque text owned by your application.

## Knowledge and inventory

**knowledge_sources** (what was imported from where, at which revision; `status` may be
`unadopted` for standards that exist but are not followed), **applications** and
**application_services** (a generic Backstage-style inventory: owner, tier, compliance, contacts,
the log-source patterns a service emits under).

## Operations

**discovery_runs** (every job, with `budget_used`), **audit_log** (every API mutation),
**llm_usage** (optional token ledger).
