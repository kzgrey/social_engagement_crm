# Kass Project — Synchronization Architecture

**Status:** Working architecture / v0.1  
**Last updated:** 2026-12-08

## 1. Purpose

Build a platform-independent system that collects Zack Kass's social and media interactions, maintains a synchronized representation of those interactions, enriches them with AI-derived information, and publishes actionable information into staff-facing systems such as Monday.com.

The immediate use case is LinkedIn engagement, particularly conversations, mentions, tags, comments, and notifications associated with speaking engagements. Instagram is a subsequent target. The architecture must support additional media platforms, including email, without redesigning the core object model.

This document establishes the conceptual architecture, shared vocabulary, component responsibilities, data contracts, and implementation methodology. Use it when defining work items, reviewing implementation decisions, or returning to the project after working on something else. It is not a finalized database migration or deployment specification.

## 2. Quick reference

The system is called the **Synchronization Pipeline**.

| Stage | Component | Output | Responsibility |
|---|---|---|---|
| Collection | **Collector** | `RawCapture` | Capture platform-native source data. |
| Ingestion | **Ingestor** | `CanonicalChange` | Convert source data into the canonical schema, deduplicate, and persist it. |
| Enrichment | **Enricher** | `EnrichmentChange` | Derive additional information from canonical data. |
| Publishing | **Publisher** | `PublishingResult` | Publish canonical and enriched information into external management systems. |

Use these exact names in design discussions, work items, interfaces, and documentation. **Publisher** replaces the earlier proposed name **Projector**; `PublishingResult` replaces `ProjectionResult`.

The fundamental distinction is:

- **Raw data:** What the source platform exposes.
- **Canonical data:** What the source data means in our platform-independent object model.
- **Enriched data:** What our system derives or associates with that data.
- **Published data:** The representation of canonical and enriched information in a destination system.

## 3. Architecture overview

<img src="mermaid-diagram.png" alt="Alt text" width="50%" />

```mermaid
flowchart TD
    A[Source platforms: LinkedIn, Instagram, email, etc.] --> B[Collector]
    B -->|RawCapture| R[(Durable raw capture storage or queue)]
    R --> C[Ingestor]
    C --> D[(Canonical data store)]
    C -->|CanonicalChange| E[Enricher]
    E --> F[(Enrichment data)]
    C -->|CanonicalChange| G[Publisher]
    E -->|EnrichmentChange| G
    D --> G
    F --> G
    G --> H[Monday.com or other destinations]
    G -->|PublishingResult| J[(Publishing state)]
    H -.->|Intent definitions: configuration read| I[Intent configuration]
    I -.-> E
```

The diagram shows logical component boundaries. In the repository, each stage is organized as an independently deployable service under `services/`, sharing versioned schemas and canonical entity definitions from `packages/`.

Although the four stages describe a logical progression, they should not be implemented as a single all-or-nothing synchronous operation. Once source data is durably captured and ingested, enrichment and publishing can be retried independently. Publishing may be triggered by canonical changes or enrichment changes, subject to the destination's readiness rules; it need not wait for every possible enrichment to complete.

### 3.1 Repository layout and technology stack

| Component / Area | Repository Path | Technology Stack |
|---|---|---|
| **Shared boundary contracts** | `packages/contracts/` (`kass-contracts`) | Python 3.11+ (`uv` workspace, Pydantic-compatible contracts) |
| **Canonical object model** | `packages/canonical-model/` (`kass-canonical-model`) | Python 3.11+ (`Entity`, `ExternalReference`, `SyncCheckpoint`, `PublishingReference`) |
| **Collector — Extension** | `services/collector/browser-extension/` | Chrome Manifest V3 JavaScript |
| **Collector — Capture Receiver** | `services/collector/receiver/` | Node.js (`>=20`, ESM) HTTP server + Docker |
| **Collector — Automation & Platforms** | `services/collector/automation/` (`kass-collector-automation`) | Python 3.11+, Windows UI Automation (`uiautomation`), Win32 `SendInput`, stdlib `urllib` |
| **Ingestor** | `services/ingestor/` (`kass-ingestor`) | Python 3.11+, FastAPI, SQLAlchemy 2.x, Alembic, PostgreSQL |
| **Enricher** | `services/enricher/` (`kass-enricher`) | Python 3.11+, FastAPI, SQLAlchemy 2.x, `httpx`, AI/rule pipelines |
| **Publisher** | `services/publisher/` (`kass-publisher`) | Python 3.11+, FastAPI, SQLAlchemy 2.x, `httpx` (Monday.com GraphQL & `Intent` sync) |
| **Infrastructure & Operations** | `infra/`, `scripts/` | Docker, Docker Compose, PostgreSQL 16 (per-stage schemas), Bash & PowerShell scripts |

