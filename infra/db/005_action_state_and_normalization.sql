-- Phase 3 & Phase 4 schema extensions:
-- 1. Structured action ownership & state on enrichment.conversation_assessments
-- 2. Canonicalized event names + event alias table for deduplication

ALTER TABLE enrichment.conversation_assessments
    ADD COLUMN IF NOT EXISTS action_owner TEXT NOT NULL DEFAULT 'none';
ALTER TABLE enrichment.conversation_assessments
    ADD COLUMN IF NOT EXISTS action_status TEXT NOT NULL DEFAULT 'no_action';
ALTER TABLE enrichment.conversation_assessments
    ADD COLUMN IF NOT EXISTS action_summary TEXT;
ALTER TABLE enrichment.conversation_assessments
    ADD COLUMN IF NOT EXISTS action_evidence_message_id TEXT REFERENCES canonical.messages(id) ON DELETE SET NULL;
ALTER TABLE enrichment.conversation_assessments
    ADD COLUMN IF NOT EXISTS action_due_at TIMESTAMPTZ;
ALTER TABLE enrichment.conversation_assessments
    ADD COLUMN IF NOT EXISTS last_message_direction TEXT;
ALTER TABLE enrichment.conversation_assessments
    ADD COLUMN IF NOT EXISTS action_assignment_source TEXT NOT NULL DEFAULT 'rule';
ALTER TABLE enrichment.conversation_assessments
    ADD COLUMN IF NOT EXISTS action_confidence DOUBLE PRECISION;
ALTER TABLE enrichment.conversation_assessments
    ADD COLUMN IF NOT EXISTS action_updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE INDEX IF NOT EXISTS idx_conv_assessments_action_owner_status
    ON enrichment.conversation_assessments (project_id, action_owner, action_status);

ALTER TABLE enrichment.events
    ADD COLUMN IF NOT EXISTS normalized_name TEXT;

CREATE TABLE IF NOT EXISTS enrichment.event_aliases (
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    normalized_alias TEXT NOT NULL,
    event_id TEXT NOT NULL REFERENCES enrichment.events(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (project_id, normalized_alias)
);

CREATE INDEX IF NOT EXISTS idx_events_project_normalized_name
    ON enrichment.events (project_id, normalized_name);
