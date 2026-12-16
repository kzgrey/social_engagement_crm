from __future__ import annotations

from dataclasses import dataclass
import json
import time
from typing import Callable, Optional, Protocol
import urllib.error
import urllib.parse
import urllib.request

from kass_contracts import canonicalize_linkedin_thread_id, extract_linkedin_activity_urn


@dataclass(frozen=True)
class CaptureReceipt:
    capture_id: str
    filename: str
    file_path: str
    capture_scope: str
    thread_id: Optional[str]
    title: Optional[str]
    message_count: int
    captured_at: str
    activity_urn: Optional[str] = None
    notification_count: int = 0


@dataclass(frozen=True)
class KnownCaptures:
    thread_ids: frozenset[str]
    titles: frozenset[str]
    activity_urns: frozenset[str] = frozenset()
    notification_keys: frozenset[str] = frozenset()


def wait_for_new_capture(
    receiver: "ReceiverClient",
    previous_id: Optional[str],
    *,
    timeout_s: float = 10.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> CaptureReceipt:
    """Poll GET /captures/latest until a newer capture receipt appears."""
    deadline = monotonic_fn() + timeout_s
    while monotonic_fn() < deadline:
        latest = receiver.get_latest_capture()
        if latest is not None and latest.capture_id and latest.capture_id != previous_id:
            return latest
        sleep_fn(0.25)
    raise TimeoutError(
        f"Timed out after {timeout_s:.1f}s waiting for receiver capture confirmation."
    )


class ReceiverClient(Protocol):
    def get_latest_capture(self) -> Optional[CaptureReceipt]: ...

    def get_known_captures(self, project: str | None = None) -> KnownCaptures: ...


class HttpReceiverClient:
    """Lightweight stdlib HTTP client for polling the local capture receiver."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8787",
        *,
        api_key: str = "",
        api_key_header: str = "X-API-Key",
        timeout_s: float = 5.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_key_header = api_key_header or "X-API-Key"
        self.timeout_s = timeout_s

    def get_latest_capture(self) -> Optional[CaptureReceipt]:
        url = f"{self.base_url}/captures/latest"
        headers: dict[str, str] = {}
        if self.api_key:
            headers[self.api_key_header] = self.api_key
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Receiver returned HTTP {exc.code} on GET /captures/latest") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Could not reach capture receiver at {url}: {exc.reason}") from exc

        cap = body.get("capture") if isinstance(body, dict) else None
        if not isinstance(cap, dict):
            return None

        return CaptureReceipt(
            capture_id=str(cap.get("id") or ""),
            filename=str(cap.get("filename") or ""),
            file_path=str(cap.get("filePath") or ""),
            capture_scope=str(cap.get("captureScope") or "full-page"),
            thread_id=cap.get("threadId"),
            title=cap.get("title"),
            message_count=int(cap.get("messageCount") or 0),
            captured_at=str(cap.get("capturedAt") or ""),
            activity_urn=cap.get("activityUrn"),
            notification_count=int(cap.get("notificationCount") or 0),
        )

    def get_known_captures(self, project: str | None = None) -> KnownCaptures:
        query = f"?project={urllib.parse.quote(project)}" if project else ""
        url = f"{self.base_url}/captures/known{query}"
        headers: dict[str, str] = {}
        if self.api_key:
            headers[self.api_key_header] = self.api_key
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return KnownCaptures(thread_ids=frozenset(), titles=frozenset())
            raise RuntimeError(f"Receiver returned HTTP {exc.code} on GET /captures/known") from exc
        except urllib.error.URLError:
            return KnownCaptures(thread_ids=frozenset(), titles=frozenset())

        thread_ids: set[str] = set()
        for raw_tid in body.get("threadIds") or []:
            tid = str(raw_tid or "").strip()
            if tid:
                thread_ids.add(tid)
                canon = canonicalize_linkedin_thread_id(tid)
                if canon:
                    thread_ids.add(canon)
        activity_urns: set[str] = set()
        for raw_urn in body.get("activityUrns") or []:
            urn = str(raw_urn or "").strip()
            if urn:
                activity_urns.add(urn)
                canon_urn = extract_linkedin_activity_urn(urn)
                if canon_urn:
                    activity_urns.add(canon_urn)
        notification_keys: set[str] = {
            str(k).strip() for k in (body.get("notificationKeys") or []) if str(k or "").strip()
        }
        titles: set[str] = set()
        for entry in body.get("entries") or []:
            if isinstance(entry, dict) and entry.get("title"):
                titles.add(str(entry["title"]).strip().lower())
        return KnownCaptures(
            thread_ids=frozenset(thread_ids),
            titles=frozenset(titles),
            activity_urns=frozenset(activity_urns),
            notification_keys=frozenset(notification_keys),
        )
