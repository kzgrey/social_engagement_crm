from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
import threading
import time
from typing import Any, Optional

import httpx

from kass_canonical import Intent
from kass_enricher.models import (
    VALID_ACTION_OWNERS,
    VALID_ACTION_STATUSES,
    ActionAssessmentResult,
    ConversationContext,
    EventCorrelationMatch,
    IntentMatch,
    NotificationContext,
    SpamAssessmentResult,
    is_other_review_intent,
)


logger = logging.getLogger(__name__)


DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_OPENAI_TIMEOUT_SECONDS = 90.0

_NO_CUSTOM_TEMPERATURE_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")
_TEMPERATURE_LOCK = threading.Lock()
_MODELS_WITHOUT_TEMPERATURE: set[tuple[str, str]] = set()
_PROACTIVE_TEMP_LOGGED: set[tuple[str, str]] = set()


def _model_disallows_custom_temperature(model: str) -> bool:
    normalized = model.strip().lower()
    for prefix in _NO_CUSTOM_TEMPERATURE_PREFIXES:
        if (
            normalized == prefix
            or normalized.startswith(f"{prefix}-")
            or normalized.startswith(f"{prefix}.")
        ):
            return True
    return False


def clear_openai_model_caches() -> None:
    """Reset runtime model capability caches (intended for tests)."""
    with _TEMPERATURE_LOCK:
        _MODELS_WITHOUT_TEMPERATURE.clear()
        _PROACTIVE_TEMP_LOGGED.clear()


class OpenAIAPIError(RuntimeError):
    """Structured error surfacing HTTP status, OpenAI error fields, and raw response context."""

    def __init__(
        self,
        *,
        status_code: int,
        reason_phrase: str,
        url: str,
        model: str,
        error_message: str,
        error_type: Optional[str] = None,
        error_code: Optional[str] = None,
        error_param: Optional[str] = None,
        response_body: str = "",
    ) -> None:
        self.status_code = status_code
        self.reason_phrase = reason_phrase
        self.url = url
        self.model = model
        self.error_message = error_message
        self.error_type = error_type
        self.error_code = error_code
        self.error_param = error_param
        self.response_body = response_body

        meta_parts = [f"model={model}"]
        if error_type:
            meta_parts.append(f"type={error_type}")
        if error_code:
            meta_parts.append(f"code={error_code}")
        if error_param:
            meta_parts.append(f"param={error_param}")
        meta = ", ".join(meta_parts)
        detail = f"OpenAI API {status_code} {reason_phrase} ({meta}) at {url}: {error_message}"
        super().__init__(detail)


def _extract_openai_error(resp: httpx.Response, *, model: str) -> OpenAIAPIError:
    raw_text = (resp.text or "").strip()
    err_type: Optional[str] = None
    err_code: Optional[str] = None
    err_param: Optional[str] = None
    err_message: str = ""

    if raw_text:
        try:
            parsed = resp.json()
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
            if isinstance(err_obj, dict):
                err_type = str(err_obj.get("type") or "").strip() or None
                err_code = str(err_obj.get("code") or "").strip() or None
                err_param = str(err_obj.get("param") or "").strip() or None
                err_message = str(err_obj.get("message") or "").strip()
        if not err_message:
            err_message = raw_text[:600]
    else:
        err_message = f"Empty {resp.status_code} response body"

    return OpenAIAPIError(
        status_code=resp.status_code,
        reason_phrase=resp.reason_phrase or "",
        url=str(resp.request.url) if resp.request is not None else "",
        model=model,
        error_message=err_message,
        error_type=err_type,
        error_code=err_code,
        error_param=err_param,
        response_body=raw_text[:1000],
    )