Note that `Configuration` (reading `Intent` definitions from Monday.com) is implemented within `services/publisher/` (`destinations/monday/`) rather than as a fifth microservice.

## 4. Component responsibilities and contracts

### 4.1 Collector — Collection

The Collector acquires source data in its native representation. Each source platform has a platform-specific collection implementation.

For the initial LinkedIn desktop workflow:

1. Standard **Google Chrome (`chrome.exe`)** runs on Windows with an authenticated client session (no Playwright Chromium or remote debugging port).
2. A Windows host automation driver (`services/collector/automation/`, invoked via `.\scripts\walk-linkedin-conversations.ps1`) attaches to the live Chrome window via **Windows UI Automation (`WindowsChromeMessagingUIA`)** to inspect rendered conversation rows (`. Press return to go to conversation details`, `. Active conversation`) and DPI-aware physical bounding rectangles.
3. The driver triggers the Chrome extension's silent `chrome.commands` keyboard shortcut (`Ctrl+Shift+Y` -> `capture-linkedin-conversation`) via Win32 `SendInput`, which invokes `executeLinkedInConversationCapture` on the active tab without injecting toast overlays into the LinkedIn DOM (avoiding unnecessary DOM mutations next to Messaging's embedded reCAPTCHA Enterprise iframe).
4. The extension captures either the full page across top + embedded `<iframe>` documents (`allFrames: true`) or the scoped single active conversation (`captureScope: "linkedin-conversation"`), transmitting it to the receiving system (default client timeout `120000` ms, max `600000` ms).
5. The receiving system durably accepts the capture (up to `500 MiB` default `DEFAULT_MAX_BODY_BYTES`, writing an inlined `.html` file alongside `_frame-<id>.html`, `.frames.json`, and `.capture.json` sidecars when applicable) and exposes the latest receipt via `GET /captures/latest`.
6. After `HttpReceiverClient` confirms persistence on `GET /captures/latest` and `JsonFileCheckpointStore` records the `SyncCheckpoint`, `LinkedInConversationWalker` moves the native Windows cursor along a randomized cubic-Bezier curve with minimum-jerk easing and endpoint-tapered jitter (`Win32InputBackend`) to a safe target point inside the next conversation row (scrolling the sidebar natively via `MOUSEEVENTF_WHEEL` if at the bottom of the visible list so LinkedIn un-occludes `msg-conversation-card--occluded` rows), performs a native left click (`isTrusted === true`), waits for the active row to change plus randomized human dwell (`4.0–9.0 s`), and repeats. A top-left corner cursor failsafe (`x <= 5, y <= 5`) aborts immediately. See [services/collector/automation/README.md](../services/collector/automation/README.md) for Windows setup and usage.

Browser automation and the Chrome extension are cooperating parts of the Collector. Other platforms may use supported APIs, webhooks, or other authorized collection mechanisms instead of browser automation.

The Collector is responsible for source access, acquisition, capture provenance, and collection progress. It does not perform canonical normalization, assign intentions, infer person identity, or publish records to Monday.com. It may extract source-native fields and identifiers from the available representation without converting them into canonical entities.

**Output: `RawCapture`**

A proposed minimal envelope contains:

- `captureId`: internally generated capture identifier, retained across delivery retries.
- `platformId`: source platform.
- `platformConnectionId`: source account or connection used for capture.
- `resourceType`: source resource being collected.
- `capturedAt`: time of acquisition.
- `payloadFormat` and `payloadVersion`: format information needed to interpret the payload.
- `payload`: source-native data, including available native identifiers and relationships.

