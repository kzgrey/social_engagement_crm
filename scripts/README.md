# Docker Management Scripts

Scripts for building and managing a Docker container running `server/` with a host bind mount for `PROJECT_REPOSITORY_PATH` (mapped to `/data` inside the container).

## Scripts

- `./scripts/build.sh` — Build the `kass-dom-capture-server:latest` image from `server/Dockerfile`.
- `./scripts/start.sh` — Create and start the container (builds the image automatically if missing).
- `./scripts/stop.sh` — Stop the running container (pass `--rm` to also remove it).
- `./scripts/restart.sh` — Restart the container (pass `--recreate` or `--build` to apply `.env` or image updates).
- `./scripts/status.sh` — Display container state, port bindings, host-to-container mount, and `/health` output.
- `./scripts/logs.sh` — Stream container logs (pass `--no-follow` to print and exit).
- `./scripts/remove.sh` — Stop and remove the container (pass `--rmi` to also remove the image; host data is preserved).

Pass `--help` to any script for all supported flags.

## Configuration

By default, all scripts read configuration from `server/.env` (falling back to defaults if absent), with support for environment variable or CLI flag overrides:

| Variable | Default | Purpose |
| --- | --- | --- |
| `PROJECT_REPOSITORY_PATH` | `/tmp/kass-dom-captures` | Host directory bind-mounted to `/data` in the container |
| `HOST` | `127.0.0.1` | Host IP to bind the published port on (container listens on `0.0.0.0` internally) |
| `PORT` | `8787` | Host and container port for the HTTP server |
| `CAPTURE_API_KEY` | *(unset)* | Optional API key passed into the container if set |
| `DOCKER_IMAGE_NAME` | `kass-dom-capture-server:latest` | Override Docker image name/tag |
| `DOCKER_CONTAINER_NAME` | `kass-dom-capture-server` | Override Docker container name |