def post_openai_chat_completion(
    client: httpx.Client,
    config: OpenAIConfig,
    body: dict[str, Any],
    *,
    context_label: str = "",
) -> dict[str, Any]:
    """Call OpenAI Chat Completions with detailed error extraction and debug telemetry."""
    url = f"{config.base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }
    ctx_prefix = f"[{context_label}] " if context_label else ""
    cache_key = (config.base_url.rstrip("/"), config.model.strip().lower())
    req_body = dict(body)

    with _TEMPERATURE_LOCK:
        cached_unsupported = cache_key in _MODELS_WITHOUT_TEMPERATURE
        should_log_proactive = cache_key not in _PROACTIVE_TEMP_LOGGED
        proactive_skip = (
            not cached_unsupported
            and config.temperature is None
            and "temperature" in req_body
            and _model_disallows_custom_temperature(config.model)
        )
        if proactive_skip and should_log_proactive:
            _PROACTIVE_TEMP_LOGGED.add(cache_key)

    if cached_unsupported or proactive_skip:
        req_body.pop("temperature", None)
        if proactive_skip and should_log_proactive:
            logger.info(
                "Model %s uses provider default temperature; omitting custom 'temperature' parameter.",
                config.model,
            )
    elif config.temperature is not None:
        req_body["temperature"] = config.temperature

    for attempt in range(2):
        t_start = time.monotonic()
        logger.debug(
            "%sPOST %s (model=%s, attempt=%d, keys=%s)",
            ctx_prefix,
            url,
            config.model,
            attempt + 1,
            sorted(req_body.keys()),
        )
        try:
            resp = client.post(url, headers=headers, json=req_body)
        except httpx.RequestError as exc:
            elapsed_ms = int((time.monotonic() - t_start) * 1000)
            logger.error(
                "%sOpenAI transport error after %dms (model=%s, url=%s): %s",
                ctx_prefix,
                elapsed_ms,
                config.model,
                url,
                exc,
            )
            raise RuntimeError(
                f"OpenAI request failed (model={config.model}, url={url}, elapsed_ms={elapsed_ms}): {exc}"
            ) from exc

        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        if not resp.is_error:
            logger.debug(
                "%sOpenAI HTTP %s in %dms (model=%s)",
                ctx_prefix,
                resp.status_code,
                elapsed_ms,
                config.model,
            )
            return resp.json()

        api_err = _extract_openai_error(resp, model=config.model)
        # Some newer/reasoning OpenAI models reject non-default temperature (400 param=temperature).
        if (
            attempt == 0
            and resp.status_code == 400
            and "temperature" in req_body
            and (
                api_err.error_param == "temperature"
                or "temperature" in api_err.error_message.lower()
            )
        ):
            with _TEMPERATURE_LOCK:
                _MODELS_WITHOUT_TEMPERATURE.add(cache_key)
            logger.warning(
                "%s%s — caching model capability and retrying once without 'temperature' override.",
                ctx_prefix,
                api_err,
            )
            req_body = {k: v for k, v in req_body.items() if k != "temperature"}
            continue

        logger.error(
            "%s%s (elapsed_ms=%d, body=%s)",
            ctx_prefix,
            api_err,
            elapsed_ms,
            api_err.response_body,
        )
        raise api_err

    raise RuntimeError(f"OpenAI request exhausted retries (model={config.model})")


