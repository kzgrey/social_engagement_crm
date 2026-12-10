-- Conceptual-to-PostgreSQL starter schema aligned with documentation/ARCHITECTURE.md
-- Separates collector, canonical, enrichment, and publishing concerns by schema,
-- and segregates canonical/ingestor entities by project_id.

CREATE SCHEMA IF NOT EXISTS collector;
CREATE SCHEMA IF NOT EXISTS canonical;
CREATE SCHEMA IF NOT EXISTS enrichment;
CREATE SCHEMA IF NOT EXISTS publishing;

CREATE TABLE IF NOT EXISTS collector.sync_checkpoints (
    platform_connection_id TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    checkpoint_data JSONB NOT NULL,
    checkpoint_version INTEGER NOT NULL DEFAULT 1,
    last_successful_sync_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (platform_connection_id, resource_type, scope_key)
);

CREATE TABLE IF NOT EXISTS canonical.projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS canonical.platforms (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canonical.people (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canonical.platform_identities (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    platform_id TEXT NOT NULL REFERENCES canonical.platforms(id),
    person_id TEXT REFERENCES canonical.people(id),
    identity_type TEXT NOT NULL DEFAULT 'person',
    username TEXT,
    vanity_name TEXT,
    display_name TEXT,
    profile_url TEXT
);

CREATE TABLE IF NOT EXISTS canonical.platform_connections (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    platform_id TEXT NOT NULL REFERENCES canonical.platforms(id),
    account_identity_id TEXT NOT NULL REFERENCES canonical.platform_identities(id),
    credential_ref TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS canonical.conversations (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    platform_id TEXT NOT NULL REFERENCES canonical.platforms(id),
    subject TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS canonical.conversation_participants (
    conversation_id TEXT NOT NULL REFERENCES canonical.conversations(id),
    platform_identity_id TEXT NOT NULL REFERENCES canonical.platform_identities(id),
    PRIMARY KEY (conversation_id, platform_identity_id)
);

CREATE TABLE IF NOT EXISTS canonical.messages (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    conversation_id TEXT REFERENCES canonical.conversations(id),
    author_identity_id TEXT REFERENCES canonical.platform_identities(id),
    type TEXT NOT NULL,
    content TEXT NOT NULL,
    parent_message_id TEXT REFERENCES canonical.messages(id),
    relative_timestamp TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS canonical.mentions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    message_id TEXT NOT NULL REFERENCES canonical.messages(id),
    mentioned_identity_id TEXT REFERENCES canonical.platform_identities(id),
    mention_text TEXT,
    is_explicit_link BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS canonical.notifications (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    recipient_identity_id TEXT NOT NULL REFERENCES canonical.platform_identities(id),
    type TEXT NOT NULL,
    related_object_type TEXT,
    related_object_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    read_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS canonical.external_references (
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    platform_id TEXT NOT NULL,
    external_type TEXT NOT NULL,
    external_namespace TEXT NOT NULL,
    external_id TEXT NOT NULL,
    last_synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at TIMESTAMPTZ,
    PRIMARY KEY (project_id, platform_id, external_type, external_namespace, external_id)
);

CREATE TABLE IF NOT EXISTS enrichment.intents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    enabled BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS enrichment.conversation_intents (
    conversation_id TEXT NOT NULL REFERENCES canonical.conversations(id),
    intent_id TEXT NOT NULL REFERENCES enrichment.intents(id),
    assignment_source TEXT NOT NULL,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    confidence DOUBLE PRECISION,
    evidence TEXT,
    PRIMARY KEY (conversation_id, intent_id)
);

CREATE TABLE IF NOT EXISTS publishing.publishing_references (
    destination_connection_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    destination_object_type TEXT NOT NULL,
    destination_scope TEXT NOT NULL,
    destination_external_id TEXT NOT NULL,
    last_published_revision INTEGER NOT NULL,
    last_published_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (destination_connection_id, entity_type, entity_id)
);
