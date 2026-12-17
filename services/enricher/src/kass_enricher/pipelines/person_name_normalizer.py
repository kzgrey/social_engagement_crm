from __future__ import annotations

from dataclasses import dataclass
import logging
import re
from typing import Optional
import unicodedata

from kass_contracts import AssignmentSource, humanize_slug, is_url_like
from kass_enricher.models import (
    PersonNameCandidate,
    PersonNameNormalizationResult,
)


logger = logging.getLogger(__name__)

PERSON_NAME_NORMALIZER_VERSION = "person-name-norm-v3"

_PRONOUN_TAG_RE = re.compile(
    r"[\(\[]\s*(?:he|she|they|ze|xe|any)(?:\s*/\s*(?:him|her|them|they|his|hers|theirs|zir|xem|all)){1,2}\s*[\)\]]",
    re.IGNORECASE,
)
_QUOTED_PHRASE_RE = re.compile(r'(?:^|\s)["\u201c\u201d\'][^"\u201c\u201d\']+["\u201c\u201d\'](?:\s|$)')
_TAGLINE_SPLIT_RE = re.compile(r"\s*(?:\||•|·|—|–|//)\s*|\s+@\s+")
_TRAILING_CREDENTIAL_RE = re.compile(
    r"(?:\s*,\s*|\s+)"
    r"(?:CFP|ChFC|MBA|Ph\.?D\.?|M\.?D\.?|CPA|CFA|PMP|CISSP|Esq\.?|J\.?D\.?|PE|"
    r"M\.?S\.?|M\.?A\.?|MSc|BSc|B\.?S\.?|B\.?A\.?|LL\.?M\.?|RN|DDS|DVM|"
    r"FACHE|FRS|CSP|CSM|CISA|CISM|CLU|CASL|RICP|AIF|CEBS|CEPA|CRPC|"
    r"CCM|CCE|PGA|CAM|MNM|IOM|CAE|AAiP|CIPP|CIPM|AIGP|SHRM-SCP|SHRM-CP|SPHR|PHR)"
    r"\s*$",
    re.IGNORECASE,
)
_TRAILING_UPPER_CREDENTIAL_RE = re.compile(
    r"(?:\s*,\s*|\s+)(?!(?:II|III|IV|V|VI|JR|SR)\b)(?:[A-Z]{2,}(?:-[A-Z]{2,})+|[A-Z][A-Za-z]?[A-Z][A-Z0-9-]*)\s*$"
)
_ACRONYM_TOKEN_RE = re.compile(
    r"^(?!(?:II|III|IV|V|VI|JR|SR)\b)(?:[A-Z]{2,}(?:-[A-Z0-9]{2,})*|[A-Z]{2,}[a-z][A-Z]+)$"
)
_LEADING_ROLE_CLUE_RE = re.compile(
    r"^(?:building|helping|founder|co-founder|ceo|cto|cfo|coo|vp|director|head of|the\s+.+\s+guy)\b",
    re.IGNORECASE,
)


def _strip_unicode_noise(text: str) -> str:
    """Fold stylized Unicode letters (NFKC) and drop emojis, symbols, and format controls while preserving accents."""
    normalized = unicodedata.normalize("NFKC", text or "")
    out: list[str] = []
    for ch in normalized:
        cp = ord(ch)
        cat = unicodedata.category(ch)
        # Drop variation selectors, ZWJ, skin-tone modifiers, keycaps, and format controls cleanly
        if cat == "Cf" or 0x1F3FB <= cp <= 0x1F3FF or cp in (0x20E3, 0xFE0E, 0xFE0F):
            continue
        # Replace pictographs/emojis/misc symbols (®, ™, ★, ⚡, etc.) with spaces, keeping letters & standard punctuation
        if cat in ("So", "Sk"):
            out.append(" ")
            continue
        if (0x2600 <= cp <= 0x27BF) or (0x1F000 <= cp <= 0x1FAFF):
            out.append(" ")
            continue
        out.append(ch)
    return " ".join("".join(out).split()).strip()


def split_first_last_name(name: str) -> tuple[Optional[str], Optional[str]]:
    tokens = [t for t in (name or "").split() if t]
    if not tokens:
        return None, None
    if len(tokens) == 1:
        return tokens[0], None
    return tokens[0], " ".join(tokens[1:])


@dataclass(frozen=True)
class DeterministicNameOutcome:
    cleaned_name: str
    first_name: Optional[str]
    last_name: Optional[str]
    stripped_extras: Optional[str]
    needs_llm: bool
    confidence: float


