# 13. Beyond security

Strip the vocabulary away and eventlex is a **semantic layer for machine event data with continuous
verification**: assets × a class catalog × bindings that carry confidence, coverage, value format and
provenance × a lifecycle × drift detection × release pins for consumers. Swap the catalog and the
consumer; keep the machinery.

| domain | classes look like | bindings say | drift catches | consumer |
|---|---|---|---|---|
| Observability / SRE | `deploy.started`, `config.changed`, `scale.event`, `error.burst`, `feature_flag.flipped` | where a deploy is recorded for service X and which field is the version | a team renames a log field and dashboards go quiet | incident-triage assistant |
| Data governance / PII discovery | `pii.email`, `pii.national_id`, `payment.pan`, `health.record` | which raw paths carry each category, with coverage | a new PII field appears in a stream | DLP policy generator, privacy impact assessment |
| Compliance continuous-control monitoring | `control.access_granted`, `control.log_retention_changed`, `control.mfa_enforced` | which source proves each control | evidence stops flowing | audit-evidence collector |
| Fraud & risk | `financial.payout_destination_change`, `financial.payment_refund`, `financial.balance_adjustment` | where money-movement events live and who acted | a payments service changes its event names | risk-rule generator |
| Product analytics | `tracking.signup_completed`, `tracking.checkout_started` | which warehouse column / event property carries each plan event | an event stops firing or a property's coverage collapses | question-to-SQL assistant |
| IT operations | application inventory + service → source lookup | which system emits this log and who owns it | — | on-call assistant |

## How to repurpose

1. Author `event_classes.yaml` for the domain and set `EVENTLEX_CATALOG_DIR`. Keep the naming
   discipline: a class is a behaviour named once that many sources express.
2. Extend `canonical_fields.yaml` and `value_formats.yaml` with the roles and shapes the domain
   needs (`service_name`, `version`, `record_count`, `currency`…).
3. Set `EVENTLEX_PROPOSER_DOMAIN_HINT` so the proposer knows what matters ("deployment, configuration
   and capacity-change semantics are the highest-value mappings").
4. Rename the realms if "external/internal identity" is not the right partition (e.g. `production`
   / `non_production` environments), or leave them unset.
5. Register adapters for the stores and point your consumer at the resolver.

The words change (analyst → steward, risk tier → priority); the trust model does not: probe before
publish, humans decide concepts, re-verify on a schedule, pin consumers to releases.
