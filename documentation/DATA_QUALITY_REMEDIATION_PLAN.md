# LinkedIn Data Quality & Pre-CRM Remediation Plan

**Document Purpose:** Living specification, root-cause diagnosis, and phased execution tracker for resolving the 9 data-quality issues identified in the LinkedIn `one-liners5.txt` export (882 conversations) prior to Monday.com publishing.  
**Created:** 2026-12-12  
**Overall Status:** `Code & Unit Tests Complete (2026-12-12); Pending Live DB Migration, Re-Enrichment & Report Verification`

---

## Executive Tracker

| Phase | Scope | Audit Issues Covered | Status | Verification State |
| - | - | - | - | - |
| **Phase 1** | Owner Identity Unification, Recipient Resolution & Project Isolation | **#1** Participant ID (51 Zack Kass records), **#4** Mixed accounts | `Implemented` | Unit tests pass; pending live DB backfill |
| **Phase 2** | Thread/Contact Model Clarity & End-to-End Provenance | **#2** Multi-thread URLs, **#6** Missing IDs & source evidence | `Implemented` | Unit tests pass; pending live DB audit |
| **Phase 3** | Structured Action Ownership & State in Enrichment DB | **#3** `Stale Open Agenda` conflicts, **#5** Action ownership | `Implemented` | Unit tests pass; pending `--force` re-enrich |
| **Phase 4** | Spam Rubric, Taxonomy Expansion & Event Canonicalization | **#7** Spam consistency, **#8** `other_review.*` gaps, **#9** Event names | `Implemented` | Unit tests pass; pending `--force` re-enrich |

---

## Baseline Diagnostic Evidence (2026-12-12)

Before designing fixes, PostgreSQL state was queried directly to establish ground truth for Issues **#1** and **#2**.

### 1. Split Owner Identities (`ZackKass_LinkedIn`)

Query against `canonical.platform_identities`, `canonical.people`, and `canonical.platform_connections` returned **two distinct `platform_identities` rows mapped to two distinct `canonical.people` rows** for Zack Kass:

| `identity_id` | `person_id` | `people.name` | `vanity_name` | `profile_url` | `is_conn_acct` |
| - | - | - | - | - | - |
| `552ffc30-a36e-4846-b53e-dbc637e21837` | `fe4913a4-9fbd-48f9-b43d-79cbcdb583aa` | `zackkass` | `zackkass` | `https://www.linkedin.com/in/zackkass` | `t` |
| `67c3346f-68bc-432d-859a-88b5402f9c24` | `f001727e-9f52-4db1-9d67-eae0e480fca2` | `Zack Kass` | *(empty)* | `https://www.linkedin.com/in/ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY` | `f` |