A capture may contain one or multiple source objects. Retain enough source information to allow reprocessing when the Ingestor changes. Capture only authorized, relevant content; exclude authentication secrets, cookies, and unrelated browser data.

### 4.2 Ingestor — Ingestion

The Ingestor is the boundary between platform-specific data and the canonical object model. It receives `RawCapture` records and uses a platform-specific normalizer to translate native objects into canonical entities.

Its responsibilities are to:

- Validate and interpret captures; preserve or quarantine unsupported or malformed data.
- Extract native identifiers and their uniqueness scope.
- Resolve or create external references and internal entities.
- Preserve source relationships, content, and timestamps.
- Perform idempotent upserts and deduplication.
- Persist canonical changes without overwriting application-owned enrichment.
- Make committed changes available to downstream components.

**Output: `CanonicalChange`**

A logical record or event describing a successfully committed canonical mutation. Suggested fields are `changeId`, `entityType`, `entityId`, `operation`, `revision`, `captureId`, and `occurredAt`. Operations can include creation, update, and confirmed source deletion. A capture can produce zero or more changes; an unchanged record should not produce a new mutation merely because it was captured again.

This contract describes changes to persisted canonical data, not the raw-to-canonical conversion code itself. Downstream components can retrieve the canonical entity by ID rather than requiring a full entity payload in every change event.

For LinkedIn HTML captures, `LinkedInNormalizer` (`services/ingestor/src/kass_ingestor/normalizers/linkedin.py`) parses structured JSON payloads, scoped single-conversation HTML/JSON captures (`data-kass-capture-scope="linkedin-conversation"` / `.capture.json`), and full-page HTML documents (including `meta[name="como-t"]`, serialized React/Como components inside `window.__como_rehydration__.push(...)` matched by `props.viewTrackingSpecs.viewName`, and inlined/sidecar iframes). A dry-run CLI (`python3 -m kass_ingestor.cli` / `scripts/inspect-capture.sh` / `scripts/inspect-capture.ps1`) inspects a captured `.html` file or a batch directory without writing to the database.

For durable persistence, `PostgresCanonicalRepository` (`services/ingestor/src/kass_ingestor/postgres_repository.py`) implements transactional `ExternalReference`-keyed idempotent upserts across `canonical.*` **segregated by `project_id`** (`canonical.projects` + `(project_id, platform_id, external_type, external_namespace, external_id)` primary key on `canonical.external_references`, ensuring separate LinkedIn accounts such as `"Kevin"` and `"ZackKass"` never collide or merge canonical entities), writes `CanonicalChange` events to `canonical.canonical_changes`, quarantines unsupported/malformed payloads to `ingestor.quarantined_captures`, and tracks processed capture files by relative path + SHA-256 content hash (`ingestor.capture_files`) so unchanged files on disk are skipped without re-parsing. `CaptureDirectoryIngestor` (`batch_ingestor.py`) and the FastAPI service (`app.py`, port `8791`) continuously poll `RAW_CAPTURE_DIR` (`/data`) and expose `GET /health`, `GET /stats`, and `POST /ingest/scan`.

Current LinkedIn HTML extraction rules and verified coverage:

- **Platform & Connection:** `meta[name="como-t"]` provides platform application metadata; `identity-module` and `identity-self-profile` (`viewerProfileId`, `currentUserNonIterableProfileId`) identify the active `PlatformConnection`.
- **PlatformIdentity & Person:** `identity-self-profile`, `feed-actor*`, `feed-header-*`, and mention navigation payloads distinguish personal (`/in/`) from organization (`/company/`) identities and keep native profile IDs, URNs, and vanity names separate; `Person` candidates are never created for organizations or merged solely on matching display names.
- **Public discussions (`feed-full-update`):** Mapped to `Conversation` (`threadUrn`, `activityId`, `rootUrn`, `postSlugUrl`), `Message` (`feed-commentary`, `feed-article*`, relative timestamps preserved as relative), and author `ConversationParticipant` (`feed-actor` only, excluding header reaction actors or mentions).
- **Mentions (`feed-commentary` → `text-attr-*`):** Emitted only when an explicit entity navigation/action target (e.g., `action.tracking.actionType = "viewCompany"` or `/in/` / `/company/` target) is present, never from plain styling or generic hyperlinks alone.
- **Unverified in initial public feed sample:** Private direct-message threads/participants (`navigation-messaging` is navigation only), individual `Notification` records (`navigation-notifications`, `BADGE_NOTIFICATIONS`, and `[data-testid="toasts-title"]` are chrome/counts only), and `Event` records (`nav-more-events` is navigation only). Do not fabricate missing entities from UI controls or counts.

