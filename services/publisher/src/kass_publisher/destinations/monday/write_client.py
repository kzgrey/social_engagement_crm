from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.request

from kass_publisher.destinations.monday.client import (
    DEFAULT_MONDAY_API_URL,
    DEFAULT_MONDAY_API_VERSION,
    MondayApiError,
)


_RETRYABLE_HTTP_CODES = frozenset({429, 502, 503, 504})
_RETRYABLE_GQL_CODES = frozenset(
    {
        "COMPLEXITY_BUDGET_EXHAUSTED",
        "RateLimitException",
        "rate_limit_exceeded",
        "maxConcurrencyExceeded",
        "INTERNAL_SERVER_ERROR",
    }
)


def _extract_retry_delay_s(
    *,
    http_headers: Any = None,
    errors: list[dict[str, Any]] | None = None,
    default_s: float = 1.0,
) -> float:
    if http_headers is not None:
        retry_after = http_headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.2, min(60.0, float(retry_after)))
            except ValueError:
                pass
    if errors:
        for err in errors:
            if not isinstance(err, dict):
                continue
            ext = err.get("extensions")
            if isinstance(ext, dict):
                for key in ("retry_in_seconds", "retryAfter", "retry_after"):
                    val = ext.get(key)
                    if isinstance(val, (int, float)) and val > 0:
                        return max(0.2, min(60.0, float(val)))
            msg = str(err.get("message") or "")
            m = re.search(r"reset in (\d+) seconds?", msg, re.IGNORECASE)
            if m:
                return max(0.2, min(60.0, float(m.group(1))))
    return default_s


def _is_retryable_graphql_errors(errors: list[Any]) -> bool:
    for err in errors:
        if not isinstance(err, dict):
            continue
        ext = err.get("extensions")
        if isinstance(ext, dict):
            code = str(ext.get("code") or ext.get("error_code") or "")
            if code in _RETRYABLE_GQL_CODES:
                return True
        msg = str(err.get("message") or "").lower()
        if any(
            tok in msg
            for tok in ("complexity budget", "rate limit", "concurrency limit", "try again")
        ):
            return True
    return False


