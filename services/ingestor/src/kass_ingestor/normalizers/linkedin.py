from __future__ import annotations

import base64
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import re
from typing import Any, Optional
from urllib.parse import unquote, urlparse

from kass_contracts import (
    RawCapture,
    canonicalize_linkedin_notification_key,
    canonicalize_linkedin_thread_id,
    extract_linkedin_activity_urn,
    extract_linkedin_slug,
    normalize_linkedin_profile_url,
    parse_relative_timestamp,
    sanitize_display_name,
)
from kass_ingestor.normalizers.base import (
    NormalizedAttachment,
    NormalizedBundle,
    NormalizedConnection,
    NormalizedConversation,
    NormalizedIdentity,
    NormalizedMention,
    NormalizedMessage,
    NormalizedNotification,
    NormalizedPerson,
    NormalizedPlatformMetadata,
)


_IN_PROFILE_RE = re.compile(r"/in/([^/?#]+)", re.IGNORECASE)
_COMPANY_RE = re.compile(r"/company/([^/?#]+)", re.IGNORECASE)
_URN_ID_RE = re.compile(r"urn:li:[A-Za-z0-9_]+:([A-Za-z0-9_-]+)")
_RECORD_REF_RE = re.compile(r"^\$(?:L|@)?([A-Za-z0-9_:-]+)$")
_NATIVE_MEMBER_ID_RE = re.compile(r"^ACoAA[A-Za-z0-9_-]{10,}$")
_MSG_EVENT_URN_RE = re.compile(
    r"urn:li:msg_message:\(urn:li:fsd_profile:([^,)]+),2-([^)]+)\)"
)


def _is_native_member_id(value: Optional[str]) -> bool:
    return bool(value and _NATIVE_MEMBER_ID_RE.match(value.strip()))


def _decode_msg_event_urn(urn: Optional[str]) -> Optional[dict[str, Optional[str]]]:
    if not urn:
        return None
    m = _MSG_EVENT_URN_RE.search(urn)
    if not m:
        return None
    viewer_id, token = m.group(1), m.group(2)
    created_at: Optional[str] = None
    thread_id: Optional[str] = None
    try:
        padded = token + "=" * (-len(token) % 4)
        decoded = base64.b64decode(padded).decode("utf-8", errors="replace")
    except Exception:
        decoded = ""
    if decoded:
        epoch_m = re.match(r"^(\d{13})", decoded)
        if epoch_m:
            ms = int(epoch_m.group(1))
            if 1_000_000_000_000 < ms < 10_000_000_000_000:
                created_at = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat()
        thread_m = re.search(r"&([^_]+)", decoded)
        if thread_m:
            thread_id = thread_m.group(1)
    return {
        "viewer_profile_id": viewer_id,
        "created_at": created_at,
        "thread_id": thread_id,
    }


def _discover_viewer_from_html(html: Optional[str]) -> Optional[str]:
    if not html:
        return None
    m = re.search(r"urn:li:fsd_profile:(ACoAA[A-Za-z0-9_-]{10,})", html)
    return m.group(1) if m else None


def _coerce_normalized_identity(
    raw: dict[str, Any],
    *,
    default_ns: str = "linkedin:id",
    default_type: str = "person",
) -> Optional[NormalizedIdentity]:
    ext_id = _as_opt_str(raw.get("externalId")) or _as_opt_str(raw.get("targetExternalId")) or _as_opt_str(raw.get("targetIdentityExternalId"))
    prof_url = normalize_linkedin_profile_url(_as_opt_str(raw.get("profileUrl")) or _as_opt_str(raw.get("targetUrl")))
    if not ext_id and prof_url:
        ext_id = extract_linkedin_slug(prof_url)
    if not ext_id:
        return None
    raw_ns = _as_opt_str(raw.get("namespace")) or _as_opt_str(raw.get("targetNamespace")) or _as_opt_str(raw.get("targetIdentityNamespace")) or default_ns
    is_native = _is_native_member_id(ext_id)
    ns = "linkedin:id" if (is_native and raw_ns == "linkedin:vanity") else raw_ns
    inferred_type = default_type
    if prof_url and "/company/" in prof_url.lower():
        inferred_type = "organization"
    identity_type = str(raw.get("identityType") or inferred_type)
    raw_vanity = _as_opt_str(raw.get("vanityName"))
    vanity_name = None if (is_native and raw_vanity == ext_id) else (unquote(raw_vanity).strip() if raw_vanity else None)
    if not vanity_name and not is_native and ns == "linkedin:vanity" and prof_url:
        vanity_name = extract_linkedin_slug(prof_url)
    native_profile_id = _as_opt_str(raw.get("nativeProfileId")) or (ext_id if is_native else None)
    return NormalizedIdentity(
        external_id=ext_id,
        external_namespace=ns,
        identity_type=identity_type,
        native_profile_id=native_profile_id,
        entity_urn=_as_opt_str(raw.get("entityUrn")),
        vanity_name=vanity_name,
        display_name=sanitize_display_name(_as_opt_str(raw.get("displayName"))),
        profile_url=prof_url,
    )


