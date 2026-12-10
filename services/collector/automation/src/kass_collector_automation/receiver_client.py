from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Optional, Protocol
import urllib.error
import urllib.request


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


class ReceiverClient(Protocol):
    def get_latest_capture(self) -> Optional[CaptureReceipt]: ...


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
        )