@dataclass
class MondayWriteClient:
    """Monday.com GraphQL v2 mutation & lookup client with rate-limit/complexity backoff."""

    api_token: str
    api_url: str = DEFAULT_MONDAY_API_URL
    api_version: str = DEFAULT_MONDAY_API_VERSION
    timeout_s: float = 20.0
    max_retries: int = 3
    backoff_base_s: float = 1.0
    transport_fn: Optional[Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]] = None
    sleep_fn: Callable[[float], None] = time.sleep

    def __post_init__(self) -> None:
        if not self.api_token or not self.api_token.strip():
            raise ValueError(
                "Missing Monday.com API token. Set MONDAY_API_TOKEN or add it to repo root .env."
            )

    def execute_graphql(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        api_version_override: Optional[str] = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": self.api_token.strip(),
            "Content-Type": "application/json",
            "API-Version": (api_version_override or self.api_version).strip(),
        }
        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables

        attempts = max(1, int(self.max_retries) + 1)
        last_error: Optional[Exception] = None

        for attempt in range(attempts):
            try:
                if self.transport_fn is not None:
                    body = self.transport_fn(self.api_url, headers, payload, self.timeout_s)
                else:
                    req = urllib.request.Request(
                        self.api_url,
                        data=json.dumps(payload).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                err_detail = ""
                try:
                    err_detail = exc.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    pass
                if exc.code in _RETRYABLE_HTTP_CODES and attempt + 1 < attempts:
                    delay = _extract_retry_delay_s(
                        http_headers=exc.headers,
                        default_s=self.backoff_base_s * (2**attempt),
                    )
                    self.sleep_fn(delay)
                    last_error = exc
                    continue
                raise MondayApiError(
                    f"Monday.com API HTTP {exc.code}: {err_detail or exc.reason}"
                ) from exc
            except urllib.error.URLError as exc:
                if attempt + 1 < attempts:
                    self.sleep_fn(self.backoff_base_s * (2**attempt))
                    last_error = exc
                    continue
                raise MondayApiError(f"Could not reach Monday.com API: {exc.reason}") from exc

            if not isinstance(body, dict):
                raise MondayApiError("Unexpected non-object JSON response from Monday.com.")

            errors = body.get("errors")
            if isinstance(errors, list) and errors:
                if _is_retryable_graphql_errors(errors) and attempt + 1 < attempts:
                    delay = _extract_retry_delay_s(
                        errors=[e for e in errors if isinstance(e, dict)],
                        default_s=self.backoff_base_s * (2**attempt),
                    )
                    self.sleep_fn(delay)
                    last_error = MondayApiError(str(errors[0]))
                    continue
                messages = [
                    str(e.get("message") or e) if isinstance(e, dict) else str(e)
                    for e in errors
                ]
                raise MondayApiError(f"Monday.com GraphQL error(s): {'; '.join(messages)}")

            if body.get("error_message"):
                raise MondayApiError(f"Monday.com API error: {body['error_message']}")

            data = body.get("data")
            if not isinstance(data, dict):
                raise MondayApiError("Monday.com response missing 'data' object.")
            return data

        raise MondayApiError(f"Monday.com request failed after {attempts} attempts: {last_error}")

    def find_item_by_column_value(
        self,
        *,
        board_id: str,
        column_id: str,
        value: str,
    ) -> Optional[str]:
        """Look up an existing Monday item ID via an exact column value (e.g. Canonical ID)."""
        gql = """
        query ($boardId: ID!, $columnId: String!, $values: [String!]!) {
          items_page_by_column_values(
            limit: 1,
            board_id: $boardId,
            columns: [{ column_id: $columnId, column_values: $values }]
          ) {
            items {
              id
              name
            }
          }
        }
        """
        data = self.execute_graphql(
            gql,
            variables={
                "boardId": str(board_id),
                "columnId": str(column_id),
                "values": [str(value)],
            },
        )
        page = data.get("items_page_by_column_values") or {}
        items = page.get("items") or []
        if not items:
            return None
        first_id = items[0].get("id")
        return str(first_id) if first_id is not None else None

    def find_item_by_name(self, *, board_id: str, item_name: str, limit: int = 100) -> Optional[str]:
        """Scan up to `limit` items on a board to match an item by exact name (fallback lookup)."""
        gql = """
        query ($boardIds: [ID!], $limit: Int!) {
          boards(ids: $boardIds) {
            items_page(limit: $limit) {
              items {
                id
                name
              }
            }
          }
        }
        """
        data = self.execute_graphql(
            gql,
            variables={"boardIds": [str(board_id)], "limit": int(limit)},
        )
        boards = data.get("boards") or []
        if not boards:
            return None
        items = ((boards[0] or {}).get("items_page") or {}).get("items") or []
        for item in items:
            if isinstance(item, dict) and str(item.get("name") or "") == item_name:
                return str(item["id"])
        return None

    def create_item(
        self,
        *,
        board_id: str,
        item_name: str,
        group_id: Optional[str] = None,
        column_values: Optional[dict[str, Any]] = None,
        create_labels_if_missing: bool = False,
    ) -> str:
        gql = """
        mutation (
          $boardId: ID!,
          $groupId: String,
          $itemName: String!,
          $columnValues: JSON,
          $createLabels: Boolean
        ) {
          create_item(
            board_id: $boardId,
            group_id: $groupId,
            item_name: $itemName,
            column_values: $columnValues,
            create_labels_if_missing: $createLabels
          ) {
            id
          }
        }
        """
        variables: dict[str, Any] = {
            "boardId": str(board_id),
            "itemName": item_name,
            "createLabels": bool(create_labels_if_missing),
        }
        if group_id:
            variables["groupId"] = str(group_id)
        if column_values is not None:
            variables["columnValues"] = json.dumps(column_values, ensure_ascii=False)
        data = self.execute_graphql(gql, variables=variables)
        created = data.get("create_item") or {}
        item_id = created.get("id")
        if not item_id:
            raise MondayApiError("Monday create_item response did not return an item id.")
        return str(item_id)

    def change_multiple_column_values(
        self,
        *,
        board_id: str,
        item_id: str,
        column_values: dict[str, Any],
        create_labels_if_missing: bool = False,
    ) -> str:
        gql = """
        mutation (
          $boardId: ID!,
          $itemId: ID!,
          $columnValues: JSON!,
          $createLabels: Boolean
        ) {
          change_multiple_column_values(
            board_id: $boardId,
            item_id: $itemId,
            column_values: $columnValues,
            create_labels_if_missing: $createLabels
          ) {
            id
          }
        }
        """
        data = self.execute_graphql(
            gql,
            variables={
                "boardId": str(board_id),
                "itemId": str(item_id),
                "columnValues": json.dumps(column_values, ensure_ascii=False),
                "createLabels": bool(create_labels_if_missing),
            },
        )
        updated = data.get("change_multiple_column_values") or {}
        return str(updated.get("id") or item_id)

    def change_item_name(
        self,
        *,
        board_id: str,
        item_id: str,
        item_name: str,
    ) -> str:
        """Update an existing Monday item's primary 'Item' ('name') column via change_simple_column_value."""
        safe_name = (item_name or "").strip()[:255]
        if not safe_name:
            raise ValueError("Monday item_name must not be empty.")
        gql = """
        mutation ($boardId: ID!, $itemId: ID!, $value: String!) {
          change_simple_column_value(
            board_id: $boardId,
            item_id: $itemId,
            column_id: "name",
            value: $value
          ) {
            id
            name
          }
        }
        """
        data = self.execute_graphql(
            gql,
            variables={
                "boardId": str(board_id),
                "itemId": str(item_id),
                "value": safe_name,
            },
        )
        updated = data.get("change_simple_column_value") or {}
        return str(updated.get("id") or item_id)

    def move_item_to_group(self, *, item_id: str, group_id: str) -> str:
        gql = """
        mutation ($itemId: ID!, $groupId: String!) {
          move_item_to_group(item_id: $itemId, group_id: $groupId) {
            id
          }
        }
        """
        data = self.execute_graphql(
            gql,
            variables={"itemId": str(item_id), "groupId": str(group_id)},
        )
        moved = data.get("move_item_to_group") or {}
        return str(moved.get("id") or item_id)

    def create_update(self, *, item_id: str, body: str) -> str:
        gql = """
        mutation ($itemId: ID!, $body: String!) {
          create_update(item_id: $itemId, body: $body) {
            id
          }
        }
        """
        data = self.execute_graphql(
            gql,
            variables={"itemId": str(item_id), "body": body},
        )
        created = data.get("create_update") or {}
        update_id = created.get("id")
        if not update_id:
            raise MondayApiError("Monday create_update response did not return an update id.")
        return str(update_id)

    def list_workspace_boards(
        self, *, workspace_id: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        gql = """
        query ($workspaceIds: [ID], $limit: Int!) {
          boards(workspace_ids: $workspaceIds, limit: $limit, state: active) {
            id
            name
            groups {
              id
              title
            }
            columns {
              id
              title
              type
            }
          }
        }
        """
        data = self.execute_graphql(
            gql,
            variables={"workspaceIds": [str(workspace_id)], "limit": int(limit)},
        )
        boards = data.get("boards") or []
        return [b for b in boards if isinstance(b, dict)]

    def get_board_schema(self, *, board_id: str) -> dict[str, Any]:
        gql = """
        query ($boardIds: [ID!]) {
          boards(ids: $boardIds) {
            id
            name
            groups {
              id
              title
            }
            columns {
              id
              title
              type
            }
          }
        }
        """
        data = self.execute_graphql(gql, variables={"boardIds": [str(board_id)]})
        boards = data.get("boards") or []
        if not boards or not isinstance(boards[0], dict):
            raise MondayApiError(f"Monday board {board_id} was not found.")
        return boards[0]

    def create_board(
        self,
        *,
        board_name: str,
        workspace_id: str,
        board_kind: str = "public",
        empty: bool = True,
    ) -> str:
        gql = """
        mutation (
          $boardName: String!,
          $boardKind: BoardKind!,
          $workspaceId: ID!,
          $empty: Boolean!
        ) {
          create_board(
            board_name: $boardName,
            board_kind: $boardKind,
            workspace_id: $workspaceId,
            empty: $empty
          ) {
            id
          }
        }
        """
        data = self.execute_graphql(
            gql,
            variables={
                "boardName": board_name,
                "boardKind": board_kind,
                "workspaceId": str(workspace_id),
                "empty": bool(empty),
            },
        )
        created = data.get("create_board") or {}
        board_id = created.get("id")
        if not board_id:
            raise MondayApiError("Monday create_board response did not return a board id.")
        return str(board_id)

    def create_group(self, *, board_id: str, group_name: str) -> str:
        gql = """
        mutation ($boardId: ID!, $groupName: String!) {
          create_group(board_id: $boardId, group_name: $groupName) {
            id
          }
        }
        """
        data = self.execute_graphql(
            gql,
            variables={"boardId": str(board_id), "groupName": group_name},
        )
        created = data.get("create_group") or {}
        group_id = created.get("id")
        if not group_id:
            raise MondayApiError("Monday create_group response did not return a group id.")
        return str(group_id)

    def create_column(
        self,
        *,
        board_id: str,
        title: str,
        column_type: str,
        defaults: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if defaults is not None:
            gql = """
            mutation (
              $boardId: ID!,
              $title: String!,
              $columnType: ColumnType!,
              $defaults: JSON
            ) {
              create_column(
                board_id: $boardId,
                title: $title,
                column_type: $columnType,
                defaults: $defaults
              ) {
                id
                title
                type
              }
            }
            """
            variables: dict[str, Any] = {
                "boardId": str(board_id),
                "title": title,
                "columnType": column_type,
                "defaults": json.dumps(defaults, ensure_ascii=False),
            }
        else:
            gql = """
            mutation ($boardId: ID!, $title: String!, $columnType: ColumnType!) {
              create_column(board_id: $boardId, title: $title, column_type: $columnType) {
                id
                title
                type
              }
            }
            """
            variables = {
                "boardId": str(board_id),
                "title": title,
                "columnType": column_type,
            }
        try:
            data = self.execute_graphql(gql, variables=variables)
        except MondayApiError as exc:
            if (
                column_type.strip().lower() == "board_relation"
                and "not supported yet in the api" in str(exc).lower()
                and self.api_version.strip() < "2025-10"
            ):
                logging.getLogger(__name__).warning(
                    "Monday API-Version '%s' rejected board_relation creation for '%s'; "
                    "retrying once with API-Version 2025-10.",
                    self.api_version,
                    title,
                )
                data = self.execute_graphql(
                    gql,
                    variables=variables,
                    api_version_override="2025-10",
                )
            else:
                raise
        created = data.get("create_column") or {}
        if not created.get("id"):
            raise MondayApiError("Monday create_column response did not return a column id.")
        return created
