from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


def find_repo_root(start: Optional[Path] = None) -> Path:
    """Locate the repository root containing `infra/docker-compose.yml` or `.git`."""
    candidates = [start.resolve()] if start is not None else [
        Path.cwd().resolve(),
        Path(__file__).resolve(),
    ]
    for origin in candidates:
        cur = origin if origin.is_dir() else origin.parent
        for parent in (cur, *cur.parents):
            if (parent / "infra" / "docker-compose.yml").is_file() or (parent / ".git").exists():
                return parent
    here = Path(__file__).resolve()
    return here.parents[4] if len(here.parents) > 4 else Path.cwd().resolve()


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a .env file without executing shell code."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values

    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and (
            (val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")
        ):
            val = val[1:-1]
        values[key] = val
    return values


def load_repo_env(
    *,
    repo_root: Optional[Path] = None,
    fallback_paths: tuple[Path, ...] = (),
    override: bool = False,
) -> Optional[Path]:
    """Load `<repo_root>/.env` into `os.environ` (without overwriting existing vars by default).

    Returns the primary `.env` path that supplied values (or `None` if no `.env` file existed).
    When `<repo_root>/.env` exists, it takes precedence over any optional `fallback_paths`.
    """
    root = find_repo_root(repo_root)
    primary = root / ".env"

    merged: dict[str, str] = {}
    loaded_from: Optional[Path] = None

    for fb in fallback_paths:
        if fb.is_file():
            merged.update(parse_env_file(fb))
            if loaded_from is None:
                loaded_from = fb

    if primary.is_file():
        merged.update(parse_env_file(primary))
        loaded_from = primary

    for key, val in merged.items():
        if override or key not in os.environ or os.environ[key] == "":
            if val != "" or key not in os.environ:
                os.environ[key] = val

    return loaded_from
