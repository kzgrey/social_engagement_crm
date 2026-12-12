from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from typing import Any, Optional

import httpx

from kass_canonical import Intent
from kass_enricher.models import (
    ConversationContext,
    EventCorrelationMatch,
    IntentMatch,
    SpamAssessmentResult,
    is_other_review_intent,
)


DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"


@dataclass(frozen=True)
class OpenAIConfig:
    api_key: str
    model: str = DEFAULT_OPENAI_MODEL
    base_url: str = DEFAULT_OPENAI_BASE_URL
    timeout_seconds: float = 45.0
    reply_tone_guide: str = (
        "Warm, concise, gracious, and practical. Avoid hype or fluff. "
        "Keep suggested replies to 2-4 clear sentences."
    )

    @property
    def enabled(self) -> bool:
        return bool(self.api_key.strip())

    @classmethod
    def from_env(cls) -> OpenAIConfig:
        return cls(
            api_key=os.environ.get("OPENAI_API_KEY", "").strip(),
            model=os.environ.get("OPENAI_MODEL", DEFAULT_OPENAI_MODEL).strip()
            or DEFAULT_OPENAI_MODEL,
            base_url=os.environ.get("OPENAI_BASE_URL", DEFAULT_OPENAI_BASE_URL).strip()
            or DEFAULT_OPENAI_BASE_URL,
            timeout_seconds=float(os.environ.get("OPENAI_TIMEOUT_SECONDS", "45.0")),
            reply_tone_guide=os.environ.get(
                "ENRICH_REPLY_TONE_GUIDE",
                (
                    "Warm, concise, gracious, and practical. Avoid hype or fluff. "
                    "Keep suggested replies to 2-4 clear sentences."
                ),
            ).strip(),
        )


@dataclass(frozen=True)
class OpenAIConversationAnalysis:
    intents: list[IntentMatch]
    spam: SpamAssessmentResult
    events: list[EventCorrelationMatch]
    reply_draft: str
    reply_rationale: Optional[str]
    model: str
    raw_payload: dict[str, Any] = field(default_factory=dict)


def _clamp_confidence(value: Any, default: float = 0.7) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, round(num, 4)))


