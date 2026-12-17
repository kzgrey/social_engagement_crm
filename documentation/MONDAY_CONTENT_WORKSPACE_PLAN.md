# Monday.com `Content Workspace` Integration & Implementation Plan

**Document Purpose:** Architectural specification, Monday.com board modeling options, field-ownership rules, and an incrementally verifiable implementation plan for publishing **People**, **Conversations**, **Intents**, **Posts**, and **Mentions** from the Social Engagement CRM PostgreSQL database into Monday.com's **`Content Workspace` (`id=13568966`)**.  
**Created:** 2026-12-16  
**Status:** `Design Specification & Phased Plan Ready for Milestone 0`

---

## 1. Context & Account Alignment

Based on the live Monday.com schema inspection in [inspect-monday.log](../inspect-monday.log) (`ZKAI` account `id=27526594`, authenticated as `Kevin Grey`):

- **`Content Workspace` (`id=13568966`, `kind=open`)** already exists in Monday.com and is isolated from active sales/keynote workspaces (`ZKAI CRM 1`, `ZKAI CRM 2`, `ZKAI CRM 3`, `ZKAI Dashboard`, `Work Management Migration`, `Sandbox`, `Sandbox CRM 3`).
- Your existing Monday.com workspace already relies on relational primitives we should match rather than flattening everything into text:
  - `board_relation` (Connect Boards) and `mirror` columns (e.g., `New CRM 3` <-> `Keynote Contracts`, `Sandbox CRM 3 Board` <-> `Contacts`)
  - Multi-value `dropdown`, workflow `status`, `people` (Owner/Staff), `date`, `link`, `long_text`, and `subtasks` (Subitems)
  - Existing `Content Pipeline` (`id=18391722933`, currently under `Work Management Migration`) already tracks `Channel` labels including `LinkedIn`, `Newsletter`, `Research Paper`, and `Website`.
- **Workspace Isolation Guardrail:** All automated publishing targets boards inside **`Content Workspace` (`13568966`)** (staged first in `Sandbox` during Milestone 0–1 testing). Existing sales CRM boards (such as `New CRM 3` `18296560824` and `ZKAI Contacts` `8275206135`) are **never modified** automatically; cross-board links to `Content Pipeline` or CRM boards remain explicit staff actions.
- **Single-Project Binding (Publisher-Side Only):** The Monday.com Publisher binds to **one configured Postgres `project_id`** (e.g., `MONDAY_PUBLISH_PROJECT_ID=ZackKass_LinkedIn`, configured once on the `publisher` service) and refuses to publish records from any other `project_id`. The Monday.com workspace and boards have **no `Project` or `Account` concept/columns at all** — every item inside **`Content Workspace`** simply represents Zack's social engagement data directly.

---

## 2. Canonical-to-Monday Entity Mapping Summary

| CRM Database Source | Semantic Role | Monday.com Representation (Recommended) |
|---|---|---|
| `canonical.people` + `canonical.platform_identities` | Deduplicated humans & organizations across channels | **`People` Board** (1 item per Person or Organization) |
| `enrichment.intents` | Controlled intent vocabulary | Multi-select **`Dropdown`** + **`Status`** category (optionally backed by an **`Intent Taxonomy`** config board) |
| `canonical.conversations` (`conversation_type = 'direct_message'`) + `enrichment.conversation_assessments` + `enrichment.conversation_intents` + `enrichment.events` + `enrichment.reply_suggestions` | Private DM threads, AI triage, spam meta-flag, action ownership, reply drafts | **`Conversations (DMs)` Board** (1 item per DM thread, connected to `People`) |
| `canonical.messages` (`type = 'direct_message'` / `'comment'`) | Chronological messages & threaded comments | **Monday Item `Updates`** timeline inside each parent DM or Post item |
| `canonical.conversations` (`conversation_type = 'feed_post'`) | Captured public/highlighted social posts | **`Social Posts` Board** (1 item per post, linked to `Post Author` & `Commenters`) |
| `canonical.mentions` + `canonical.notifications` + `enrichment.notification_intents` + `enrichment.notification_assessments` | Explicit `@mentions` (kept strictly separate from participants/contributors) and notification events | **`Mentions & Notifications` Board** (1 item per notification/mention event, linked to `Actor`, `Mentioned Entity`, and `Source Post`) |
| `publishing.publishing_references` | Idempotency ledger & revision watermark | PostgreSQL mapping `(destination_connection_id, entity_type, entity_id)` <-> `(board_id, item_id, last_published_revision)` |

