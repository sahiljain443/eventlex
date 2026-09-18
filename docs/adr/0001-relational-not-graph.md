# ADR 0001 — Relational Postgres, not a graph database

**Status:** accepted

## Context
An ontology is conceptually a graph. The obvious implementation is a graph store.

## Decision
Store the ontology in plain Postgres tables.

## Reasons
- It is a *metadata* graph: dozens of assets, tens of classes, thousands of bindings. Every consumer
  query is a fixed-shape 2–3 hop join known at design time; there is no variable-depth traversal.
- The trust machinery *is* the product: lifecycle state machines, partial unique indexes (one
  published truth per fact), CHECK vocabularies, foreign keys from consumer pins to releases,
  transactional publication. These are relational strengths.
- Operationally, every adopter already runs Postgres.

## Consequences
An *entity* graph (actual users ↔ sessions ↔ addresses ↔ devices, millions of nodes, "three hops
from this account") is a different problem and is out of scope. The schema keeps the door open:
`identity_key_bindings` records analyst-verified joins, and the dataset is small enough to export.