def normalize_person_name_deterministic(
    raw_name: str,
    *,
    vanity_name: Optional[str] = None,
    profile_url: Optional[str] = None,
    fallback_id: str = "",
) -> DeterministicNameOutcome:
    """Deterministically clean emojis, taglines, pronouns, and credentials, flagging ambiguous cases for OpenAI."""
    raw = (raw_name or "").strip()
    extras: list[str] = []

    if not raw or is_url_like(raw):
        slug_name = humanize_slug(profile_url or vanity_name) or fallback_id or "Unknown"
        cleaned = _strip_unicode_noise(slug_name)
        first, last = split_first_last_name(cleaned)
        return DeterministicNameOutcome(
            cleaned_name=cleaned,
            first_name=first,
            last_name=last,
            stripped_extras="from_slug",
            needs_llm=bool(" " not in cleaned and len(cleaned) > 6),
            confidence=0.75,
        )

    step = _strip_unicode_noise(raw)
    if step != raw:
        extras.append("symbols_or_emojis")

    if step.startswith("@"):
        extras.append("leading_at")
        step = step.lstrip("@").strip()

    # Strip pronoun parentheticals/brackets
    no_pronouns = _PRONOUN_TAG_RE.sub(" ", step)
    if no_pronouns != step:
        extras.append("pronouns")
        step = " ".join(no_pronouns.split()).strip()

    # Split tagline suffixes on |, •, ·, —, –, //, @
    parts = _TAGLINE_SPLIT_RE.split(step, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and any(ch.isalpha() for ch in parts[0]):
        left = parts[0].strip()
        right = parts[1].strip()
        if right:
            extras.append(right)
        step = left

    # Strip trailing credentials repeatedly (e.g. ", MBA, MNM, IOM, CAE, AAiP" or "SHRM-SCP SPHR")
    while True:
        trimmed = _TRAILING_CREDENTIAL_RE.sub("", step).strip(" ,;-")
        if trimmed == step:
            cand_upper = _TRAILING_UPPER_CREDENTIAL_RE.sub("", step).strip(" ,;-")
            if cand_upper != step and len(cand_upper.split()) >= 2:
                trimmed = cand_upper
        if trimmed == step or not trimmed or not any(ch.isalpha() for ch in trimmed):
            break
        removed = step[len(trimmed):].strip(" ,;-")
        if removed:
            extras.append(removed)
        step = trimmed

    # Trim stray outer punctuation
    step = step.strip(" -–—|/\\:;,.!*+~@")
    step = " ".join(step.split()).strip()

    if not step or not any(ch.isalpha() for ch in step):
        slug_name = humanize_slug(profile_url or vanity_name) or fallback_id or "Unknown"
        step = _strip_unicode_noise(slug_name) or (fallback_id or "Unknown")
        extras.append("slug_fallback")

    needs_llm = False
    if _QUOTED_PHRASE_RE.search(step):
        needs_llm = True
    elif any(ch in step for ch in ("(", ")", "[", "]", "/", "@", "+", ":", ",")):
        needs_llm = True
    elif any(ch.isdigit() for ch in step):
        needs_llm = True
    elif _LEADING_ROLE_CLUE_RE.search(step):
        needs_llm = True

    tokens = step.split()
    if len(tokens) > 4:
        needs_llm = True
    elif len(tokens) == 1 and len(step) > 5 and step.islower():
        # Merged lowercase vanity handle used as name (e.g., "zackkass")
        needs_llm = True
    elif len(step) > 4 and step.isupper():
        needs_llm = True
    elif any(_ACRONYM_TOKEN_RE.match(tok.strip(",.")) for tok in tokens[1:]):
        needs_llm = True

    slug_hint = humanize_slug(profile_url or vanity_name)
    if slug_hint:
        slug_words = {
            w.lower() for w in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]{2,}", slug_hint)
        }
        name_words = {
            w.lower() for w in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]{2,}", step)
        }
        if len(slug_words) >= 2 and name_words and not (slug_words & name_words):
            needs_llm = True

    first, last = split_first_last_name(step)
    return DeterministicNameOutcome(
        cleaned_name=step,
        first_name=first,
        last_name=last,
        stripped_extras="; ".join(dict.fromkeys(extras)) if extras else None,
        needs_llm=needs_llm,
        confidence=0.65 if needs_llm else 0.95,
    )


