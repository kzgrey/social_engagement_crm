-- Notifications, Mentions & Conversation Channel Separation
-- 1. Isolate direct messages from public feed posts on canonical.conversations
-- 2. Enrich canonical.notifications with actor identity, summary, URLs, and revision tracking
-- 3. Add notification intent assignments & meta-assessments under enrichment.*

ALTER TABLE canonical.conversations
    ADD COLUMN IF NOT EXISTS conversation_type TEXT NOT NULL DEFAULT 'direct_message';
ALTER TABLE canonical.conversations
    ADD COLUMN IF NOT EXISTS source_url TEXT;

UPDATE canonical.conversations c
SET conversation_type = 'feed_post'
WHERE c.conversation_type = 'direct_message'
  AND EXISTS (
      SELECT 1
      FROM canonical.messages m
      WHERE m.conversation_id = c.id
        AND m.type IN ('feed_post', 'post')
  );

CREATE INDEX IF NOT EXISTS idx_conversations_project_type
    ON canonical.conversations (project_id, conversation_type, updated_at DESC);

ALTER TABLE canonical.notifications
    ADD COLUMN IF NOT EXISTS actor_identity_id TEXT REFERENCES canonical.platform_identities(id);
ALTER TABLE canonical.notifications
    ADD COLUMN IF NOT EXISTS summary TEXT;
ALTER TABLE canonical.notifications
    ADD COLUMN IF NOT EXISTS source_url TEXT;
ALTER TABLE canonical.notifications
    ADD COLUMN IF NOT EXISTS target_url TEXT;
ALTER TABLE canonical.notifications
    ADD COLUMN IF NOT EXISTS relative_timestamp TEXT;
ALTER TABLE canonical.notifications
    ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 1;
ALTER TABLE canonical.notifications
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE INDEX IF NOT EXISTS idx_notifications_project_created
    ON canonical.notifications (project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notifications_related_object
    ON canonical.notifications (project_id, related_object_type, related_object_id);
CREATE INDEX IF NOT EXISTS idx_notifications_actor
    ON canonical.notifications (project_id, actor_identity_id);

CREATE TABLE IF NOT EXISTS enrichment.notification_intents (
    notification_id TEXT NOT NULL REFERENCES canonical.notifications(id),
    intent_id TEXT NOT NULL REFERENCES enrichment.intents(id),
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    assignment_source TEXT NOT NULL,
    confidence DOUBLE PRECISION,
    evidence TEXT,
    llm_description TEXT,
    input_revision INTEGER NOT NULL DEFAULT 1,
    model_or_rule_version TEXT,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (notification_id, intent_id)
);

CREATE INDEX IF NOT EXISTS idx_notification_intents_project_intent
    ON enrichment.notification_intents (project_id, intent_id);

CREATE TABLE IF NOT EXISTS enrichment.notification_assessments (
    notification_id TEXT PRIMARY KEY REFERENCES canonical.notifications(id),
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    is_spam BOOLEAN NOT NULL DEFAULT FALSE,
    spam_confidence DOUBLE PRECISION,
    spam_reason TEXT,
    spam_assignment_source TEXT NOT NULL DEFAULT 'rule',
    action_owner TEXT NOT NULL DEFAULT 'none',
    action_status TEXT NOT NULL DEFAULT 'no_action',
    action_summary TEXT,
    action_due_at TIMESTAMPTZ,
    action_assignment_source TEXT NOT NULL DEFAULT 'rule',
    action_confidence DOUBLE PRECISION,
    action_updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    input_revision INTEGER NOT NULL DEFAULT 1,
    model_or_rule_version TEXT,
    assessed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_notif_assessments_action_owner_status
    ON enrichment.notification_assessments (project_id, action_owner, action_status);

INSERT INTO enrichment.intents (id, name, description, enabled)
VALUES
    (
        'social_engagement.post_mention',
        'Post mention',
        'Tags or @mentions the recipient inside a LinkedIn post without an explicit commercial or scheduling ask.',
        TRUE
    ),
    (
        'social_engagement.comment_mention',
        'Comment mention',
        'Tags or @mentions the recipient inside a comment or reply thread.',
        TRUE
    ),
    (
        'social_engagement.content_share',
        'Content share or repost',
        'Shares, quotes, or amplifies the recipient''s book, talk, article, or work in a public post.',
        TRUE
    )
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    description = EXCLUDED.description,
    enabled = EXCLUDED.enabled;
