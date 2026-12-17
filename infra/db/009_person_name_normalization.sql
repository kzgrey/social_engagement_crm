-- Structured enrichment metadata for normalized canonical.people names.
-- Raw ingested display names stay untouched in canonical.platform_identities.display_name.

CREATE TABLE IF NOT EXISTS enrichment.person_name_normalizations (
    person_id TEXT PRIMARY KEY REFERENCES canonical.people(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    raw_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    first_name TEXT,
    last_name TEXT,
    stripped_extras TEXT,
    assignment_source TEXT NOT NULL DEFAULT 'rule',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    model_or_rule_version TEXT NOT NULL DEFAULT 'person-name-norm-v1',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_person_name_norm_project_source
    ON enrichment.person_name_normalizations (project_id, assignment_source);
