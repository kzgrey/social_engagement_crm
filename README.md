# Kass Project — Social Engagement CRM

Synchronization Pipeline microservices for collecting social and media interactions, normalizing them into a canonical schema, enriching them with AI/rule-derived metadata, and publishing actionable records to staff-facing systems such as Monday.com. See [documentation/ARCHITECTURE.md](documentation/ARCHITECTURE.md) for the full architecture.

## The Fundamental Question
"Which relationships and opportunities deserve attention today, why do they matter, and what specific evidence supports that recommendation?"

## Repository Layout

- `packages/contracts/` — Shared Python boundary contracts (`RawCapture`, `CanonicalChange`, `EnrichmentChange`, `PublishingResult`).
- `packages/canonical-model/` — Shared Python canonical entities and reference models (`ExternalReference`, `SyncCheckpoint`, `PublishingReference`).
- `services/collector/`
  - `browser-extension/` — Manifest V3 Chrome extension for capturing active DOM payloads.
  - `receiver/` — Local/containerized Node.js HTTP capture receiver (`GET /health`, `GET /captures/latest`, `POST /capture`).
  - `automation/` — Python Windows UIA + humanized Win32 `SendInput` Chrome conversation walker and `SyncCheckpoint` helpers (`services/collector/automation/README.md`).
- `services/ingestor/` — Python service for `RawCapture` normalization, `ExternalReference` deduplication, and canonical persistence.
- `services/enricher/` — Python service for intent classification, person resolution, event correlation, and reply drafting.
- `services/publisher/` — Python service for Monday.com publishing, `PublishingReference` reconciliation, and `Intent` config sync.
- `infra/` — `docker-compose.yml` and PostgreSQL schema (`infra/db/001_initial_schema.sql` through `003_enrichment_tables.sql`).
- `scripts/` — Bash (`.sh`) and PowerShell (`.ps1`) scripts for managing the Docker Compose deployment (`start`, `restart`, `stop`, `build`, `status`, `logs`, `remove`, `psql`, `db-backup`, `enrich`) and CLI utilities.

## Quick Start

### 1. Configure Root `.env` & Start Full Stack (Postgres + Receiver + Ingestor + Enricher)

Copy [`.env.example`](.env.example) to `.env` at the repository root and set values like `PROJECT_REPOSITORY_PATH`, `OPENAI_API_KEY`, and `MONDAY_API_TOKEN`.

Build and start PostgreSQL (`infra/db/*.sql`), the Capture Receiver (`:8787`), the continuous Ingestor worker (`:8791`), and the Enricher service (`:8792`, auto-detecting un-enriched canonical rows with OpenAI or rule fallback) in one command:

```powershell
.\scripts\start.ps1
```

Or on Linux/macOS/WSL:

```bash
./scripts/start.sh
```

Stop or restart the stack:

```powershell
.\scripts\restart.ps1          # Restart running Compose services (-Build to rebuild images)
.\scripts\stop.ps1             # Stop Compose services (-Remove to also run docker compose down)
```

Database operations:

```powershell
.\scripts\psql.ps1        # Open interactive psql prompt
.\scripts\db-backup.ps1   # Save timestamped .sql backup to .\backups\
```

*(For receiver-only standalone mode outside Docker, run `npm start` in `services/collector/receiver`.)*

### 2. Load the Chrome Extension

1. Open `chrome://extensions` in Chrome.
2. Enable **Developer mode** (top right).
3. Click **Load unpacked** and select `services/collector/browser-extension/` in this repo.
4. Click the extension toolbar icon on any `http://` or `https://` page and choose **Capture** or **Capture LinkedIn Conversation** (or press `Ctrl+Shift+Y` on LinkedIn Messaging; choose **Settings** to customize the endpoint URL).

### 3. Automated LinkedIn Conversation Walk (Windows)

On Windows with standard Google Chrome open to LinkedIn Messaging, install dependencies and run the native OS mouse walker (see [services/collector/automation/README.md](services/collector/automation/README.md) for full Windows setup instructions):

```powershell
.\scripts\setup-collector-automation.ps1
.\scripts\walk-linkedin-conversations.ps1 --dry-run
.\scripts\walk-linkedin-conversations.ps1 --max-conversations 10
```

## Verification

Run the Python package and service tests:

```bash
PYTHONPATH="packages/contracts/src:packages/canonical-model/src:services/collector/automation/src:services/ingestor/src:services/enricher/src:services/publisher/src" \
  python3 -m unittest discover -s packages/contracts/tests && \
PYTHONPATH="packages/contracts/src:packages/canonical-model/src:services/collector/automation/src:services/ingestor/src:services/enricher/src:services/publisher/src" \
  python3 -m unittest discover -s packages/canonical-model/tests && \
PYTHONPATH="packages/contracts/src:packages/canonical-model/src:services/collector/automation/src:services/ingestor/src:services/enricher/src:services/publisher/src" \
  python3 -m unittest discover -s services/collector/automation/tests && \
PYTHONPATH="packages/contracts/src:packages/canonical-model/src:services/collector/automation/src:services/ingestor/src:services/enricher/src:services/publisher/src" \
  python3 -m unittest discover -s services/ingestor/tests && \
PYTHONPATH="packages/contracts/src:packages/canonical-model/src:services/collector/automation/src:services/ingestor/src:services/enricher/src:services/publisher/src" \
  python3 -m unittest discover -s services/enricher/tests && \
PYTHONPATH="packages/contracts/src:packages/canonical-model/src:services/collector/automation/src:services/ingestor/src:services/enricher/src:services/publisher/src" \
  python3 -m unittest discover -s services/publisher/tests
```

Run the capture receiver & Chrome extension tests:

```bash
npm --prefix services/collector/receiver test
node --test services/collector/browser-extension/test/extension.test.js
```

Dry-run the LinkedIn HTML normalizer against a captured `.html` file or batch directory without writing to a database:

```bash
./scripts/inspect-capture.sh /path/to/0001.html
./scripts/inspect-capture.sh /path/to/batch_dir/
```
