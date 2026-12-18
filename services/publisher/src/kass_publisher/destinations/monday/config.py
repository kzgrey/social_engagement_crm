from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any, Mapping, Optional

from kass_contracts import find_repo_root, parse_env_file


DEFAULT_MONDAY_CONNECTION_ID = "monday-content-workspace"
DEFAULT_CONTENT_WORKSPACE_ID = "19012544"
DEFAULT_SANDBOX_WORKSPACE_ID = "19012544"

STAFF_OWNED_COLUMN_KEYS = frozenset(
    {
        "assigned_staff",
        "staff_status",
        "staff_notes",
        "relationship_notes",
        "promoted_crm_lead",
        "content_pipeline_link",
    }
)


def resolve_publish_project_id(
    explicit_project_id: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    env_paths: Optional[list[Path]] = None,
) -> str:
    """Resolve and strictly validate the single CRM project_id bound to Monday.com publishing.

    Monday.com boards remain completely unaware of the `project` concept; this binding exists
    solely in backend configuration so captures from other accounts never leak into Monday.
    """
    raw = (explicit_project_id or "").strip()
    if not raw:
        source_env = env if env is not None else os.environ
        raw = (source_env.get("MONDAY_PUBLISH_PROJECT_ID") or "").strip()
    if not raw:
        paths = env_paths if env_paths is not None else [find_repo_root() / ".env", Path.cwd() / ".env"]
        for path in paths:
            parsed = parse_env_file(path)
            cand = (parsed.get("MONDAY_PUBLISH_PROJECT_ID") or "").strip()
            if cand:
                raw = cand
                break

    if not raw:
        raise ValueError(
            "MONDAY_PUBLISH_PROJECT_ID must be set to a single PostgreSQL project_id "
            "(e.g. 'ZackKass_LinkedIn') before publishing."
        )
    if raw.upper() == "ALL" or "*" in raw or "," in raw or ";" in raw:
        raise ValueError(
            f"Invalid MONDAY_PUBLISH_PROJECT_ID '{raw}': only a single project_id may sync to Monday.com."
        )
    return raw


def resolve_config_file_path(raw_path: Optional[str | Path]) -> Optional[Path]:
    """Resolve an optional Monday board-mapping JSON path relative to CWD or repo root."""
    text = str(raw_path or "").strip()
    if not text:
        return None
    candidate = Path(text)
    if candidate.is_file() or candidate.is_absolute():
        return candidate
    repo_candidate = find_repo_root() / candidate
    if repo_candidate.is_file():
        return repo_candidate
    return candidate


@dataclass(frozen=True)
class MondayBoardMapping:
    board_id: str = ""
    canonical_id_column_id: str = ""
    groups: dict[str, str] = field(default_factory=dict)
    columns: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_id": self.board_id,
            "canonical_id_column_id": self.canonical_id_column_id,
            "groups": dict(self.groups),
            "columns": dict(self.columns),
        }


@dataclass(frozen=True)
class MondayPublisherConfig:
    project_id: str
    destination_connection_id: str = DEFAULT_MONDAY_CONNECTION_ID
    workspace_id: str = DEFAULT_CONTENT_WORKSPACE_ID
    people: MondayBoardMapping = field(default_factory=MondayBoardMapping)
    conversations: MondayBoardMapping = field(default_factory=MondayBoardMapping)
    posts: MondayBoardMapping = field(default_factory=MondayBoardMapping)
    notifications: MondayBoardMapping = field(default_factory=MondayBoardMapping)

    def to_dict(self) -> dict[str, Any]:
        # Intentionally omit project_id so exported Monday config contains no project concept.
        return {
            "destination_connection_id": self.destination_connection_id,
            "workspace_id": self.workspace_id,
            "people": self.people.to_dict(),
            "conversations": self.conversations.to_dict(),
            "posts": self.posts.to_dict(),
            "notifications": self.notifications.to_dict(),
        }

    def save_to_file(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        return path

    @classmethod
    def from_env(
        cls,
        *,
        project_id: Optional[str] = None,
        config_path: Optional[Path] = None,
    ) -> MondayPublisherConfig:
        resolved_project = resolve_publish_project_id(project_id)
        cfg_file = resolve_config_file_path(
            config_path if config_path else os.environ.get("MONDAY_CONFIG_FILE", "")
        )
        raw_json: dict[str, Any] = {}
        if cfg_file is not None:
            if not cfg_file.is_file():
                raise ValueError(f"MONDAY_CONFIG_FILE not found: {cfg_file}")
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError(f"MONDAY_CONFIG_FILE must contain a JSON object: {cfg_file}")
            raw_json = loaded

        def _board(section_key: str, env_prefix: str) -> MondayBoardMapping:
            sec = raw_json.get(section_key)
            sec_dict = sec if isinstance(sec, dict) else {}
            board_id = (
                os.environ.get(f"{env_prefix}_BOARD_ID", "").strip()
                or str(sec_dict.get("board_id") or "").strip()
            )
            canonical_col = (
                os.environ.get(f"{env_prefix}_CANONICAL_ID_COL", "").strip()
                or str(sec_dict.get("canonical_id_column_id") or "").strip()
            )
            groups = {
                str(k): str(v)
                for k, v in (sec_dict.get("groups") or {}).items()
                if v is not None
            }
            columns = {
                str(k): str(v)
                for k, v in (sec_dict.get("columns") or {}).items()
                if v is not None and str(k) not in STAFF_OWNED_COLUMN_KEYS
            }
            return MondayBoardMapping(
                board_id=board_id,
                canonical_id_column_id=canonical_col,
                groups=groups,
                columns=columns,
            )

        return cls(
            project_id=resolved_project,
            destination_connection_id=(
                os.environ.get("MONDAY_DESTINATION_CONNECTION_ID", "").strip()
                or str(raw_json.get("destination_connection_id") or "").strip()
                or DEFAULT_MONDAY_CONNECTION_ID
            ),
            workspace_id=(
                os.environ.get("MONDAY_WORKSPACE_ID", "").strip()
                or str(raw_json.get("workspace_id") or "").strip()
                or DEFAULT_CONTENT_WORKSPACE_ID
            ),
            people=_board("people", "MONDAY_PEOPLE"),
            conversations=_board("conversations", "MONDAY_CONVERSATIONS"),
            posts=_board("posts", "MONDAY_POSTS"),
            notifications=_board("notifications", "MONDAY_NOTIFICATIONS"),
        )
