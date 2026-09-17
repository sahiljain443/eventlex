"""Knowledge sources and the application inventory.

- ontology.knowledge_sources: what was imported from where, at which revision. A source is a URL
  (vendor documentation, an internal catalog export) or a file in the knowledge corpus. Sources
  can be recorded as 'unadopted' — a standard that exists but is not followed — so the ontology can
  state that fact instead of searching for fields that never appear.
- ontology.applications / ontology.application_services: a generic application inventory (the shape
  of a Backstage-style catalog export): which application a service belongs to, its criticality,
  owner and compliance scope, and the log-source patterns each service emits under. Contacts are a
  free-form JSONB object so any chat / ticketing system fits.

Revision ID: 0005_knowledge_applications
Revises: 0004_measurements
"""

from alembic import op

revision = "0005_knowledge_applications"
down_revision = "0004_measurements"
branch_labels = None
depends_on = None

KNOWLEDGE_KINDS = ("url", "file")
KNOWLEDGE_STATUSES = ("active", "unadopted", "deprecated")


def sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE ontology.knowledge_sources (
            source_key         TEXT PRIMARY KEY,
            kind               TEXT NOT NULL CHECK (kind IN ({sql_list(KNOWLEDGE_KINDS)})),
            locator            TEXT NOT NULL,
            title              TEXT NOT NULL,
            purpose            TEXT NOT NULL,
            status             TEXT NOT NULL DEFAULT 'active'
                               CHECK (status IN ({sql_list(KNOWLEDGE_STATUSES)})),
            revision           TEXT,
            fetched_at         TIMESTAMPTZ,
            last_imported_at   TIMESTAMPTZ,
            last_import_run_id UUID REFERENCES ontology.discovery_runs(run_id),
            facts              JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            notes              TEXT,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE TABLE ontology.applications (
            app_id            TEXT PRIMARY KEY,
            name              TEXT NOT NULL,
            parent_app_id     TEXT,
            is_subsection     BOOLEAN NOT NULL DEFAULT false,
            tier              TEXT,
            exposure          TEXT,
            category          TEXT,
            business_unit     TEXT,
            audiences         TEXT[] NOT NULL DEFAULT '{{}}',
            data_sensitivity  TEXT[] NOT NULL DEFAULT '{{}}',
            compliance        TEXT[] NOT NULL DEFAULT '{{}}',
            lifecycle         TEXT,
            owner             TEXT,
            description       TEXT,
            source_key        TEXT REFERENCES ontology.knowledge_sources(source_key),
            evidence          JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE TABLE ontology.application_services (
            service_id      TEXT PRIMARY KEY,
            app_id          TEXT NOT NULL REFERENCES ontology.applications(app_id) ON DELETE CASCADE,
            name            TEXT NOT NULL,
            repo            TEXT,
            repo_url        TEXT,
            group_name      TEXT,
            service_type    TEXT,
            tier            TEXT,
            owner           TEXT,
            contacts        JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            department      TEXT,
            artifact_type   TEXT,
            lifecycle       TEXT,
            compliance      TEXT[] NOT NULL DEFAULT '{{}}',
            source_patterns TEXT[] NOT NULL DEFAULT '{{}}',
            live_source     JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            evidence        JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX idx_application_services_app ON ontology.application_services (app_id);
        CREATE INDEX idx_application_services_repo ON ontology.application_services (repo);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS ontology.application_services;
        DROP TABLE IF EXISTS ontology.applications;
        DROP TABLE IF EXISTS ontology.knowledge_sources;
        """
    )
