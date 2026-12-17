-- Milestone 1: Durable publishing ledger, payload hash fingerprinting,
-- attempt history, and batch run audit tables.

CREATE SCHEMA IF NOT EXISTS publishing;

ALTER TABLE publishing.publishing_references
    ADD COLUMN IF NOT EXISTS payload_sha256 TEXT;

CREATE INDEX IF NOT EXISTS idx_publishing_refs_entity
    ON publishing.publishing_references (entity_type, entity_id);

CREATE TABLE IF NOT EXISTS publishing.publish_attempts (
    attempt_id TEXT PRIMARY KEY,
    destination_connection_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    published_revision INTEGER NOT NULL,
    operation TEXT NOT NULL,
    status TEXT NOT NULL,
    destination_external_id TEXT,
    failure_reason TEXT,
    attempted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_publish_attempts_entity_time
    ON publishing.publish_attempts (destination_connection_id, entity_type, entity_id, attempted_at DESC);

CREATE INDEX IF NOT EXISTS idx_publish_attempts_status_time
    ON publishing.publish_attempts (status, attempted_at DESC);

CREATE TABLE IF NOT EXISTS publishing.publish_runs (
    run_id TEXT PRIMARY KEY,
    destination_connection_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    dry_run BOOLEAN NOT NULL DEFAULT FALSE,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    scanned_count INTEGER NOT NULL DEFAULT 0,
    created_count INTEGER NOT NULL DEFAULT 0,
    updated_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    errors_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    summary_json JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_publish_runs_project_time
    ON publishing.publish_runs (project_id, started_at DESC);
