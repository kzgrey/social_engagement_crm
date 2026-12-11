# PostgreSQL & `psql` Quick Reference

Practical guide for connecting to the running PostgreSQL instance, navigating schemas, and verifying ingestion in the Kass Social Engagement CRM stack.

---

## 1. Connecting to PostgreSQL

### Interactive `psql` session

- **Bash (WSL / macOS / Linux):**
  ```bash
  ./scripts/psql.sh
  ```
- **PowerShell (Windows):**
  ```powershell
  .\scripts\psql.ps1
  ```

### Run a single SQL command

- **Bash:**
  ```bash
  ./scripts/psql.sh -c "SELECT project_id, COUNT(*) FROM canonical.conversations GROUP BY project_id;"
  ```
- **PowerShell:**
  ```powershell
  .\scripts\psql.ps1 -Command "SELECT project_id, COUNT(*) FROM canonical.conversations GROUP BY project_id;"
  ```

### Run a `.sql` file

- **Bash:**
  ```bash
  ./scripts/psql.sh -f ./path/to/query.sql
  ```
- **PowerShell:**
  ```powershell
  .\scripts\psql.ps1 -File .\path\to\query.sql
  ```

### External SQL clients (DBeaver, pgAdmin, DataGrip, etc.)

Default connection settings from [`infra/docker-compose.yml`](../infra/docker-compose.yml) (overridable via `.env` at the repository root):

| Setting | Default |
| --- | --- |
| Host | `127.0.0.1` |
| Port | `5432` |
| Database | `kass_crm` |
| User | `kass` |
| Password | `kass` |

---

## 2. Why `\dt` Looks Empty (Schemas & `psql` Tips)

In `psql`, plain `\dt` only lists tables in your active `search_path` (which defaults to `public`). All tables in this project are organized into dedicated schemas (`canonical`, `ingestor`, `collector`, `enrichment`, `publishing`), so `public` has no tables.

### Essential `psql` meta-commands

| Command | What it does |
| --- | --- |
| `\dn` | List all schemas |
| `\dt *.*` | List tables across **all** schemas |
| `\dt canonical.*` | List canonical entity tables |
| `\dt ingestor.*` | List ingestor ledger and quarantine tables |
| `\dt collector.*` | List collector checkpoint tables |
| `\dt enrichment.*` | List enrichment/intent tables |
| `\dt publishing.*` | List publishing reference tables |
| `\d canonical.messages` | Describe columns, types, and indexes for a table |
| `\x auto` | Automatically switch to expanded vertical output for wide rows |
| `\q` | Quit `psql` |

**Optional session shortcut** so plain `\dt` and unqualified table names work in your current `psql` session:

```sql
SET search_path TO canonical, ingestor, collector, enrichment, publishing, public;
\dt
```

---

## 3. Verifying Ingestion

