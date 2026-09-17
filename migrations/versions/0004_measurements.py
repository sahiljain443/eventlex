"""Measurement history for re-verification and drift.

Append-only records of what each re-verification sweep measured: coverage per binding, volume and
shape composition per asset, stamped with the UTC weekday. Drift is judged against the SAME-WEEKDAY
history — workforce sources legitimately drop on weekends — and a slow decline is visible against
the binding's fixed baseline_coverage instead of yesterday's number.

Revision ID: 0004_measurements
Revises: 0003_proposals_usage_identity
"""

from alembic import op

revision = "0004_measurements"
down_revision = "0003_proposals_usage_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE ontology.binding_measurements (
            measurement_id BIGSERIAL PRIMARY KEY,
            binding_table  TEXT NOT NULL CHECK (binding_table IN ('event_bindings', 'field_bindings')),
            binding_id     UUID NOT NULL,
            measured_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            weekday        SMALLINT NOT NULL CHECK (weekday BETWEEN 0 AND 6),
            coverage       NUMERIC(5,4),
            denominator    INT,
            sample_method  TEXT,
            run_id         UUID REFERENCES ontology.discovery_runs(run_id)
        );
        CREATE INDEX idx_binding_measurements_binding
            ON ontology.binding_measurements (binding_table, binding_id, measured_at DESC);

        CREATE TABLE ontology.asset_measurements (
            measurement_id BIGSERIAL PRIMARY KEY,
            asset_id       TEXT NOT NULL REFERENCES ontology.telemetry_assets(asset_id),
            measured_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            weekday        SMALLINT NOT NULL CHECK (weekday BETWEEN 0 AND 6),
            volume_24h     BIGINT,
            sample_size    INT,
            composition    JSONB NOT NULL DEFAULT '{}'::jsonb,
            run_id         UUID REFERENCES ontology.discovery_runs(run_id)
        );
        CREATE INDEX idx_asset_measurements_asset
            ON ontology.asset_measurements (asset_id, measured_at DESC);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS ontology.asset_measurements;
        DROP TABLE IF EXISTS ontology.binding_measurements;
        """
    )
