# Trust model

The point of eventlex is that a consumer can trust a published binding. This page states exactly
what earns that trust and what can revoke it.

## Provenance ladder

| provenance | means | typical confidence |
|---|---|---|
| `analyst` | a human published, confirmed or edited it | ≥ 0.95 |
| `imported_mapping` | lifted from a curated mapping file you maintain | as declared, default 0.95 |
| `imported_knowledge` | a cited fact from a source of record (vendor docs, an internal catalog) **that a live probe confirmed** | 0.6 – 0.95 |
| `discovery_llm` | a model's proposal grounded in a redacted profile | model-scored; honest scoring is enforced by the prompt |

Confidence describes how sure we are of the *meaning*. Only a live probe says whether the fact
exists in *your* pipeline. Both are stored; only the probe can unlock automatic publication.

## Validation (deterministic, before anything publishes)

For an event binding: the discriminator field and value appeared in real samples; the value is
counted live (24 h, then a 168 h pass for rare-by-design behaviours); no published binding claims the
same fact with a different class. For a field binding: the path appeared in samples; observed type
matches the canonical role; coverage is measured inside the record family; no conflicting published
row. Every probe result is one of `live: true | false | null`; `null` (not probed / inconclusive) is
never treated as absence.

## Auto-publish policy (`EVENTLEX_AUTO_PUBLISH_POLICY`)

| policy | publishes without a human when… |
|---|---|
| `structural` (default) | confidence > floor (default 0.85) **and** none of the structural gates trip: first binding of this class on the asset; a discriminator field not yet published on the asset; an identity field (`actor_*`); field coverage below 0.5 |
| `confidence_only` | confidence > floor and the probe is `live: true` |
| `none` | never |

Regardless of policy, these are **always** analyst-gated: failed or inconclusive validation,
conflicts with a published row, new event classes, identity links, edits and deprecations of
published rows, and drift / outcome flags. Every auto-published row lands in the `auto_published`
lane of the docket and can be approved (blessed as `analyst`) or rejected (deprecated) after the
fact.

## Analyst verdicts

- **approve** — new_* proposals publish; update_* proposals confirm the target in place (provenance
  → analyst, confidence floor 0.95, caveat resolved). No release is minted for a confirmation.
- **reject** — update_* proposals deprecate the target; new_* proposals simply close.
- **keep / retire** — only for `reverify_drift` and `outcome_low` flags. Keep records the judgment
  and resets the streak without touching confidence or provenance; retire deprecates.

A verdict that finds nothing to act on is never stamped as if it did: the proposal is closed as
`superseded` when the world moved past it (binding already retired, class already exists), or stays
open with `conflicts_with_published` when a different published mapping of the same fact blocks it.

## Re-verification and drift

Identity-realm assets are re-swept daily, others weekly; a drifted asset is re-swept daily until it
recovers. Coverage is measured on a time-stratified sample and compared against the binding's
`baseline_coverage` and the same-weekday history; a `reverify_drift` proposal is raised after two
consecutive drifted sweeps. Drift is stamped onto every `consumer_pins` row that used the binding
and cleared when the analyst keeps it or the measurement recovers.

## What a consumer may rely on

- A `published` row was validated, has provenance, and is re-verified on a schedule.
- `release_id` is a stable version to pin; the pin tells you when that knowledge drifted.
- `value_format` is authoritative for the shape of literals compared against the field.
- Coverage is a measurement, not a promise: a 0.6 coverage field is missing on 40 % of events.
