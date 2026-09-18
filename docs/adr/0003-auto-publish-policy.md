# ADR 0003 — Three auto-publish policies, structural by default

**Status:** accepted

## Context
Automatic publication of high-confidence, live-probed bindings removes most analyst toil, but each
retired guardrail has a concrete failure it used to prevent: a mis-profiled discriminator field, a
whole new behaviour appearing on a source unseen, an identity join key changing silently.

## Decision
Ship a `structural` policy (confidence floor **plus** structural gates) as the default; offer
`confidence_only` for teams who prefer to review the auto-published lane after the fact; offer
`none` for teams who want every change reviewed. Failed/inconclusive validation, conflicts and all
non-binding proposal types remain gated under every policy.

## Consequences
Under `confidence_only`, reviewability of the auto-published lane becomes the primary control, and
the proposer prompt tells the model that an inflated score is an unreviewed change, not optimism.
`retier_open_proposals` re-evaluates an existing queue when the policy changes, reusing recorded
validation rather than re-probing.
