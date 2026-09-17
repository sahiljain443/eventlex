"""eventlex schema — releases, identity realms, discovery runs, telemetry assets.

The ontology is a metadata graph stored relationally: a fixed catalog of event classes plus
per-asset binding rows that project raw discriminators and fields onto it, versioned by lightweight
release ranges and continuously re-verified against live data.

- ontology.releases: monotonic publish counter. Bindings carry published_in_release /
  superseded_in_release ranges instead of full snapshots.
- ontology.identity_realms: trusted configuration, never inferred. Created empty; the application
  seeds it from the realms catalog at startup so the vocabulary lives in one place.
- ontology.telemetry_assets: one row per source:scope. ``source`` is the key of the registered
  source adapter (no fixed vendor list); ``selector`` is the adapter-native query prefix that
  scopes the asset; ``family_key`` names the field that splits a scope into record families (for
  Splunk, ``sourcetype``). registry_status='discovered' rows come from the census; 'curated' rows
  are hand-verified. sensitivity defaults 'high': an asset nobody vetted never has sample VALUES
  shown to a model until an administrator downgrades it.
- ontology.discovery_runs: audit log for every scheduled job, with an explicit budget_used record
  so silent truncation is visible.

Revision ID: 0001_schema
Revises: None
"""

from alembic import op

revision = "0001_schema"
down_revision = None
branch_labels = None
depends_on = None

RUN_TYPES = ("census", "profile", "reverify", "targeted", "feedback", "knowledge_import")
RUN_STATUSES = ("running", "complete", "failed")
TRIGGERS = ("scheduled", "on_demand", "backfill")
ASSET_STATUSES = ("discovered", "catalogued", "registered", "curated", "disabled")
SENSITIVITIES = ("low", "medium", "high", "restricted")


def sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute(
        f"""
        CREATE EXTENSION IF NOT EXISTS pgcrypto;
        CREATE SCHEMA IF NOT EXISTS ontology;

        CREATE TABLE ontology.releases (
            release_id     BIGSERIAL PRIMARY KEY,
            status         TEXT NOT NULL DEFAULT 'published'
                           CHECK (status IN ('published', 'superseded')),
            summary        TEXT NOT NULL,
            published_by   TEXT NOT NULL,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE TABLE ontology.identity_realms (
            realm_key         TEXT PRIMARY KEY,
            description       TEXT NOT NULL,
            sensitivity_notes TEXT
        );

        CREATE TABLE ontology.discovery_runs (
            run_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            run_type          TEXT NOT NULL CHECK (run_type IN ({sql_list(RUN_TYPES)})),
            source            TEXT,
            status            TEXT NOT NULL DEFAULT 'running'
                              CHECK (status IN ({sql_list(RUN_STATUSES)})),
            assets_touched    INT NOT NULL DEFAULT 0,
            proposals_created INT NOT NULL DEFAULT 0,
            budget_used       JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            error             TEXT,
            triggered_by      TEXT NOT NULL CHECK (triggered_by IN ({sql_list(TRIGGERS)})),
            started_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            finished_at       TIMESTAMPTZ
        );

        CREATE TABLE ontology.telemetry_assets (
            asset_id                   TEXT PRIMARY KEY,
            source                     TEXT NOT NULL,
            scope                      TEXT NOT NULL,
            registry_status            TEXT NOT NULL DEFAULT 'discovered'
                                       CHECK (registry_status IN ({sql_list(ASSET_STATUSES)})),
            selector                   TEXT,
            family_key                 TEXT,
            identity_realm             TEXT REFERENCES ontology.identity_realms(realm_key),
            sensitivity                TEXT NOT NULL DEFAULT 'high'
                                       CHECK (sensitivity IN ({sql_list(SENSITIVITIES)})),
            owner                      TEXT,
            tags                       TEXT[] NOT NULL DEFAULT '{{}}',
            observed_volume_per_hour   NUMERIC,
            observed_freshness_minutes NUMERIC,
            discovery_window           TEXT NOT NULL DEFAULT '24h',
            profile_notes              JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            profile_priority           SMALLINT,
            profile_requested_at       TIMESTAMPTZ,
            reverify_suspect_until     TIMESTAMPTZ,
            last_discovery_run_id      UUID REFERENCES ontology.discovery_runs(run_id),
            last_verified_at           TIMESTAMPTZ,
            published_in_release       BIGINT REFERENCES ontology.releases(release_id),
            superseded_in_release      BIGINT REFERENCES ontology.releases(release_id),
            created_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK (asset_id = source || ':' || scope),
            UNIQUE (source, scope)
        );
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS ontology.telemetry_assets;
        DROP TABLE IF EXISTS ontology.discovery_runs;
        DROP TABLE IF EXISTS ontology.identity_realms;
        DROP TABLE IF EXISTS ontology.releases;
        DROP SCHEMA IF EXISTS ontology;
        """
    )