def _dedupe_relative_timestamp(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = " ".join(raw.split()).strip()
    if not cleaned:
        return None
    dup_m = re.match(r"^(.+?)\s+\1$", cleaned, re.IGNORECASE)
    if dup_m:
        return dup_m.group(1).strip()
    return cleaned


class _ComoHtmlExtractor(HTMLParser):
    """Extracts meta[name='como-t'], __como_rehydration__ scripts, and embedded iframe/template HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.como_t_values: list[str] = []
        self.rehydration_scripts: list[str] = []
        self.embedded_html_blocks: list[str] = []
        self.has_toasts_title: bool = False

        self._in_script = False
        self._script_chunks: list[str] = []

        self._template_depth = 0
        self._template_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag_lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if attr_map.get("data-testid") == "toasts-title":
            self.has_toasts_title = True

        if tag_lower == "meta" and attr_map.get("name", "").lower() == "como-t":
            content = attr_map.get("content", "").strip()
            if content:
                self.como_t_values.append(content)
            elif attr_map:
                self.como_t_values.append(json.dumps(attr_map))

        if tag_lower == "iframe" and attr_map.get("srcdoc"):
            self.embedded_html_blocks.append(attr_map["srcdoc"])

        if tag_lower == "template" and (
            "data-kass-frame-id" in attr_map or self._template_depth > 0
        ):
            if self._template_depth == 0:
                self._template_chunks = []
            else:
                self._template_chunks.append(self.get_starttag_text() or f"<{tag}>")
            self._template_depth += 1
            return

        if self._template_depth > 0:
            self._template_chunks.append(self.get_starttag_text() or f"<{tag}>")

        if tag_lower == "script" and self._template_depth == 0:
            self._in_script = True
            self._script_chunks = []

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if self._template_depth > 0:
            if tag_lower == "template":
                self._template_depth -= 1
                if self._template_depth == 0:
                    self.embedded_html_blocks.append("".join(self._template_chunks))
                    self._template_chunks = []
                    return
            self._template_chunks.append(f"</{tag}>")
            return

        if tag_lower == "script" and self._in_script:
            self._in_script = False
            script_text = "".join(self._script_chunks)
            self._script_chunks = []
            if "__como_rehydration__" in script_text:
                self.rehydration_scripts.append(script_text)

    def handle_data(self, data: str) -> None:
        if self._template_depth > 0:
            self._template_chunks.append(data)
        elif self._in_script:
            self._script_chunks.append(data)


def _extract_balanced_call_args(text: str, open_paren_idx: int) -> tuple[str, int] | None:
    depth = 0
    in_quote: Optional[str] = None
    escaped = False
    for idx in range(open_paren_idx, len(text)):
        ch = text[idx]
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren_idx + 1 : idx], idx + 1
    return None


def _split_top_level_args(arg_str: str) -> list[str]:
    args: list[str] = []
    cur: list[str] = []
    depth = 0
    in_quote: Optional[str] = None
    escaped = False
    for ch in arg_str:
        if in_quote is not None:
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
        elif ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}"):
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            item = "".join(cur).strip()
            if item:
                args.append(item)
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        args.append(tail)
    return args


def _unescape_js_string(raw: str) -> str:
    """Decode a single- or double-quoted JS string literal into a Python str."""
    out: list[str] = []
    i = 1
    end = len(raw) - 1
    simple = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "b": "\b",
        "f": "\f",
        "'": "'",
        '"': '"',
        "\\": "\\",
        "/": "/",
    }
    while i < end:
        ch = raw[i]
        if ch == "\\" and i + 1 < end:
            nxt = raw[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if nxt == "u" and i + 5 < end:
                try:
                    out.append(chr(int(raw[i + 2 : i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            if nxt == "x" and i + 3 < end:
                try:
                    out.append(chr(int(raw[i + 2 : i + 4], 16)))
                    i += 4
                    continue
                except ValueError:
                    pass
        out.append(ch)
        i += 1
    return "".join(out)


def _try_parse_json_or_rsc_chunk(raw: str, record_table: dict[str, Any]) -> Any:
    raw = raw.strip()
    if not raw:
        return None
    if len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'":
        return _decode_string_payload(_unescape_js_string(raw), record_table)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return _expand_embedded_strings(parsed, record_table)


def _decode_string_payload(text: str, record_table: dict[str, Any]) -> Any:
    stripped = text.strip()
    if stripped.startswith(("[", "{")):
        try:
            return _expand_embedded_strings(json.loads(stripped), record_table)
        except json.JSONDecodeError:
            pass

    # Parse RSC line-indexed chunks like "1a:[\"$\",\"div\",null,{...}]" or "2:I[...]"
    decoded_lines: list[Any] = []
    for line in text.splitlines():
        line_match = re.match(r"^([A-Za-z0-9_:-]+):([A-Z]*)(.*)$", line.strip())
        if not line_match:
            continue
        rec_id, rec_tag, payload_part = (
            line_match.group(1),
            line_match.group(2),
            line_match.group(3).strip(),
        )
        if not payload_part:
            continue
        if payload_part.startswith(("[", "{", '"')) or payload_part in ("true", "false", "null"):
            try:
                val = json.loads(payload_part)
                # Keep rendered component/data records (skip module import metadata tag "I")
                if rec_tag != "I":
                    record_table[rec_id] = val
                    decoded_lines.append(val)
            except json.JSONDecodeError:
                continue
    return decoded_lines if decoded_lines else text


def _expand_embedded_strings(value: Any, record_table: dict[str, Any]) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("[", "{")) or re.match(
            r"^[A-Za-z0-9_:-]+:[A-Z]*[\[{\"']", stripped
        ):
            return _decode_string_payload(value, record_table)
        return value
    if isinstance(value, list):
        return [_expand_embedded_strings(item, record_table) for item in value]
    if isinstance(value, dict):
        rec_id = value.get("$id") or value.get("id")
        expanded = {k: _expand_embedded_strings(v, record_table) for k, v in value.items()}
        if isinstance(rec_id, str) and rec_id.startswith("$"):
            record_table[rec_id.lstrip("$")] = expanded
        return expanded
    return value


def _extract_rehydration_payloads(scripts: list[str]) -> tuple[list[Any], dict[str, Any]]:
    payloads: list[Any] = []
    record_table: dict[str, Any] = {}
    push_re = re.compile(r"__como_rehydration__[^;\n]*?\.push\s*\(", re.DOTALL)

    for script in scripts:
        pos = 0
        while True:
            match = push_re.search(script, pos)
            if not match:
                break
            open_idx = match.end() - 1
            extracted = _extract_balanced_call_args(script, open_idx)
            if extracted is None:
                pos = match.end()
                continue
            args_text, next_pos = extracted
            pos = next_pos
            for arg in _split_top_level_args(args_text):
                parsed = _try_parse_json_or_rsc_chunk(arg, record_table)
                if parsed is not None:
                    payloads.append(parsed)
    return payloads, record_table


def _resolve_ref(value: Any, record_table: dict[str, Any], seen: set[str] | None = None) -> Any:
    if isinstance(value, str):
        # Support property path refs like "$9c:props:children:props:viewTrackingSpecs"
        if value.startswith("$") and ":" in value:
            parts = value[1:].split(":")
            root_id = parts[0].lstrip("L@")
            if root_id in record_table:
                visited = seen if seen is not None else set()
                if value not in visited:
                    visited.add(value)
                    cur: Any = record_table[root_id]
                    for part in parts[1:]:
                        if part == "props" and _is_como_element(cur):
                            cur = cur[3]
                        elif isinstance(cur, dict) and part in cur:
                            cur = cur[part]
                        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                            cur = cur[int(part)]
                        else:
                            cur = None
                            break
                    if cur is not None:
                        return _resolve_ref(cur, record_table, visited)
        match = _RECORD_REF_RE.match(value)
        if match:
            ref_id = match.group(1)
            if ref_id in record_table:
                visited = seen if seen is not None else set()
                if ref_id not in visited:
                    visited.add(ref_id)
                    return _resolve_ref(record_table[ref_id], record_table, visited)
    return value


def _is_como_element(node: Any) -> bool:
    return (
        isinstance(node, list)
        and len(node) >= 4
        and node[0] == "$"
        and isinstance(node[3], dict)
    )


def _get_view_names(props: dict[str, Any]) -> list[str]:
    specs = props.get("viewTrackingSpecs")
    names: list[str] = []
    if isinstance(specs, dict):
        vn = specs.get("viewName")
        if isinstance(vn, str) and vn:
            names.append(vn)
    elif isinstance(specs, list):
        for item in specs:
            if isinstance(item, dict):
                vn = item.get("viewName")
                if isinstance(vn, str) and vn:
                    names.append(vn)
    return names


def _walk_como_elements(
    node: Any, record_table: dict[str, Any], visited_ids: set[int] | None = None
):
    if visited_ids is None:
        visited_ids = set()
    node = _resolve_ref(node, record_table)
    if isinstance(node, (list, dict)):
        obj_id = id(node)
        if obj_id in visited_ids:
            return
        visited_ids.add(obj_id)

    if _is_como_element(node):
        yield node
        comp_type = node[1]
        if isinstance(comp_type, str) and _RECORD_REF_RE.match(comp_type):
            yield from _walk_como_elements(comp_type, record_table, visited_ids)
        props = node[3]
        for v in props.values():
            yield from _walk_como_elements(v, record_table, visited_ids)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_como_elements(item, record_table, visited_ids)
    elif isinstance(node, dict):
        for v in node.values():
            yield from _walk_como_elements(v, record_table, visited_ids)


def _find_first_prop(
    node: Any,
    prop_names: tuple[str, ...],
    record_table: dict[str, Any],
    visited: set[int] | None = None,
    *,
    scalar_only: bool = True,
) -> Any:
    if visited is None:
        visited = set()
    node = _resolve_ref(node, record_table)
    if isinstance(node, (list, dict)):
        obj_id = id(node)
        if obj_id in visited:
            return None
        visited.add(obj_id)

    if isinstance(node, dict):
        for name in prop_names:
            if name in node and node[name] not in (None, ""):
                val = _resolve_ref(node[name], record_table)
                if not scalar_only or not isinstance(val, (dict, list, bool)):
                    return val
                nested = _find_first_prop(
                    val, prop_names, record_table, visited, scalar_only=scalar_only
                )
                if nested is not None:
                    return nested
        for val in node.values():
            found = _find_first_prop(
                val, prop_names, record_table, visited, scalar_only=scalar_only
            )
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_first_prop(
                item, prop_names, record_table, visited, scalar_only=scalar_only
            )
            if found is not None:
                return found
    return None


def _get_nested_path(node: Any, path_parts: tuple[str, ...], record_table: dict[str, Any]) -> Any:
    cur = _resolve_ref(node, record_table)
    for part in path_parts:
        if isinstance(cur, dict) and part in cur:
            cur = _resolve_ref(cur[part], record_table)
        else:
            return None
    return cur


def _find_nested_path(
    node: Any, path_parts: tuple[str, ...], record_table: dict[str, Any], visited: set[int] | None = None
) -> Any:
    if visited is None:
        visited = set()
    node = _resolve_ref(node, record_table)
    if isinstance(node, (list, dict)):
        obj_id = id(node)
        if obj_id in visited:
            return None
        visited.add(obj_id)

    direct = _get_nested_path(node, path_parts, record_table)
    if direct not in (None, ""):
        return direct
    if isinstance(node, dict):
        for val in node.values():
            found = _find_nested_path(val, path_parts, record_table, visited)
            if found not in (None, ""):
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_nested_path(item, path_parts, record_table, visited)
            if found not in (None, ""):
                return found
    return None


def _extract_text_ordered(node: Any, record_table: dict[str, Any], visited: set[int] | None = None) -> str:
    if visited is None:
        visited = set()
    node = _resolve_ref(node, record_table)
    if node is None or isinstance(node, bool):
        return ""
    if isinstance(node, (int, float)):
        return str(node)
    if isinstance(node, str):
        return "" if _RECORD_REF_RE.match(node) else node
    if isinstance(node, (list, dict)):
        obj_id = id(node)
        if obj_id in visited:
            return ""
        visited.add(obj_id)

    if _is_como_element(node):
        comp_type = node[1]
        props = node[3]
        if isinstance(comp_type, str) and comp_type.lower() == "br":
            return "\n"
        text_props = props.get("textProps")
        if isinstance(text_props, dict) and "children" in text_props:
            return _extract_text_ordered(text_props["children"], record_table, visited)
        if "children" in props:
            return _extract_text_ordered(props["children"], record_table, visited)
        if isinstance(props.get("text"), str):
            return props["text"]
        return ""

    if isinstance(node, list):
        return "".join(_extract_text_ordered(item, record_table, visited) for item in node)
    if isinstance(node, dict):
        if "textProps" in node and isinstance(node["textProps"], dict):
            return _extract_text_ordered(node["textProps"].get("children"), record_table, visited)
        if "children" in node:
            return _extract_text_ordered(node["children"], record_table, visited)
        if isinstance(node.get("text"), str):
            return node["text"]
    return ""


def _parse_como_t(como_t_values: list[str]) -> NormalizedPlatformMetadata:
    app_urn: Optional[str] = None
    app_id: Optional[str] = None
    service_name: Optional[str] = None

    for raw in como_t_values:
        parsed_obj: Any = None
        if raw.startswith("{"):
            try:
                parsed_obj = json.loads(raw)
            except json.JSONDecodeError:
                parsed_obj = None
        if isinstance(parsed_obj, dict):
            app_urn = app_urn or _as_opt_str(parsed_obj.get("applicationUrn"))
            app_id = app_id or _as_opt_str(parsed_obj.get("appId"))
            service_name = service_name or _as_opt_str(
                parsed_obj.get("serviceName") or parsed_obj.get("service")
            )
            continue

        for key_name, attr in (
            ("applicationUrn", "applicationUrn"),
            ("appId", "appId"),
            ("serviceName", "serviceName"),
            ("service", "serviceName"),
        ):
            m = re.search(rf"{key_name}\s*[:=]\s*[\"']?([^;,\s\"']+)", raw)
            if m:
                if attr == "applicationUrn" and not app_urn:
                    app_urn = m.group(1)
                elif attr == "appId" and not app_id:
                    app_id = m.group(1)
                elif attr == "serviceName" and not service_name:
                    service_name = m.group(1)

    return NormalizedPlatformMetadata(
        platform_id="linkedin",
        application_urn=app_urn,
        app_id=app_id,
        service_name=service_name,
    )


def _as_opt_str(value: Any) -> Optional[str]:
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    s = str(value).strip()
    return s if s else None


def _classify_identity(
    *,
    url: Optional[str],
    entity_urn: Optional[str],
    action_type: Optional[str],
) -> tuple[str, Optional[str]]:
    vanity: Optional[str] = None
    identity_type = "unknown"

    if url:
        m_company = _COMPANY_RE.search(url)
        m_person = _IN_PROFILE_RE.search(url)
        if m_company:
            identity_type = "organization"
            vanity = m_company.group(1)
        elif m_person:
            identity_type = "person"
            vanity = m_person.group(1)

    if entity_urn:
        lowered = entity_urn.lower()
        if "company" in lowered or "organization" in lowered:
            identity_type = "organization"
        elif "profile" in lowered or "member" in lowered or "person" in lowered:
            if identity_type == "unknown":
                identity_type = "person"

    if action_type and "company" in action_type.lower():
        identity_type = "organization"

    return identity_type, vanity


def _clean_action_label_name(label: Optional[str]) -> Optional[str]:
    if not label:
        return None
    cleaned = label.strip()
    cleaned = re.sub(r"^View\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^company:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"[’']s?\s+(?:profile|company\s+page)$", "", cleaned, flags=re.IGNORECASE
    )
    return cleaned.strip() or label.strip()


def _extract_identity_from_subtree(
    subtree: Any,
    record_table: dict[str, Any],
    fallback_display_name: Optional[str] = None,
) -> Optional[NormalizedIdentity]:
    profile_id = _as_opt_str(
        _find_first_prop(
            subtree,
            ("vieweeProfileId", "viewerProfileId", "currentUserNonIterableProfileId", "companyId"),
            record_table,
        )
    )
    vanity_prop = _as_opt_str(_find_first_prop(subtree, ("vanityName",), record_table))
    entity_urn = _as_opt_str(_find_first_prop(subtree, ("entityUrn",), record_table))
    url = _as_opt_str(_find_first_prop(subtree, ("url", "href", "navigationUrl"), record_table))
    action_type = _as_opt_str(_find_nested_path(subtree, ("tracking", "actionType"), record_table))
    action_label = _as_opt_str(_find_first_prop(subtree, ("actionLabel",), record_table))
    image_url = _as_opt_str(
        _find_first_prop(subtree, ("src", "imageUrl"), record_table)
    )
    explicit_name = _as_opt_str(
        _find_first_prop(subtree, ("displayName", "name", "actorName"), record_table)
    )
    label_name = _clean_action_label_name(action_label)
    display_name = sanitize_display_name(
        explicit_name or label_name or _as_opt_str(fallback_display_name)
    )

    identity_type, url_vanity = _classify_identity(
        url=url, entity_urn=entity_urn, action_type=action_type
    )
    raw_vanity = vanity_prop or url_vanity
    vanity_name = unquote(raw_vanity).strip() if raw_vanity else None
    clean_profile_url = normalize_linkedin_profile_url(url) or url

    if not profile_id and entity_urn:
        urn_match = _URN_ID_RE.search(entity_urn)
        if urn_match and identity_type == "organization":
            profile_id = urn_match.group(1)

    if profile_id:
        ext_ns = "linkedin:id"
        ext_id = profile_id
    elif entity_urn:
        ext_ns = "linkedin:urn"
        ext_id = entity_urn
    elif vanity_name:
        ext_ns = "linkedin:company" if identity_type == "organization" else "linkedin:vanity"
        ext_id = vanity_name
    else:
        return None

    return NormalizedIdentity(
        external_id=ext_id,
        external_namespace=ext_ns,
        identity_type=identity_type,
        native_profile_id=profile_id,
        entity_urn=entity_urn,
        vanity_name=vanity_name,
        display_name=display_name,
        profile_url=clean_profile_url,
        image_url=image_url,
    )


def _find_view_nodes(
    root: Any, target_view_names: set[str], record_table: dict[str, Any]
) -> list[tuple[str, list[Any]]]:
    matches: list[tuple[str, list[Any]]] = []
    for elem in _walk_como_elements(root, record_table):
        for vn in _get_view_names(elem[3]):
            if vn in target_view_names:
                matches.append((vn, elem))
    return matches


def _extract_mentions_from_commentary(
    commentary_elem: list[Any],
    message_external_id: str,
    record_table: dict[str, Any],
) -> tuple[list[NormalizedMention], list[NormalizedIdentity]]:
    mentions: list[NormalizedMention] = []
    identities: list[NormalizedIdentity] = []
    seen_mentions: set[tuple[str, str]] = set()

    for elem in _walk_como_elements(commentary_elem, record_table):
        key = elem[2]
        if not isinstance(key, str) or not key.startswith("text-attr-"):
            continue
        props = elem[3]
        action = props.get("action")
        if not isinstance(action, dict):
            continue

        action_type = _as_opt_str(_find_nested_path(action, ("tracking", "actionType"), record_table))
        action_label = _as_opt_str(action.get("actionLabel"))
        target_url = _as_opt_str(_find_first_prop(action, ("url", "href", "navigationUrl"), record_table))
        target_identity = _extract_identity_from_subtree(
            action, record_table, fallback_display_name=action_label
        )

        is_linked_entity = False
        if target_identity is not None and target_identity.identity_type in ("person", "organization"):
            is_linked_entity = True
        elif action_type and action_type.lower() in ("viewcompany", "viewprofile"):
            is_linked_entity = True
        elif target_url and (_COMPANY_RE.search(target_url) or _IN_PROFILE_RE.search(target_url)):
            is_linked_entity = True

        if not is_linked_entity:
            continue

        mention_text = _extract_text_ordered(elem, record_table).strip() or (action_label or "")
        if not mention_text:
            continue

        if target_identity is not None:
            identities.append(target_identity)

        target_id = (
            target_identity.external_id
            if target_identity
            else (target_url or mention_text)
        )
        mention_ext_id = f"{message_external_id}:{key}:{target_id}"
        dedup_key = (message_external_id, mention_ext_id)
        if dedup_key in seen_mentions:
            continue
        seen_mentions.add(dedup_key)

        mentions.append(
            NormalizedMention(
                external_id=mention_ext_id,
                external_namespace="linkedin:mention",
                message_external_id=message_external_id,
                mention_text=mention_text,
                is_explicit_link=True,
                action_type=action_type,
                target_identity_external_id=target_identity.external_id if target_identity else None,
                target_identity_namespace=target_identity.external_namespace if target_identity else None,
                target_url=target_url,
            )
        )

    return mentions, identities


class _ScopedConversationHtmlParser(HTMLParser):
    """Parses a single-conversation HTML capture (data-kass-capture-scope='linkedin-conversation')."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.thread_id: Optional[str] = None
        self.source_url: Optional[str] = None
        self.title: str = ""
        self.participants: dict[tuple[str, str], NormalizedIdentity] = {}
        self.mentioned_identities: dict[tuple[str, str], NormalizedIdentity] = {}
        self.messages: list[dict[str, Any]] = []

        self._depth = 0
        self._in_title = False
        self._title_chunks: list[str] = []

        self._header_depth: Optional[int] = None
        self._header_chunks: list[str] = []

        self._date_heading_depth: Optional[int] = None
        self._date_heading_chunks: list[str] = []
        self._current_date_heading = ""

        self._event_depth: Optional[int] = None
        self._current_event: Optional[dict[str, Any]] = None

        self._sender_name_depth: Optional[int] = None
        self._sender_name_chunks: list[str] = []

        self._body_depth: Optional[int] = None
        self._body_chunks: list[str] = []

        self._time_depth: Optional[int] = None
        self._time_chunks: list[str] = []

        self._anchor_depth: Optional[int] = None
        self._anchor_href: str = ""
        self._anchor_urn: str = ""
        self._anchor_chunks: list[str] = []
        self._anchor_in_body: bool = False
        self._anchor_in_sender_or_header: bool = False

        self._current_sender: Optional[NormalizedIdentity] = None

    @staticmethod
    def _classes(attr_map: dict[str, str]) -> set[str]:
        return set(attr_map.get("class", "").split())

    def _parse_profile_anchor(
        self, href: str, text: str, urn: str
    ) -> Optional[NormalizedIdentity]:
        m_in = _IN_PROFILE_RE.search(href)
        m_co = _COMPANY_RE.search(href)
        if not m_in and not m_co:
            return None
        raw_slug = unquote(m_co.group(1) if m_co else m_in.group(1)).strip()
        id_type = "organization" if m_co else "person"
        is_native = not m_co and _is_native_member_id(raw_slug)
        ext_id = urn or raw_slug
        ext_ns = (
            "linkedin:urn"
            if urn
            else (
                "linkedin:company"
                if m_co
                else ("linkedin:id" if is_native else "linkedin:vanity")
            )
        )
        return NormalizedIdentity(
            external_id=ext_id,
            external_namespace=ext_ns,
            identity_type=id_type,
            native_profile_id=raw_slug if is_native else None,
            entity_urn=urn or None,
            vanity_name=None if is_native else raw_slug,
            display_name=sanitize_display_name(text),
            profile_url=normalize_linkedin_profile_url(href) or href,
        )

    _VOID_TAGS = frozenset(
        {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag_lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = self._classes(attr_map)

        if tag_lower in self._VOID_TAGS:
            if self._body_depth is not None and tag_lower == "br":
                self._body_chunks.append("\n")
            return

        self._depth += 1

        if tag_lower == "html":
            self.thread_id = attr_map.get("data-thread-id") or None
            self.source_url = attr_map.get("data-source-url") or None

        if tag_lower == "title":
            self._in_title = True
            self._title_chunks = []

        if self._header_depth is None and (
            "msg-entity-lockup__entity-title" in classes
            or "msg-overlay-bubble-header__title" in classes
        ):
            self._header_depth = self._depth
            self._header_chunks = []

        if self._date_heading_depth is None and "msg-s-message-list__time-heading" in classes:
            self._date_heading_depth = self._depth
            self._date_heading_chunks = []

        data_urn = attr_map.get("data-urn", "")
        is_message_urn = "msg_event" in data_urn or "msg_message" in data_urn
        is_event_start = (
            "msg-thread" not in classes
            and (
                "msg-s-message-list__event" in classes
                or "msg-s-event-listitem" in classes
                or bool(attr_map.get("data-event-urn"))
                or is_message_urn
            )
        )
        if self._event_depth is None and is_event_start:
            self._event_depth = self._depth
            msg_urn = attr_map.get("data-event-urn") or (data_urn if is_message_urn else "")
            self._current_event = {
                "externalId": msg_urn,
                "urn": msg_urn,
                "sender": None,
                "senderName": "",
                "bodyParts": [],
                "timeIso": None,
                "timeLabel": "",
                "dateHeading": self._current_date_heading,
                "mentions": [],
            }

        if self._current_event is not None:
            event_urn_attr = attr_map.get("data-event-urn") or (data_urn if is_message_urn else "")
            if event_urn_attr and not self._current_event["urn"]:
                self._current_event["urn"] = event_urn_attr
                self._current_event["externalId"] = event_urn_attr

            if self._sender_name_depth is None and "msg-s-message-group__name" in classes:
                self._sender_name_depth = self._depth
                self._sender_name_chunks = []

            if self._body_depth is None and (
                "msg-s-event-listitem__body" in classes or "msg-s-event__content" in classes
            ):
                self._body_depth = self._depth
                self._body_chunks = []

            if self._time_depth is None and (
                tag_lower == "time" or "msg-s-message-group__timestamp" in classes
            ):
                if "msg-s-message-list__time-heading" not in classes:
                    self._time_depth = self._depth
                    self._time_chunks = []
                    if attr_map.get("datetime"):
                        self._current_event["timeIso"] = attr_map["datetime"]

        if tag_lower == "a" and self._anchor_depth is None and attr_map.get("href"):
            self._anchor_depth = self._depth
            self._anchor_href = attr_map["href"]
            self._anchor_urn = attr_map.get("data-entity-urn") or attr_map.get("data-urn") or ""
            self._anchor_chunks = []
            self._anchor_in_body = self._body_depth is not None
            self._anchor_in_sender_or_header = (
                self._current_event is None
                or self._body_depth is None
            )

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in self._VOID_TAGS:
            return

        if tag_lower == "title" and self._in_title:
            self._in_title = False
            self.title = "".join(self._title_chunks).strip()
            self._title_chunks = []

        if self._anchor_depth == self._depth:
            anchor_text = "".join(self._anchor_chunks).strip()
            identity = self._parse_profile_anchor(
                self._anchor_href, anchor_text, self._anchor_urn
            )
            if identity is not None:
                key = (identity.external_namespace, identity.external_id)
                if self._anchor_in_sender_or_header:
                    self.participants.setdefault(key, identity)
                    if self._current_event is not None:
                        self._current_sender = identity
                        self._current_event["sender"] = identity
                if self._anchor_in_body and self._current_event is not None:
                    self.mentioned_identities.setdefault(key, identity)
                    self._current_event["mentions"].append((anchor_text, identity))
            self._anchor_depth = None
            self._anchor_chunks = []

        if self._time_depth == self._depth and self._current_event is not None:
            self._current_event["timeLabel"] = "".join(self._time_chunks).strip()
            self._time_depth = None
            self._time_chunks = []

        if self._body_depth == self._depth and self._current_event is not None:
            self._current_event["bodyParts"].append("".join(self._body_chunks).strip())
            self._body_depth = None
            self._body_chunks = []

        if self._sender_name_depth == self._depth and self._current_event is not None:
            self._current_event["senderName"] = "".join(self._sender_name_chunks).strip()
            self._sender_name_depth = None
            self._sender_name_chunks = []

        if self._date_heading_depth == self._depth:
            heading = "".join(self._date_heading_chunks).strip()
            if heading:
                self._current_date_heading = heading
                if self._current_event is not None:
                    self._current_event["dateHeading"] = heading
            self._date_heading_depth = None
            self._date_heading_chunks = []

        if self._header_depth == self._depth:
            hdr = "".join(self._header_chunks).strip()
            if hdr and not self.title:
                self.title = hdr
            self._header_depth = None
            self._header_chunks = []

        if self._event_depth == self._depth and self._current_event is not None:
            ev = self._current_event
            if ev["sender"] is None and ev["senderName"]:
                if (
                    self._current_sender is not None
                    and self._current_sender.display_name == ev["senderName"]
                ):
                    ev["sender"] = self._current_sender
                else:
                    sender_id = NormalizedIdentity(
                        external_id=ev["senderName"],
                        external_namespace="linkedin:display_name",
                        identity_type="person",
                        display_name=ev["senderName"],
                    )
                    self._current_sender = sender_id
                    ev["sender"] = sender_id
            elif ev["sender"] is None and self._current_sender is not None:
                ev["sender"] = self._current_sender

            if ev["bodyParts"]:
                self.messages.append(ev)
            self._current_event = None
            self._event_depth = None

        self._depth = max(0, self._depth - 1)

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_chunks.append(data)
        if self._header_depth is not None:
            self._header_chunks.append(data)
        if self._date_heading_depth is not None:
            self._date_heading_chunks.append(data)
        if self._sender_name_depth is not None:
            self._sender_name_chunks.append(data)
        if self._body_depth is not None:
            self._body_chunks.append(data)
        if self._time_depth is not None:
            self._time_chunks.append(data)
        if self._anchor_depth is not None:
            self._anchor_chunks.append(data)


class LinkedInNormalizer:
    """Translates LinkedIn RawCapture payloads (HTML or structured JSON) into canonical bundles."""

    platform_id = "linkedin"

    def normalize(self, capture: RawCapture) -> NormalizedBundle:
        if capture.platform_id != self.platform_id:
            raise ValueError(f"Unsupported platform '{capture.platform_id}' for LinkedInNormalizer")

        payload = capture.payload
        if (
            isinstance(payload.get("conversation"), dict)
            or isinstance(payload.get("conversations"), list)
            or isinstance(payload.get("notifications"), list)
        ):
            structured: dict[str, Any] = dict(payload)
            if isinstance(payload.get("conversation"), dict) and "conversations" not in structured:
                structured["conversations"] = [payload["conversation"]]
            html_fallback = payload.get("html") if isinstance(payload.get("html"), str) else None
            return self._normalize_structured_payload(
                structured,
                html_fallback=html_fallback,
                reference_dt=capture.captured_at,
                platform_connection_id=capture.platform_connection_id,
            )

        html = payload.get("html")
        if isinstance(html, str) and html.strip():
            if 'data-kass-capture-scope="linkedin-conversation"' in html:
                return self._normalize_scoped_conversation_html(
                    html, reference_dt=capture.captured_at
                )
            if 'data-kass-capture-scope="linkedin-notifications"' in html:
                return self._normalize_scoped_notifications_html(
                    html,
                    reference_dt=capture.captured_at,
                    platform_connection_id=capture.platform_connection_id,
                )
            if 'data-kass-capture-scope="linkedin-post"' in html:
                return self._normalize_scoped_post_html(
                    html, reference_dt=capture.captured_at
                )
            frame_htmls = [
                f["html"]
                for f in (payload.get("frames") or [])
                if isinstance(f, dict) and isinstance(f.get("html"), str)
            ]
            return self._normalize_como_html(html, extra_html_blocks=frame_htmls)

        raise ValueError(
            "LinkedIn capture payload must include 'conversations'/'notifications' or 'html'"
        )

    def _normalize_scoped_notifications_html(
        self,
        html: str,
        *,
        reference_dt: Optional[datetime] = None,
        platform_connection_id: Optional[str] = None,
    ) -> NormalizedBundle:
        viewer_id = _discover_viewer_from_html(html) or (platform_connection_id or "viewer")
        identities: dict[tuple[str, str], NormalizedIdentity] = {}
        viewer_ns = "linkedin:id" if _is_native_member_id(viewer_id) else "linkedin:vanity"
        identities[(viewer_ns, viewer_id)] = NormalizedIdentity(
            external_id=viewer_id,
            external_namespace=viewer_ns,
            identity_type="person" if _is_native_member_id(viewer_id) else "unknown",
            native_profile_id=viewer_id if _is_native_member_id(viewer_id) else None,
        )
        connections = (
            NormalizedConnection(
                platform_id="linkedin",
                external_id=viewer_id,
                external_namespace="linkedin:connection",
                viewer_profile_id=viewer_id if _is_native_member_id(viewer_id) else None,
                account_identity_external_id=viewer_id,
            ),
        )
        source_url_m = re.search(r'data-kass-url="([^"]+)"', html)
        source_url = source_url_m.group(1) if source_url_m else None
        notifications: list[NormalizedNotification] = []
        seen_keys: set[str] = set()
        for match in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.DOTALL | re.IGNORECASE):
            href = match.group(1)
            activity_urn = extract_linkedin_activity_urn(href)
            if not activity_urn:
                continue
            notif_type = "mention" if "MENTIONED_YOU" in href.upper() else "notification"
            text = " ".join(re.sub(r"<[^>]+>", " ", match.group(2)).split()).strip()
            key = canonicalize_linkedin_notification_key(
                notification_type=notif_type,
                target_url=href,
                related_object_external_id=activity_urn,
                summary=text,
            )
            if key in seen_keys:
                continue
            seen_keys.add(key)
            notifications.append(
                NormalizedNotification(
                    external_id=key,
                    external_namespace="linkedin:notification",
                    recipient_external_id=viewer_id,
                    recipient_namespace=viewer_ns,
                    notification_type=notif_type,
                    related_object_type="Conversation",
                    related_object_external_id=activity_urn,
                    summary=text or None,
                    source_url=source_url,
                    target_url=href,
                    created_at=reference_dt.isoformat() if reference_dt else None,
                )
            )
        return NormalizedBundle(
            platform=NormalizedPlatformMetadata(platform_id="linkedin"),
            connections=connections,
            identities=tuple(identities.values()),
            notifications=tuple(notifications),
        )

    def _normalize_scoped_post_html(
        self,
        html: str,
        *,
        reference_dt: Optional[datetime] = None,
    ) -> NormalizedBundle:
        urn_m = re.search(r'data-activity-urn="([^"]+)"', html)
        activity_urn = extract_linkedin_activity_urn(urn_m.group(1)) if urn_m else None
        if not activity_urn:
            activity_urn = extract_linkedin_activity_urn(html) or "linkedin-post"

        clean_html = re.sub(r"<script\b[\s\S]*?</script>|<style\b[\s\S]*?</style>", " ", html)
        identities: dict[tuple[str, str], NormalizedIdentity] = {}
        author_identity: Optional[NormalizedIdentity] = None
        mentions: list[NormalizedMention] = []
        seen_mentions: set[str] = set()

        for a_match in re.finditer(
            r'<a\b([^>]*\bhref="([^"]+)"[^>]*)>([\s\S]*?)</a>',
            clean_html,
            re.IGNORECASE,
        ):
            attrs, href, inner = a_match.group(1), a_match.group(2), a_match.group(3)
            in_match = _IN_PROFILE_RE.search(href)
            co_match = _COMPANY_RE.search(href)
            if not (in_match or co_match):
                continue
            slug = unquote((in_match or co_match).group(1)).strip().strip("/")
            if not slug:
                continue
            is_company = bool(co_match and not in_match)
            is_native = _is_native_member_id(slug)
            ns = "linkedin:id" if is_native else "linkedin:vanity"
            kind = "company" if is_company else "in"
            profile_url = normalize_linkedin_profile_url(f"https://www.linkedin.com/{kind}/{slug}")
            inner_text = " ".join(re.sub(r"<[^>]+>", " ", inner).split()).strip()
            aria_m = re.search(r'aria-label="([^"]+)"', attrs, re.IGNORECASE)
            aria_text = aria_m.group(1).strip() if aria_m else ""
            aria_clean = re.sub(
                r"^(?:view\s+company:\s*|view\s+)|['’]s\s+(?:profile|graphic\s+link)$",
                "",
                aria_text,
                flags=re.IGNORECASE,
            ).strip()
            display_name = sanitize_display_name(
                re.split(r"\s*[•·]\s*(?:\d+(?:st|nd|rd|th)\+?|Follow)", inner_text)[0].strip()
                or aria_clean
            )

            ident = identities.get((ns, slug)) or NormalizedIdentity(
                external_id=slug,
                external_namespace=ns,
                identity_type="organization" if is_company else "person",
                native_profile_id=slug if is_native else None,
                vanity_name=None if is_native else slug,
                display_name=display_name,
                profile_url=profile_url,
            )
            if not ident.display_name and display_name:
                ident = NormalizedIdentity(
                    external_id=ident.external_id,
                    external_namespace=ident.external_namespace,
                    identity_type=ident.identity_type,
                    native_profile_id=ident.native_profile_id,
                    vanity_name=ident.vanity_name,
                    display_name=display_name,
                    profile_url=ident.profile_url,
                )
            identities[(ns, slug)] = ident

            if author_identity is None:
                author_identity = ident
                continue

            if ident.external_id == author_identity.external_id and not author_identity.display_name and ident.display_name:
                author_identity = ident
                continue
            if ident.external_id == author_identity.external_id:
                continue

            mention_text = inner_text or aria_clean or display_name
            if not mention_text:
                continue
            m_key = f"{activity_urn}:post:{slug}"
            if m_key in seen_mentions:
                continue
            seen_mentions.add(m_key)
            mentions.append(
                NormalizedMention(
                    external_id=m_key,
                    external_namespace="linkedin:mention",
                    message_external_id=f"{activity_urn}:post",
                    mention_text=mention_text,
                    is_explicit_link=True,
                    target_identity_external_id=ident.external_id,
                    target_identity_namespace=ident.external_namespace,
                    target_url=ident.profile_url,
                )
            )

        stripped = " ".join(re.sub(r"<[^>]+>", " ", clean_html).split()).strip()
        msg = NormalizedMessage(
            external_id=f"{activity_urn}:post",
            external_namespace="linkedin:post",
            content=stripped,
            message_type="feed_post",
            conversation_external_id=activity_urn,
            author_external_id=author_identity.external_id if author_identity else None,
            author_namespace=author_identity.external_namespace if author_identity else "linkedin:vanity",
            author_display_name=author_identity.display_name if author_identity else None,
            activity_urn=activity_urn,
            created_at=reference_dt.isoformat() if reference_dt else None,
            mentions=tuple(mentions),
        )
        participants = (author_identity.external_id,) if author_identity else ()
        subject_prefix = f"{author_identity.display_name}: " if author_identity and author_identity.display_name else ""
        conv = NormalizedConversation(
            external_id=activity_urn,
            external_namespace="linkedin:post",
            subject=(f"{subject_prefix}{stripped}")[:90] or activity_urn,
            conversation_type="feed_post",
            participant_external_ids=participants,
            messages=(msg,),
        )
        return NormalizedBundle(
            platform=NormalizedPlatformMetadata(platform_id="linkedin"),
            identities=tuple(identities.values()),
            conversations=(conv,),
            mentions=tuple(mentions),
        )

    def _normalize_scoped_conversation_html(
        self, html: str, *, reference_dt: Optional[datetime] = None
    ) -> NormalizedBundle:
        parser = _ScopedConversationHtmlParser()
        parser.feed(html)
        parser.close()

        thread_id = parser.thread_id or "active-thread"
        viewer_profile_id: Optional[str] = None
        decoded_by_idx: dict[int, dict[str, Optional[str]]] = {}
        for idx, ev in enumerate(parser.messages, start=1):
            decoded = _decode_msg_event_urn(ev.get("urn"))
            if decoded:
                decoded_by_idx[idx] = decoded
                if not viewer_profile_id and decoded.get("viewer_profile_id"):
                    viewer_profile_id = decoded["viewer_profile_id"]
                if thread_id == "active-thread" and decoded.get("thread_id"):
                    thread_id = decoded["thread_id"] or thread_id

        raw_thread_id = thread_id
        canon_thread_id = canonicalize_linkedin_thread_id(raw_thread_id) or raw_thread_id
        thread_urn = raw_thread_id if raw_thread_id.startswith("urn:") else None
        if canon_thread_id != raw_thread_id:
            thread_id = canon_thread_id
            thread_ns = "linkedin:thread"
        else:
            thread_ns = "linkedin:urn" if thread_id.startswith("urn:") else "linkedin:thread"

        identities: dict[tuple[str, str], NormalizedIdentity] = dict(parser.participants)
        participant_ids: list[str] = [ident.external_id for ident in parser.participants.values()]
        for key, m_ident in parser.mentioned_identities.items():
            identities.setdefault(key, m_ident)
        messages: list[NormalizedMessage] = []
        all_mentions: list[NormalizedMention] = []
        warnings: list[str] = []
        missing_native_msg_ids = 0

        for idx, ev in enumerate(parser.messages, start=1):
            msg_urn = ev.get("urn") or ""
            decoded = decoded_by_idx.get(idx)
            if msg_urn:
                msg_ext_id = msg_urn
                msg_ns = "linkedin:urn"
            else:
                msg_ext_id = f"{thread_id}#msg-{idx}"
                msg_ns = f"linkedin:thread-dom:{thread_id}"
                missing_native_msg_ids += 1

            sender: Optional[NormalizedIdentity] = ev.get("sender")
            if sender is not None:
                identities.setdefault((sender.external_namespace, sender.external_id), sender)
                if sender.external_id not in participant_ids:
                    participant_ids.append(sender.external_id)

            msg_mentions: list[NormalizedMention] = []
            for mention_text, target in ev.get("mentions") or []:
                if not mention_text:
                    continue
                mention = NormalizedMention(
                    external_id=f"{msg_ext_id}:{target.external_id}",
                    external_namespace="linkedin:mention",
                    message_external_id=msg_ext_id,
                    mention_text=mention_text,
                    is_explicit_link=True,
                    target_identity_external_id=target.external_id,
                    target_identity_namespace=target.external_namespace,
                    target_url=target.profile_url,
                )
                msg_mentions.append(mention)
                all_mentions.append(mention)

            date_heading = (ev.get("dateHeading") or "").strip()
            time_label = (ev.get("timeLabel") or "").strip()
            time_parts = [date_heading] if date_heading else []
            if time_label and time_label.lower() != date_heading.lower():
                time_parts.append(time_label)
            rel_ts = " ".join(time_parts).strip() or None
            created_at = ev.get("timeIso") or (decoded.get("created_at") if decoded else None)
            if not created_at and rel_ts:
                parsed_rel = parse_relative_timestamp(rel_ts, reference_dt=reference_dt)
                if parsed_rel is not None:
                    created_at = parsed_rel.isoformat()

            content = "\n".join(p for p in ev.get("bodyParts") or [] if p).strip()
            messages.append(
                NormalizedMessage(
                    external_id=msg_ext_id,
                    external_namespace=msg_ns,
                    content=content,
                    message_type="direct_message",
                    conversation_external_id=thread_id,
                    author_external_id=sender.external_id if sender else None,
                    author_namespace=sender.external_namespace if sender else "linkedin:id",
                    author_display_name=sender.display_name if sender else None,
                    created_at=created_at,
                    relative_timestamp=rel_ts,
                    mentions=tuple(msg_mentions),
                )
            )

        if missing_native_msg_ids > 0:
            warnings.append(
                f"{missing_native_msg_ids} message(s) lacked native data-event-urn/data-urn attributes and used scoped DOM positional fallback IDs."
            )

        connections: list[NormalizedConnection] = []
        if viewer_profile_id:
            if not any(i.external_id == viewer_profile_id for i in identities.values()):
                identities[("linkedin:id", viewer_profile_id)] = NormalizedIdentity(
                    external_id=viewer_profile_id,
                    external_namespace="linkedin:id",
                    identity_type="person",
                    native_profile_id=viewer_profile_id,
                )
            connections.append(
                NormalizedConnection(
                    platform_id="linkedin",
                    external_id=viewer_profile_id,
                    external_namespace="linkedin:connection",
                    viewer_profile_id=viewer_profile_id,
                    account_identity_external_id=viewer_profile_id,
                )
            )

        people = [
            NormalizedPerson(
                name=ident.display_name,
                identity_external_id=ident.external_id,
                identity_namespace=ident.external_namespace,
            )
            for ident in identities.values()
            if ident.identity_type == "person" and ident.native_profile_id and ident.display_name
        ]

        conversation = NormalizedConversation(
            external_id=thread_id,
            external_namespace=thread_ns,
            subject=parser.title or None,
            thread_urn=thread_urn,
            participant_external_ids=tuple(participant_ids),
            messages=tuple(messages),
        )

        return NormalizedBundle(
            platform=NormalizedPlatformMetadata(platform_id="linkedin"),
            connections=tuple(connections),
            identities=tuple(identities.values()),
            people=tuple(people),
            conversations=(conversation,),
            mentions=tuple(all_mentions),
            warnings=tuple(warnings),
        )

    def _normalize_structured_payload(
        self,
        payload: dict[str, Any],
        *,
        html_fallback: Optional[str] = None,
        reference_dt: Optional[datetime] = None,
        platform_connection_id: Optional[str] = None,
    ) -> NormalizedBundle:
        conversations: list[NormalizedConversation] = []
        identities: dict[tuple[str, str], NormalizedIdentity] = {}
        connections: dict[str, NormalizedConnection] = {}
        all_mentions: list[NormalizedMention] = []

        viewer_dict = payload.get("viewer") if isinstance(payload.get("viewer"), dict) else None
        top_viewer_id = (
            _as_opt_str((viewer_dict or {}).get("viewerProfileId"))
            or _as_opt_str((viewer_dict or {}).get("externalId"))
            or _discover_viewer_from_html(html_fallback)
        )
        if viewer_dict:
            v_ident = _coerce_normalized_identity(viewer_dict, default_ns="linkedin:vanity")
            if v_ident is not None:
                identities[(v_ident.external_namespace, v_ident.external_id)] = v_ident
                top_viewer_id = v_ident.external_id
                conn_id = v_ident.native_profile_id or v_ident.external_id
                connections[conn_id] = NormalizedConnection(
                    platform_id="linkedin",
                    external_id=conn_id,
                    external_namespace="linkedin:connection",
                    viewer_profile_id=v_ident.native_profile_id,
                    account_identity_external_id=v_ident.external_id,
                )

        top_source_url = _as_opt_str(payload.get("url"))

        html_rel_ts_by_msg_id: dict[str, str] = {}
        if html_fallback and 'data-kass-capture-scope="linkedin-conversation"' in html_fallback:
            html_bundle = self._normalize_scoped_conversation_html(
                html_fallback, reference_dt=reference_dt
            )
            for c in html_bundle.conversations:
                for m in c.messages:
                    if m.relative_timestamp:
                        html_rel_ts_by_msg_id[m.external_id] = m.relative_timestamp

        for conv in payload.get("conversations") or []:
            if not isinstance(conv, dict) or not conv.get("externalId"):
                raise ValueError("Each LinkedIn conversation requires a non-empty 'externalId'")

            raw_messages = conv.get("messages") or []
            if not isinstance(raw_messages, list):
                raise ValueError("Conversation 'messages' must be a list")

            conv_ext_id = str(conv["externalId"])
            conv_ns = str(conv.get("namespace") or "linkedin:global")
            conv_thread_urn = _as_opt_str(conv.get("threadUrn"))
            viewer_profile_id = _as_opt_str(conv.get("viewerProfileId"))

            decoded_msg_meta: list[Optional[dict[str, Optional[str]]]] = []
            for msg in raw_messages:
                if not isinstance(msg, dict) or not msg.get("externalId") or "content" not in msg:
                    raise ValueError("Each LinkedIn message requires 'externalId' and 'content'")
                decoded = _decode_msg_event_urn(str(msg["externalId"]))
                decoded_msg_meta.append(decoded)
                if decoded:
                    if not viewer_profile_id and decoded.get("viewer_profile_id"):
                        viewer_profile_id = decoded["viewer_profile_id"]
                    if conv_ext_id == "active-thread" and decoded.get("thread_id"):
                        conv_ext_id = decoded["thread_id"] or conv_ext_id

            canon_conv_ext_id = canonicalize_linkedin_thread_id(conv_ext_id) or conv_ext_id
            if canon_conv_ext_id != conv_ext_id:
                if conv_ext_id.startswith("urn:") and not conv_thread_urn:
                    conv_thread_urn = conv_ext_id
                conv_ext_id = canon_conv_ext_id
                conv_ns = "linkedin:thread"

            messages: list[NormalizedMessage] = []
            participants: list[str] = []
            for raw_p in conv.get("participants") or []:
                if not isinstance(raw_p, dict) or not raw_p.get("externalId"):
                    continue
                p_id = str(raw_p["externalId"])
                raw_ns = str(raw_p.get("namespace") or "linkedin:id")
                is_native = _is_native_member_id(p_id)
                p_ns = "linkedin:id" if (is_native and raw_ns == "linkedin:vanity") else raw_ns
                raw_vanity = _as_opt_str(raw_p.get("vanityName"))
                vanity_name = None if (is_native and raw_vanity == p_id) else raw_vanity
                native_profile_id = _as_opt_str(raw_p.get("nativeProfileId")) or (
                    p_id if is_native else None
                )
                identities.setdefault(
                    (p_ns, p_id),
                    NormalizedIdentity(
                        external_id=p_id,
                        external_namespace=p_ns,
                        identity_type=str(raw_p.get("identityType") or "person"),
                        native_profile_id=native_profile_id,
                        entity_urn=_as_opt_str(raw_p.get("entityUrn")),
                        vanity_name=unquote(vanity_name).strip() if vanity_name else None,
                        display_name=sanitize_display_name(_as_opt_str(raw_p.get("displayName"))),
                        profile_url=normalize_linkedin_profile_url(_as_opt_str(raw_p.get("profileUrl"))),
                    ),
                )
                if p_id not in participants:
                    participants.append(p_id)

            for msg, decoded in zip(raw_messages, decoded_msg_meta):
                msg_ext_id = str(msg["externalId"])
                author_ext_id = (
                    str(msg["authorExternalId"]) if msg.get("authorExternalId") else None
                )
                raw_author_ns = str(msg.get("authorNamespace") or "linkedin:id")
                author_is_native = _is_native_member_id(author_ext_id)
                author_ns = (
                    "linkedin:id"
                    if (author_is_native and raw_author_ns == "linkedin:vanity")
                    else raw_author_ns
                )
                author_name = (
                    str(msg["authorDisplayName"]) if msg.get("authorDisplayName") else None
                )
                if author_ext_id:
                    author_identity_type = str(
                        msg.get("authorIdentityType")
                        or ("organization" if author_ext_id in {
                            i.external_id for i in identities.values() if i.identity_type == "organization"
                        } else "person")
                    )
                    author_profile_url = normalize_linkedin_profile_url(
                        _as_opt_str(msg.get("authorProfileUrl"))
                    )
                    if not author_profile_url and author_ns in ("linkedin:vanity", "linkedin:id"):
                        path_kind = "company" if author_identity_type == "organization" else "in"
                        author_profile_url = normalize_linkedin_profile_url(
                            f"https://www.linkedin.com/{path_kind}/{author_ext_id}"
                        )
                    identities.setdefault(
                        (author_ns, author_ext_id),
                        NormalizedIdentity(
                            external_id=author_ext_id,
                            external_namespace=author_ns,
                            identity_type=author_identity_type,
                            native_profile_id=author_ext_id if author_is_native else None,
                            vanity_name=None if author_is_native else author_ext_id,
                            display_name=sanitize_display_name(author_name),
                            profile_url=author_profile_url,
                        ),
                    )
                    if author_ext_id not in participants:
                        participants.append(author_ext_id)

                # Explicit @mentions stay strictly separated from conversation_participants
                msg_mentions: list[NormalizedMention] = []
                for raw_m in msg.get("mentions") or []:
                    if not isinstance(raw_m, dict) or not raw_m.get("mentionText"):
                        continue
                    target_id = _as_opt_str(raw_m.get("targetIdentityExternalId")) or _as_opt_str(
                        raw_m.get("targetExternalId")
                    )
                    raw_target_ns = (
                        _as_opt_str(raw_m.get("targetIdentityNamespace"))
                        or _as_opt_str(raw_m.get("targetNamespace"))
                        or "linkedin:id"
                    )
                    target_is_native = _is_native_member_id(target_id)
                    target_ns = (
                        "linkedin:id"
                        if (target_is_native and raw_target_ns == "linkedin:vanity")
                        else raw_target_ns
                    )
                    raw_target_ident = (
                        raw_m.get("targetIdentity")
                        if isinstance(raw_m.get("targetIdentity"), dict)
                        else raw_m
                    )
                    coerced_target = (
                        _coerce_normalized_identity(raw_target_ident, default_ns=target_ns)
                        if isinstance(raw_target_ident, dict)
                        else None
                    )
                    if coerced_target is not None:
                        target_id = coerced_target.external_id
                        target_ns = coerced_target.external_namespace
                        identities.setdefault(
                            (coerced_target.external_namespace, coerced_target.external_id),
                            coerced_target,
                        )
                    mention = NormalizedMention(
                        external_id=str(
                            raw_m.get("externalId") or f"{msg_ext_id}:{target_id or raw_m['mentionText']}"
                        ),
                        external_namespace=str(raw_m.get("namespace") or "linkedin:mention"),
                        message_external_id=msg_ext_id,
                        mention_text=str(raw_m["mentionText"]),
                        is_explicit_link=bool(raw_m.get("isExplicitLink", True)),
                        action_type=_as_opt_str(raw_m.get("actionType")),
                        target_identity_external_id=target_id,
                        target_identity_namespace=target_ns if target_id else None,
                        target_url=_as_opt_str(raw_m.get("targetUrl")),
                    )
                    msg_mentions.append(mention)
                    all_mentions.append(mention)

                created_at = _as_opt_str(msg.get("createdAt")) or (
                    decoded.get("created_at") if decoded else None
                )
                rel_ts = html_rel_ts_by_msg_id.get(msg_ext_id) or _dedupe_relative_timestamp(
                    _as_opt_str(msg.get("relativeTimestamp"))
                )
                if not created_at and rel_ts:
                    parsed_rel = parse_relative_timestamp(rel_ts, reference_dt=reference_dt)
                    if parsed_rel is not None:
                        created_at = parsed_rel.isoformat()

                messages.append(
                    NormalizedMessage(
                        external_id=msg_ext_id,
                        external_namespace=str(msg.get("namespace") or "linkedin:thread"),
                        content=str(msg["content"]),
                        message_type=str(msg.get("type") or "direct_message"),
                        conversation_external_id=conv_ext_id,
                        author_external_id=author_ext_id,
                        author_namespace=author_ns,
                        author_display_name=author_name,
                        parent_external_id=(
                            str(msg["parentExternalId"]) if msg.get("parentExternalId") else None
                        ),
                        created_at=created_at,
                        relative_timestamp=rel_ts,
                        mentions=tuple(msg_mentions),
                    )
                )

            if viewer_profile_id and viewer_profile_id not in connections:
                if not any(i.external_id == viewer_profile_id for i in identities.values()):
                    identities[("linkedin:id", viewer_profile_id)] = NormalizedIdentity(
                        external_id=viewer_profile_id,
                        external_namespace="linkedin:id",
                        identity_type="person",
                        native_profile_id=viewer_profile_id,
                    )
                connections[viewer_profile_id] = NormalizedConnection(
                    platform_id="linkedin",
                    external_id=viewer_profile_id,
                    external_namespace="linkedin:connection",
                    viewer_profile_id=viewer_profile_id,
                    account_identity_external_id=viewer_profile_id,
                )

            inferred_conv_type = _as_opt_str(conv.get("conversationType"))
            if not inferred_conv_type:
                if conv_ns == "linkedin:post" or (
                    messages and all(m.message_type in ("feed_post", "post", "comment") for m in messages)
                ):
                    inferred_conv_type = "feed_post"
                else:
                    inferred_conv_type = "direct_message"

            conversations.append(
                NormalizedConversation(
                    external_id=conv_ext_id,
                    external_namespace=conv_ns,
                    subject=conv.get("subject"),
                    conversation_type=inferred_conv_type,
                    source_url=_as_opt_str(conv.get("sourceUrl")) or top_source_url,
                    thread_urn=conv_thread_urn,
                    activity_id=_as_opt_str(conv.get("activityUrn")),
                    participant_external_ids=tuple(participants),
                    messages=tuple(messages),
                )
            )

        notifications: list[NormalizedNotification] = []
        seen_notif_keys: set[str] = set()
        fallback_recipient = top_viewer_id or (
            next(iter(connections.values())).account_identity_external_id if connections else None
        ) or (platform_connection_id or "viewer")
        for raw_notif in payload.get("notifications") or []:
            if not isinstance(raw_notif, dict):
                continue
            notif_type = str(
                raw_notif.get("type") or raw_notif.get("notificationType") or "generic"
            )
            summary = _as_opt_str(raw_notif.get("summary"))
            target_url = _as_opt_str(raw_notif.get("targetUrl"))
            rel_obj_ext_id = _as_opt_str(raw_notif.get("relatedObjectExternalId")) or (
                extract_linkedin_activity_urn(target_url)
            )
            rel_obj_type = _as_opt_str(raw_notif.get("relatedObjectType")) or (
                "Conversation" if rel_obj_ext_id else None
            )

            actor_raw = raw_notif.get("actor") if isinstance(raw_notif.get("actor"), dict) else None
            actor_ident: Optional[NormalizedIdentity] = None
            if actor_raw:
                actor_ident = _coerce_normalized_identity(actor_raw, default_ns="linkedin:vanity")
            elif raw_notif.get("actorExternalId"):
                actor_ident = _coerce_normalized_identity(
                    {
                        "externalId": raw_notif.get("actorExternalId"),
                        "namespace": raw_notif.get("actorNamespace") or "linkedin:id",
                        "displayName": raw_notif.get("actorDisplayName"),
                        "profileUrl": raw_notif.get("actorProfileUrl"),
                    },
                    default_ns=str(raw_notif.get("actorNamespace") or "linkedin:id"),
                )
            if actor_ident is not None:
                identities.setdefault(
                    (actor_ident.external_namespace, actor_ident.external_id),
                    actor_ident,
                )

            native_urn = _as_opt_str(raw_notif.get("nativeUrn"))
            raw_ext_id = _as_opt_str(raw_notif.get("externalId"))
            if native_urn:
                canon_notif_id = canonicalize_linkedin_notification_key(native_urn=native_urn)
            elif raw_ext_id and (raw_ext_id.startswith("notif:") or "notification:" in raw_ext_id.lower()):
                canon_notif_id = canonicalize_linkedin_notification_key(
                    native_urn=raw_ext_id if "notification:" in raw_ext_id.lower() else None,
                    notification_type=notif_type,
                    target_url=target_url,
                    related_object_external_id=rel_obj_ext_id,
                    actor_external_id=actor_ident.external_id if actor_ident else None,
                    actor_name=actor_ident.display_name if actor_ident else None,
                    summary=summary,
                )
            elif raw_ext_id and not (target_url or rel_obj_ext_id or summary):
                canon_notif_id = raw_ext_id
            else:
                canon_notif_id = canonicalize_linkedin_notification_key(
                    native_urn=native_urn,
                    notification_type=notif_type,
                    target_url=target_url,
                    related_object_external_id=rel_obj_ext_id,
                    actor_external_id=actor_ident.external_id if actor_ident else None,
                    actor_name=actor_ident.display_name if actor_ident else None,
                    summary=summary,
                )

            if canon_notif_id in seen_notif_keys:
                continue
            seen_notif_keys.add(canon_notif_id)

            recipient_id = _as_opt_str(raw_notif.get("recipientExternalId")) or fallback_recipient
            recipient_ns = _as_opt_str(raw_notif.get("recipientNamespace")) or (
                "linkedin:id" if _is_native_member_id(recipient_id) else "linkedin:vanity"
            )
            identities.setdefault(
                (recipient_ns, recipient_id),
                NormalizedIdentity(
                    external_id=recipient_id,
                    external_namespace=recipient_ns,
                    identity_type="person" if _is_native_member_id(recipient_id) else "unknown",
                    native_profile_id=recipient_id if _is_native_member_id(recipient_id) else None,
                ),
            )

            rel_ts = _dedupe_relative_timestamp(_as_opt_str(raw_notif.get("relativeTimestamp")))
            notif_created_at = _as_opt_str(raw_notif.get("createdAt"))
            if not notif_created_at and rel_ts:
                parsed_rel = parse_relative_timestamp(rel_ts, reference_dt=reference_dt)
                if parsed_rel is not None:
                    notif_created_at = parsed_rel.isoformat()
            elif not notif_created_at and reference_dt is not None:
                notif_created_at = reference_dt.isoformat()

            is_read = raw_notif.get("isRead") if isinstance(raw_notif.get("isRead"), bool) else None
            read_at = _as_opt_str(raw_notif.get("readAt"))
            if not read_at and is_read is True and reference_dt is not None:
                read_at = reference_dt.isoformat()

            notifications.append(
                NormalizedNotification(
                    external_id=canon_notif_id,
                    external_namespace=str(raw_notif.get("namespace") or "linkedin:notification"),
                    recipient_external_id=recipient_id,
                    recipient_namespace=recipient_ns,
                    notification_type=notif_type,
                    related_object_type=rel_obj_type,
                    related_object_external_id=rel_obj_ext_id,
                    read_at=read_at,
                    actor_external_id=actor_ident.external_id if actor_ident else None,
                    actor_namespace=actor_ident.external_namespace if actor_ident else None,
                    actor_display_name=actor_ident.display_name if actor_ident else None,
                    summary=summary,
                    source_url=_as_opt_str(raw_notif.get("sourceUrl")) or top_source_url,
                    target_url=target_url,
                    relative_timestamp=rel_ts,
                    created_at=notif_created_at,
                    is_read=is_read,
                )
            )

        people = [
            NormalizedPerson(
                name=ident.display_name,
                identity_external_id=ident.external_id,
                identity_namespace=ident.external_namespace,
            )
            for ident in identities.values()
            if ident.identity_type == "person" and ident.native_profile_id and ident.display_name
        ]

        return NormalizedBundle(
            platform=NormalizedPlatformMetadata(platform_id="linkedin"),
            connections=tuple(connections.values()),
            identities=tuple(identities.values()),
            people=tuple(people),
            conversations=tuple(conversations),
            mentions=tuple(all_mentions),
            notifications=tuple(notifications),
        )

    def _normalize_como_html(
        self, html: str, *, extra_html_blocks: list[str] | None = None
    ) -> NormalizedBundle:
        como_t_values: list[str] = []
        scripts: list[str] = []
        has_toasts_title = False

        queue: list[str] = [html, *(extra_html_blocks or [])]
        while queue:
            block = queue.pop(0)
            parser = _ComoHtmlExtractor()
            parser.feed(block)
            parser.close()
            como_t_values.extend(parser.como_t_values)
            scripts.extend(parser.rehydration_scripts)
            if parser.has_toasts_title:
                has_toasts_title = True
            queue.extend(parser.embedded_html_blocks)

        platform = _parse_como_t(como_t_values)
        payloads, record_table = _extract_rehydration_payloads(scripts)

        identities: dict[tuple[str, str], NormalizedIdentity] = {}
        people: dict[tuple[str, str], NormalizedPerson] = {}
        connections: dict[str, NormalizedConnection] = {}
        conversations: list[NormalizedConversation] = []
        seen_conv_keys: set[str] = set()
        all_mentions: list[NormalizedMention] = []
        warnings: list[str] = []

        def register_identity(identity: Optional[NormalizedIdentity]) -> Optional[NormalizedIdentity]:
            if identity is None:
                return None
            key = (identity.external_namespace, identity.external_id)
            existing = identities.get(key)
            if existing is None:
                identities[key] = identity
                chosen = identity
            else:
                chosen = NormalizedIdentity(
                    external_id=existing.external_id,
                    external_namespace=existing.external_namespace,
                    identity_type=(
                        existing.identity_type
                        if existing.identity_type != "unknown"
                        else identity.identity_type
                    ),
                    native_profile_id=existing.native_profile_id or identity.native_profile_id,
                    entity_urn=existing.entity_urn or identity.entity_urn,
                    vanity_name=existing.vanity_name or identity.vanity_name,
                    display_name=existing.display_name or identity.display_name,
                    profile_url=existing.profile_url or identity.profile_url,
                    image_url=existing.image_url or identity.image_url,
                    description=existing.description or identity.description,
                )
                identities[key] = chosen

            # Only propose a Person candidate when explicit personal native ID + display name exist
            if (
                chosen.identity_type == "person"
                and chosen.native_profile_id
                and chosen.display_name
            ):
                people.setdefault(
                    key,
                    NormalizedPerson(
                        name=chosen.display_name,
                        identity_external_id=chosen.external_id,
                        identity_namespace=chosen.external_namespace,
                    ),
                )
            return chosen

        # Track whether notification/event nav chrome was seen (must NOT fabricate entities)
        saw_notification_chrome = has_toasts_title
        saw_event_nav = False
        discovered_viewer_id: Optional[str] = None
        discovered_non_iter_id: Optional[str] = None
        self_profile_identity: Optional[NormalizedIdentity] = None

        for root in payloads:
            if discovered_viewer_id is None:
                discovered_viewer_id = _as_opt_str(
                    _find_first_prop(root, ("viewerProfileId",), record_table)
                )
            if discovered_non_iter_id is None:
                discovered_non_iter_id = _as_opt_str(
                    _find_first_prop(root, ("currentUserNonIterableProfileId",), record_table)
                )

            # 1) PlatformConnection & self-profile identities
            for vn, elem in _find_view_nodes(
                root, {"identity-module", "identity-self-profile"}, record_table
            ):
                viewer_id = _as_opt_str(_find_first_prop(elem, ("viewerProfileId",), record_table))
                non_iter_id = _as_opt_str(
                    _find_first_prop(elem, ("currentUserNonIterableProfileId",), record_table)
                )
                conn_id = viewer_id or non_iter_id
                raw_self = _extract_identity_from_subtree(elem, record_table)
                if raw_self is not None and conn_id and not raw_self.native_profile_id:
                    raw_self = NormalizedIdentity(
                        external_id=raw_self.external_id,
                        external_namespace=raw_self.external_namespace,
                        identity_type=raw_self.identity_type,
                        native_profile_id=conn_id,
                        entity_urn=raw_self.entity_urn,
                        vanity_name=raw_self.vanity_name,
                        display_name=raw_self.display_name,
                        profile_url=raw_self.profile_url,
                        image_url=raw_self.image_url,
                        description=raw_self.description,
                    )
                self_identity = register_identity(raw_self)
                if vn == "identity-self-profile" and self_identity is not None:
                    self_profile_identity = self_identity
                if conn_id and conn_id not in connections:
                    connections[conn_id] = NormalizedConnection(
                        platform_id="linkedin",
                        external_id=conn_id,
                        external_namespace="linkedin:connection",
                        viewer_profile_id=viewer_id,
                        current_user_non_iterable_profile_id=non_iter_id,
                        account_identity_external_id=(
                            self_identity.external_id if self_identity else conn_id
                        ),
                    )

            # 2) Secondary/standalone identities in feed headers
            for _, elem in _find_view_nodes(
                root, {"feed-header-actor-image", "feed-header-text"}, record_table
            ):
                register_identity(_extract_identity_from_subtree(elem, record_table))

            # 3) Check nav/badge indicators without fabricating records
            for vn, _ in _find_view_nodes(
                root,
                {"navigation-notifications", "BADGE_NOTIFICATIONS", "nav-more-events"},
                record_table,
            ):
                if vn in ("navigation-notifications", "BADGE_NOTIFICATIONS"):
                    saw_notification_chrome = True
                elif vn == "nav-more-events":
                    saw_event_nav = True

            # 4) Public feed discussions -> Conversation + Message + Mentions + Author Participant
            for _, update_elem in _find_view_nodes(root, {"feed-full-update"}, record_table):
                raw_thread_urn = _find_first_prop(update_elem, ("threadUrn",), record_table)
                thread_urn = _as_opt_str(raw_thread_urn)
                nested_activity_id = _as_opt_str(
                    _find_nested_path(
                        update_elem,
                        ("threadUrn", "threadUrnActivityThreadUrn", "activityUrn", "activityId"),
                        record_table,
                    )
                )
                activity_id = nested_activity_id or _as_opt_str(
                    _find_first_prop(update_elem, ("activityId",), record_table)
                )
                activity_urn = _as_opt_str(
                    _find_first_prop(update_elem, ("activityUrn",), record_table)
                )
                root_urn = _as_opt_str(
                    _find_first_prop(update_elem, ("rootUrn",), record_table)
                )
                post_slug_url = _as_opt_str(
                    _find_first_prop(update_elem, ("postSlugUrl",), record_table)
                )
                update_urn = _as_opt_str(
                    _find_first_prop(update_elem, ("updateUrn",), record_table)
                )

                conv_external_id = thread_urn or activity_id or root_urn or post_slug_url or update_urn
                msg_external_id = root_urn or update_urn or activity_urn or activity_id or post_slug_url or thread_urn

                # Author from feed-actor (plus image & sub-description)
                actor_nodes = _find_view_nodes(
                    update_elem,
                    {"feed-actor", "feed-actor-image", "feed-actor-sub-description"},
                    record_table,
                )
                author_identity: Optional[NormalizedIdentity] = None
                relative_ts: Optional[str] = None
                actor_desc: Optional[str] = None

                merged_actor_text: Optional[str] = None
                for vn, a_elem in actor_nodes:
                    text_val = _extract_text_ordered(a_elem, record_table).strip()
                    if vn == "feed-actor" and text_val and not merged_actor_text:
                        merged_actor_text = text_val
                    elif vn == "feed-actor-sub-description" and text_val:
                        actor_desc = text_val
                        ts_match = re.search(
                            r"\b(\d+\s*(?:m|h|d|w|mo|yr|min|hr|day|wk)s?\b|now|just now)\b",
                            text_val,
                            re.IGNORECASE,
                        )
                        if ts_match:
                            relative_ts = ts_match.group(1)

                for _, a_elem in actor_nodes:
                    candidate = _extract_identity_from_subtree(
                        a_elem, record_table, fallback_display_name=merged_actor_text
                    )
                    if candidate is not None:
                        if actor_desc and not candidate.description:
                            candidate = NormalizedIdentity(
                                external_id=candidate.external_id,
                                external_namespace=candidate.external_namespace,
                                identity_type=candidate.identity_type,
                                native_profile_id=candidate.native_profile_id,
                                entity_urn=candidate.entity_urn,
                                vanity_name=candidate.vanity_name,
                                display_name=candidate.display_name,
                                profile_url=candidate.profile_url,
                                image_url=candidate.image_url,
                                description=actor_desc,
                            )
                        author_identity = register_identity(candidate)
                        break

                commentary_nodes = _find_view_nodes(
                    update_elem, {"feed-commentary"}, record_table
                )
                commentary_texts: list[str] = []
                msg_mentions: list[NormalizedMention] = []
                seen_msg_mention_ids: set[str] = set()
                for _, c_elem in commentary_nodes:
                    txt = _extract_text_ordered(c_elem, record_table).strip()
                    if txt:
                        commentary_texts.append(txt)
                    if msg_external_id:
                        extracted_mentions, mention_identities = _extract_mentions_from_commentary(
                            c_elem, msg_external_id, record_table
                        )
                        for m_id in mention_identities:
                            register_identity(m_id)
                        for mention in extracted_mentions:
                            if mention.external_id in seen_msg_mention_ids:
                                continue
                            seen_msg_mention_ids.add(mention.external_id)
                            msg_mentions.append(mention)
                            all_mentions.append(mention)

                attachments: list[NormalizedAttachment] = []
                for vn, att_elem in _find_view_nodes(
                    update_elem, {"feed-article", "feed-article-image"}, record_table
                ):
                    att_title = _extract_text_ordered(att_elem, record_table).strip() or _as_opt_str(
                        _find_first_prop(att_elem, ("title",), record_table)
                    )
                    att_url = _as_opt_str(_find_first_prop(att_elem, ("url", "href"), record_table))
                    att_img = _as_opt_str(_find_first_prop(att_elem, ("src", "imageUrl"), record_table))
                    if att_title or att_url or att_img:
                        attachments.append(
                            NormalizedAttachment(
                                kind=vn,
                                title=att_title,
                                url=att_url,
                                image_url=att_img,
                            )
                        )

                body_text = "\n\n".join(commentary_texts).strip()
                if not conv_external_id or (not body_text and not attachments):
                    continue
                if conv_external_id in seen_conv_keys:
                    continue
                seen_conv_keys.add(conv_external_id)

                assert msg_external_id is not None
                msg = NormalizedMessage(
                    external_id=msg_external_id,
                    external_namespace="linkedin:post",
                    content=body_text,
                    message_type="feed_post",
                    conversation_external_id=conv_external_id,
                    author_external_id=author_identity.external_id if author_identity else None,
                    author_namespace=(
                        author_identity.external_namespace if author_identity else "linkedin:id"
                    ),
                    author_display_name=author_identity.display_name if author_identity else None,
                    root_urn=root_urn,
                    post_slug_url=post_slug_url,
                    activity_urn=activity_urn,
                    activity_id=activity_id,
                    update_urn=update_urn,
                    thread_urn=thread_urn,
                    relative_timestamp=relative_ts,
                    attachments=tuple(attachments),
                    mentions=tuple(msg_mentions),
                )

                subject_preview = (body_text.splitlines()[0][:80] if body_text else None) or post_slug_url
                participants = (
                    (author_identity.external_id,) if author_identity is not None else ()
                )
                conversations.append(
                    NormalizedConversation(
                        external_id=conv_external_id,
                        external_namespace="linkedin:thread",
                        subject=subject_preview,
                        conversation_type="feed_post",
                        source_url=post_slug_url,
                        thread_urn=thread_urn,
                        activity_id=activity_id,
                        root_urn=root_urn,
                        post_slug_url=post_slug_url,
                        participant_external_ids=participants,
                        messages=(msg,),
                    )
                )

        if not connections and (discovered_viewer_id or discovered_non_iter_id):
            conn_id = discovered_viewer_id or discovered_non_iter_id
            assert conn_id is not None
            acct_id = (
                self_profile_identity.external_id
                if self_profile_identity is not None
                else conn_id
            )
            connections[conn_id] = NormalizedConnection(
                platform_id="linkedin",
                external_id=conn_id,
                external_namespace="linkedin:connection",
                viewer_profile_id=discovered_viewer_id,
                current_user_non_iterable_profile_id=discovered_non_iter_id,
                account_identity_external_id=acct_id,
            )

        if not scripts:
            warnings.append("No __como_rehydration__ script blocks found in HTML.")
        if saw_notification_chrome:
            warnings.append(
                "Observed notification badge/navigation chrome only; no Notification records created."
            )
        if saw_event_nav:
            warnings.append(
                "Observed nav-more-events navigation control only; no Event records created."
            )

        return NormalizedBundle(
            platform=platform,
            connections=tuple(connections.values()),
            identities=tuple(identities.values()),
            people=tuple(people.values()),
            conversations=tuple(conversations),
            mentions=tuple(all_mentions),
            notifications=(),
            warnings=tuple(warnings),
        )
