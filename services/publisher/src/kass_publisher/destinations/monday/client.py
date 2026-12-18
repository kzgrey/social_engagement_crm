from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Callable, Optional
import urllib.error
import urllib.request

from kass_contracts import find_repo_root, parse_env_file


DEFAULT_MONDAY_API_URL = "https://api.monday.com/v2"
DEFAULT_MONDAY_API_VERSION = "2025-10"

_MUTATION_RE = re.compile(r"^\s*(?:#[^\n]*\n\s*)*mutation\b", re.IGNORECASE)


class MondayApiError(RuntimeError):
    """Raised when Monday.com returns HTTP or GraphQL errors."""


def parse_column_labels(settings_str: str | dict[str, Any] | None) -> list[str]:
    """Extract configured status/dropdown labels from a Monday column's settings JSON."""
    if not settings_str:
        return []
    if isinstance(settings_str, dict):
        parsed: Any = settings_str
    else:
        try:
            parsed = json.loads(settings_str)
        except (TypeError, ValueError):
            return []
    if not isinstance(parsed, dict):
        return []

    raw_labels = parsed.get("labels")
    labels: list[str] = []
    if isinstance(raw_labels, dict):
        for val in raw_labels.values():
            if isinstance(val, str) and val.strip():
                labels.append(val.strip())
    elif isinstance(raw_labels, list):
        for entry in raw_labels:
            if isinstance(entry, dict):
                name = entry.get("name") or entry.get("label")
                if isinstance(name, str) and name.strip():
                    labels.append(name.strip())
            elif isinstance(entry, str) and entry.strip():
                labels.append(entry.strip())
    return labels


def load_env_token(env_paths: list[Path] | None = None) -> tuple[str, str]:
    """Load MONDAY_API_TOKEN (and optional MONDAY_API_VERSION) from root .env (with legacy fallback)."""
    if env_paths is None:
        root = find_repo_root()
        here = Path(__file__).resolve()
        candidates = [
            root / ".env",
            Path.cwd() / ".env",
            here.parents[4] / ".env",
            Path.cwd() / "services" / "publisher" / ".env",
        ]
    else:
        candidates = env_paths

    token = ""
    version = ""
    for path in candidates:
        values = parse_env_file(path)
        if not values:
            continue
        if not token:
            token = values.get("MONDAY_API_TOKEN") or values.get("MONDAY_API_KEY") or ""
        if not version:
            version = values.get("MONDAY_API_VERSION") or ""
        if token and version:
            break
    return token, version


