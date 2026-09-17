"""Consumer pins, audit log, optional LLM usage ledger.

- ontology.consumer_pins: a consuming application (a detection-rule compiler, an investigation
  assistant, a normalizer) records which ontology release and which bindings a given version of a
  given artifact was built against. Re-verification stamps drift_detected_at on every pin that
  includes a binding whose live measurement drifted, and clears it when the drift is resolved, so
  the consumer can show "the knowledge this was built on has changed" without polling.
- ontology.audit_log: every mutation through the API, who did it and from where.
- ontology.llm_usage: per-call token usage when a usage sink is enabled (off by default).

Revision ID: 0006_consumer_pins_audit_usage
Revises: 0005_knowledge_applications
"""

from alembic import op

revision = "0006_consumer_pins_audit_usage"
down_revision = "0005_knowledge_applications"
branch_labels = None
depends_on = None

AUDIT_OUTCOMES = ("success", "denied", "error")


def sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE ontology.consumer_pins (
            consumer_kind     TEXT NOT NULL,
            consumer_id       TEXT NOT NULL,
            consumer_version  TEXT NOT NULL,
            release_id        BIGINT REFERENCES ontology.releases(release_id),
            bindings_used     JSONB NOT NULL DEFAULT '[]'::jsonb,
            pinned_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            drift_detected_at TIMESTAMPTZ,
            PRIMARY KEY (consumer_kind, consumer_id, consumer_version)
        );
        CREATE INDEX idx_consumer_pins_bindings
            ON ontology.consumer_pins USING GIN (bindings_used jsonb_path_ops);
        CREATE INDEX idx_consumer_pins_drift
            ON ontology.consumer_pins (drift_detected_at) WHERE drift_detected_at IS NOT NULL;

        CREATE TABLE ontology.audit_log (
            audit_id      BIGSERIAL PRIMARY KEY,
            at            TIMESTAMPTZ NOT NULL DEFAULT now(),
            actor         TEXT NOT NULL,
            actor_role    TEXT,
            action        TEXT NOT NULL,
            resource_type TEXT NOT NULL,
            resource_id   TEXT,
            outcome       TEXT NOT NULL DEFAULT 'success' CHECK (outcome IN ({sql_list(AUDIT_OUTCOMES)})),
            before        JSONB,
            after         JSONB,
            source_ip     TEXT,
            user_agent    TEXT,
            request_id    TEXT
        );
        CREATE INDEX idx_audit_log_at ON ontology.audit_log (at DESC);
        CREATE INDEX idx_audit_log_resource ON ontology.audit_log (resource_type, resource_id);

        CREATE TABLE ontology.llm_usage (
            usage_id           BIGSERIAL PRIMARY KEY,
            at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
            provider           TEXT NOT NULL,
            model              TEXT NOT NULL,
            operation          TEXT,
            input_tokens       INT NOT NULL DEFAULT 0,
            output_tokens      INT NOT NULL DEFAULT 0,
            cache_read_tokens  INT NOT NULL DEFAULT 0,
            cache_write_tokens INT NOT NULL DEFAULT 0,
            latency_ms         INT,
            context            JSONB NOT NULL DEFAULT '{{}}'::jsonb
        );
        CREATE INDEX idx_llm_usage_at ON ontology.llm_usage (at DESC);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS ontology.llm_usage;
        DROP TABLE IF EXISTS ontology.audit_log;
        DROP TABLE IF EXISTS ontology.consumer_pins;
        """
    )