---

## 3. Architectural Design Options & Trade-offs

Before provisioning boards in Monday.com, four structural choices govern usability, reporting, and API complexity.

### Decision 1: Board Topology (`DMs` vs `Posts` vs `Mentions`)

| Option | Structure | Pros | Cons | Verdict |
|---|---|---|---|---|
| **Option 1A: Separate Domain Boards** (`People`, `Conversations (DMs)`, `Social Posts`, `Mentions & Notifications`) | Dedicated board per channel/concept connected via `board_relation` | Clean workflows tailored to each job (DM inbox reply triage vs social post amplification vs mention queue); zero column bloat; matches DB separation (`direct_message` vs `feed_post` vs `mentions`) | 4 boards to configure (20–30 column IDs total) | **Recommended** |
| **Option 1B: Combined `Social Engagement` Board + `People`** | Both `direct_message` and `feed_post` on one board differentiated by `Channel` status; mentions as Subitems | Fewer top-level boards in left nav | Mixes private DMs with public posts; `Author` / `Mentioned` / `Commenters` columns clutter DM rows; harder for non-technical staff views | Good fallback if board count must stay <= 2 |
| **Option 1C: Post-Centric with Subitems for Mentions & Comments** | `Social Posts` top-level items, with `@mentions` and `comments` stored as Monday Subitems | Every artifact under one post is visually nested | Cross-board queries ("all unread mentions across all posts this week") and linking `Notification` intents are weaker on Monday subitems than top-level items | Viable if staff rarely triage individual mentions |

### Decision 2: Representing Intents (`enrichment.intents`)

| Option | Structure | Pros | Cons | Verdict |
|---|---|---|---|---|
| **Option 2A: Multi-Select `Dropdown` + Top-Level `Status` Category** | `Intent Category` (`status`) for primary grouping + `Intents` (`dropdown`, multi-select) for exact codes/names + `Other Intent Summary` (`long_text`) for `llm_description` | Native Monday filtering, Kanban/Chart widgets, zero extra board-relation lookups per item, supports multi-intent threads cleanly | Adding new taxonomy codes requires updating dropdown labels via Monday API or board settings | Best simple UX |
| **Option 2B: Dedicated `Intent Taxonomy` Board + `board_relation`** | 1 item per active intent (`speaking_request.keynote`, etc.) with description, SLA, default staff assignee, and `Enabled` checkbox | Matches [ARCHITECTURE.md](ARCHITECTURE.md) vision of Monday.com as taxonomy authority; staff can edit descriptions/owners directly in Monday | Slightly heavier UI clicks to filter; Monday `board_relation` summary cells are less scannable than colored pills | Best for staff-managed config |
| **Option 2C: Hybrid (Taxonomy Board + Synced `Dropdown`)** | **`Intent Taxonomy`** board holds human-editable intent descriptions/enabled flags; Publisher syncs enabled labels to the **`Intents` `dropdown`** column on target boards | Gets both: self-service taxonomy management in Monday **and** colored multi-select filtering on DM/Post/Mention boards | Requires keeping label names synchronized | **Recommended** (add Taxonomy sync in Milestone 5) |

### Decision 3: Representing Messages & Comments (`canonical.messages`)