### 4.3 Enricher — Enrichment

The Enricher operates on canonical data after ingestion. It adds information our application derives from the source data, using AI, deterministic rules, or human review as appropriate.

Initial enrichment responsibilities:

- Classify conversations against the configured intention vocabulary.
- Resolve platform identities to real-world people when sufficient evidence exists.
- Correlate conversations and interactions with speaking engagements or organizations.
- Generate suggested responses in Zack's tone, using approved reference material and conversation history.

The Enricher must not replace source-native message content, source identifiers, or source relationships with inferred values. Classification failure must not cause loss of source data or require another collection pass. Reprocessing enrichment should be possible without re-collecting data.

**Output: `EnrichmentChange`**

A logical record or event describing a committed change to application-derived information. Suggested fields are `changeId`, `entityType`, `entityId`, `enrichmentType`, `revision`, `inputRevision`, `assignmentSource`, and `occurredAt`. Record confidence, evidence, model or rule version, and review status where relevant.

Enrichment should distinguish AI-generated information from human-confirmed information. Automated reclassification must not silently overwrite human-confirmed decisions.

### 4.4 Publisher — Publishing

The Publisher translates our canonical and enriched data into the destination system's native representation. Monday.com is the initial destination.

Its responsibilities are to:

- Determine which entities or changes should be published.
- Apply destination-specific mapping rules.
- Create or update destination records without creating duplicates.
- Maintain mappings between internal IDs and destination record IDs.
- Record publishing outcomes and retry failures independently of source collection or ingestion.

**Output: `PublishingResult`**

A record of a publishing attempt, including `publishingAttemptId`, `destinationConnectionId`, `entityType`, `entityId`, `publishedRevision`, `operation`, `status`, `destinationExternalId` (if known), `attemptedAt`, and failure information when applicable.

Publishing is not the act of sending a reply to a social media user. Suggested responses and staff-facing records may be published, but automatic outbound social replies are not part of the agreed initial architecture.

## 5. Canonical object model

The canonical schema is our private, platform-independent representation. Platform-specific data should be translated at the ingestion boundary rather than leaking into business logic. Internal objects have immutable internal IDs; source-native identifiers remain available through external references.

The following is a conceptual schema, not a finalized physical database design.

| Entity | Meaning and representative fields |
|---|---|
| `Platform` | Source system or supported platform. `id`, `name`, `type`. |
| `PlatformConnection` | A configured account or connection through which a platform is accessed. `id`, `platformId`, `accountIdentityId`, `credentialRef`. |
| `Person` | A real-world individual. `id`, `name`. |
| `PlatformIdentity` | An identity on a particular platform; may be associated with a known Person. `id`, `platformId`, `personId` (nullable), `username`, `displayName`, `profileUrl`. |
| `Conversation` | A persistent source conversation or thread. `id`, `platformId`, `subject`, `createdAt`, `updatedAt`. |
| `ConversationParticipant` | Links a conversation to its participating platform identities. `conversationId`, `platformIdentityId`. |
| `Message` | A source interaction containing content. `id`, `conversationId` (nullable), `authorIdentityId` (nullable if unknown), `type`, `content`, `parentMessageId`, `createdAt`, `updatedAt`. |
| `Mention` | A reference to a platform identity within a message, post, or comment. `id`, `messageId`, `mentionedIdentityId` (if known), `createdAt`. |
| `Notification` | A source-provided notification, possibly referencing another entity. `id`, `recipientIdentityId`, `type`, `relatedObjectType`, `relatedObjectId` (if resolved), `createdAt`, `readAt` (if available). |
| `Event` | A speaking engagement or other meaningful event. `id`, `name`, `organization`, `location`, `startTime`, `endTime`. |
| `Intent` | A configured category of intention or conversation context. `id`, `name`, `description`, `enabled`. |
| `ConversationIntent` | An assignment of an intention to a conversation. `conversationId`, `intentId`, `assignedAt`, `assignmentSource`, `confidence` (when applicable). |
| `ConversationEvent` | An association between a conversation and an event. `conversationId`, `eventId`; optional source, evidence, and confidence. |