class PersonNameNormalizer:
    """Two-tier person name normalizer: fast Unicode/rule cleaning + optional batched OpenAI disambiguation."""

    def __init__(self, *, batch_size: int = 15) -> None:
        self.batch_size = max(1, int(batch_size))

    def normalize_batch(
        self,
        candidates: list[PersonNameCandidate],
        *,
        openai_analyzer: Optional[object] = None,
        force_llm: bool = False,
    ) -> list[PersonNameNormalizationResult]:
        if not candidates:
            return []

        outcomes: dict[str, DeterministicNameOutcome] = {}
        flagged_for_llm: list[tuple[PersonNameCandidate, DeterministicNameOutcome]] = []

        for cand in candidates:
            det = normalize_person_name_deterministic(
                cand.raw_name,
                vanity_name=cand.vanity_name,
                profile_url=cand.profile_url,
                fallback_id=cand.person_id,
            )
            outcomes[cand.person_id] = det
            if det.needs_llm or force_llm:
                flagged_for_llm.append((cand, det))

        llm_overrides: dict[str, dict[str, object]] = {}
        failed_llm_ids: set[str] = set()
        llm_model_name = PERSON_NAME_NORMALIZER_VERSION
        if (
            flagged_for_llm
            and openai_analyzer is not None
            and getattr(getattr(openai_analyzer, "config", None), "enabled", False)
            and callable(getattr(openai_analyzer, "normalize_person_names", None))
        ):
            llm_model_name = f"openai:{openai_analyzer.config.model}"
            for start in range(0, len(flagged_for_llm), self.batch_size):
                chunk = flagged_for_llm[start : start + self.batch_size]
                chunk_payload = [
                    {
                        "person_id": c.person_id,
                        "raw_name": c.raw_name,
                        "heuristic_name": det.cleaned_name,
                        "vanity_name": c.vanity_name,
                        "profile_url": c.profile_url,
                    }
                    for c, det in chunk
                ]
                try:
                    resolved = openai_analyzer.normalize_person_names(chunk_payload)
                    for item in resolved:
                        pid = str(item.get("person_id") or "").strip()
                        if pid:
                            llm_overrides[pid] = item
                except Exception as exc:
                    logger.warning(
                        "OpenAI person name normalization batch failed (%d candidates); falling back to rules: %s",
                        len(chunk),
                        exc,
                    )
                    failed_llm_ids.update(c.person_id for c, _ in chunk)
                    continue

        results: list[PersonNameNormalizationResult] = []
        for cand in candidates:
            det = outcomes[cand.person_id]
            override = llm_overrides.get(cand.person_id)
            if override:
                raw_clean = str(override.get("normalized_name") or "").strip()
                sanitized = _strip_unicode_noise(raw_clean)
                if sanitized and not is_url_like(sanitized) and any(ch.isalpha() for ch in sanitized):
                    first = _strip_unicode_noise(str(override.get("first_name") or "")) or None
                    last = _strip_unicode_noise(str(override.get("last_name") or "")) or None
                    if not first:
                        first, last = split_first_last_name(sanitized)
                    extras_parts = [
                        p
                        for p in (
                            det.stripped_extras,
                            str(override.get("stripped_extras") or "").strip() or None,
                        )
                        if p
                    ]
                    conf_raw = override.get("confidence", 0.9)
                    try:
                        conf = max(0.0, min(1.0, float(conf_raw)))
                    except (TypeError, ValueError):
                        conf = 0.9
                    results.append(
                        PersonNameNormalizationResult(
                            person_id=cand.person_id,
                            project_id=cand.project_id,
                            raw_name=cand.raw_name,
                            normalized_name=sanitized[:120],
                            first_name=first[:60] if first else None,
                            last_name=last[:80] if last else None,
                            stripped_extras="; ".join(dict.fromkeys(extras_parts)) or None,
                            assignment_source=AssignmentSource.AI,
                            confidence=conf,
                            model_or_rule_version=llm_model_name,
                        )
                    )
                    continue

            results.append(
                PersonNameNormalizationResult(
                    person_id=cand.person_id,
                    project_id=cand.project_id,
                    raw_name=cand.raw_name,
                    normalized_name=det.cleaned_name[:120],
                    first_name=det.first_name[:60] if det.first_name else None,
                    last_name=det.last_name[:80] if det.last_name else None,
                    stripped_extras=det.stripped_extras,
                    assignment_source=AssignmentSource.RULE,
                    confidence=det.confidence,
                    model_or_rule_version=(
                        f"{PERSON_NAME_NORMALIZER_VERSION}:llm_fallback"
                        if cand.person_id in failed_llm_ids
                        else PERSON_NAME_NORMALIZER_VERSION
                    ),
                )
            )
        return results
