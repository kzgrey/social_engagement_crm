# Docker Management Scripts

Scripts for building and managing a Docker container running `services/collector/receiver/` with a host bind mount for `PROJECT_REPOSITORY_PATH` (mapped to `/data` inside the container).

## Scripts

Both Bash (`.sh`) and PowerShell (`.ps1`) versions are provided:

- `./scripts/deploy.sh` / `.\scripts\deploy.ps1` — Push-button Docker Compose deployment of `postgres`, `collector-receiver`, and `ingestor` (mounts `PROJECT_REPOSITORY_PATH` to `/data`, builds images, waits for healthy status, and removes any conflicting standalone capture container; supports `--down`/`-Down`, `--status`/`-Status`, `--logs`/`-Logs`, `--scan`/`-Scan`).
- `./scripts/db-backup.sh` / `.\scripts\db-backup.ps1` — Back up the running PostgreSQL database onto the host machine (default `<repo>/backups/*.sql`; supports `--format custom`/`-Format custom` for `.dump` and `--keep-last`/`-KeepLast`).
- `./scripts/psql.sh` / `.\scripts\psql.ps1` — Open an interactive `psql` shell directly into the running PostgreSQL container (or run `-Command <sql>` / `-File <path.sql>`).
- `./scripts/build.sh` / `.\scripts\build.ps1` — Build the standalone `kass-dom-capture-server:latest` image from `services/collector/receiver/Dockerfile`.
- `./scripts/start.sh` / `.\scripts\start.ps1` — Create and start the container (builds the image automatically if missing).
- `./scripts/stop.sh` / `.\scripts\stop.ps1` — Stop the running container (pass `--rm` / `-Remove` to also remove it).
- `./scripts/restart.sh` / `.\scripts\restart.ps1` — Restart the container (pass `--recreate` / `-Recreate` or `--build` / `-Build` to apply `.env` or image updates).
- `./scripts/status.sh` / `.\scripts\status.ps1` — Display container state, port bindings, host-to-container mount, and `/health` output.
- `./scripts/logs.sh` / `.\scripts\logs.ps1` — Stream container logs (pass `--no-follow` / `-NoFollow` to print and exit).
- `./scripts/remove.sh` / `.\scripts\remove.ps1` — Stop and remove the container (pass `--rmi` / `-RemoveImage` to also remove the image; host data is preserved).
- `python3 scripts/generate_schema_diagram.py` / `./scripts/generate-schema-diagram.sh` — Parse `infra/db/*.sql` and render a Graphviz ER diagram PNG to `documentation/schema-diagram.png` (requires Graphviz `dot`; pass `--help` for `--input`, `--output`, and `--dot-out`).
- `./scripts/inspect-capture.sh` / `.\scripts\inspect-capture.ps1` — Dry-run `LinkedInNormalizer` against a captured `.html` file or batch directory (auto-loading `.frames.json` and `.capture.json` sidecars) and print extracted canonical entities without writing to a database.
- `./scripts/inspect-monday.sh` / `.\scripts\inspect-monday.ps1` — Read-only Monday.com GraphQL inspector (`kass_publisher.destinations.monday.cli`): validates API credentials (`$MONDAY_API_TOKEN` or `services/publisher/.env`), lists workspaces/boards/columns/status labels, and inspects individual board items (`--board-id <ID>`).
- `.\scripts\setup-collector-automation.ps1` — Create/activate `.venv` and install editable Python packages (`kass-contracts`, `kass-canonical-model`, `kass-collector-automation`, including `uiautomation` on Windows) for the Windows collector walker.
- `.\scripts\walk-linkedin-conversations.ps1` — Windows PowerShell launcher for `kass_collector_automation.cli`: walks LinkedIn Messaging in a live Windows Chrome window using UIA row discovery, `Ctrl+Shift+Y` extension shortcut capture, `GET /captures/latest` confirmation, `SyncCheckpoint` persistence, and humanized cubic-Bezier Win32 mouse clicks (automatically uses `.venv` when present; pass `--dry-run` first to inspect targets without clicking; see `services/collector/automation/README.md`).

Pass `--help` (Bash) or `-Help` (PowerShell) to any script for all supported options.

## Configuration

By default, all scripts read configuration from `services/collector/receiver/.env` (falling back to defaults if absent), with support for environment variable or CLI flag overrides:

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
| `DB_BACKUP_DIR` | `<repo>/backups` | Host directory for `db-backup.ps1` / `db-backup.sh` outputs |
| `DOCKER_IMAGE_NAME` | `kass-dom-capture-server:latest` | Override standalone Docker image name/tag |
| `DOCKER_CONTAINER_NAME` | `kass-dom-capture-server` | Override standalone Docker container name |
