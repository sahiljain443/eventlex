# 7. Reviewing the docket

The docket (`/review` in the UI, `GET /ontology/proposals?lane=…` in the API) is where trust is
granted. Every proposal carries a **plain-language block**: what was found, why it matters, whether a
hunter would ever search for it, and a suggested verdict — written deterministically for imports and
flags, by the model for discovery proposals.

## Lanes

| lane | what is in it | verdicts |
|---|---|---|
| `mapping` | a new or updated event / field binding waiting for a human | approve · reject |
| `concept` | a proposed **new event class** (always human) | approve · reject |
| `conflict` | a binding that disagrees with a published one for the same fact | approve (after retiring the other) · reject |
| `drift` | a published binding whose live measurement drifted | keep · retire |
| `outcome` | a binding every consumer built on it matched nothing with | keep · retire |
| `auto_published` | published automatically under the policy — review after the fact | approve (bless) · reject (deprecate) |
| `failed_checks` | grounding or probe failed | reject, or fix the source and re-profile |

## Verdicts and what they do

- **approve** publishes a new binding (or creates the class), or confirms an existing one in place —
  provenance `analyst`, confidence at least 0.95, caveat resolved. Confirmations do not mint a release.
- **reject** deprecates the target of an update, or closes a new proposal with no side effects.
- **keep** records your judgment on a flag and resets the drift streak; confidence and provenance are
  untouched — keeping a mapping through a noisy week is not verifying it.
- **retire** deprecates the flagged binding and supersedes proposals that targeted it.

A verdict that finds nothing to act on tells you why: the proposal is closed as *superseded* when
its binding was already retired or the class already exists, or stays open with
`conflicts_with_published` and the exact competing mapping when another published row blocks it.

Approvals in one sitting share a release (30-minute session window), so a docket of twenty verdicts
is one release, not twenty.

## Asset page

Per asset: sensitivity, realm, priority, disable, "profile now"; every binding with coverage,
baseline, streak, confidence, provenance and last verification; edit value format / class /
confidence; retire; add a manual binding with a **caveat**; declare and revoke identity joins with
another asset's field. Analyst **source notes** written here are rendered to every consumer ahead of
the bindings.

## Working the queue efficiently

1. Start with `conflict` and `drift` — they change what consumers read today.
2. Then `concept` — a new class unlocks bindings across every source.
3. Then `mapping`, highest risk tier first.
4. Skim `auto_published` weekly if you run `confidence_only`.
5. `failed_checks` is diagnostic: usually a wrong selector, an unfaceted attribute, or a dead feed.