### 5.1 Core relationships

```mermaid
erDiagram
    Platform ||--o{ PlatformConnection : has
    Platform ||--o{ PlatformIdentity : contains
    Person o|--o{ PlatformIdentity : resolves
    Platform ||--o{ Conversation : originates
    Conversation ||--o{ ConversationParticipant : has
    PlatformIdentity ||--o{ ConversationParticipant : participates
    Conversation o|--o{ Message : contains
    PlatformIdentity o|--o{ Message : authors
    Message ||--o{ Mention : contains
    PlatformIdentity o|--o{ Mention : references
    PlatformIdentity ||--o{ Notification : receives
    Conversation ||--o{ ConversationIntent : has
    Intent ||--o{ ConversationIntent : defines
    Conversation ||--o{ ConversationEvent : associated
    Event ||--o{ ConversationEvent : associated
```

A Person is distinct from a PlatformIdentity. A LinkedIn profile, Instagram account, and email address may ultimately resolve to the same Person, but a matching display name is not sufficient evidence to merge them. Messages and conversation participants retain their original platform identities even if person resolution changes later.

For now, Conversations are platform-specific. Cross-platform grouping by Person, Event, or Intent can be supported without asserting that two unrelated platform threads are the same Conversation. A unified cross-platform conversation entity is not yet defined.

Posts and comments may initially be represented as Message subtypes with parent relationships. This is a provisional representation to validate against actual source payloads. Notifications are distinct from the objects they reference: a notification about a mention is not a second copy of the mention or the message.

## 6. External references, deduplication, and checkpoints

### 6.1 ExternalReference

Maintain a mapping between every synchronized source object with a usable native identifier and its corresponding canonical entity.

| Field | Meaning |
|---|---|
| `entityType`, `entityId` | Canonical entity being referenced. |
| `platformId` | Originating platform. |
| `externalType` | Native object or identifier type. |
| `externalNamespace` | Scope within which the native identifier is unique. |
| `externalId` | Native identifier, treated as an opaque string. |
| `lastSyncedAt` | Most recent successful observation or synchronization. |
| `deletedAt` | Confirmed source deletion, where available. |

Enforce a unique constraint on:

```text
(platformId, externalType, externalNamespace, externalId)
```

The namespace must reflect the platform's actual ID uniqueness scope. It might represent the platform itself, an account, or a conversation. Do not automatically use the connection ID as the namespace if an object can be observed through multiple connections under the same native ID scope. Use a non-null, consistently normalized namespace even for globally unique identifiers.

Repeated captures of the same object must resolve to the same internal record. Preserve all available source identifiers and parent relationships; do not replace them with inferred or content-derived identifiers. Where a source does not expose a stable identifier, define a platform-specific fallback only after inspecting its behavior. A content hash alone cannot establish identity because distinct messages can contain identical content.

### 6.2 SyncCheckpoint

A `SyncCheckpoint` is a platform-specific progress marker, not necessarily an API cursor.

Suggested fields: `platformConnectionId`, `resourceType`, `scopeKey`, `checkpointData`, `checkpointVersion`, and `lastSuccessfulSyncAt`.

The Collector owns the interpretation of `checkpointData`. It might represent a native message ID, a timestamp with a tie-breaker, a pagination token, or traversal progress through conversations. A scope key allows checkpointing individual inboxes, threads, or other partitions when necessary.

Advance collection progress only after the associated captures are durably accepted and replayable. If the receiving system cannot acknowledge durable capture, retry rather than assume delivery succeeded. Collect overlapping windows or periodically reconcile when platform ordering, edits, late arrivals, or pagination make a simple high-water mark insufficient.