**Confirmed Root Cause Chain:**
1. In `services/ingestor/src/kass_ingestor/normalizers/linkedin.py` (`identity-self-profile` in feed/homepage HTML captures), `_extract_identity_from_subtree` extracted Zack's self-profile using `vanity_name = "zackkass"` (`linkedin:vanity`), while the enclosing container carried `viewerProfileId = "ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY"`. This registered `canonical.platform_connections` with `external_id = "ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY"` pointing to `account_identity_id = 552ffc30-...` (`zackkass`).
2. Subsequent messaging captures extracted `viewerProfileId = ACoAAAP4n-...` (`linkedin:id`) with display name `"Zack Kass"`, creating `67c3346f-...` (`Zack Kass`, `.../in/ACoAAAP4n-...`).
3. In `services/ingestor/src/kass_ingestor/postgres_repository.py`, `upsert_connection` matched the existing `external_references` entry for `ACoAAAP4n-...` and returned early without reconciling `67c3346f-...` or linking it to `552ffc30-...`.
4. In `services/enricher/src/kass_enricher/postgres_repository.py`, `resolve_identity` saw zero intersecting `profile_url`/`vanity_name`/`external_id` fields between `552ffc30` (`/in/zackkass`) and `67c3346f` (`/in/ACoAAAP4n...`), so it created two separate `canonical.people` rows (`fe4913a4` and `f001727e`).
5. In `services/enricher/src/kass_enricher/one_liners.py`, `fetch_conversations_for_one_liners` only excluded `account_identity_id` (`552ffc30`). Consequently, `67c3346f` (`Zack Kass`) bypassed the owner filter in `_resolve_recipient_record` and `determine_last_message_from`, causing **51 records** (such as outbound-only threads or threads where an external participant's display name sorted after `"Zack Kass"` / was absent) to report Zack Kass as the external recipient.

### 2. Multi-Thread Non-Zack Profile URLs

Querying the three cited multi-record contacts in `ZackKass_LinkedIn` returned **6 distinct conversations with 6 distinct native LinkedIn thread UUIDs**:

| `canonical.conversations.id` | `subject` | `external_namespace` | `external_id` (LinkedIn Thread UUID) | `msgs` | `min(created_at)` | `max(created_at)` |
| - | - | - | - | - | - | - |
| `ac2cb416-eb0a-405e-af14-19d5bc4f9c92` | `Malay Kashyap` | `linkedin:thread` | `61a5a08f-ebce-44b0-9d4e-68ebfcd2b27c` | `1` | `2026-07-30 07:04:20.938+00` | `2026-07-30 07:04:20.938+00` |
| `c62672d7-9686-4ab1-bd0e-a7d777ce5edc` | `Malay Kashyap` | `linkedin:thread` | `18c8c96a-5a0e-4c03-8d04-8eedfbdafb26` | `1` | `2026-08-25 10:30:07.234+00` | `2026-08-25 10:30:07.234+00` |
| `f85e659b-4964-40f0-9b62-5745c2bfaa9c` | `Mary Renner Beech` | `linkedin:thread` | `9020480d-9f0d-4492-a0f6-c06456057029` | `1` | `2026-04-03 14:02:43.147+00` | `2026-04-03 14:02:43.147+00` |
| `d3598f77-5427-4028-befb-b55b9f821aba` | `Mary Renner Beech` | `linkedin:thread` | `8ec553bb-e4c7-4db8-96f1-f49c4a75dedb` | `2` | `2026-04-03 14:02:43.991+00` | `2026-04-03 14:02:44.6+00` |
| `7d9d3a72-f3e5-49f3-8d2d-b0c00b96e352` | `Mick Doran` | `linkedin:thread` | `bfb61837-b47c-4025-b95f-94e8afb6137c` | `3` | `2026-03-21 15:41:35.858+00` | `2026-03-21 16:26:20.724+00` |
| `ba014fc2-73cd-442a-8233-9a7996256c36` | `Mick Doran` | `linkedin:thread` | `0acee8aa-2635-48a1-bdb4-87850045260d` | `1` | `2026-03-21 16:28:42.419+00` | `2026-03-21 16:28:42.419+00` |

**Diagnosis:** These are **not ingestor duplicate bugs of the same thread UUID**—LinkedIn itself assigned two different native thread UUIDs to each contact (e.g., an InMail / connection acceptance note vs a direct messaging thread, or separate outreach threads on different dates). They appeared "ambiguous" in `one-liners5.txt` because `--format text` omitted `conversation_id` and `linkedin:thread` UUIDs (#6) and because Contact records (`canonical.people`) were not separated from Conversation records (`canonical.conversations`).

---

## Phase 1: Owner Identity Unification, Recipient Resolution & Project Isolation

**Fixes:** Audit Issue **#1** (51 Zack Kass records) and Audit Issue **#4** (mixed `ZackKass_LinkedIn` / `Kevin_LinkedIn` projects).  
**Status:** `Pending`

### Precise Technical Changes

1. **Ingestor: Reconcile `platform_connections` with Native `linkedin:id` Owner Identity**
   - **Files:**
     - `services/ingestor/src/kass_ingestor/normalizers/linkedin.py`
     - `services/ingestor/src/kass_ingestor/service.py`
     - `services/ingestor/src/kass_ingestor/postgres_repository.py`
   - **Behavior:**
     - When `LinkedInNormalizer` extracts a self-profile node (`identity-self-profile` / `identity-module`) alongside `viewerProfileId`, ensure `NormalizedIdentity` includes `native_profile_id = viewer_id` so the native `linkedin:id` (`ACoAA...`) is anchored alongside `vanity_name` (`zackkass`), preventing two unlinked identities from being created.
     - In `PostgresCanonicalRepository.upsert_connection`, if an incoming connection shares `(project_id, platform_id, external_id)` with an existing `platform_connections` row whose `account_identity_id != new_account_identity_id`, attach an `external_references` alias or link both identities cleanly rather than silently keeping a disconnected secondary identity.

2. **Enricher / DB Repair: Merge Split Owner `platform_identities` & `canonical.people`**
   - **Files:**
     - `services/enricher/src/kass_enricher/postgres_repository.py`
     - `services/enricher/tests/test_enricher.py`
   - **Behavior:**
     - Extend `PostgresEnrichmentRepository.repair_corrupted_person_names()` (or add a companion `repair_split_connection_owner_identities()` called by `ensure_schema()`):
       - Within each `project_id`, find `platform_connections` rows and inspect their `canonical.external_references` (`entity_type = 'PlatformConnection'`, `external_id` e.g. `ACoAAAP4n...`).
       - Find all `canonical.platform_identities` in the same `(project_id, platform_id)` whose `external_references.external_id`, `username`, or `/in/<id>` `profile_url` matches either `pc.account_identity_id` OR the connection's `external_id`.
       - Merge their `person_id` into a single canonical `canonical.people` row (choosing the best human display name, e.g., `"Zack Kass"` over `"zackkass"`), delete orphaned empty `canonical.people` rows, and update `canonical.platform_identities.person_id`.
     - Ensure `resolve_identity()` also checks `canonical.platform_connections` external IDs / `username` matches so future identities belonging to a connected account always resolve to the owner's `Person`.

3. **One-Liner Exporter: Owner Exclusion by `person_id` & Handle + Safe Fallbacks**
   - **Files:**
     - `services/enricher/src/kass_enricher/one_liners.py`
     - `services/enricher/tests/test_one_liners.py`
   - **Behavior:**
     - Expand `account_identity_ids` in `fetch_conversations_for_one_liners` to include:
       1. `pc.account_identity_id`
       2. Every `pi.id` in the same `project_id` sharing `person_id` with `pc.account_identity_id`
       3. Every `pi.id` matched via `platform_connections` `external_references` (`external_id`)
     - In `_resolve_recipient_record`:
       - Never select any identity whose `identity_id` OR `person_id` belongs to the account owner set (or whose normalized `profile_url` / `vanity_name` matches a known owner identity).
       - If `conversation_participants` has no non-owner candidates (e.g., outbound-only threads or unparsed recipient), inspect **non-owner message authors** (`ctx.messages`) before falling back to `clean_subject`.
       - If only `clean_subject` is available (and differs from owner name), return `(clean_subject, None, None)` instead of ever emitting the owner's name or URL as the correspondent.
     - Inspect the 51 affected `ZackKass_LinkedIn` conversations in PostgreSQL during execution to determine whether those threads have a second participant lacking a `person` identity or only contain Zack's identity in `conversation_participants` (and record findings below).

4. **CLI / Project Isolation Guardrail (#4)**
   - **Files:**
     - `services/enricher/src/kass_enricher/one_liners_cli.py`
     - `scripts/conversation-one-liners.sh`
     - `scripts/conversation-one-liners.ps1`
   - **Behavior:**
     - When `--project` is omitted and `canonical.conversations` contains multiple distinct `project_id`s, require explicit opt-in via `--all-projects` (or pass `--project ZackKass_LinkedIn` explicitly in report runs and log a clear error/warning if mixed projects would otherwise be merged into one inbox file).
     - Ensure `scripts/README.md` documents `--project <PROJECT_ID>` vs `--all-projects`.

### Phase 1 Acceptance Criteria
- Query #1 returns **1 unified `person_id`** for Zack Kass (`people.name = 'Zack Kass'`).
- Re-running `./scripts/conversation-one-liners.sh --project ZackKass_LinkedIn` yields **0 records** whose `recipient_name == 'Zack Kass'` or `recipient_linkedin_url` contains `zackkass` / `ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY`.
- `--project` isolation prevents `Kevin_LinkedIn` records from mixing into Zack's inbox export unless `--all-projects` is explicitly specified.
- Unit tests in `test_enricher.py`, `test_one_liners.py`, and `test_ingestor.py` pass.

### Phase 1 Findings & Execution Notes
- **Implemented (2026-12-12):**
  - `services/ingestor/src/kass_ingestor/normalizers/linkedin.py`: Feed `identity-self-profile` / `identity-module` now preserves `native_profile_id = conn_id` (`viewerProfileId` / `currentUserNonIterableProfileId`) on the self identity.
  - `services/enricher/src/kass_enricher/postgres_repository.py`: Added `repair_split_connection_owner_identities()` (invoked via `ensure_schema()` / `repair_corrupted_person_names()`) to merge split owner `canonical.people` rows matching `platform_connections` and updated `resolve_identity_to_person()` to match `PlatformConnection` external references.
  - `services/enricher/src/kass_enricher/one_liners.py`: Expanded `fetch_conversations_for_one_liners()` owner exclusion across `account_identity_ids`, `account_person_ids`, `account_handles`, and `account_names`; `_resolve_recipient_record()` now skips all owner identities/persons/handles and scans non-owner message authors before falling back to `subject`.
  - `services/enricher/src/kass_enricher/one_liners_cli.py`: Added `--all-projects` guardrail; refuses to mix multiple projects when `--project` is omitted.
- **Pending Live DB Verification:** Run `ensure_schema()` / `./scripts/enrich.sh --project ZackKass_LinkedIn --force --limit 0` on the live Postgres instance and verify Query #1 collapses to 1 `person_id` and 0 exported records have Zack Kass as recipient.

---

## Phase 2: Thread/Contact Model Clarity & End-to-End Provenance

**Fixes:** Audit Issue **#2** (potential duplicate conversations) and Audit Issue **#6** (missing conversation IDs & source evidence).  
**Status:** `Pending`

### Precise Technical Changes

1. **Audit All Repeated Non-Zack Profile URLs Across `ZackKass_LinkedIn`**
   - Run a PostgreSQL grouping query over `canonical.conversations` -> `conversation_participants` -> `platform_identities` -> `canonical.people` where `COUNT(DISTINCT conversation_id) > 1` within `ZackKass_LinkedIn`.
   - Classify each multi-thread person into:
     - **Case A:** Distinct native `linkedin:thread` UUIDs (separate real LinkedIn threads linked to one `canonical.people` Contact — keep separate at Conversation level, link to same Contact in Monday.com).
     - **Case B:** True duplicate captures of the same underlying LinkedIn thread (different namespace/slug variants) — extend `reconcile_linkedin_conversation_threads` if any unmerged pattern appears.

2. **Add Conversation, Thread, Person, and Message Provenance Fields**
   - **Files:**
     - `services/enricher/src/kass_enricher/one_liners.py`
     - `services/enricher/src/kass_enricher/one_liners_cli.py`
     - `services/enricher/tests/test_one_liners.py`
   - **Behavior:**
     - Extend `fetch_conversations_for_one_liners` to fetch:
       - `thread_external_id` & `thread_external_namespace` from `canonical.external_references` (`entity_type = 'Conversation'`)
       - `recipient_person_id` & `recipient_identity_id`
     - Extend `extract_message_dates` to return `(initial_date, latest_date, days_since, initial_message_id, latest_message_id)` so every `Initial` / `Latest` date traces directly to an exact `canonical.messages.id`.
     - Expose on `ConversationOneLinerRecord` (`to_dict()`, `csv`, `markdown`, and `text`):
       - `conversation_id`, `thread_external_id`, `recipient_person_id`, `initial_message_id`, `latest_message_id`, and `intent_evidence` (from `enrichment.conversation_intents.evidence`).
       - In `--format text`, add a compact provenance suffix (e.g., `Ref: conv=<uuid> thread=<ext_id> msgs=<init_msg_id>..<last_msg_id>`) or clean structured block so `.txt` exports are auditable on their own.

3. **Define CRM Sync Separation Rule (Contacts vs Conversations)**
   - **Files:** `documentation/ARCHITECTURE.md` or Monday.com Publisher design notes
   - **Spec:** Monday.com sync (`services/publisher`) must maintain two relational entities cleanly:
     - **Contacts** keyed by `(project_id, canonical.people.id)` (1 row per real person).
     - **Conversations / Engagements** keyed by `(project_id, canonical.conversations.id)` linked to Contact (`person_id`), preventing multi-thread people like Malay Kashyap or Mick Doran from looking like duplicate contacts.

### Phase 2 Acceptance Criteria
- Every exported record (`text`, `markdown`, `csv`, `json`) traces unambiguously to `conversation_id`, `linkedin:thread` external ID, `recipient_person_id`, `initial_message_id`, `latest_message_id`, and stored `evidence`.
- Multi-thread contacts report matches verified DB counts with 0 unresolved same-thread duplicates.

### Phase 2 Findings & Execution Notes
- **Implemented (2026-12-12):**
  - `services/enricher/src/kass_enricher/one_liners.py`: Added `extract_message_dates_with_provenance()` returning `(initial_date, latest_date, days_since, initial_message_id, latest_message_id)`, fetched `thread_external_id` / `thread_external_namespace` from `canonical.external_references`, and added `recipient_person_id`, `recipient_identity_id`, and `intent_evidence` to `ConversationOneLinerRecord`, JSON, CSV, and `--format text` (`Ref: conv=... thread=... msgs=...`).
  - `services/enricher/src/kass_enricher/one_liners_cli.py`: Added `thread_external_id`, `recipient_person_id`, `intent_evidence`, `initial_message_id`, and `latest_message_id` to CSV output.
- **Pending Live DB Verification:** Run multi-thread grouping query across all 11 repeated non-Zack URLs in `ZackKass_LinkedIn` to confirm all are distinct native `linkedin:thread` UUIDs.

---

## Phase 3: Structured Action Ownership & State in Enrichment DB

**Fixes:** Audit Issue **#3** (`Stale Open Agenda` conflicts) and Audit Issue **#5** (boolean cannot represent action ownership).  
**Status:** `Pending`

### Precise Technical Changes

1. **PostgreSQL Schema Migration (`infra/db/005_action_state_and_normalization.sql`)**
   - Extend `enrichment.conversation_assessments` (which already holds per-conversation meta-assessments with `human` override tracking) with explicit action-state columns:
     - `action_owner TEXT NOT NULL DEFAULT 'none'` (`CHECK (action_owner IN ('owner', 'correspondent', 'staff', 'external', 'none'))`)
     - `action_status TEXT NOT NULL DEFAULT 'no_action'` (`CHECK (action_status IN ('awaiting_our_reply', 'awaiting_their_reply', 'scheduled', 'completed', 'no_action'))`)
     - `action_summary TEXT` (1 crisp phrase naming the concrete next step / pending deliverable)
     - `action_evidence_message_id TEXT REFERENCES canonical.messages(id)`
     - `action_due_at TIMESTAMPTZ`
     - `last_message_direction TEXT` (`'inbound' | 'outbound' | 'unknown'`)
     - `action_assignment_source TEXT NOT NULL DEFAULT 'rule'`
     - `action_confidence DOUBLE PRECISION`
     - `action_updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`

2. **Enrichment Prompt & Deterministic Guardrails (`services/enricher`)**
   - **Files:**
     - `services/enricher/src/kass_enricher/openai_client.py`
     - `services/enricher/src/kass_enricher/models.py`
     - `services/enricher/src/kass_enricher/pipelines/` (action derivation / deterministic fallback)
     - `services/enricher/src/kass_enricher/postgres_repository.py`
     - `services/enricher/src/kass_enricher/service.py`
   - **Behavior:**
     - Update `OpenAIConversationAnalyzer` JSON schema so enrichment directly classifies `action`:
       ```json
       "action": {
         "owner": "owner|correspondent|staff|external|none",
         "status": "awaiting_our_reply|awaiting_their_reply|scheduled|completed|no_action",
         "summary": "<concise next action or why closed>",
         "evidence_message_index": 0,
         "due_at_iso": "<YYYY-MM-DD or null>",
         "confidence": 0.0-1.0
       }
       ```
     - Map `evidence_message_index` to the actual `canonical.messages.id` for verifiable provenance.
     - Compute `last_message_direction` deterministically from the latest chronological message's `author_identity_id` vs unified owner `account_identity_ids` + owner `person_id`.
     - Add consistency guardrails: e.g., if `is_spam=true` and no reply was sent by owner, default `action_owner='none'`, `action_status='no_action'` unless explicitly flagged; preserve `AssignmentSource.HUMAN` overrides on re-enrichment.
     - Emit `EnrichmentChange` audit records when action state changes.

3. **One-Liner Report Alignment**
   - **Files:**
     - `services/enricher/src/kass_enricher/one_liners.py`
     - `services/enricher/src/kass_enricher/one_liners_cli.py`
   - **Behavior:**
     - Read persisted `action_owner`, `action_status`, `action_summary`, `action_due_at`, and `last_message_direction` directly from PostgreSQL instead of inventing `stale_with_open_agenda: bool` ad hoc inside the one-liner script.
     - Derive `stale_for_owner` deterministically: `(action_owner in ('owner', 'staff') and action_status == 'awaiting_our_reply' and days_since_latest >= stale_days)`.
     - Display separate columns/fields: `Action Owner`, `Action Status`, `Stale (Our Action)`, and `Next Step` — eliminating contradictions like Eva Bandelj (`"response pending"` -> marked stale/non-stale inconsistently) and distinguishing "reporter to email Zack" (`correspondent` / `awaiting_their_reply`) from "Zack owes fee quote" (`owner` / `awaiting_our_reply`).

### Phase 3 Acceptance Criteria
- Schema migration `005_...sql` applies cleanly and preserves idempotent re-enrichment (`--force --limit 0`).
- Every conversation in PostgreSQL has structured `action_owner`, `action_status`, `last_message_direction`, and `action_evidence_message_id`.
- `awaiting_their_reply` threads never show up as overdue actions owed by Zack/staff.

### Phase 3 Findings & Execution Notes
- **Implemented (2026-12-12):**
  - `infra/db/005_action_state_and_normalization.sql`: Added `action_owner`, `action_status`, `action_summary`, `action_evidence_message_id`, `action_due_at`, `last_message_direction`, `action_assignment_source`, `action_confidence`, and `action_updated_at` to `enrichment.conversation_assessments`.
  - `services/enricher/src/kass_enricher/pipelines/action_classifier.py` + `models.py` + `openai_client.py`: Added `ActionAssessmentResult`, `ActionClassifier`, indexed message transcripts (`[idx] (OWNER|CORRESPONDENT)`) for `evidence_message_index` provenance, and structured `action` extraction in `OpenAIConversationAnalyzer`.
  - `services/enricher/src/kass_enricher/repository.py` + `postgres_repository.py` + `service.py`: Added `record_action_assessment()` with `AssignmentSource.HUMAN` override protection and `EnrichmentChange` audit emission; populated `owner_identity_ids` in `_load_conversation_context()`.
  - `services/enricher/src/kass_enricher/one_liners.py` + `one_liners_cli.py`: Exported persisted `action_owner`, `action_status`, `action_summary`, `action_evidence_message_id`, and `last_message_direction`; derived `stale_with_open_agenda` deterministically when `action_owner in ('owner', 'staff') and action_status == 'awaiting_our_reply' and days_since >= stale_days`.
- **Verified:** `test_action_classifier_and_event_canonicalization` and `test_excludes_secondary_owner_by_person_id_and_emits_provenance_and_action_state` pass. Pending live `--force` re-enrichment.

---

## Phase 4: Spam Rubric, Taxonomy Expansion & Event Canonicalization

**Fixes:** Audit Issues **#7** (inconsistent spam), **#8** (taxonomy gaps like Amazon/Goodreads review requests), and **#9** (event name variants).  
**Status:** `Pending`

### Precise Technical Changes

1. **Explicit Cold-Outreach / Spam Rubric (#7)**
   - **Files:**
     - `services/enricher/src/kass_enricher/openai_client.py`
     - `services/enricher/tests/test_enricher.py`
   - **Behavior:**
     - Replace the vague spam instruction in `OpenAIConversationAnalyzer` with explicit decision criteria:
       - `is_spam = true`: Unsolicited mass/templated cold B2B sales, SaaS demos, lead-gen/appointment-setting, marketing agency pitches, automated sequence follow-ups ("bumping this to the top of your inbox"), or irrelevant affiliate/crypto blasts with no prior relationship or warm intro. *(Keep assigning the topical `vendor_pitch.*` intent alongside `is_spam = true`, preserving spam as an orthogonal meta concept.)*
       - `is_spam = false`: Genuine inbound speaking/media/advisory/book/consulting inquiries, warm mutual introductions, prior event attendees, existing contacts, or threads where Zack replied positively.
     - Re-run enrichment (`--force`) after updating prompt so `Frederic Brouillet`-style cold demo pitches are flagged uniformly.

2. **Cluster `other_review.*` & Expand Intent Taxonomy (#8)**
   - **Files:**
     - `infra/db/006_taxonomy_additions_and_event_aliases.sql` (or combined into `005`/`006`)
     - `services/enricher/src/kass_enricher/models.py` (`DEFAULT_INTENTS`)
   - **Pre-edit Investigation:** Query all rows in `enrichment.conversation_intents` where `intent_id LIKE 'other_review%'` (`~40` rows) grouped by `llm_description` / summary to identify every recurring uncovered intent.
   - **Planned Additive Intents (verified non-breaking — no existing IDs removed):**
     - e.g. `endorsement_request.reader_book_review` ("Amazon/Goodreads review request: Asks the recipient to leave a consumer book review or rating on a retail platform.")
     - Any other clear clusters discovered from the 40 `other_review.*` `llm_description` rows.

3. **Event Name Canonicalization & Alias Table (#9)**
   - **Files:**
     - `infra/db/005_action_state_and_normalization.sql` (or `006_...sql`)
     - `services/enricher/src/kass_enricher/openai_client.py`
     - `services/enricher/src/kass_enricher/pipelines/event_correlator.py`
     - `services/enricher/src/kass_enricher/postgres_repository.py`
     - `services/enricher/src/kass_enricher/one_liners.py`
   - **Behavior:**
     - Add `normalized_name TEXT` on `enrichment.events` + `enrichment.event_aliases (project_id, normalized_alias, event_id, PRIMARY KEY (project_id, normalized_alias))`.
     - Add deterministic normalizer `normalize_event_name(raw_name, organization=None) -> str`:
       - Strip edition/ordinal/year suffixes (`", 6th edition"`, `"2026"`, `"Annual"`, etc. — preserving edition metadata separately if desired without splitting the parent event key).
       - Strip leading possessive sponsor/host prefixes (`"Pattern's Accelerate Conference"` -> `name="Accelerate Conference"`, `organization="Pattern"`).
       - Normalize trailing generic descriptor duplicates (`"Vartech conference"` / `"Vartech"` -> normalized key `"vartech"`, while retaining clean display `name` `"Vartech Conference"` or `"Digital Now"`).
     - Update `OpenAIConversationAnalyzer` prompt to output `name` as the **canonical series name** (e.g., `"Digital Now"`, without `", 6th edition"`) and put host/sponsor into `organization`.
     - Update `PostgresEnrichmentRepository.record_event_correlation` to match on `enrichment.events.normalized_name` and `enrichment.event_aliases` before creating a new `enrichment.events` row.
     - Add an idempotent SQL/Python backfill repair helper (`merge_duplicate_events()`) to collapse existing duplicates like `"Digital Now"` / `"Digital Now, 6th edition"` and `"Vartech"` / `"Vartech conference"`, remapping `enrichment.conversation_events` without violating PKs.

### Phase 4 Acceptance Criteria
- Unsolicited cold product/agency pitches are flagged consistently (`is_spam = true` + `vendor_pitch.*`).
- `other_review.*` volume drops cleanly to only genuinely ambiguous/multi-topic/novel outreach, with identified clusters promoted to `enrichment.intents`.
- Duplicate variants (`Digital Now` / `Digital Now, 6th edition`, `Accelerate conference` / `Pattern's Accelerate conference`, `Vartech` / `Vartech conference`) map to a single canonical `event_id` per project.

### Phase 4 Findings & Execution Notes
- **Implemented (2026-12-12):**
  - `services/enricher/src/kass_enricher/openai_client.py`: Added explicit cold-outreach / spam classification rubric (`is_spam=true` for unsolicited SaaS/demo/agency/lead-gen pitches while keeping `vendor_pitch.*` intent) and canonical event series naming instructions.
  - `infra/db/006_taxonomy_additions.sql` + `services/enricher/src/kass_enricher/models.py`: Added `endorsement_request.reader_book_review` (bringing `DEFAULT_INTENTS` to 182 intents).
  - `infra/db/005_action_state_and_normalization.sql` + `services/enricher/src/kass_enricher/pipelines/event_correlator.py` + `postgres_repository.py` + `repository.py`: Added `normalize_event_name()`, `enrichment.events.normalized_name`, `enrichment.event_aliases`, alias-aware `record_event_correlation()`, and idempotent `merge_duplicate_events()`.
- **Verified Unit Tests (2026-12-12, Post-Review Fix Pass):**
  - `packages/contracts/tests`: 7 passed
  - `packages/canonical-model/tests`: 4 passed
  - `services/ingestor/tests`: 9 passed
  - `services/enricher/tests`: 22 passed (with closed-connection mock enforcement in `_FakeConnection` / `_RepairConn`)
- **Review Fix Pass Findings (2026-12-12):**
  - Fixed `psycopg.OperationalError: the connection is closed` in `services/enricher/src/kass_enricher/postgres_repository.py` (`repair_corrupted_person_names()` had dedented `return { ... }` outside `with self._cursor() as cur:`, calling `repair_split_connection_owner_identities(cur=cur)` and `merge_duplicate_events(cur=cur)` after connection close).
  - Replaced unescaped `LIKE` suffix match on `pi.profile_url` with exact `/in/<id>` `SPLIT_PART` equality so `_` in LinkedIn base64url `ACoAA...` IDs cannot act as a wildcard.
  - Updated `PostgresCanonicalRepository.upsert_connection()` (`services/ingestor/src/kass_ingestor/postgres_repository.py`) to propagate known `person_id` between differing `account_identity_id` rows sharing a `PlatformConnection`.
  - Changed `infra/db/005_action_state_and_normalization.sql` `action_evidence_message_id` FK to `ON DELETE SET NULL`.
  - Updated `one_liners.py` (`fetch_conversations_for_one_liners`, `generate_one_liner`, `_call_openai`) so migration `005` default (`none`/`no_action` with `last_message_direction IS NULL` and `action_confidence IS NULL`) does not mask un-enriched conversations, and secondary owner `profile_url` `/in/<id>` handles are excluded even prior to DB repair.
  - Added `repo.ensure_schema()` to `one_liners_cli.py` so migrations and owner/event repairs run automatically before report generation.
- **Pending Live DB Verification:** Rebuild containers, run `--force` re-enrichment on `ZackKass_LinkedIn`, and inspect remaining `other_review.*` clusters and merged `enrichment.events`.

---

## Verification & Rollout Protocol (Per Phase)

After each phase is implemented:
1. Run unit tests for touched packages/services (`packages/contracts`, `packages/canonical-model`, `services/ingestor`, `services/enricher`).
2. Rebuild and restart Docker services (`./scripts/build.sh` / `./scripts/restart.sh --build`) if `ingestor` / `enricher` containers changed.
3. Run targeted re-enrichment (`./scripts/enrich.sh --project ZackKass_LinkedIn --force --limit 0` after Phases 3/4, or `./scripts/enrich.sh --force --limit 5` first).
4. Re-run `./scripts/psql.sh` validation queries and regenerate `./scripts/conversation-one-liners.sh --project ZackKass_LinkedIn --format ...` to confirm metrics.
5. Record exact findings, SQL counts, and commit/verification notes directly under that phase's **`Findings & Execution Notes`** section in this document.