*(You can also check the ingestor's HTTP summary without SQL via `http://127.0.0.1:8791/stats`.)*

### Check capture file ledger (`ingestor.capture_files`)

Summary of processed files by status and project:

```sql
SELECT project_name, status, COUNT(*) AS files
FROM ingestor.capture_files
GROUP BY project_name, status
ORDER BY project_name, status;
```

Most recently ingested files:

```sql
SELECT relative_path, project_name, status, entity_counts, error_message, ingested_at
FROM ingestor.capture_files
ORDER BY ingested_at DESC
LIMIT 20;
```

Check any files that errored:

```sql
SELECT relative_path, project_name, error_message, warnings, updated_at
FROM ingestor.capture_files
WHERE status <> 'ingested'
ORDER BY updated_at DESC
LIMIT 20;
```

### Check quarantined captures

```sql
SELECT project_id, platform_id, reason, source_path, created_at
FROM ingestor.quarantined_captures
ORDER BY created_at DESC
LIMIT 20;
```

### Entity counts by project

```sql
SELECT
  p.id AS project_id,
  (SELECT COUNT(*) FROM canonical.conversations c        WHERE c.project_id  = p.id) AS conversations,
  (SELECT COUNT(*) FROM canonical.messages m             WHERE m.project_id  = p.id) AS messages,
  (SELECT COUNT(*) FROM canonical.platform_identities pi WHERE pi.project_id = p.id) AS identities,
  (SELECT COUNT(*) FROM canonical.people pe              WHERE pe.project_id = p.id) AS people,
  (SELECT COUNT(*) FROM canonical.mentions mn            WHERE mn.project_id = p.id) AS mentions,
  (SELECT COUNT(*) FROM canonical.notifications n        WHERE n.project_id  = p.id) AS notifications
FROM canonical.projects p
ORDER BY p.id;
```

---

## 4. Exploring Ingested Conversations & Messages

### Recent conversations with message counts

```sql
SELECT
  c.id,
  c.project_id,
  c.subject,
  COUNT(m.id) AS message_count,
  c.updated_at
FROM canonical.conversations c
LEFT JOIN canonical.messages m ON m.conversation_id = c.id
GROUP BY c.id, c.project_id, c.subject, c.updated_at
ORDER BY c.updated_at DESC
LIMIT 20;
```

### Recent messages with author display name

```sql
SELECT
  m.project_id,
  m.conversation_id,
  COALESCE(pi.display_name, pi.vanity_name, m.author_identity_id) AS author,
  m.relative_timestamp,
  LEFT(m.content, 100) AS preview,
  m.created_at
FROM canonical.messages m
LEFT JOIN canonical.platform_identities pi ON pi.id = m.author_identity_id
ORDER BY m.created_at DESC
LIMIT 25;
```

### Read all messages in a specific conversation

Replace `<conversation_id>` with an `id` from `canonical.conversations`:

```sql
SELECT
  m.id,
  COALESCE(pi.display_name, pi.vanity_name, m.author_identity_id) AS author,
  m.relative_timestamp,
  m.content,
  m.revision
FROM canonical.messages m
LEFT JOIN canonical.platform_identities pi ON pi.id = m.author_identity_id
WHERE m.conversation_id = '<conversation_id>'
ORDER BY m.created_at ASC, m.id ASC;
```

### Participants in a conversation

```sql
SELECT
  cp.conversation_id,
  pi.id AS identity_id,
  pi.display_name,
  pi.vanity_name,
  pi.profile_url
FROM canonical.conversation_participants cp
JOIN canonical.platform_identities pi ON pi.id = cp.platform_identity_id
WHERE cp.conversation_id = '<conversation_id>';
```

### Verify deduplication (`external_references`) & change log (`canonical_changes`)

```sql
SELECT project_id, entity_type, COUNT(*) AS refs
FROM canonical.external_references
GROUP BY project_id, entity_type
ORDER BY project_id, entity_type;
```

```sql
SELECT project_id, entity_type, entity_id, operation, revision, occurred_at
FROM canonical.canonical_changes
ORDER BY occurred_at DESC
LIMIT 25;
```

---

## 5. Verifying Enrichment

*(HTTP summary: `http://127.0.0.1:8792/stats`.)*

### Pending un-enriched conversations & unresolved identities

```sql
SELECT COUNT(*) AS pending_conversations
FROM canonical.conversations c
LEFT JOIN enrichment.entity_state es
  ON es.entity_type = 'Conversation'
 AND es.entity_id = c.id
 AND es.pipeline_name = 'conversation_enrichment'
WHERE es.entity_id IS NULL
   OR c.revision > es.last_enriched_input_revision;

SELECT COUNT(*) AS unresolved_person_identities
FROM canonical.platform_identities
WHERE identity_type = 'person' AND person_id IS NULL;
```

### Assigned intents, spam meta-assessment, and reply drafts

```sql
SELECT
  c.project_id,
  c.id AS conversation_id,
  ca.is_spam,
  ca.spam_reason,
  ARRAY_AGG(ci.intent_id ORDER BY ci.confidence DESC NULLS LAST) AS intents,
  LEFT(rs.draft_text, 90) AS reply_preview
FROM canonical.conversations c
LEFT JOIN enrichment.conversation_assessments ca ON ca.conversation_id = c.id
LEFT JOIN enrichment.conversation_intents ci ON ci.conversation_id = c.id
LEFT JOIN LATERAL (
  SELECT draft_text
  FROM enrichment.reply_suggestions
  WHERE conversation_id = c.id
  ORDER BY updated_at DESC
  LIMIT 1
) rs ON TRUE
GROUP BY c.project_id, c.id, ca.is_spam, ca.spam_reason, rs.draft_text
ORDER BY c.project_id, c.id
LIMIT 25;
```

---

## 6. Backups & Restoring

### Create a backup on the host

- **Bash:**
  ```bash
  ./scripts/db-backup.sh
  ```
- **PowerShell:**
  ```powershell
  .\scripts\db-backup.ps1
  ```

Backups are written to `$DB_BACKUP_DIR` (configured in the repo root `.env` or shell; defaults to `<repo>/backups/`, `.sql` by default or `.dump` with `--format custom` / `-Format custom`).

### Restore a plain `.sql` backup

- **Bash:**
  ```bash
  ./scripts/psql.sh -f ./backups/kass_crm_YYYY-MM-DD_HHMMSS.sql
  ```
- **PowerShell:**
  ```powershell
  .\scripts\psql.ps1 -File .\backups\kass_crm_YYYY-MM-DD_HHMMSS.sql
  ```
