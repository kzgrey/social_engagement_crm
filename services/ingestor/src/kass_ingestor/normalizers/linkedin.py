from __future__ import annotations

from kass_contracts import RawCapture
from kass_ingestor.normalizers.base import NormalizedConversation, NormalizedMessage


class LinkedInNormalizer:
    """Translates LinkedIn RawCapture payloads into normalized conversation records."""

    platform_id = "linkedin"

    def normalize(self, capture: RawCapture) -> list[NormalizedConversation]:
        if capture.platform_id != self.platform_id:
            raise ValueError(f"Unsupported platform '{capture.platform_id}' for LinkedInNormalizer")

        payload = capture.payload
        raw_conversations = payload.get("conversations")
        if not isinstance(raw_conversations, list):
            raise ValueError("LinkedIn capture payload must include a 'conversations' list")

        results: list[NormalizedConversation] = []
        for conv in raw_conversations:
            if not isinstance(conv, dict) or not conv.get("externalId"):
                raise ValueError("Each LinkedIn conversation requires a non-empty 'externalId'")

            raw_messages = conv.get("messages") or []
            if not isinstance(raw_messages, list):
                raise ValueError("Conversation 'messages' must be a list")

            messages: list[NormalizedMessage] = []
            for msg in raw_messages:
                if not isinstance(msg, dict) or not msg.get("externalId") or "content" not in msg:
                    raise ValueError("Each LinkedIn message requires 'externalId' and 'content'")
                messages.append(
                    NormalizedMessage(
                        external_id=str(msg["externalId"]),
                        external_namespace=str(msg.get("namespace") or "linkedin:thread"),
                        content=str(msg["content"]),
                        message_type=str(msg.get("type") or "direct_message"),
                        author_external_id=(
                            str(msg["authorExternalId"]) if msg.get("authorExternalId") else None
                        ),
                        author_display_name=(
                            str(msg["authorDisplayName"]) if msg.get("authorDisplayName") else None
                        ),
                        parent_external_id=(
                            str(msg["parentExternalId"]) if msg.get("parentExternalId") else None
                        ),
                    )
                )

            results.append(
                NormalizedConversation(
                    external_id=str(conv["externalId"]),
                    external_namespace=str(conv.get("namespace") or "linkedin:global"),
                    subject=conv.get("subject"),
                    messages=tuple(messages),
                )
            )

        return results