Collection checkpoints are distinct from ingestion, enrichment, and publishing processing state. Advancing a collection checkpoint does not imply that downstream processing is complete.

### 6.3 Publishing identity

Maintain a separate destination mapping for the Publisher, conceptually a `PublishingReference` with destination connection, canonical entity type and ID, destination object type/scope and ID, and last published revision. Source external references establish source identity; publishing references establish the destination representation of that identity.

Retries must use existing mappings or reconcile an uncertain previous creation before attempting another create. Destination-specific limitations may require additional reconciliation; exactly-once delivery across external systems is not assumed.

## 7. Intentions and conversation context

An **Intent** is a configurable category describing the purpose or context of an interaction. A `ConversationIntent` associates that category with a Conversation. Intent is independent of platform, interaction type, and event association.

Conversations can have multiple intentions. If someone initially contacts Zack to discuss a speaking engagement and later proposes a business partnership, retain one Conversation and associate both relevant intentions. Do not overwrite its earlier intention merely because the discussion has evolved.

Initial intention vocabulary from project discussions:

| Client-requested categories | Proposed additional categories |
|---|---|
| Speaking request | Business opportunity |
| Fan mail | Post-event engagement |
| Advisory request | Media or interview request |
| Testimonial | General networking |
| | Unsolicited solicitation or spam |
| | Other or requires review |

The first four are the initial client-requested categories; the others are proposed and should be validated. The vocabulary must be extensible without code changes.

Use stable intention identifiers independent of display labels. Renaming an intention should not invalidate existing assignments; retiring an intention should prevent new assignments without deleting history. The Enricher must classify against the current allowed vocabulary rather than inventing new intention identifiers.

The agreed initial direction is to use Monday.com as the configuration authority for intention definitions, provided the existing board and column setup supports the desired mapping. Import the vocabulary into our private system for validation and use during classification. A configuration file is a reasonable temporary fallback while validating the integration, but should not become a competing authority.

Message-level intention assignments, per-intention workflow state, and detailed context segmentation are possible extensions; conversation-level multi-intent tagging is the baseline. If assignments are corrected or retired, preserve sufficient provenance to distinguish intentional correction from an ordinary conversation pivot.

## 8. Monday.com integration

Monday.com is intended to be the staff-facing management interface, not the sole repository of source conversations or the canonical data store.

Provisional mapping, pending inspection of the client's existing boards:

| Canonical concept | Potential Monday.com representation |
|---|---|
| Conversation | Board item |
| Intentions | Multi-select Dropdown column |
| Messages | Item updates or another suitable representation |
| Person | Item on a Contacts board |
| Event | Item on an Events board |
| Relationships | Connect Boards columns |
| Assigned staff member | People column |
| Follow-up state | Status column |

Two distinct directions are involved:

- **Configuration read:** Monday.com supplies intention definitions to the private application.
- **Publishing:** The Publisher creates or updates staff-facing records from canonical and enriched data.

Maintain stable mappings between Monday.com intention labels and internal Intent IDs. Determine which fields are owned by Monday.com versus the private system before enabling updates to existing items. Staff-edited workflow fields should not be blindly overwritten by a publishing retry. General bidirectional synchronization of staff edits is not yet specified.

The final board structure, column IDs, labels, permissions, destination mappings, and ownership rules must be established after reviewing the client's current Monday.com environment. The table above is a design hypothesis, not a description of their actual boards.

## 9. Data ownership and processing guarantees

| Data | Ownership |
|---|---|
| Source message content, native IDs, timestamps, source relationships | Source platform; maintained by Ingestor |
| Canonical IDs and external references | Private application; maintained by Ingestor |
| Person resolution, intent assignments, event associations, suggested replies | Private application / Enricher, with human override where applicable |
| Intent definitions | Monday.com, subject to integration validation |
| Staff workflow fields | To be assigned explicitly during Monday.com integration |
| Destination record mappings and publishing state | Publisher |

Implementation principles:

