# 1. Concepts

**Telemetry asset** — one queryable slice of a store: a Splunk index, a Datadog `source:` or
`service:`, a table. Identified as `source:scope` (`splunk:idp`). Has a *selector* (the query prefix
that scopes it), an optional *family key* (the field that splits it into record families), a
*sensitivity*, and an *identity realm*.

**Record family** — events inside one asset that share a shape (Splunk `sourcetype`). A scope can
mix real activity logs with inventory snapshots; profiling and coverage are measured per family so
a 98 % field on one family is not reported as 40 % across the mix.

**Event class** — a behaviour named once that many sources can express:
`authentication.logon_failure`, `account_change.mfa_factor_change`, `cloud.audit_tamper`. The
catalog is fixed and curated; a model may propose a new class, never create one.

**Discriminator** — the raw field whose value tells event types apart (`eventType`, `data.type`,
`eventName`) and one of its values.

**Event binding** — `asset + discriminator field + discriminator value → class`. The row that lets
"failed login" resolve to `data.type IN ("f", "fp", "fu")` on one asset and
`eventType="user.session.start" AND outcome.result="FAILURE"`-style facts on another.

**Canonical field** — a role: `actor_user`, `src_ip`, `geo_country`, `target`, `tenant_id`… The
vocabulary is small, shared by adapters, the proposer and consumers, and extensible through the
catalog.

**Field binding** — `asset (+ optional class) + canonical field ← raw path`, with a **value format**
(`iso3166_alpha2` vs `country_name`, `ip_address`, `email`, …) and a **coverage ratio** measured on
real events.

**Identity realm** — whose identity an event is about: `external` (customers, partners) or
`internal` (workforce). Configuration, never inferred; it keeps customer behaviour from being
correlated into employee investigations by accident.

**Proposal** — every change to trusted state passes through the docket as a proposal in a **lane**:
`mapping`, `concept`, `conflict`, `drift`, `outcome`, `auto_published`, `failed_checks`.

**Release** — a monotonic version number. Consumers pin to it.

**Consumer pin** — "artifact X version N was built against release R using these bindings". When
re-verification finds drift in one of them, the pin is stamped so the consumer can react.

**Drift** — a published binding whose live measurement no longer matches its baseline (event type
gone, coverage collapsed) on two consecutive same-weekday sweeps.

**Caveat** — an analyst's warning about how a field may be *read* ("this address is the load
balancer, not the client"). Rendered to consumers next to the binding.
