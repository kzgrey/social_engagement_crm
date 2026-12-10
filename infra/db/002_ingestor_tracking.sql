-- Ingestion tracking ledger, quarantined captures, canonical change log,
-- and idempotent project_id segregation upgrades for existing databases.

CREATE SCHEMA IF NOT EXISTS ingestor;

CREATE TABLE IF NOT EXISTS canonical.projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO canonical.projects (id, name)
VALUES ('Default', 'Default')
ON CONFLICT (id) DO NOTHING;

INSERT INTO canonical.platforms (id, name, type)
VALUES ('linkedin', 'LinkedIn', 'social_network')
ON CONFLICT (id) DO NOTHING;

ALTER TABLE canonical.people
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id);
ALTER TABLE canonical.platform_identities
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id);
ALTER TABLE canonical.platform_connections
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id);
ALTER TABLE canonical.conversations
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id);
ALTER TABLE canonical.messages
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id);
ALTER TABLE canonical.messages
    ADD COLUMN IF NOT EXISTS relative_timestamp TEXT;
ALTER TABLE canonical.mentions
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id);
ALTER TABLE canonical.notifications
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id);
ALTER TABLE canonical.external_references
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.key_column_usage kcu
        JOIN information_schema.table_constraints tc
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
         AND tc.table_name = kcu.table_name
        WHERE tc.table_schema = 'canonical'
          AND tc.table_name = 'external_references'
          AND tc.constraint_type = 'PRIMARY KEY'
          AND kcu.column_name = 'project_id'
    ) THEN
        ALTER TABLE canonical.external_references DROP CONSTRAINT IF EXISTS external_references_pkey;
        ALTER TABLE canonical.external_references
            ADD PRIMARY KEY (project_id, platform_id, external_type, external_namespace, external_id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS ingestor.capture_files (
    id TEXT PRIMARY KEY,
    relative_path TEXT NOT NULL UNIQUE,
    project_name TEXT,
    source_name TEXT,
    content_sha256 TEXT NOT NULL,
    capture_id TEXT NOT NULL,
    status TEXT NOT NULL,
    entity_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    warnings JSONB NOT NULL DEFAULT '[]'::jsonb,
    error_message TEXT,
    normalizer_version TEXT NOT NULL DEFAULT '1.0',
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ingestor.quarantined_captures (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default',
    capture_id TEXT NOT NULL,
    platform_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    source_path TEXT,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE ingestor.quarantined_captures
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default';

CREATE TABLE IF NOT EXISTS canonical.canonical_changes (
    change_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default',
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    revision INTEGER NOT NULL,
    capture_id TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE canonical.canonical_changes
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default';

CREATE INDEX IF NOT EXISTS idx_external_refs_entity
    ON canonical.external_references (entity_type, entity_id);

CREATE INDEX IF NOT EXISTS idx_conversations_project_id
    ON canonical.conversations (project_id);

CREATE INDEX IF NOT EXISTS idx_messages_project_id
    ON canonical.messages (project_id);

CREATE INDEX IF NOT EXISTS idx_messages_conversation_id
    ON canonical.messages (conversation_id);

CREATE INDEX IF NOT EXISTS idx_identities_project_id
    ON canonical.platform_identities (project_id);

CREATE INDEX IF NOT EXISTS idx_capture_files_status
    ON ingestor.capture_files (status);

CREATE INDEX IF NOT EXISTS idx_capture_files_project
    ON ingestor.capture_files (project_name);

CREATE INDEX IF NOT EXISTS idx_canonical_changes_capture
    ON canonical.canonical_changes (capture_id);