| Option | Structure | Pros | Cons | Verdict |
|---|---|---|---|---|
| **Option 3A: Monday Item `Updates` (Activity Stream)** | Each message or post comment is posted as a formatted Monday Update (`[YYYY-MM-DD HH:MM] Sender: content`) | Keeps board row counts equal to conversations/posts (hundreds, not thousands); preserves chronological thread & reply context cleanly; no subitem limit issues | Not queryable as structured columns in Monday table view | **Recommended** |
| **Option 3B: `Subitems` per Message/Comment** | 1 subitem per message under each DM/Post item | Can assign owners/status per comment | 3,845+ messages quickly inflate workspace item quotas and slow board loads | Only use selectively for escalated comments |
| **Option 3C: Single `long_text` Transcript Column** | Latest N messages concatenated into a `long_text` field | Zero `create_update` API calls | Truncation / readability limits; awkward for long threads or nested post comments | Use only for a short `Latest Message Snippet` preview column alongside Updates |

### Decision 4: Representing Mentions & Notifications (`canonical.mentions` & `canonical.notifications`)

| Option | Structure | Pros | Cons | Verdict |
|---|---|---|---|---|
| **Option 4A: Dedicated `Mentions & Notifications` Triage Board** | Each item represents an incoming notification or mention event linked via `board_relation` to **`Actor` (`People`)**, **`Mentioned Entity` (`People`)**, and **`Source Post` (`Social Posts`)**, plus `mirror` columns from the post | Explicitly preserves the boundary between **who posted (`Actor` / `Post Author`)**, **who was `@tagged` (`Mentioned Entity`)**, and **who commented (`Participants`)**; handles multi-mention posts (e.g., Lucas tagging both Cristina Junqueira and Zack Kass) and unread/read state natively | Adds a 4th board in `Content Workspace` | **Recommended** |
| **Option 4B: Mention Summary Column + Subitems on `Social Posts`** | Store `Mentioned People` (`board_relation`) on `Social Posts`, and detailed notification events as subitems | Fewer top-level boards | Cannot easily sort/triage a chronological inbox of notifications mixed across posts, comments, and reposts | Viable lightweight alternative |

---

## 4. Detailed Board Schemas (Recommended Design: Options 1A + 2C + 3A + 4A)

All boards live inside **`Content Workspace` (`id=13568966`)** (with initial sandbox validation in **`Sandbox` (`14549224`)**).

### Board A: `People & Organizations`

- **Groups:**
  1. `External Contacts`
  2. `Organizations`
  3. `Primary Owner` (e.g., Zack Kass)
- **Columns:**

| Column Name | Monday Type | Source Field(s) | Owner |
|---|---|---|---|
| `Name` | `name` | `canonical.people.name` (or org `display_name`) | System |
| `Entity Type` | `status` | `Person` \| `Organization` (from `platform_identities.identity_type`) | System |
| `LinkedIn Profile` | `link` | `platform_identities.profile_url` | System |
| `Primary Handle` | `text` | `COALESCE(vanity_name, username)` | System |
| `Identities Count` | `numbers` | Count of linked `canonical.platform_identities` rows | System |
| `DM Threads` | `board_relation` | Back-links from **`Conversations (DMs)`** | System |
| `Authored Posts` | `board_relation` | Back-links from **`Social Posts`** | System |
| `Mentions` | `board_relation` | Back-links from **`Mentions & Notifications`** | System |
| `Relationship Notes` | `long_text` | Freeform staff context | **Staff** |
| `Canonical ID` | `text` | `canonical.people.id` (or `platform_identities.id` for orgs) | Audit Key |

---

### Board B: `Conversations (DMs)`

- **Groups (mapped from `enrichment.conversation_assessments`):**
  1. `Needs Our Reply` (`action_owner IN ('owner', 'staff') AND action_status = 'awaiting_our_reply' AND NOT is_spam`)
  2. `Awaiting Their Reply` (`action_status = 'awaiting_their_reply' AND NOT is_spam`)
  3. `Scheduled` (`action_status = 'scheduled' AND NOT is_spam`)
  4. `Completed / No Action` (`action_status IN ('completed', 'no_action') AND NOT is_spam`)
  5. `Spam / Unsolicited` (`is_spam = TRUE`)
- **Columns:**