@dataclass(frozen=True)
class OpenAIConfig:
    api_key: str
    model: str = DEFAULT_OPENAI_MODEL
    base_url: str = DEFAULT_OPENAI_BASE_URL
    timeout_seconds: float = DEFAULT_OPENAI_TIMEOUT_SECONDS
    temperature: Optional[float] = None
    reply_tone_guide: str = (
        "Warm, concise, gracious, and practical. Avoid hype or fluff. "
        "Keep suggested replies to 2-4 clear sentences."
    )

    @property
    def enabled(self) -> bool:
        return bool(self.api_key.strip())

    @classmethod
    def from_env(cls) -> OpenAIConfig:
        raw_temp = os.environ.get("OPENAI_TEMPERATURE", "").strip()
        parsed_temp: Optional[float] = None
        if raw_temp and raw_temp.lower() not in ("auto", "default", "none"):
            parsed_temp = float(raw_temp)
        return cls(
            api_key=os.environ.get("OPENAI_API_KEY", "").strip(),
            model=os.environ.get("OPENAI_MODEL", DEFAULT_OPENAI_MODEL).strip()
            or DEFAULT_OPENAI_MODEL,
            base_url=os.environ.get("OPENAI_BASE_URL", DEFAULT_OPENAI_BASE_URL).strip()
            or DEFAULT_OPENAI_BASE_URL,
            timeout_seconds=float(
                os.environ.get("OPENAI_TIMEOUT_SECONDS", str(DEFAULT_OPENAI_TIMEOUT_SECONDS))
            ),
            temperature=parsed_temp,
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
    action: Optional[ActionAssessmentResult] = None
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
        if ctx.messages:
            indexed_lines: list[str] = []
            if ctx.subject:
                indexed_lines.append(f"Subject: {ctx.subject}")
            for idx, msg in enumerate(ctx.messages):
                role_tag = (
                    "OWNER"
                    if (ctx.owner_identity_ids and msg.author_identity_id in ctx.owner_identity_ids)
                    else "CORRESPONDENT"
                )
                author = (
                    msg.author_display_name
                    or msg.author_vanity_name
                    or msg.author_identity_id
                    or "Unknown"
                )
                ts = f" [{msg.relative_timestamp}]" if msg.relative_timestamp else ""
                indexed_lines.append(f"[{idx}] ({role_tag}) {author}{ts}: {msg.content}")
            transcript = "\n".join(indexed_lines).strip()
            if len(transcript) > 12000:
                transcript = transcript[-12000:]
        else:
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
            "2. Spam rubric (orthogonal META concept in `spam`):\n"
            "   - Set `is_spam=true` for unsolicited cold B2B sales pitches, SaaS product demos, lead-gen/appointment-setting offers, agency pitches, automated sequence follow-ups, or irrelevant blasts with no warm intro or prior relationship (still assign the matching `vendor_pitch.*` intent).\n"
            "   - Set `is_spam=false` for genuine inbound speaking/media/advisory/book/consulting inquiries, warm mutual introductions, event attendee follow-ups, or threads where the OWNER replied positively.\n"
            "3. Assign multiple topical intents when a conversation covers more than one topic.\n"
            "4. Whenever `intent_id` is `other_review` or starts with `other_review.` "
            "(`other_review.ambiguous`, `other_review.multi_topic`, `other_review.unclassified`), "
            "you MUST include a concise 1-2 sentence `llm_description` explaining what the sender appears to be asking or why staff review is needed. "
            "For all other intent IDs, set `llm_description` to null.\n"
            "5. Events normalization: Extract concrete named conferences, summits, or events. Put ONLY the canonical event series name in `events[].name` (strip edition/year suffixes like ', 6th edition' or '2026', and strip possessive sponsor prefixes like 'Pattern\\'s '—put the sponsor in `organization`).\n"
            "6. Action ownership (`action`): Distinguish clearly who owes the next step:\n"
            "   - `owner`: Zack/inbox owner owes a reply, quote, decision, or intro (`status`: `awaiting_our_reply`).\n"
            "   - `staff`: Zack's team/assistant needs to coordinate logistics (`status`: `awaiting_our_reply` or `scheduled`).\n"
            "   - `correspondent`: The other person owes a reply, email, or deliverable (`status`: `awaiting_their_reply`).\n"
            "   - `external`: A third party owes a follow-up (`status`: `awaiting_their_reply`).\n"
            "   - `none`: Spam, polite closing, or no pending ask (`status`: `completed` or `no_action`).\n"
            "   Set `evidence_message_index` to the integer `[idx]` of the message supporting the action state (or null).\n"
            "7. Always draft a short suggested reply (`reply.draft_text`) even if `is_spam` is true.\n"
            f"8. Reply tone guidance: {self.config.reply_tone_guide}\n\n"
            "Required JSON schema:\n"
            "{\n"
            '  "intents": [{"intent_id": "<allowed_id>", "confidence": 0.0-1.0, "evidence": "<short quote/reason>", "llm_description": "<required 1-2 sentence description when intent_id is other_review or other_review.*, otherwise null>"}],\n'
            '  "spam": {"is_spam": true|false, "confidence": 0.0-1.0, "reason": "<short explanation>"},\n'
            '  "events": [{"name": "<canonical event name>", "organization": "<org or null>", "location": "<location or null>", "confidence": 0.0-1.0, "evidence": "<short quote>"}],\n'
            '  "action": {"owner": "owner|correspondent|staff|external|none", "status": "awaiting_our_reply|awaiting_their_reply|scheduled|completed|no_action", "summary": "<concise next step or null>", "evidence_message_index": 0, "due_at_iso": "<YYYY-MM-DD or null>", "confidence": 0.0-1.0},\n'
            '  "reply": {"draft_text": "<suggested reply>", "rationale": "<why this reply>"}\n'
            "}"
        )

        user_prompt = (
            f"Project: {ctx.project_id}\n"
            f"Platform: {ctx.platform_id}\n"
            f"Conversation ID: {ctx.conversation_id}\n\n"
            f"Transcript:\n{transcript}"
        )

        body: dict[str, Any] = {
            "model": self.config.model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        payload = post_openai_chat_completion(
            self._client,
            self.config,
            body,
            context_label=f"conv:{ctx.conversation_id}",
        )
        choices = payload.get("choices") or []
        if not choices:
            raise ValueError("OpenAI response contained no choices")
        raw_content = choices[0].get("message", {}).get("content", "")
        if not raw_content:
            raise ValueError("OpenAI response message content was empty")

        return self._parse_analysis_response(
            raw_content,
            allowed_ids=allowed_ids,
            message_ids=[m.id for m in ctx.messages],
        )

    def analyze_notification(
        self,
        ctx: NotificationContext,
        enabled_intents: list[Intent],
    ) -> OpenAIConversationAnalysis:
        if not self.config.enabled:
            raise RuntimeError("OPENAI_API_KEY is not configured")

        allowed_ids = {intent.id for intent in enabled_intents}
        vocab_lines = "\n".join(
            f"- {intent.id}: {intent.name} — {intent.description}"
            for intent in enabled_intents
        )
        content_block = ctx.format_context() or "(empty notification payload)"

        system_prompt = (
            "You are an enrichment analyst for a social engagement CRM.\n"
            "Analyze this LinkedIn notification (such as a post @mention, comment @mention, or share) "
            "and its linked post content when available. Return ONLY valid JSON matching the exact schema below.\n\n"
            "Allowed topical intent IDs (choose one or more ONLY from this list; never invent new IDs):\n"
            f"{vocab_lines}\n\n"
            "Important rules:\n"
            "1. Prefer the most specific `category.subcategory` intent ID whenever it applies (e.g. `fan_mail.reader_feedback`, `testimonial.speaking_testimonial`, `social_engagement.post_mention`).\n"
            "2. Set `is_spam=true` for promotional tag-spam or cold B2B solicitation disguised as a tag.\n"
            "3. Whenever `intent_id` is `other_review` or starts with `other_review.`, include a concise 1-2 sentence `llm_description`. Otherwise set `llm_description` to null.\n"
            "4. Set `action.owner` (`owner|staff|correspondent|external|none`) and `action.status` (`awaiting_our_reply|awaiting_their_reply|scheduled|completed|no_action`) reflecting whether Zack/team should respond or engage on the post/mention (set `evidence_message_index` to null).\n\n"
            "Required JSON schema:\n"
            "{\n"
            '  "intents": [{"intent_id": "<allowed_id>", "confidence": 0.0-1.0, "evidence": "<short quote/reason>", "llm_description": "<required when other_review*, else null>"}],\n'
            '  "spam": {"is_spam": true|false, "confidence": 0.0-1.0, "reason": "<short explanation>"},\n'
            '  "events": [{"name": "<canonical event name>", "organization": "<org or null>", "location": "<location or null>", "confidence": 0.0-1.0, "evidence": "<short quote>"}],\n'
            '  "action": {"owner": "owner|correspondent|staff|external|none", "status": "awaiting_our_reply|awaiting_their_reply|scheduled|completed|no_action", "summary": "<concise next step or null>", "evidence_message_index": null, "due_at_iso": null, "confidence": 0.0-1.0},\n'
            '  "reply": {"draft_text": "<suggested comment or follow-up>", "rationale": "<why>"}\n'
            "}"
        )
        user_prompt = (
            f"Project: {ctx.project_id}\n"
            f"Platform: {ctx.platform_id}\n"
            f"Notification ID: {ctx.notification_id}\n\n"
            f"{content_block}"
        )
        body: dict[str, Any] = {
            "model": self.config.model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        payload = post_openai_chat_completion(
            self._client,
            self.config,
            body,
            context_label=f"notif:{ctx.notification_id}",
        )
        choices = payload.get("choices") or []
        if not choices:
            raise ValueError("OpenAI response contained no choices")
        raw_content = choices[0].get("message", {}).get("content", "")
        if not raw_content:
            raise ValueError("OpenAI response message content was empty")

        return self._parse_analysis_response(raw_content, allowed_ids=allowed_ids, message_ids=None)

    def _parse_analysis_response(
        self,
        raw_content: str,
        *,
        allowed_ids: set[str],
        message_ids: Optional[list[str]],
    ) -> OpenAIConversationAnalysis:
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

        action_obj = parsed.get("action") if isinstance(parsed.get("action"), dict) else None
        action_result: Optional[ActionAssessmentResult] = None
        if action_obj is not None:
            raw_owner = str(action_obj.get("owner") or "none").strip().lower()
            raw_status = str(action_obj.get("status") or "no_action").strip().lower()
            owner = raw_owner if raw_owner in VALID_ACTION_OWNERS else "none"
            status = raw_status if raw_status in VALID_ACTION_STATUSES else "no_action"
            ev_idx = action_obj.get("evidence_message_index")
            ev_msg_id: Optional[str] = None
            if message_ids:
                if isinstance(ev_idx, int) and 0 <= ev_idx < len(message_ids):
                    ev_msg_id = message_ids[ev_idx]
                else:
                    ev_msg_id = message_ids[-1]
            due_dt: Optional[datetime] = None
            raw_due = str(action_obj.get("due_at_iso") or "").strip()
            if raw_due:
                try:
                    due_dt = datetime.fromisoformat(raw_due.replace("Z", "+00:00"))
                    if due_dt.tzinfo is None:
                        due_dt = due_dt.replace(tzinfo=timezone.utc)
                except ValueError:
                    due_dt = None
            action_result = ActionAssessmentResult(
                action_owner=owner,
                action_status=status,
                action_summary=(str(action_obj.get("summary") or "").strip() or None),
                action_evidence_message_id=ev_msg_id,
                action_due_at=due_dt,
                confidence=_clamp_confidence(action_obj.get("confidence"), 0.75),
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
            action=action_result,
            raw_payload=parsed,
        )

    def normalize_person_names(
        self, candidates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Batch-normalize ambiguous LinkedIn Person display names via OpenAI."""
        if not self.config.enabled or not candidates:
            return []

        system_prompt = (
            "You clean contact display names for a CRM directory. "
            "For each entry, extract ONLY the person's real human name (first [middle] last). "
            "Rules:\n"
            "1. Remove all emojis, decorative symbols, clever catchphrases, quoted nicknames/monikers, "
            "job titles, company taglines, pronouns (e.g., She/Her), and academic/professional credentials (e.g., CFP, MBA, PhD, MD).\n"
            "2. Preserve authentic accents/diacritics (e.g., Núñez, Özer, Bösch), hyphens, apostrophes in surnames (e.g., O'Connor), "
            "and generational suffixes (Jr., Sr., III).\n"
            "3. Use vanity_name/profile_url as a hint when display_name is ambiguous or an all-lowercase merged handle (e.g. 'zackkass' -> 'Zack Kass').\n"
            "4. Never invent an unrelated name or return a URL.\n"
            "Return strict JSON matching {\"results\": [{\"person_id\": string, \"normalized_name\": string, "
            "\"first_name\": string|null, \"last_name\": string|null, \"stripped_extras\": string|null, \"confidence\": number}]}."
        )
        req_body: dict[str, Any] = {
            "model": self.config.model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps({"candidates": candidates}, ensure_ascii=False)},
            ],
        }
        if not _model_disallows_custom_temperature(self.config.model):
            req_body["temperature"] = 0.0

        data = _post_chat_completion(
            self._client,
            config=self.config,
            body=req_body,
            context_label=f"person-names:{len(candidates)}",
        )
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        results = parsed.get("results")
        if not isinstance(results, list):
            return []
        return [r for r in results if isinstance(r, dict)]
