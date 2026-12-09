from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol

from kass_contracts import RawCapture


@dataclass(frozen=True)
class NormalizedMessage:
    external_id: str
    external_namespace: str
    content: str
    message_type: str = "direct_message"
    author_external_id: Optional[str] = None
    author_display_name: Optional[str] = None
    parent_external_id: Optional[str] = None


@dataclass(frozen=True)
class NormalizedConversation:
    external_id: str
    external_namespace: str
    subject: Optional[str]
    messages: tuple[NormalizedMessage, ...]


class PlatformNormalizer(Protocol):
    platform_id: str

    def normalize(self, capture: RawCapture) -> list[NormalizedConversation]: ...