| Column Name | Monday Type | Source Field(s) | Owner |
|---|---|---|---|
| `Correspondent / Subject` | `name` | Recipient name / `canonical.conversations.subject` | System |
| `Participants` | `board_relation` | Contributors from `canonical.conversation_participants` (excluding owner or marked via separate Owner badge/group) -> **`People & Organizations`** | System |
| `Profile URL` | `mirror` | Mirrored `LinkedIn Profile` from `Participants` | System |
| `Intent Category` | `status` | Primary top-level intent prefix (`speaking_request`, `advisory_request`, etc.) | System |
| `Intents` | `dropdown` | Multi-select from `enrichment.conversation_intents` | System |
| `Other Intent Details` | `long_text` | `enrichment.conversation_intents.llm_description` (when `other_review*` is present) | System |
| `Action Owner` | `status` | `Owner` \| `Correspondent` \| `Staff` \| `External` \| `None` | System |
| `Action Status` | `status` | `Awaiting Our Reply` \| `Awaiting Their Reply` \| `Scheduled` \| `Completed` \| `No Action` | System |
| `Action Summary` | `long_text` | `enrichment.conversation_assessments.action_summary` | System |
| `Action Due` | `date` | `enrichment.conversation_assessments.action_due_at` | System |
| `Is Spam` | `checkbox` | `enrichment.conversation_assessments.is_spam` | System |
| `Spam Reason` | `text` | `enrichment.conversation_assessments.spam_reason` | System |
| `Event` | `text` / `dropdown` | `enrichment.events.name` | System |
| `Draft Reply` | `long_text` | Latest `enrichment.reply_suggestions.draft_text` | System |
| `Initial Contact` | `date` | `MIN(canonical.messages.created_at)` | System |
| `Latest Activity` | `date` | `MAX(canonical.messages.created_at)` | System |
| `Message Count` | `numbers` | `COUNT(canonical.messages.*)` | System |
| `Thread Link / ID` | `link` | Deep-link to LinkedIn thread (`source_url` or thread URL) | System |
| `Assigned Staff` | `people` | Staff member responsible in Monday | **Staff** |
| `Staff Status` | `status` | `New` \| `In Review` \| `Replied` \| `Escalated to CRM` \| `Dismissed` | **Staff** |
| `Staff Notes` | `long_text` | Internal triage notes | **Staff** |
| `Promoted CRM Lead` | `board_relation` | Optional manual link to `New CRM 3` (`18296560824`) when escalated | **Staff** |
| `Canonical ID` | `text` | `canonical.conversations.id` | Audit Key |
- **Item Updates:** Messages posted chronologically (`[Date] Sender: content`), tracked idempotently so existing messages are never duplicated on re-sync.

---

### Board C: `Social Posts`

- **Groups:**
  1. `Mentioned Posts` (`feed_post` linked from a `mention` notification)
  2. `Other Captured Posts`
  3. `Reviewed / Archived`
- **Columns:**

| Column Name | Monday Type | Source Field(s) | Owner |
|---|---|---|---|
| `Post Summary / Title` | `name` | `canonical.conversations.subject` (`Author: excerpt`) | System |
| `Post Author` | `board_relation` | Author of `messages[type='feed_post']` -> **`People & Organizations`** | System |
| `Commenters` | `board_relation` | Authors of `messages[type='comment']` -> **`People & Organizations`** (strictly contributors) | System |
| `Mentioned Entities` | `board_relation` | Distinct `mentioned_identity_id` across post & comments -> **`People & Organizations`** | System |
| `Post Content` | `long_text` | Expanded text of `messages[type='feed_post'].content` | System |
| `Intent Category` | `status` | Primary intent from `enrichment.conversation_intents` | System |
| `Intents` | `dropdown` | Multi-select intents on the post thread | System |
| `Other Intent Details` | `long_text` | `llm_description` if `other_review*` | System |
| `Is Spam` | `checkbox` | `enrichment.conversation_assessments.is_spam` | System |
| `Action Owner` | `status` | `conversation_assessments.action_owner` | System |
| `Action Status` | `status` | `conversation_assessments.action_status` | System |
| `Post URL` | `link` | `canonical.conversations.source_url` | System |
| `Posted At` | `date` | Parsed `created_at` of `feed_post` message | System |
| `Comments` | `numbers` | Count of `messages[type='comment']` | System |
| `Mentions` | `numbers` | Count of `canonical.mentions` on post + comments | System |
| `Content Pipeline Link` | `board_relation` | Optional manual link to **`Content Pipeline` (`18391722933`)** to turn a mention/post into an amplification/content item | **Staff** |
| `Assigned Staff` | `people` | Staff reviewer | **Staff** |
| `Staff Status` | `status` | `To Review` \| `Engage / Comment` \| `Amplify / Repost` \| `Done` \| `Ignore` | **Staff** |
| `Canonical ID` | `text` | `canonical.conversations.id` | Audit Key |
- **Item Updates:** Full expanded post text (if exceeding `long_text` preview) plus each comment (`[Relative/Date] Commenter: text`).

