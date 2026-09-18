# ADR 0002 — The adapter owns query syntax, path semantics and budgets

**Status:** accepted

## Context
The discovery loop needs to sample, count and probe telemetry in several stores. Early versions
built query text in the callers and branched on the vendor at 57 call sites.

## Decision
`BaseAdapter` is the only place query text exists. Callers hold opaque expression strings produced
by `shape_expr` / `exists_expr` / `family_expr` / `and_expr` and pass them back. Stored
`source_path` values are adapter-native. Charset gates, row caps, windows and timeouts are applied
inside the adapter.

## Consequences
- Adding a store is one class with ten methods and a set of golden-string tests.
- A binding learned through one adapter is not automatically valid through another adapter for the
  same vendor (the paths differ); the knowledge corpus carries paths per adapter.
- Callers cannot accidentally smuggle sampled data into a query.