def _strip_json_fences(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


class OpenAIConversationAnalyzer:
    """Calls OpenAI Chat Completions JSON mode to analyze a conversation holistically."""

    def __init__(
        self,
        config: OpenAIConfig,
        *,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=config.timeout_seconds)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def analyze_conversation(
        self,
        ctx: ConversationContext,
        enabled_intents: list[Intent],
    ) -> OpenAIConversationAnalysis:
        if not self.config.enabled:
            raise RuntimeError("OPENAI_API_KEY is not configured")

        allowed_ids = {intent.id for intent in enabled_intents}
        vocab_lines = "\n".join(
            f"- {intent.id}: {intent.name} — {intent.description}"
            for intent in enabled_intents
        )
        transcript = ctx.format_transcript()
        if not transcript:
            transcript = "(empty conversation transcript; no message body captured yet)"

        system_prompt = (
            "You are an enrichment analyst for a social engagement CRM.\n"
            "Analyze the LinkedIn conversation and return ONLY valid JSON matching the exact schema below.\n\n"
            "Allowed topical intent IDs (choose one or more ONLY from this list; never invent new IDs):\n"
            f"{vocab_lines}\n\n"
            "Important rules:\n"
            "1. Prefer the most specific `category.subcategory` intent ID whenever a subcategory fits rather than the broad top-level category.\n"
            "2. Treat spam/unsolicited commercial blasts as a META concept in the 'spam' object (`is_spam`, `confidence`, `reason`), "
            "separate from topical intents.\n"
            "3. Assign multiple topical intents when a conversation covers more than one topic.\n"
            "4. Whenever `intent_id` is `other_review` or starts with `other_review.` "
            "(`other_review.ambiguous`, `other_review.multi_topic`, `other_review.unclassified`), "
            "you MUST include a concise 1-2 sentence `llm_description` explaining what the sender appears to be asking or why staff review is needed. "
            "For all other intent IDs, set `llm_description` to null.\n"
            "5. Extract concrete named conferences, events, summits, or speaking organizations if mentioned.\n"
            "6. Always draft a short suggested reply (`reply.draft_text`) even if `is_spam` is true "
            "(for spam, suggest a brief polite decline or minimal acknowledgement and note it in `reply.rationale`).\n"
            f"7. Reply tone guidance: {self.config.reply_tone_guide}\n\n"
            "Required JSON schema:\n"
            "{\n"
            '  "intents": [{"intent_id": "<allowed_id>", "confidence": 0.0-1.0, "evidence": "<short quote/reason>", "llm_description": "<required 1-2 sentence description when intent_id is other_review or other_review.*, otherwise null>"}],\n'
            '  "spam": {"is_spam": true|false, "confidence": 0.0-1.0, "reason": "<short explanation>"},\n'
            '  "events": [{"name": "<event name>", "organization": "<org or null>", "location": "<location or null>", "confidence": 0.0-1.0, "evidence": "<short quote>"}],\n'
            '  "reply": {"draft_text": "<suggested reply>", "rationale": "<why this reply>"}\n'
            "}"
        )

        user_prompt = (
            f"Project: {ctx.project_id}\n"
            f"Platform: {ctx.platform_id}\n"
            f"Conversation ID: {ctx.conversation_id}\n\n"
            f"Transcript:\n{transcript}"
        )

        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        body: dict[str, Any] = {
            "model": self.config.model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        resp = self._client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        payload = resp.json()
        choices = payload.get("choices") or []
        if not choices:
            raise ValueError("OpenAI response contained no choices")
        raw_content = choices[0].get("message", {}).get("content", "")
        if not raw_content:
            raise ValueError("OpenAI response message content was empty")

        parsed = json.loads(_strip_json_fences(raw_content))

        intents: list[IntentMatch] = []
        seen_intents: set[str] = set()
        for item in parsed.get("intents") or []:
            if not isinstance(item, dict):
                continue
            intent_id = str(item.get("intent_id") or "").strip()
            if intent_id in allowed_ids and intent_id not in seen_intents:
                seen_intents.add(intent_id)
                evidence_text = str(item.get("evidence") or "").strip() or None
                raw_llm_desc = str(item.get("llm_description") or "").strip() or None
                if is_other_review_intent(intent_id):
                    llm_desc = (
                        raw_llm_desc
                        or evidence_text
                        or "Requires human triage; intent did not map cleanly to a specific category."
                    )
                else:
                    llm_desc = None
                intents.append(
                    IntentMatch(
                        intent_id=intent_id,
                        confidence=_clamp_confidence(item.get("confidence"), 0.8),
                        evidence=evidence_text,
                        llm_description=llm_desc,
                    )
                )

        if not intents:
            fallback_id = (
                "other_review.unclassified"
                if "other_review.unclassified" in allowed_ids
                else ("other_review" if "other_review" in allowed_ids else None)
            )
            if fallback_id is not None:
                intents.append(
                    IntentMatch(
                        intent_id=fallback_id,
                        confidence=0.5,
                        evidence="No specific topical intent matched with high confidence.",
                        llm_description="Requires human triage; no listed intent matched with high confidence.",
                    )
                )

        spam_obj = parsed.get("spam") if isinstance(parsed.get("spam"), dict) else {}
        spam = SpamAssessmentResult(
            is_spam=bool(spam_obj.get("is_spam", False)),
            confidence=_clamp_confidence(spam_obj.get("confidence"), 0.75),
            reason=(str(spam_obj.get("reason") or "").strip() or None),
        )

        events: list[EventCorrelationMatch] = []
        seen_events: set[str] = set()
        for ev in parsed.get("events") or []:
            if not isinstance(ev, dict):
                continue
            ev_name = str(ev.get("name") or "").strip()
            if not ev_name or ev_name.lower() in seen_events:
                continue
            seen_events.add(ev_name.lower())
            events.append(
                EventCorrelationMatch(
                    name=ev_name,
                    organization=(str(ev.get("organization") or "").strip() or None),
                    location=(str(ev.get("location") or "").strip() or None),
                    confidence=_clamp_confidence(ev.get("confidence"), 0.75),
                    evidence=(str(ev.get("evidence") or "").strip() or None),
                )
            )

        reply_obj = parsed.get("reply") if isinstance(parsed.get("reply"), dict) else {}
        draft_text = str(reply_obj.get("draft_text") or "").strip()
        rationale = str(reply_obj.get("rationale") or "").strip() or None

        return OpenAIConversationAnalysis(
            intents=intents,
            spam=spam,
            events=events,
            reply_draft=draft_text,
            reply_rationale=rationale,
            model=self.config.model,
            raw_payload=parsed,
        )