---

### Board D: `Mentions & Notifications`

- **Groups:**
  1. `Unread Mentions` (`type = 'mention' AND read_at IS NULL`)
  2. `Read Mentions` (`type = 'mention' AND read_at IS NOT NULL`)
  3. `Comments & Reposts` (`type IN ('comment', 'repost')`)
  4. `Other Notifications` (`type IN ('reaction', 'connection', 'message', 'notification')`)
- **Columns:**

| Column Name | Monday Type | Source Field(s) | Owner |
|---|---|---|---|
| `Notification Summary` | `name` | Concise summary (`"{Actor} mentioned you in a post"`) | System |
| `Notification Type` | `status` | `mention` \| `comment` \| `repost` \| `reaction` \| `connection` \| `message` | System |
| `Read State` | `status` | `Unread` (`read_at IS NULL`) \| `Read` | System |
| `Actor (Who Posted / Triggered)` | `board_relation` | `actor_identity_id` -> **`People & Organizations`** | System |
| `Mentioned Entity` | `board_relation` | `canonical.mentions.mentioned_identity_id` (when linked to specific `@mention`) -> **`People & Organizations`** | System |
| `Mentioned Type` | `status` | `Person` \| `Organization` | System |
| `Source Post` | `board_relation` | Linked `related_object_id` -> **`Social Posts`** (or `Conversations`) | System |
| `Post URL` | `mirror` | Mirrored `Post URL` from `Source Post` | System |
| `Notification Intents` | `dropdown` | `enrichment.notification_intents` (`social_engagement.post_mention`, etc.) | System |
| `Action Status` | `status` | `enrichment.notification_assessments.action_status` | System |
| `Is Spam` | `checkbox` | `enrichment.notification_assessments.is_spam` | System |
| `Context / Snippet` | `long_text` | `canonical.notifications.summary` / mention message snippet | System |
| `Occurred At` | `date` | `canonical.notifications.created_at` | System |
| `Target Link` | `link` | `canonical.notifications.target_url` | System |
| `Assigned Staff` | `people` | Staff owner | **Staff** |
| `Staff Status` | `status` | `Needs Triage` \| `Engaged` \| `Closed` | **Staff** |
| `Canonical ID` | `text` | `canonical.notifications.id` (or `canonical.mentions.id` when emitting standalone mention rows) | Audit Key |

---

### Board E (Optional): `Intent Taxonomy` (Option 2B / 2C Config Board)

- **Columns:** `Intent ID` (`text`, e.g. `speaking_request.keynote`), `Name` (`name`), `Category` (`status`), `Description` (`long_text`), `Enabled` (`checkbox`), `Default Staff Owner` (`people`), `System Sync Status` (`status`).

---

## 5. Idempotency, Field Ownership & Dependency Ordering

Because boards reference one another via `board_relation`, the publisher enforces a strict **dependency-ordered DAG** and idempotency contract:

1. **Topological Sync Order (every publish pass):**
   `People & Organizations` -> `Conversations (DMs)` & `Social Posts` -> `Mentions & Notifications` -> `Message/Comment Updates`
   - Resolving `People` first guarantees `publishing.publishing_references` already contains every person's Monday `item_id` when wiring `Participants`, `Post Author`, `Commenters`, `Actor`, and `Mentioned Entities`.