@dataclass(frozen=True)
class MondayReadOnlyClient:
    """Strictly read-only Monday.com GraphQL v2 client for workspace & board inspection."""

    api_token: str
    api_url: str = DEFAULT_MONDAY_API_URL
    api_version: str = DEFAULT_MONDAY_API_VERSION
    timeout_s: float = 15.0
    transport_fn: Optional[Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]] = None

    def __post_init__(self) -> None:
        if not self.api_token or not self.api_token.strip():
            raise ValueError(
                "Missing Monday.com API token. Pass --token, set MONDAY_API_TOKEN, "
                "or add MONDAY_API_TOKEN to the repo root .env."
            )

    def _post_graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if _MUTATION_RE.match(query or ""):
            raise ValueError("Refusing to execute GraphQL mutation in read-only inspection client.")

        headers = {
            "Authorization": self.api_token.strip(),
            "Content-Type": "application/json",
            "API-Version": self.api_version,
        }
        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables

        if self.transport_fn is not None:
            body = self.transport_fn(self.api_url, headers, payload, self.timeout_s)
        else:
            req = urllib.request.Request(
                self.api_url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                err_detail = ""
                try:
                    err_detail = exc.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    pass
                raise MondayApiError(
                    f"Monday.com API HTTP {exc.code}: {err_detail or exc.reason}"
                ) from exc
            except urllib.error.URLError as exc:
                raise MondayApiError(f"Could not reach Monday.com API: {exc.reason}") from exc

        if not isinstance(body, dict):
            raise MondayApiError("Unexpected non-object JSON response from Monday.com.")

        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            messages = [
                str(e.get("message") or e) if isinstance(e, dict) else str(e) for e in errors
            ]
            raise MondayApiError(f"Monday.com GraphQL error(s): {'; '.join(messages)}")
        if body.get("error_message"):
            raise MondayApiError(f"Monday.com API error: {body['error_message']}")

        data = body.get("data")
        if not isinstance(data, dict):
            raise MondayApiError("Monday.com response missing 'data' object.")
        return data

    def query(self, graphql_query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run an arbitrary read-only GraphQL query (mutations rejected)."""
        return self._post_graphql(graphql_query, variables=variables)

    def fetch_overview(
        self,
        *,
        board_limit: int = 50,
        include_users: bool = False,
        workspace_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Inspect authenticated identity, workspaces, boards, groups, and column schemas."""
        users_fragment = (
            """
            users(limit: 50) {
              id
              name
              email
              enabled
              is_admin
              is_guest
            }
            """
            if include_users
            else ""
        )
        ws_filter_arg = (
            ", workspace_ids: $workspaceIds" if workspace_id else ""
        )
        ws_var_decl = (
            ", $workspaceIds: [ID]" if workspace_id else ""
        )
        gql = f"""
        query ($boardLimit: Int!, $page: Int!{ws_var_decl}) {{
          me {{
            id
            name
            email
            account {{
              id
              name
              slug
            }}
          }}
          workspaces(limit: 50) {{
            id
            name
            kind
            description
          }}
          boards(limit: $boardLimit, page: $page{ws_filter_arg}) {{
            id
            name
            state
            board_kind
            items_count
            workspace {{
              id
              name
            }}
            groups {{
              id
              title
              color
            }}
            columns {{
              id
              title
              type
              settings_str
            }}
          }}
          {users_fragment}
        }}
        """
        variables: dict[str, Any] = {"boardLimit": int(board_limit), "page": 1}
        if workspace_id:
            variables["workspaceIds"] = [str(workspace_id)]

        data = self._post_graphql(gql, variables=variables)
        all_boards: list[dict[str, Any]] = list(data.get("boards") or [])

        # Paginate all boards when filtering inside a specific workspace
        if workspace_id and len(all_boards) >= int(board_limit):
            page_gql = """
            query ($boardLimit: Int!, $page: Int!, $workspaceIds: [ID]) {
              boards(limit: $boardLimit, page: $page, workspace_ids: $workspaceIds) {
                id
                name
                state
                board_kind
                items_count
                workspace {
                  id
                  name
                }
                groups {
                  id
                  title
                  color
                }
                columns {
                  id
                  title
                  type
                  settings_str
                }
              }
            }
            """
            page = 2
            while page <= 20:
                more = self._post_graphql(
                    page_gql,
                    variables={
                        "boardLimit": int(board_limit),
                        "page": page,
                        "workspaceIds": [str(workspace_id)],
                    },
                )
                batch = more.get("boards") or []
                if not batch:
                    break
                all_boards.extend(batch)
                if len(batch) < int(board_limit):
                    break
                page += 1
            data["boards"] = all_boards

        for board in data.get("boards") or []:
            if not isinstance(board, dict):
                continue
            for col in board.get("columns") or []:
                if isinstance(col, dict):
                    col["labels"] = parse_column_labels(col.get("settings_str"))
        return data

    def inspect_board(self, board_id: str, *, item_limit: int = 10) -> dict[str, Any]:
        """Inspect a single board's columns, groups, and a sample of its items."""
        gql = """
        query ($boardIds: [ID!], $itemLimit: Int!) {
          boards(ids: $boardIds) {
            id
            name
            state
            board_kind
            items_count
            workspace {
              id
              name
            }
            groups {
              id
              title
              color
            }
            columns {
              id
              title
              type
              settings_str
            }
            items_page(limit: $itemLimit) {
              cursor
              items {
                id
                name
                created_at
                group {
                  id
                  title
                }
                column_values {
                  id
                  type
                  text
                  value
                }
              }
            }
          }
        }
        """
        data = self._post_graphql(
            gql, variables={"boardIds": [str(board_id)], "itemLimit": item_limit}
        )
        boards = data.get("boards") or []
        if not boards:
            raise MondayApiError(f"Board '{board_id}' was not found or not accessible.")
        board = boards[0]
        for col in board.get("columns") or []:
            if isinstance(col, dict):
                col["labels"] = parse_column_labels(col.get("settings_str"))
        return board
