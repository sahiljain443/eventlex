"""Change-proposal queue, binding usage facts, cross-asset identity links.

- ontology.change_proposals: the single funnel every mutation goes through. Discovery, imports and
  re-verification write proposals; deterministic code (never the model) assigns risk_tier per the
  auto-publish policy; validated 'auto_publishable' rows publish without a human, 'analyst_gated'
  rows wait in the review docket. review_lane is the deterministic queue label (mapping / concept /
  conflict / drift / outcome / auto_published / failed_checks). Auto-published facts stay fully
  reviewable after the fact.
- ontology.binding_usage: append-only (consumer, version) ↔ binding facts recorded when a consumer
  pins the ontology, so outcome feedback can score bindings from real consumer behaviour.
  Deliberately FK-free: usage history must survive the consumer being deleted. Consumer ids are
  opaque text — they belong to the consuming application.
- ontology.identity_key_bindings: "field X on asset A names the same identity as field Y on asset
  B". Nothing populates it automatically; every published row is an analyst's verified statement.

Revision ID: 0003_proposals_usage_identity
Revises: 0002_classes_bindings
"""

from alembic import op

revision = "0003_proposals_usage_identity"
down_revision = "0002_classes_bindings"
branch_labels = None
depends_on = None

PROPOSAL_TYPES = (
    "new_event_binding",
    "update_event_binding",
    "new_field_binding",
    "update_field_binding",
    "new_event_class",
    "new_identity_link",
    "deprecate_binding",
    "reverify_ok",
    "reverify_drift",
    "outcome_low",
)
PROPOSAL_RISK_TIERS = ("auto_publishable", "analyst_gated")
PROPOSAL_STATUSES = (
    "pending_validation",
    "validated",
    "auto_published",
    "pending_review",
    "approved",
    "rejected",
    "superseded",
    "kept",
    "retired",
)
REVIEW_LANES = ("mapping", "concept", "conflict", "drift", "outcome", "auto_published", "failed_checks")
IDENTITY_LINK_PROVENANCES = ("authoritative", "analyst_confirmed", "observed", "llm_suggested")
IDENTITY_LINK_STATUSES = ("suggested", "analyst_confirmed", "published", "revoked")


def sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE ontology.change_proposals (
            proposal_id       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            proposal_type     TEXT NOT NULL CHECK (proposal_type IN ({sql_list(PROPOSAL_TYPES)})),
            asset_id          TEXT REFERENCES ontology.telemetry_assets(asset_id),
            target_table      TEXT,
            target_id         UUID,
            payload           JSONB NOT NULL,
            rationale         TEXT NOT NULL,
            confidence        NUMERIC(3,2),
            risk_tier         TEXT NOT NULL CHECK (risk_tier IN ({sql_list(PROPOSAL_RISK_TIERS)})),
            review_lane       TEXT CHECK (review_lane IS NULL OR review_lane IN ({sql_list(REVIEW_LANES)})),
            validation_result JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            status            TEXT NOT NULL DEFAULT 'pending_validation'
                              CHECK (status IN ({sql_list(PROPOSAL_STATUSES)})),
            discovery_run_id  UUID REFERENCES ontology.discovery_runs(run_id),
            created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            resolved_at       TIMESTAMPTZ,
            resolved_by       TEXT
        );
        CREATE INDEX idx_change_proposals_queue
            ON ontology.change_proposals (status, risk_tier, created_at DESC);
        CREATE INDEX idx_change_proposals_lane
            ON ontology.change_proposals (review_lane, status, created_at DESC);
        CREATE INDEX idx_change_proposals_target
            ON ontology.change_proposals (target_table, target_id);

        CREATE TABLE ontology.binding_usage (
            binding_table    TEXT NOT NULL CHECK (binding_table IN ('event_bindings', 'field_bindings')),
            binding_id       UUID NOT NULL,
            consumer_kind    TEXT NOT NULL,
            consumer_id      TEXT NOT NULL,
            consumer_version TEXT NOT NULL,
            used_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (binding_table, binding_id, consumer_kind, consumer_id, consumer_version)
        );
        CREATE INDEX idx_binding_usage_consumer
            ON ontology.binding_usage (consumer_kind, consumer_id, consumer_version);

        CREATE TABLE ontology.identity_key_bindings (
            link_id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            from_asset_id        TEXT NOT NULL REFERENCES ontology.telemetry_assets(asset_id),
            from_canonical_field TEXT NOT NULL,
            to_asset_id          TEXT NOT NULL REFERENCES ontology.telemetry_assets(asset_id),
            to_canonical_field   TEXT NOT NULL,
            provenance           TEXT NOT NULL CHECK (provenance IN ({sql_list(IDENTITY_LINK_PROVENANCES)})),
            status               TEXT NOT NULL DEFAULT 'suggested'
                                 CHECK (status IN ({sql_list(IDENTITY_LINK_STATUSES)})),
            confidence           NUMERIC(3,2),
            evidence             JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS ontology.identity_key_bindings;
        DROP TABLE IF EXISTS ontology.binding_usage;
        DROP TABLE IF EXISTS ontology.change_proposals;
        """
    )