2. **Idempotent Reconciliation (`publishing.publishing_references`):**
   - Already defined in [001_initial_schema.sql](../infra/db/001_initial_schema.sql#L139-L149) and implemented in memory in [reconciliation.py](../services/publisher/src/kass_publisher/reconciliation.py):
     - Key: `(destination_connection_id, entity_type, entity_id)` where `entity_type` is one of `Person`, `OrganizationIdentity`, `Conversation`, `FeedPost`, `Notification`, `Mention`, `MessageUpdate`.
     - **Crash / timeout recovery:** If `publishing_references` lacks an entry, `find_existing_id()` queries Monday's `items_page_by_column_values` on the `Canonical ID` column before calling `create_item`.
     - **No-op skip:** When `last_published_revision >= current_revision`, updates are skipped.
3. **Single-Project Service Scope (Invisible to Monday.com):**
   - `PostgresPublishingRepository` always queries `WHERE project_id = $MONDAY_PUBLISH_PROJECT_ID` (single required string, e.g., `ZackKass_LinkedIn`) and uses a project-scoped `destination_connection_id` in `publishing.publishing_references`. Monday.com boards receive zero `Project` or `Account` fields.
4. **Strict Column Ownership:**
   - **Never overwrite staff-owned columns** (`Assigned Staff`, `Staff Status`, `Staff Notes`, `Promoted CRM Lead`, `Content Pipeline Link`) during `change_multiple_column_values` updates.
   - **Message / Comment Updates idempotency:** Tag each Monday Update (or track each `message_id` in `publishing.publishing_references` with `destination_object_type = 'update'`) so retries never post duplicate comments to an item's Updates feed.

---

## 6. Incremental Implementation Plan & Validation Milestones

Each milestone produces an independently runnable, verifiable slice before proceeding to the next.

### Milestone 0 — Live Workspace Inspection, Sandbox Provisioning & Mapping Config
**Goal:** Lock down exact board IDs, group IDs, and column IDs in a safe test environment before writing any records.

- **Changes:**
  - Extend `MondayReadOnlyClient` / `cli.py` ([client.py](../services/publisher/src/kass_publisher/destinations/monday/client.py), [cli.py](../services/publisher/src/kass_publisher/destinations/monday/cli.py)) with `--workspace-id 13568966` (and `--workspace-id 14549224` for Sandbox) so `inspect-monday.sh` paginates all boards inside a specific workspace without hitting the 50-board overview cap.
  - Create or provision the 4 target boards (`People & Organizations`, `Conversations (DMs)`, `Social Posts`, `Mentions & Notifications`) — **first in `Sandbox` (`14549224`)** for Milestones 1–4 validation, or in **`Content Workspace` (`13568966`)** once layout is approved.
  - Add a declarative Monday board/column mapping config loader (e.g., `services/publisher/src/kass_publisher/destinations/monday/config.py`) mapping semantic CRM fields -> board IDs, group IDs, and column IDs.
- **Validation Gate (How You Verify):**
  - Run `./scripts/inspect-monday.sh --workspace-id 13568966` and `--workspace-id 14549224`.
  - Confirm all expected boards, groups, column IDs, and `status`/`dropdown` labels are discovered cleanly and match the mapping config (`--validate-config`).

---

### Milestone 1 — PostgreSQL Publishing Ledger, Write Client & Dry-Run CLI
**Goal:** Build durable state tracking (`publishing.publishing_references`), the GraphQL mutation client, and a dry-run preview CLI before mutating any live board.

- **Changes:**
  - Implement `PostgresPublishingRepository` in `services/publisher/src/kass_publisher/postgres_repository.py` reading `canonical.*` and `enrichment.*` snapshots + persisting `publishing.publishing_references` (and optionally `infra/db/008_publishing_tracking.sql` if we add a `publishing.publish_runs` ledger / dead-letter error table).
  - Build `MondayWriteClient` (`create_item`, `change_multiple_column_values`, `move_item_to_group`, `create_update`, `items_page_by_column_values` lookup, plus complexity/rate-limit retry/backoff).
  - Add `kass_publisher.cli` + wrapper scripts `scripts/publish.sh` & `scripts/publish.ps1` bound to the single configured `MONDAY_PUBLISH_PROJECT_ID` from root `.env` (supporting `--dry-run --limit 5`).
- **Validation Gate:**
  - Unit tests pass with mocked GraphQL transport + fake Postgres cursor (covering retry recovery when `create_item` succeeded remotely before local DB commit, plus verifying records from any non-bound `project_id` are never queried or emitted).
  - Running `./scripts/publish.sh --dry-run --limit 5` prints exact JSON column payloads for 5 records from `MONDAY_PUBLISH_PROJECT_ID` with zero Monday writes and no project/account column values.
  - Smoke-test creating 1 throwaway item in `Sandbox` via CLI, run a second time, verify `publishing.publishing_references` prevents duplicate creation, and confirm `items_page_by_column_values` recovery works if the local reference row is deleted and re-run.

---

### Milestone 2 — `People & Organizations` Sync
**Goal:** Populate the anchor directory board cleanly and verify deduplicated identity/person linking.

- **Changes:**
  - Implement `PeoplePublisher` syncing `canonical.people` and `identity_type = 'organization'` rows in `canonical.platform_identities` exclusively for the configured `MONDAY_PUBLISH_PROJECT_ID`.
  - Compute revision fingerprint from `(person.name, primary_profile_url, primary_vanity_name, identity_count)` so updates only fire on real changes.
- **Validation Gate:**
  - Run `./scripts/publish.sh --stage people --limit 25` against the Sandbox/target `People & Organizations` board.
  - Open Monday.com in browser: confirm Zack Kass appears under `Primary Owner`, external humans under `External Contacts` with clickable LinkedIn profile URLs, and organizations (like companies from `@mentions`) under `Organizations`.
  - Re-run `--stage people --limit 25` -> verify **0 created, 0 updated (skipped)** and Postgres `publishing.publishing_references` count = `25`.

---

### Milestone 3 — `Conversations (DMs)` & Chronological Message Updates Sync
**Goal:** Publish private DMs (`conversation_type = 'direct_message'`) with relational links to `People`, AI enrichment metadata, and message transcripts while protecting staff edits.

- **Changes:**
  - Implement `ConversationPublisher`:
    - Automatically ensures referenced `People` exist in Monday first (dependency-ordered).
    - Maps `enrichment.conversation_assessments` -> group placement (`Needs Our Reply`, `Awaiting Their Reply`, `Scheduled`, `Completed / No Action`, `Spam / Unsolicited`), `Is Spam`, `Action Owner`, `Action Status`, `Action Summary`.
    - Maps `enrichment.conversation_intents` -> multi-select `Intents` (`dropdown`) + `Other Intent Details` (`llm_description` when `other_review*` is present).
    - Maps `enrichment.events` & `enrichment.reply_suggestions` -> `Event` & `Draft Reply`.
    - Posts each `canonical.messages` entry chronologically as a Monday Update (`entity_type = 'MessageUpdate'` in `publishing.publishing_references` so messages are never reposted twice).
    - Omits all **Staff-Owned** columns (`Assigned Staff`, `Staff Status`, `Staff Notes`, `Promoted CRM Lead`) from every `create`/`update` payload.
- **Validation Gate:**
  - Publish a curated sample of 10–15 DMs covering all 5 groups (needs reply, awaiting reply, completed, spam, `other_review`).
  - **Staff-Preservation Test:** In the Monday.com UI, manually assign a staff member to `Assigned Staff`, set `Staff Status = 'In Review'`, and write `"Test staff note"` in `Staff Notes`. Then force a revision bump/update on that conversation and re-run `publish.sh`:
    - Verify `Action Summary` / `Intents` update cleanly,
    - Verify `Assigned Staff`, `Staff Status`, and `Staff Notes` are **100% preserved**, and
    - Verify existing message Updates are **not duplicated**.

---

### Milestone 4 — `Social Posts` & `Mentions & Notifications` Sync
**Goal:** Publish `conversation_type = 'feed_post'`, `canonical.mentions`, and `canonical.notifications` while preserving strict separation between **Post Author**, **Commenters**, and **@Mentioned Entities**.

- **Changes:**
  - Implement `PostPublisher`: publishes `feed_post` conversations to **`Social Posts`**, wiring `Post Author` (`feed_post` author), `Commenters` (`conversation_participants` minus post author), and `Mentioned Entities` (`canonical.mentions`), plus posting post body + comments as Updates.
  - Implement `NotificationMentionPublisher`: publishes `canonical.notifications` (and unlinked `canonical.mentions` if standalone) to **`Mentions & Notifications`**, linking `Actor`, `Mentioned Entity`, and `Source Post`, syncing `Read State` (`Unread`/`Read`), `Notification Intents`, and `Action Status`.
- **Validation Gate:**
  - Publish recently captured `@mention` posts (e.g., Lucas de Medeiros Henrique mentioning Cristina Junqueira & Zack Kass; Ryan Kelly mentioning Zack Kass).
  - Verify in Monday UI & CRM Viewer (`http://127.0.0.1:8794`):
    - On the Lucas post item: `Post Author = Lucas de Medeiros Henrique`, `Commenters` has **only** commenters, and `Mentioned Entities` contains `Zack Kass` + `Cristina Junqueira`.
    - On the Mentions board: notification row links cleanly to `Actor = Lucas`, `Source Post`, and `Mirrored Post URL`, and transitioning a notification from `Unread` -> `Read` in Postgres moves the Monday item cleanly on re-sync without duplicating it.

---

### Milestone 5 — Bidirectional `Intent Taxonomy` Config Read (Optional / When Ready)
**Goal:** Allow staff to curate intent definitions in Monday.com's `Intent Taxonomy` board and pull them into `enrichment.intents`.

- **Changes:**
  - Implement `IntentTaxonomySync` in `services/publisher/` reading `Intent Taxonomy` items into `enrichment.intents` (preserving backward compatibility with existing intent codes) and syncing label options onto the `Dropdown` columns of `Conversations (DMs)`, `Social Posts`, and `Mentions & Notifications`.
- **Validation Gate:**
  - Update an intent description on the Monday `Intent Taxonomy` board -> run taxonomy sync -> verify `enrichment.intents` updates in PostgreSQL (`./scripts/psql.sh`) and `enricher` reflects the updated description without breaking existing `conversation_intents` foreign keys.

---

### Milestone 6 — Continuous Publisher Worker, Safety Controls & CRM Viewer Links
**Goal:** Turn `services/publisher` into an automated background stage alongside `ingestor` (:8791) and `enricher` (:8792).

- **Changes:**
  - Wire FastAPI service (`/health`, `/stats`, `/publish/scan`) on port `8793` in `services/publisher/src/kass_publisher/app.py` and enable its background poller reading `canonical.canonical_changes` / `enrichment.enrichment_changes` vs `publishing.publishing_references` strictly scoped to the single configured `MONDAY_PUBLISH_PROJECT_ID` (failing closed if unset).
  - Move config from `Sandbox` (`14549224`) to production **`Content Workspace` (`13568966`)** boards (removing `profiles: ["scaffold"]` from `infra/docker-compose.yml` once verified).
  - Add a read-only join to `publishing.publishing_references` in `services/viewer` (`:8794`) so inspecting any Person, Conversation, Post, or Notification displays its live Monday.com item ID / deep link.
- **Validation Gate:**
  - Run `./scripts/status.sh` -> all services (`postgres`, `collector-receiver`, `ingestor`, `enricher`, `publisher`, `viewer`) report healthy.
  - Capture a fresh LinkedIn DM or `@mention` -> wait for `ingestor` (5s) -> `enricher` (10s) -> `publisher` -> confirm the record appears in Monday **`Content Workspace`** and its Monday link shows in the **CRM Viewer** (`http://127.0.0.1:8794`).
