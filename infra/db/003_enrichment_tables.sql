-- Enrichment schema extensions: default topical intent vocabulary, spam meta-assessments,
-- speaking/event correlations, reply suggestions, backfill/staleness watermarks,
-- and persistent EnrichmentChange audit log.

CREATE SCHEMA IF NOT EXISTS enrichment;

INSERT INTO enrichment.intents (id, name, description, enabled)
VALUES
    ('speaking_request', 'Speaking request', 'Inquiries about keynotes, panels, conferences, or speaking appearances.', TRUE),
    ('fan_mail', 'Fan mail', 'Appreciation, praise, or reader/listener feedback without a commercial ask.', TRUE),
    ('advisory_request', 'Advisory request', 'Requests for strategic advice, advisor/board roles, or mentoring.', TRUE),
    ('testimonial', 'Testimonial', 'Positive endorsement or quote about a talk, book, or collaboration.', TRUE),
    ('business_opportunity', 'Business opportunity', 'Commercial partnerships, investments, consulting, or revenue proposals.', TRUE),
    ('post_event_engagement', 'Post-event engagement', 'Follow-ups referencing a recent event, conference, or talk.', TRUE),
    ('media_request', 'Media or interview request', 'Podcasts, press, interviews, articles, or video features.', TRUE),
    ('general_networking', 'General networking', 'Warm introductions, catch-ups, or general relationship building.', TRUE),
    ('other_review', 'Other or requires review', 'Ambiguous or multi-topic outreach needing staff triage.', TRUE)
ON CONFLICT (id) DO NOTHING;

ALTER TABLE enrichment.conversation_intents
    ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id);
ALTER TABLE enrichment.conversation_intents
    ADD COLUMN IF NOT EXISTS input_revision INTEGER NOT NULL DEFAULT 1;
ALTER TABLE enrichment.conversation_intents
    ADD COLUMN IF NOT EXISTS model_or_rule_version TEXT;
ALTER TABLE enrichment.conversation_intents
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE TABLE IF NOT EXISTS enrichment.conversation_assessments (
    conversation_id TEXT PRIMARY KEY REFERENCES canonical.conversations(id),
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    is_spam BOOLEAN NOT NULL DEFAULT FALSE,
    spam_confidence DOUBLE PRECISION,
    spam_reason TEXT,
    spam_assignment_source TEXT NOT NULL,
    input_revision INTEGER NOT NULL DEFAULT 1,
    model_or_rule_version TEXT,
    assessed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS enrichment.events (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    name TEXT NOT NULL,
    organization TEXT,
    location TEXT,
    start_time TIMESTAMPTZ,
    end_time TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS enrichment.conversation_events (
    conversation_id TEXT NOT NULL REFERENCES canonical.conversations(id),
    event_id TEXT NOT NULL REFERENCES enrichment.events(id),
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    assignment_source TEXT NOT NULL,
    confidence DOUBLE PRECISION,
    evidence TEXT,
    input_revision INTEGER NOT NULL DEFAULT 1,
    model_or_rule_version TEXT,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (conversation_id, event_id)
);

CREATE TABLE IF NOT EXISTS enrichment.reply_suggestions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    conversation_id TEXT NOT NULL REFERENCES canonical.conversations(id),
    input_revision INTEGER NOT NULL DEFAULT 1,
    draft_text TEXT NOT NULL,
    rationale TEXT,
    assignment_source TEXT NOT NULL,
    model_or_rule_version TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS enrichment.entity_state (
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    pipeline_name TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    last_enriched_input_revision INTEGER NOT NULL DEFAULT 0,
    last_source_updated_at TIMESTAMPTZ,
    last_canonical_change_id TEXT,
    model_or_rule_version TEXT,
    status TEXT NOT NULL,
    error_message TEXT,
    enriched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (entity_type, entity_id, pipeline_name)
);

CREATE TABLE IF NOT EXISTS enrichment.enrichment_changes (
    change_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    enrichment_type TEXT NOT NULL,
    revision INTEGER NOT NULL,
    input_revision INTEGER NOT NULL,
    assignment_source TEXT NOT NULL,
    confidence DOUBLE PRECISION,
    model_or_rule_version TEXT,
    evidence TEXT,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_conv_intents_project_id
    ON enrichment.conversation_intents (project_id);

CREATE INDEX IF NOT EXISTS idx_conv_assessments_project_spam
    ON enrichment.conversation_assessments (project_id, is_spam);

CREATE INDEX IF NOT EXISTS idx_events_project_name
    ON enrichment.events (project_id, name);

CREATE INDEX IF NOT EXISTS idx_reply_suggestions_conv
    ON enrichment.reply_suggestions (conversation_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_enrichment_entity_state_project_status
    ON enrichment.entity_state (project_id, pipeline_name, status);

CREATE INDEX IF NOT EXISTS idx_enrichment_changes_project_time
    ON enrichment.enrichment_changes (project_id, occurred_at DESC);