1. **Idempotency:** Replaying the same capture or change must not create duplicate logical records or repeat external creations unintentionally.
2. **Durability:** Preserve source data before acknowledging it or advancing collection checkpoints. Canonical writes and their downstream change records must not silently diverge after a crash.
3. **Replayability:** Allow re-ingestion of retained raw captures and re-enrichment of canonical data without revisiting the source platform.
4. **Isolation:** Failures at one stage must not erase successfully completed work at earlier stages.
5. **Provenance:** Track source identifiers, capture references, timestamps, enrichment evidence, and destination mappings.
6. **Reconciliation:** Account for partial captures, edits, late-arriving records, and uncertain publishing outcomes. Do not infer deletion merely because an object is absent from a partial crawl.
7. **Version awareness:** Prevent older captures or stale enrichment results from blindly overwriting newer state. Where a source lacks reliable version metadata, define a platform-specific reconciliation policy.
8. **Privacy and access:** Protect captured client communications and restrict access. Keep credentials outside payloads, logs, and source control. Establish retention and authorized collection rules before production use.

The repository standardizes on **Python 3.11+** (`uv` workspace, FastAPI, SQLAlchemy/Alembic, Pydantic contracts, plus Windows UIA / Win32 native input for desktop Chrome automation) for the backend pipeline services (`collector/automation`, `ingestor`, `enricher`, `publisher`), **PostgreSQL** (with separate schemas for `collector`, `canonical`, `enrichment`, and `publishing`), and **Chrome Manifest V3 / Node.js** for the initial Collector browser extension and capture receiver POC. Event delivery transport/queueing, capture retention periods, exact retry policies, and production deployment topology remain implementation decisions. The component names and responsibilities do not depend on those choices.

## 10. Work-item methodology

Use component names as work-item prefixes so that responsibility is apparent from the title. Use the contract names when work crosses component boundaries.

| Prefix | Example work item |
|---|---|
| `[Collector][LinkedIn]` | Capture conversation and message payloads from Chrome. |
| `[Collector][LinkedIn]` | Define and persist platform-specific SyncCheckpoint state. |
| `[Ingestor]` | Implement RawCapture acceptance and durable replay. |
| `[Ingestor][LinkedIn]` | Normalize LinkedIn messages and threads into canonical entities. |
| `[Ingestor]` | Enforce ExternalReference uniqueness and idempotent upserts. |
| `[Enricher]` | Implement configurable conversation intent classification. |
| `[Enricher]` | Correlate conversations with Events. |
| `[Publisher][Monday]` | Map Conversation records to the existing staff board. |
| `[Publisher][Monday]` | Persist publishing references and reconcile retries. |
| `[Configuration][Monday]` | Retrieve and map the configured intention vocabulary. |
| `[Pipeline]` | Verify end-to-end recovery from a failure at each stage. |

`Configuration` and `Pipeline` are work-item groupings, not additional synchronization stages.

Every implementation work item should identify its component, input contract, expected output or durable state change, failure/retry behavior, and acceptance tests. The suggested work-item titles above are examples, not commitments to a particular backlog or deployment design.

### 10.1 Minimum end-to-end proof of concept

A suggested first vertical slice:

- Capture one accessible LinkedIn conversation and its messages as a `RawCapture`.
- Ingest the capture into Conversation, Message, PlatformIdentity, and ExternalReference records.
- Replay the same capture and confirm the canonical IDs and record counts remain unchanged.
- Classify the conversation against a configured intention list; persist the associations separately from source data.
- Re-run enrichment and confirm the original message content and source identifiers remain unchanged.
- After validating the destination configuration, publish the conversation and intention labels into Monday.com; retry and verify that no duplicate item is created.
- Simulate failures between stages and confirm that processing can resume without unnecessary source collection.

### 10.2 Additional acceptance scenarios

- A conversation pivots from post-event engagement to a business opportunity; both valid intentions remain associated with the same Conversation.
- Two different people share a display name; their identities are not automatically merged.
- A notification references a message that has not yet been collected; the unresolved reference can later be reconciled without duplicating either object.
- An existing source message is edited; ingestion updates the same canonical entity, preserving application-owned metadata.
- An intention is renamed; existing assignments continue to refer to its stable ID.
- Publishing times out after a destination record is created; retry reconciles the existing record rather than blindly creating another.

