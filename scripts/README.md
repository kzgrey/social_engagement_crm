# Docker & Stack Management Scripts

Scripts for building, running, backing up, and inspecting the Docker Compose deployment (`infra/docker-compose.yml`: `postgres`, `collector-receiver`, `ingestor`, `enricher`, and `viewer`, mounting host `PROJECT_REPOSITORY_PATH` to `/data` inside containers) as well as running local CLI utilities.

## Scripts

Both Bash (`.sh`) and PowerShell (`.ps1`) versions are provided:

- `./scripts/start.sh` / `.\scripts\start.ps1` — Build and start the full Docker Compose deployment (`postgres`, `collector-receiver`, `ingestor`, and `enricher`, mounting `PROJECT_REPOSITORY_PATH` to `/data`, waiting for healthy status, and removing any conflicting legacy standalone container; supports `--no-build`/`-NoBuild`, `--recreate`/`-Recreate`, `--scan`/`-Scan`, and `--data-dir`/`-DataDir`).
- `./scripts/stop.sh` / `.\scripts\stop.ps1` — Stop all running Compose services (pass `--rm` / `--down` or `-Remove` / `-Down` to also run `docker compose down`, preserving `postgres_data` and host captures).
- `./scripts/restart.sh` / `.\scripts\restart.ps1` — Restart all Compose services (pass `--recreate` / `-Recreate` or `--build` / `-Build` to apply `.env` or code/image updates).
- `./scripts/db-backup.sh` / `.\scripts\db-backup.ps1` — Back up the running PostgreSQL database onto the host machine (default `<repo>/backups/*.sql`; supports `--format custom`/`-Format custom` for `.dump` and `--keep-last`/`-KeepLast`).
- `./scripts/psql.sh` / `.\scripts\psql.ps1` — Open an interactive `psql` shell directly into the running PostgreSQL container (or run `-Command <sql>` / `-File <path.sql>`).
- `./scripts/build.sh` / `.\scripts\build.ps1` — Build the Docker Compose images for `kass-crm` (`collector-receiver`, `ingestor`, `enricher`; supports `--no-cache`/`-NoCache` and `--service`/`-Service`).
- `./scripts/status.sh` / `.\scripts\status.ps1` — Display Compose stack container status (`docker compose ps -a`) and check live `/health` and `/stats` endpoints for `collector-receiver`, `ingestor`, `enricher`, and `viewer`.
- `./scripts/logs.sh` / `.\scripts\logs.ps1` — Stream Compose stack logs across all services or filtered by service (`postgres`, `collector-receiver`, `ingestor`, `enricher`; pass `--no-follow` / `-NoFollow` to print and exit).
- `./scripts/remove.sh` / `.\scripts\remove.ps1` — Stop and remove all Compose containers and networks (`docker compose down`; pass `--rmi` / `-RemoveImage` to remove locally built images, or `--volumes` / `-Volumes` to also remove `postgres_data`; host captures are always preserved).
- `./scripts/enrich.sh` / `.\scripts\enrich.ps1` — CLI backfill & inspection runner for `kass_enricher.cli`: auto-detects existing un-enriched `canonical.conversations` (`conversation_type='direct_message'`), `canonical.notifications`, and `canonical.platform_identities` (`--dry-run` previews backlog without writing; supports `--project`, `--limit`, `--notification-limit`, and `--force`).
- `./scripts/viewer.sh` / `.\scripts\viewer.ps1` — Run the read-only CRM Database & Relationship Viewer (`kass_viewer`, default `http://127.0.0.1:8794`) locally against PostgreSQL outside Docker.
- `./scripts/conversation-one-liners.sh` / `.\scripts\conversation-one-liners.ps1` — Generates report-grade one-liner summaries across all conversations from PostgreSQL and OpenAI (recipient, LinkedIn profile URL, `enrichment.intents` context, initial/latest historical dates, and stale open-agenda status; supports `--project`, `--limit`, `--workers`, `--sort latest|stale|oldest`, `--stale-days`, `--exclude-spam`, `--format text|markdown|csv|json`, and `--output`).
- `python3 scripts/generate_schema_diagram.py` / `./scripts/generate-schema-diagram.sh` — Parse `infra/db/*.sql` and render a Graphviz ER diagram PNG to `documentation/schema-diagram.png` (requires Graphviz `dot`; pass `--help` for `--input`, `--output`, and `--dot-out`).
- `./scripts/inspect-capture.sh` / `.\scripts\inspect-capture.ps1` — Dry-run `LinkedInNormalizer` against a captured `.html` file or batch directory (auto-loading `.frames.json` and `.capture.json` sidecars) and print extracted canonical entities without writing to a database.
- `./scripts/inspect-monday.sh` / `.\scripts\inspect-monday.ps1` — Read-only Monday.com GraphQL inspector (`kass_publisher.destinations.monday.cli`): validates API credentials (`$MONDAY_API_TOKEN` or root `.env`), lists workspaces/boards/columns/status labels (supports `--workspace-id <ID>` and paginated board discovery), validates mappings (`--validate-config --config-file <PATH>`), and inspects individual board items (`--board-id <ID>`).
- `./scripts/publish.sh` / `.\scripts\publish.ps1` — Single-project Monday.com publisher CLI (`kass_publisher.cli`): enforces single-project binding (`MONDAY_PUBLISH_PROJECT_ID`, e.g., `ZackKass_LinkedIn`) while keeping Monday.com payloads/config project-agnostic; supports `--dry-run`, `--provision-workspace --workspace-id 19012544 --write-config monday-boards.json`, `--validate-config`, `--provision-people-board`, `--config-file <PATH> --stage people|conversations|posts|notifications|all`, `--limit`, `--entity-id`, `--connection-id`, `--force`, `--published-only`, and live Milestone 1 Sandbox board smoke-testing (`--smoke-board-id <ID>`).
- `./scripts/setup-venv.sh` / `.\scripts\setup-venv.ps1` — Create/update the repository Python `>=3.10` virtual environment (`.venv`) and install all workspace packages and services (`contracts`, `canonical-model`, `collector/automation`, `ingestor`, `enricher`, `publisher`). Every Python-based script in `scripts/` automatically uses `.venv` once created.
- `.\scripts\setup-collector-automation.ps1` — Legacy alias that delegates directly to `.\scripts\setup-venv.ps1`.
- `.\scripts\walk-linkedin-conversations.ps1` — Windows PowerShell launcher for `kass_collector_automation.cli`: walks LinkedIn Messaging in a live Windows Chrome window using UIA row discovery, `Ctrl+Shift+Y` extension shortcut capture, `GET /captures/latest` confirmation, `SyncCheckpoint` persistence, and humanized cubic-Bezier Win32 mouse clicks (automatically uses `.venv` when present; pass `--dry-run` first to inspect targets without clicking; see `services/collector/automation/README.md`).
- `.\scripts\walk-linkedin-notifications.ps1` — Windows PowerShell launcher for `kass_collector_automation.notifications_cli`: uses pure OS-level Win32 keyboard/mouse operations (`Ctrl+L`, `KEYEVENTF_UNICODE`, humanized Bezier mouse clicks, `Ctrl+Shift+Y` extension capture + `GET /captures/latest` confirmation, `Alt+Left`) to navigate Chrome to LinkedIn Notifications, optionally select a filter pill (e.g., `--filter Mentions`), capture notification views, open each item, expand truncated post controls (`…more` / `see more`), capture the expanded post/thread, and return idempotently (supports `--no-capture`, `--skip-known`/`--no-skip-known`, `--seen-streak-limit`, `--project`, `--receiver-url`).
- `.\scripts\scheduler\run-linkedin-sync-job.ps1` — Back-to-back LinkedIn Messages + Notifications runner with mutex overlap protection, Chrome/Receiver pre-flight checks, safety-stop halting, and partitioned post-mortem logging (`<LogRoot>\YYYY\MM\DD\HHMMSS_<run-id>\` with `run.log`, `01-messages.log`, `02-notifications.log`, and `summary.json`).
- `.\scripts\scheduler\register-linkedin-sync-task.ps1` — Creates the hourly Windows Scheduled Task (`KassCRM-LinkedIn-HourlySync`) configured with `-LogonType Interactive` and `-WindowStyle Minimized` so Windows UIA/SendInput can drive Chrome cleanly.
- `.\scripts\scheduler\update-linkedin-sync-task.ps1` — Modifies an existing scheduled task's interval, start time, walker arguments, log root, execution time limit, or enabled/disabled state (`-Enable`, `-Disable`, `-RunNow`).
- `.\scripts\scheduler\unregister-linkedin-sync-task.ps1` — Removes the scheduled task (supports `-StopIfRunning`, `-WhatIf`, and optional `-PurgeLogs`).

Pass `--help` (Bash) or `-Help` (PowerShell) to any script for all supported options.

## Configuration

By default, all scripts read configuration from `.env` at the repository root (copy `.env.example` to `.env`; falls back to legacy service `.env` files or defaults if absent), with support for environment variable or CLI flag overrides:

| Variable | Default | Purpose |
| --- | --- | --- |
| `PROJECT_REPOSITORY_PATH` | `/tmp/kass-dom-captures` | Host directory bind-mounted to `/data` in the container |
| `HOST` | `127.0.0.1` | Host IP to bind the published port on (container listens on `0.0.0.0` internally) |
| `PORT` | `8787` | Host and container port for the HTTP server |
| `CAPTURE_API_KEY` | *(unset)* | Optional API key passed into the container if set |
| `POSTGRES_USER` | `kass` | PostgreSQL user for Compose stack, `db-backup`, and `psql` |
| `POSTGRES_PASSWORD` | `kass` | PostgreSQL password for Compose stack |
| `POSTGRES_DB` | `kass_crm` | PostgreSQL database name for Compose stack, `db-backup`, and `psql` |
| `POSTGRES_PORT` | `5432` | Host port mapped to Postgres container |
| `INGESTOR_PORT` | `8791` | Host port mapped to `ingestor` FastAPI service |
| `ENRICHER_PORT` | `8792` | Host port mapped to `enricher` FastAPI service |
| `VIEWER_PORT` | `8794` | Host port mapped to `viewer` read-only CRM web UI |
| `OPENAI_API_KEY` | *(unset)* | Optional OpenAI API key (root `.env` or shell) for AI enrichment; uses deterministic rules when unset |
| `OPENAI_MODEL` | `gpt-4o-mini` | OpenAI model used by `enricher` |
| `ENRICH_POLL_INTERVAL_SECONDS` | `10.0` | Background poll interval for `enricher` auto-detection/backfill |
| `PUBLISHER_PORT` | `8793` | Host port reserved for `publisher` service |
| `MONDAY_PUBLISH_PROJECT_ID` | *(required for sync)* | Single PostgreSQL `project_id` bound to Monday.com publishing (e.g., `ZackKass_LinkedIn`; invisible inside Monday.com) |
| `MONDAY_DESTINATION_CONNECTION_ID` | `monday-content-workspace` | Destination key stored in `publishing.publishing_references` and `publishing.publish_runs` |
| `MONDAY_API_TOKEN` | *(unset)* | Monday.com GraphQL API token (`inspect-monday` and `publish`) |
| `MONDAY_API_VERSION` | `2025-10` | Monday.com `API-Version` header value |
| `DB_BACKUP_DIR` | `<repo>/backups` | Host directory for `db-backup.ps1` / `db-backup.sh` outputs |
| `KASS_SYNC_LOG_DIR` | `<repo>/logs/linkedin-sync` | Partitioned log root (`YYYY\MM\DD\HHMMSS_<run-id>`) for `scripts/scheduler/run-linkedin-sync-job.ps1` |
| `DOCKER_IMAGE_NAME` | `kass-dom-capture-server:latest` | Override standalone Docker image name/tag |
| `DOCKER_CONTAINER_NAME` | `kass-dom-capture-server` | Override standalone Docker container name |
