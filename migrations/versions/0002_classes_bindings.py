"""Event-class catalog and per-asset event / field bindings.

- ontology.event_classes: the FIXED, curated catalog of normalized behaviours
  (authentication.logon_success, account_change.password_change, ...). OCSF class / activity ids
  are labels for a vocabulary outsiders recognise, not a compliance target. canonical_fields is the
  per-class field template that makes coverage gaps queryable. analyst_terms carries aliases so
  intent phrasing resolves to a class. risk_tier is the hunting priority of the BEHAVIOUR;
  external_refs holds citations and any crosswalk names for the class. New classes are ALWAYS
  analyst-gated — a model may propose one, never create one.
- ontology.event_bindings: one row per (asset, discriminator field, discriminator value) → class.
- ontology.field_bindings: canonical field ↔ raw source path per asset, optionally class-scoped.
  value_format is a fixed vocabulary so two sources carrying the same concept in different shapes
  are told apart. coverage_ratio is the latest measurement; baseline_coverage the value at
  publish time; drift_streak counts consecutive drifted sweeps.

Both binding tables carry the full lifecycle with per-row provenance / confidence / evidence and a
partial UNIQUE index guaranteeing at most one PUBLISHED truth per fact.

Revision ID: 0002_classes_bindings
Revises: 0001_schema
"""

from alembic import op

revision = "0002_classes_bindings"
down_revision = "0001_schema"
branch_labels = None
depends_on = None

LIFECYCLE = (
    "discovered",
    "llm_proposed",
    "machine_validated",
    "analyst_confirmed",
    "published",
    "deprecated",
)
PROVENANCES = ("discovery_llm", "analyst", "imported_mapping", "imported_knowledge")
RISK_TIERS = ("critical", "high", "medium", "low")
VALUE_FORMATS = (
    "iso3166_alpha2",
    "country_name",
    "ip_address",
    "hostname",
    "email",
    "url_path",
    "uuid",
    "epoch_seconds",
    "iso8601",
    "enum",
    "free_text",
)


def sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE ontology.event_classes (
            class_key        TEXT PRIMARY KEY,
            category         TEXT NOT NULL,
            ocsf_class_uid   INT,
            ocsf_activity_id INT,
            description      TEXT NOT NULL,
            canonical_fields JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            analyst_terms    TEXT[] NOT NULL DEFAULT '{{}}',
            risk_tier        TEXT CHECK (risk_tier IS NULL OR risk_tier IN ({sql_list(RISK_TIERS)})),
            external_refs    JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            status           TEXT NOT NULL DEFAULT 'active'
                             CHECK (status IN ('active', 'deprecated')),
            seeded           BOOLEAN NOT NULL DEFAULT true,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE TABLE ontology.event_bindings (
            binding_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            asset_id              TEXT NOT NULL REFERENCES ontology.telemetry_assets(asset_id),
            discriminator_field   TEXT NOT NULL,
            discriminator_value   TEXT NOT NULL,
            class_key             TEXT NOT NULL REFERENCES ontology.event_classes(class_key),
            status                TEXT NOT NULL DEFAULT 'discovered'
                                  CHECK (status IN ({sql_list(LIFECYCLE)})),
            confidence            NUMERIC(3,2),
            outcome_score         NUMERIC(3,2),
            drift_streak          SMALLINT NOT NULL DEFAULT 0,
            provenance            TEXT NOT NULL CHECK (provenance IN ({sql_list(PROVENANCES)})),
            evidence              JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            proposed_by           TEXT,
            reviewed_by           TEXT,
            published_in_release  BIGINT REFERENCES ontology.releases(release_id),
            superseded_in_release BIGINT REFERENCES ontology.releases(release_id),
            last_verified_at      TIMESTAMPTZ,
            created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE UNIQUE INDEX idx_event_bindings_published_unique
            ON ontology.event_bindings (asset_id, discriminator_field, discriminator_value)
            WHERE status = 'published';
        CREATE INDEX idx_event_bindings_asset ON ontology.event_bindings (asset_id, status);
        CREATE INDEX idx_event_bindings_class ON ontology.event_bindings (class_key, status);

        CREATE TABLE ontology.field_bindings (
            binding_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            asset_id              TEXT NOT NULL REFERENCES ontology.telemetry_assets(asset_id),
            class_key             TEXT REFERENCES ontology.event_classes(class_key),
            canonical_field       TEXT NOT NULL,
            source_path           TEXT NOT NULL,
            value_format          TEXT CHECK (value_format IS NULL OR value_format IN ({sql_list(VALUE_FORMATS)})),
            observed_type         TEXT,
            coverage_ratio        NUMERIC(5,4),
            baseline_coverage     NUMERIC(5,4),
            drift_streak          SMALLINT NOT NULL DEFAULT 0,
            status                TEXT NOT NULL DEFAULT 'discovered'
                                  CHECK (status IN ({sql_list(LIFECYCLE)})),
            confidence            NUMERIC(3,2),
            outcome_score         NUMERIC(3,2),
            provenance            TEXT NOT NULL CHECK (provenance IN ({sql_list(PROVENANCES)})),
            evidence              JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            proposed_by           TEXT,
            reviewed_by           TEXT,
            published_in_release  BIGINT REFERENCES ontology.releases(release_id),
            superseded_in_release BIGINT REFERENCES ontology.releases(release_id),
            last_verified_at      TIMESTAMPTZ,
            created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        -- class_key NULL means "applies to every class on the asset"; COALESCE folds NULL into the
        -- uniqueness so an asset-wide binding and a class-scoped binding for the same canonical
        -- field can coexist, but two published asset-wide bindings for one field cannot.
        CREATE UNIQUE INDEX idx_field_bindings_published_unique
            ON ontology.field_bindings (asset_id, COALESCE(class_key, ''), canonical_field)
            WHERE status = 'published';
        CREATE INDEX idx_field_bindings_asset ON ontology.field_bindings (asset_id, status);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS ontology.field_bindings;
        DROP TABLE IF EXISTS ontology.event_bindings;
        DROP TABLE IF EXISTS ontology.event_classes;
        """
    )