## 11. Resume here: current decisions and open work

The architectural vocabulary, microservices directory structure, shared contract packages, and initial stage service scaffolds are established. In the current repository, the Collector Chrome extension (with all-frames iframe capture, scoped single-conversation capture, and silent `Ctrl+Shift+Y` `chrome.commands` shortcut), Node.js capture receiver POC (500 MiB default body limit, inlined + sidecar frame persistence, `GET /captures/latest` confirmation endpoint), Windows native Collector walker (`services/collector/automation/` using UIA + humanized Win32 `SendInput` + `JsonFileCheckpointStore`), the **PostgreSQL-backed Ingestor stage** (`PostgresCanonicalRepository`, `ingestor.capture_files` SHA-256 ledger, `canonical.canonical_changes` log, continuous `/data` poller + FastAPI `/health`/`/stats`/`/ingest/scan`, plus Compose `start`/`restart`/`stop`/`status`/`logs`/`build`/`remove`, `db-backup`, and `psql` scripts), and the **PostgreSQL-backed Enricher stage** (`PostgresEnrichmentRepository`, `enrichment.entity_state` auto-detection of pre-existing un-enriched & newly updated canonical records, OpenAI Chat Completions JSON analyzer + deterministic rule fallback, `PersonResolver` 1:1 `canonical.people` resolution, spam modeled orthogonally as a meta concept in `enrichment.conversation_assessments`, `enrichment.events`/`conversation_events`, `enrichment.reply_suggestions`, `enrichment.enrichment_changes`, and FastAPI `/health`/`/stats`/`/enrich/scan` on `:8792`) are implemented, along with Python boundary contracts, `LinkedInNormalizer`, dry-run CLIs (`kass_ingestor.cli`, `kass_enricher.cli`), and read-only Monday.com inspector (`services/publisher`). Live Monday.com publishing synchronization remains to be wired.

**Agreed direction:** Four-stage Synchronization Pipeline (Collector, Ingestor, Enricher, Publisher) structured as microservices under `services/` with shared Python `packages/`; Python 3.11+ (`uv`, FastAPI, SQLAlchemy/PostgreSQL, plus Windows UIA / Win32 native input for real desktop Chrome automation) for backend pipeline services alongside the Manifest V3 Chrome extension and Node.js capture receiver; platform-independent canonical schema; preservation of native IDs; separate Person and PlatformIdentity; idempotent ingestion; platform-specific SyncCheckpoint; multiple intentions per Conversation; separate source and enriched data (with spam tracked as an orthogonal meta-assessment); Monday.com as the staff-facing destination and intended intention configuration authority.

**Immediate next steps:**

1. Start the Compose stack (`.\scripts\start.ps1` / `./scripts/start.sh`) with `OPENAI_API_KEY` configured in the repository root `.env` (or shell) and verify ingestion (`http://127.0.0.1:8791/stats`), auto-backfill enrichment (`http://127.0.0.1:8792/stats`), and Postgres state via `.\scripts\psql.ps1`.
2. Inspect the client's existing Monday.com boards and intention-related configuration before selecting final mappings or creating new boards.
3. Connect `services/publisher` workers consuming `enrichment.enrichment_changes` and `canonical.canonical_changes` to Monday.com with `publishing.publishing_references` reconciliation.

**Open design questions and dependencies:**

- LinkedIn authentication, authorized access, collection limits, and availability of historical messages, mentions, tags, and comments.
- Exact representation of posts, comments, attachments, mentions without stable IDs, and unresolved references.
- Whether to support message-level intentions, intent-specific workflow, or cross-platform conversation grouping.
- Event and organization representation and correlation rules.
- Destination board mapping, staff field ownership, and whether broader inbound Monday.com synchronization is needed.
- Event transport/queueing mechanism (e.g., Postgres transactional outbox vs. dedicated broker), raw capture retention, and production deployment details.

When returning to this project, begin with the four-stage vocabulary in Section 2, the entity model in Section 5, and the open work in this section. Keep the architecture small enough for the initial proof of concept while preserving the synchronization boundaries needed for additional platforms.
